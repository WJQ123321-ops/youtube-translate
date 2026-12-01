"""Offline behavioral tests; Windows access tests do not impersonate another user."""
import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import download_and_transcribe as download
MOCK_MEDIA = {'streams': [{'codec_type': 'video', 'width': 1920, 'height': 1012, 'codec_name': 'h264'}, {'codec_type': 'audio', 'codec_name': 'aac'}], 'format': {'duration': '2'}}
import review_workflow as review
import runtime_utils as runtime
import srt_utils as srt
from stage_state import State
from test_skill import cli


def pair(directory, language='en'):
    source, zh = directory / f'{language}.srt', directory / 'translation.srt'
    srt.write_srt([srt.Segment(1, 0, 2, 'English first\nEnglish second')], source)
    srt.write_srt([srt.Segment(1, 0, 2, '中文第一行\n中文第二行')], zh)
    return source, zh


class PublicationTests(unittest.TestCase):
    def test_copy_and_commit_failures_preserve_old(self):
        for operation in ('shutil.copyfileobj', 'os.replace'):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as tmp:
                source, target = Path(tmp) / 'source', Path(tmp) / 'target'
                source.write_bytes(b'new'); target.write_bytes(b'old')
                with patch('runtime_utils.' + operation, side_effect=PermissionError('simulated ACL denial')):
                    with self.assertRaises(PermissionError):
                        runtime.publish(source, target, True)
                self.assertEqual(target.read_bytes(), b'old')
                self.assertEqual(source.read_bytes(), b'new')
                self.assertFalse(list(Path(tmp).glob('.publish-*')))

    @unittest.skipUnless(os.name == 'nt', 'Windows file-object check')
    def test_windows_new_file_object_not_source_hardlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, target = Path(tmp) / 'source', Path(tmp) / 'target'
            alias = Path(tmp) / 'source-alias'
            source.write_bytes(b'contents')
            os.link(source, alias)
            with patch('runtime_utils.os.link', side_effect=AssertionError('must not hardlink publication')):
                runtime.publish(source, target)
            self.assertFalse(alias.samefile(target))
            self.assertEqual(alias.read_bytes(), target.read_bytes())

    @unittest.skipUnless(os.name == 'nt' and shutil.which('powershell'), 'Windows ACL inheritance check')
    def test_windows_destination_inherits_instead_of_source_protected_acl(self):
        # Modify ONLY a disposable fixture's inheritance flag, retaining all its
        # existing grants. No elevation, denial, directory reset or impersonation.
        with tempfile.TemporaryDirectory() as tmp:
            source, target = Path(tmp) / 'source', Path(tmp) / 'target'
            source.write_bytes(b'fixture')
            env = dict(os.environ, YT_ACL_FIXTURE=str(source))
            command = "$acl = Get-Acl -LiteralPath $env:YT_ACL_FIXTURE; $acl.SetAccessRuleProtection($true, $true); Set-Acl -LiteralPath $env:YT_ACL_FIXTURE -AclObject $acl; (Get-Acl -LiteralPath $env:YT_ACL_FIXTURE).AreAccessRulesProtected"
            before = subprocess.run([shutil.which('pwsh') or 'powershell', '-NoProfile', '-NonInteractive', '-Command', command], env=env, capture_output=True, text=True, check=True)
            self.assertEqual(before.stdout.strip(), 'True')
            runtime.publish(source, target)
            env['YT_ACL_FIXTURE'] = str(target)
            after = subprocess.run([shutil.which('pwsh') or 'powershell', '-NoProfile', '-NonInteractive', '-Command', '(Get-Acl -LiteralPath $env:YT_ACL_FIXTURE).AreAccessRulesProtected'], env=env, capture_output=True, text=True, check=True)
            self.assertEqual(after.stdout.strip(), 'False')
            self.assertEqual(target.read_bytes(), b'fixture')

    def test_commit_race_cannot_clobber(self):
        if os.name != 'nt':
            self.skipTest('Windows rename race')
        with tempfile.TemporaryDirectory() as tmp:
            source, target = Path(tmp) / 'source', Path(tmp) / 'target'
            source.write_bytes(b'new')
            rename = os.rename
            def race(a, b):
                target.write_bytes(b'competitor')
                return rename(a, b)
            with patch('runtime_utils.os.rename', side_effect=race), self.assertRaises(FileExistsError):
                runtime.publish(source, target)
            self.assertEqual(target.read_bytes(), b'competitor')


class WorkflowTests(unittest.TestCase):
    def test_delivery_publication_failure_resumes_completed_stages(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            source, zh = pair(directory)
            publish = review.publish
            def fail_prompt(source, target, overwrite=False):
                if target.name == 'review_prompt.txt':
                    raise PermissionError(f'simulated publication denial: {target}')
                return publish(source, target, overwrite)
            with patch.object(review, 'publish', side_effect=fail_prompt), self.assertRaises(PermissionError):
                review.deliver(source, zh, directory / 'out', 'en', 'platform')
            preserved = runtime.fingerprint(directory / 'out/bilingual.srt')
            result = review.deliver(source, zh, directory / 'out', 'en', 'platform')
            self.assertFalse(result['burned'])
            self.assertEqual(runtime.fingerprint(directory / 'out/bilingual.srt'), preserved)

    def test_permission_failure_does_not_trigger_download(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp); p = directory / 'video.mp4'; p.write_bytes(b'mock')
            state = State(directory, {'url': 'https://youtu.be/one', 'quality': '1080p'})
            state.complete('download', p, {}, title='One', duration='2')
            with patch.object(sys, 'argv', ['download', 'https://youtu.be/one', tmp]), patch('stage_state.fingerprint', side_effect=PermissionError(f'read denied: {p}')), patch.object(download, 'download_video', side_effect=AssertionError('must not redownload')):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(download.main(), 1)
            self.assertIn(str(p), json.loads(output.getvalue())['message'])

    def test_delivery_stops_preserves_originals_and_resumes(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            source, zh = pair(directory)
            before = [p.read_bytes() for p in (source, zh)]
            with patch('burn_subtitles.burn_subtitles', side_effect=AssertionError('delivery must never burn')):
                result = review.deliver(source, zh, directory / 'delivery', 'en', 'platform')
                again = review.deliver(source, zh, directory / 'delivery', 'en', 'platform')
            self.assertEqual(result['status'], 'awaiting_external_review')
            self.assertFalse(result['burned']); self.assertFalse(again['burned'])
            self.assertEqual([p.read_bytes() for p in (source, zh)], before)
            entries = srt.validate_srt(directory / 'delivery/bilingual.srt')
            self.assertEqual(entries[0].text, '中文第一行\n中文第二行\nEnglish first\nEnglish second')
            self.assertEqual({Path(p).name for p in result['files']}, {'en.srt', 'zh.srt', 'bilingual.srt', 'review_prompt.txt'})
            self.assertFalse(list(directory.rglob('*.mp4')))
            state = json.loads((directory / 'delivery/stages.json').read_text(encoding='utf-8'))
            self.assertTrue({'translation', 'awaiting_review'}.issubset(state['stages']))

    def test_non_english_and_source_chinese_do_not_collide(self):
        for language in ('ja', 'zh'):
            with self.subTest(language=language), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                source, zh = pair(directory, language)
                result = review.deliver(source, zh, directory / 'out', language, 'speech_recognition')
                names = {Path(p).name for p in result['files']}
                self.assertNotIn('en.srt', names)
                self.assertIn('zh.source.srt' if language == 'zh' else 'ja.srt', names)

    def test_strict_validation_rejects_silent_loss_counts_and_timing(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            source, zh = pair(directory)
            good = zh.read_text(encoding='utf-8')
            for bad in (good + '\ninvalid block\n', good.replace('1\n', '7\n', 1),
                        good.replace('00:00:02,000', '00:00:03,000'), '',
                        good + '\n2\n00:00:02,000 --> 00:00:03,000\nextra\n'):
                zh.write_text(bad, encoding='utf-8')
                with self.assertRaises(ValueError):
                    review.deliver(source, zh, directory / 'out', 'en', 'platform')

    def test_bilingual_cli_default_and_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            source, zh = pair(directory)
            for order in ('zh-first', 'source-first'):
                out = directory / f'{order}.srt'
                result = cli('srt_utils.py', 'bilingual', source, zh, out, '--strict', '--order', order)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(srt.validate_srt(out)[0].text.splitlines()[0], '中文第一行' if order == 'zh-first' else 'English first')

    def test_transcription_failure_keeps_download_and_reuses(self):
        def fake_download(url, directory, *a, **kw):
            path = directory / 'video.mp4'; path.write_bytes(b'validated mock video')
            return path, 'Test', '2'
        def fake_audio(video, directory):
            path = directory / 'audio.wav'; path.write_bytes(b'validated mock audio')
            return path
        def good_transcribe(audio, directory, *a):
            p = directory / 'en.srt'
            srt.write_srt([srt.Segment(1, 0, 2, 'Hello')], p)
            return p, 'en'
        with tempfile.TemporaryDirectory() as tmp, patch.object(download, 'probe_media', return_value=MOCK_MEDIA), patch.object(download, 'platform_subtitles', return_value=None), patch.object(download, 'download_video', side_effect=fake_download) as dl, patch.object(download, 'extract_audio', side_effect=fake_audio) as audio:
            argv = ['download', 'https://youtu.be/first', tmp]
            def run():
                output = io.StringIO()
                with patch.object(sys, 'argv', argv), contextlib.redirect_stdout(output):
                    code = download.main()
                return code, json.loads(output.getvalue())
            with patch.object(download, 'transcribe', side_effect=RuntimeError('model failure')):
                code, result = run()
            self.assertEqual((code, result['stage']), (1, 'transcribe'))
            self.assertTrue((Path(tmp) / 'video.mp4').is_file())
            self.assertTrue((Path(tmp) / 'audio.wav').is_file())
            self.assertTrue((Path(tmp) / 'metadata.json').is_file())
            with patch.object(download, 'transcribe', side_effect=good_transcribe) as asr:
                self.assertEqual(run()[0], 0)
                self.assertEqual(run()[0], 0)
                self.assertEqual(asr.call_count, 1)
            self.assertEqual(dl.call_count, 1); self.assertEqual(audio.call_count, 1)
            argv[1] = 'https://youtu.be/different'
            self.assertEqual(run()[0], 1)
            argv[1] = 'https://youtu.be/first'
            (Path(tmp) / 'video.mp4').write_bytes(b'partial')
            self.assertEqual(run()[0], 1)
            self.assertEqual(dl.call_count, 1)

    def test_stage_parameters_and_untracked_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp); p = directory / 'video.mp4'; p.write_bytes(b'valid')
            state = State(directory, {'url': 'one'})
            self.assertIsNone(state.reuse('download', {}, lambda p: None))
            state.complete('download', p, {'quality': '720p'})
            self.assertIsNone(state.reuse('download', {'quality': '1080p'}, lambda p: None))
            with self.assertRaises(ValueError):
                State(directory, {'url': 'two'})

    def test_existing_platform_subtitle_skips_audio_and_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp); output = directory / 'out'; output.mkdir()
            source, _ = pair(directory)
            def fake_download(url, directory, *a, **kw):
                p = directory / 'video.mp4'; p.write_bytes(b'valid mock')
                return p, 'Test', '2'
            with patch.object(sys, 'argv', ['download', 'https://youtu.be/one', str(output), '--source-srt', str(source), '--subtitle-origin', 'platform']), patch.object(download, 'download_video', side_effect=fake_download), patch.object(download, 'probe_media', return_value=MOCK_MEDIA), patch.object(download, 'extract_audio', side_effect=AssertionError('must skip')), patch.object(download, 'transcribe', side_effect=AssertionError('must skip')), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(download.main(), 0)
            metadata = json.loads((output / 'metadata.json').read_text(encoding='utf-8'))
            self.assertEqual(metadata['subtitle_origin'], 'platform')
            self.assertFalse((output / 'audio.wav').exists())

    def test_default_platform_fetch_skips_media_redownload_and_asr(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            commands = []
            def fake_download(url, output, *a, **kw):
                path = output / 'video.mp4'; path.write_bytes(b'validated mock video')
                return path, 'One', '2'
            def platform_command(cmd, **kw):
                commands.append(cmd)
                self.assertIn('--skip-download', cmd)
                staging = Path(cmd[cmd.index('-o') + 1]).parent
                srt.write_srt([srt.Segment(1, 0, 2, 'Platform source')], staging / 'video.en.srt')
            with patch.object(sys, 'argv', ['download', 'https://youtu.be/one', tmp]), patch.object(download, 'download_video', side_effect=fake_download), patch.object(download, 'probe_media', return_value=MOCK_MEDIA), patch.object(download, '_check_tool', return_value='mock-yt-dlp'), patch.object(download, 'run_logged', side_effect=platform_command), patch.object(download, 'extract_audio', side_effect=AssertionError('must skip')), patch.object(download, 'transcribe', side_effect=AssertionError('must skip')), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(download.main(), 0)
            self.assertEqual(len(commands), 1)
            self.assertEqual(srt.validate_srt(directory / 'en.srt')[0].text, 'Platform source')
            metadata = json.loads((directory / 'metadata.json').read_text(encoding='utf-8'))
            self.assertTrue(metadata['subtitle_origin'].startswith('platform'))


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'ffmpeg/ffprobe needed')
class LocalRenderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.directory = Path(self.tmp.name)
        self.source, self.zh = pair(self.directory)
        self.video = self.directory / 'video.mp4'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=black:s=640x480:d=2:r=12',
                        '-f', 'lavfi', '-i', 'sine=frequency=440:duration=2',
                        '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-shortest', str(self.video)], check=True, capture_output=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_real_video_audio_survive_asr_failure_and_retry(self):
        out = self.directory / 'pipeline'
        def local_download(url, directory, *a, **kw):
            target = directory / 'video.mp4'
            shutil.copyfile(self.video, target)
            runtime.probe_media(target)
            return target, 'Local fixture', '2'
        args = ['download', 'https://youtu.be/local_fixture', str(out), '--no-platform-subtitles', '--quality', '480p']
        with patch.object(sys, 'argv', args), patch.object(download, 'download_video', side_effect=local_download) as dl, patch.object(download, 'transcribe', side_effect=RuntimeError('simulated model failure')):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(download.main(), 1)
                runtime.probe_media(out / 'video.mp4')
                runtime.probe_media(out / 'audio.wav', 'audio')
                with patch.object(download, 'extract_audio', side_effect=AssertionError('must reuse real audio')):
                    self.assertEqual(download.main(), 1)
            self.assertEqual(dl.call_count, 1)
        self.assertEqual(runtime.fingerprint(out / 'video.mp4'), runtime.fingerprint(self.video))

    def test_missing_font_is_not_a_pass(self):
        import burn_subtitles as burn
        with patch.object(burn, 'detect_cjk_font', return_value=None), self.assertRaisesRegex(ValueError, 'No Chinese font'):
            burn.burn_subtitles(self.video, self.zh, self.directory / 'missing-font.mp4')
        self.assertFalse((self.directory / 'missing-font.mp4').exists())

    def test_reviewed_local_preview_then_full_and_changed_input_rejected(self):
        output = self.directory / 'render'
        base = [self.source, self.zh, output, '--video', self.video, '--reviewed', '--mode', 'dual', '--encoder', 'libx264', '--quality', '480p']
        denied = cli('review_workflow.py', 'burn', *base)
        self.assertNotEqual(denied.returncode, 0)
        preview = cli('review_workflow.py', 'preview', *base)
        self.assertEqual(preview.returncode, 0, preview.stdout + preview.stderr)
        self.assertFalse((output / 'video_subtitled.mp4').exists())
        self.assertEqual(srt.validate_srt(output / 'bilingual.reviewed.srt')[0].text.splitlines()[0], '中文第一行')
        # Test-only caller attestation checks the gate; it is NOT a visual QA claim.
        full = cli('review_workflow.py', 'burn', *base, '--preview-checked')
        self.assertEqual(full.returncode, 0, full.stdout + full.stderr)
        runtime.probe_media(output / 'video_subtitled.mp4')
        self.zh.write_text(self.zh.read_text(encoding='utf-8').replace('第一行', '改动行'), encoding='utf-8')
        changed = cli('review_workflow.py', 'burn', *base, '--preview-checked', '--overwrite')
        self.assertNotEqual(changed.returncode, 0)
        self.assertIn('changed', changed.stdout)
        no_auth = cli('review_workflow.py', 'preview', self.source, self.zh, output, '--video', self.video)
        self.assertNotEqual(no_auth.returncode, 0)

    def test_actual_bilingual_and_dual_layout_pixels(self):
        # Give source a red font and Chinese green. Pixel y positions identify
        # each language after real libass rendering, including multiline text.
        self.source.write_text(self.source.read_text(encoding='utf-8').replace('English first\nEnglish second', '<font color="#FF0000">English first\nEnglish second</font>'), encoding='utf-8')
        self.zh.write_text(self.zh.read_text(encoding='utf-8').replace('中文第一行\n中文第二行', '<font color="#00FF00">中文第一行\n中文第二行</font>'), encoding='utf-8')
        for mode in ('bilingual', 'dual'):
            for order in ('zh-first', 'source-first'):
                out = self.directory / f'{mode}-{order}.mp4'
                bi = self.directory / f'{order}.srt'
                if not bi.exists():
                    src, zh = srt.validate_pair(self.source, self.zh)
                    srt.write_srt(srt.merge_bilingual(zh, src, 0, True) if order == 'zh-first' else srt.merge_bilingual(src, zh, 0, True), bi)
                args = [bi, '--bilingual'] if mode == 'bilingual' else ['--dual', self.source, self.zh, '--order', order]
                result = cli('burn_subtitles.py', self.video, *args, '-o', out, '--encoder', 'libx264', '--font-size', '20')
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                frame = subprocess.run(['ffmpeg', '-v', 'error', '-ss', '0.5', '-i', str(out), '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'], capture_output=True, check=True).stdout
                red, green = [], []
                for i in range(0, len(frame), 3):
                    r, g, b = frame[i:i+3]
                    y = (i // 3) // 640
                    if r > 80 and r > g * 1.8 and r > b * 1.8: red.append(y)
                    if g > 80 and g > r * 1.8 and g > b * 1.8: green.append(y)
                self.assertTrue(red and green, (mode, order))
                if order == 'zh-first': self.assertLess(max(green), min(red), (mode, order))
                else: self.assertLess(max(red), min(green), (mode, order))


if __name__ == '__main__':
    unittest.main()
