"""Offline regression suite. Network test is opt-in; never loads Whisper models."""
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
import warnings

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import burn_subtitles as burn
import download_and_transcribe as download
MOCK_MEDIA = {'streams': [{'codec_type': 'video', 'width': 1920, 'height': 1012, 'codec_name': 'h264'}, {'codec_type': 'audio', 'codec_name': 'aac'}], 'format': {'duration': '2'}}
import srt_utils as srt
from runtime_utils import Redactor, RedactedWriter, run_logged, publish


def cli(script, *args, env=None):
    return subprocess.run([sys.executable, str(ROOT / 'scripts' / script), *map(str, args)],
                          capture_output=True, text=True, encoding='utf-8', env=env)


class SrtTests(unittest.TestCase):
    content = '1\r\n00:00:00,000 --> 00:00:01,000\r\nHello\r\n世界\r\n\r\n'

    def test_encodings_multiline_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'input.srt'
            for encoding in ('utf-8', 'utf-8-sig', 'utf-16'):
                p.write_bytes(self.content.encode(encoding))
                segments = srt.parse_srt_file(p)
                self.assertEqual(segments[0].text, 'Hello\n世界')
                srt.write_srt(segments, p)
                self.assertEqual(srt.parse_srt_file(p), segments)
                self.assertFalse(p.read_bytes().startswith(b'\xef\xbb\xbf'))
            for encoding in ('utf-16-le', 'utf-16-be'):
                p.write_bytes(self.content.encode(encoding))
                with self.assertRaisesRegex(ValueError, 'BOM'):
                    srt.parse_srt_file(p)
            p.write_bytes(b'\xfe\xff' + self.content.encode('utf-16-be'))
            self.assertEqual(srt.parse_srt_file(p)[0].text, 'Hello\n世界')

    def test_carry(self):
        self.assertEqual(srt._seconds_to_ts(59.9996), '00:01:00,000')
        self.assertEqual(srt._seconds_to_ts(3599.9996), '01:00:00,000')
        self.assertEqual(srt._seconds_to_ts(-1), '00:00:00,000')

    def test_merge_reordered_equal_count(self):
        primary = [srt.Segment(1, 0, 1, 'a'), srt.Segment(2, 5, 6, 'b')]
        secondary = [srt.Segment(1, 5, 6, '乙'), srt.Segment(2, 0, 1, '甲')]
        result = srt.merge_bilingual(primary, secondary, strict=True)
        self.assertEqual([x.secondary for x in result], ['甲', '乙'])
        self.assertIsNone(primary[0].secondary)
        self.assertIn('a\n甲', srt.format_srt(result))

    def test_mismatch_endpoints_counts_duplicates(self):
        p = [srt.Segment(1, 0, 1, 'a')]
        for secondary in ([], [srt.Segment(1, 0, 9, 'bad')],
                          [srt.Segment(1, 0, 1, 'a'), srt.Segment(2, 0, 1, 'b')]):
            with self.subTest(secondary=secondary):
                with self.assertRaises(ValueError):
                    srt.merge_bilingual(p, secondary, strict=True)
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter('always')
                    srt.merge_bilingual(p, secondary)
                    self.assertTrue(caught)
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            srt.merge_bilingual(p + p, p, strict=True)


class CliTests(unittest.TestCase):
    def test_all_help(self):
        for script in ('download_and_transcribe.py', 'burn_subtitles.py', 'srt_utils.py', 'check_deps.py',
                       'download_video.py', 'asr_preflight.py', 'media_quality.py'):
            with self.subTest(script=script):
                self.assertEqual(cli(script, '--help').returncode, 0)

    def test_missing_srt_arguments(self):
        for args in ((), ('parse',), ('bilingual',)):
            result = cli('srt_utils.py', *args)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('usage:', result.stderr)
            self.assertNotIn('Traceback', result.stderr)

    def test_cookie_exclusivity_and_output_ambiguity(self):
        result = cli('download_and_transcribe.py', 'https://youtu.be/test', '--cookies', 'file', '--cookies-from-browser', 'chrome')
        self.assertNotEqual(result.returncode, 0)
        result = cli('burn_subtitles.py', 'video.mp4', 'out.mp4', '--dual', 'en.srt', 'zh.srt')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('use -o', result.stderr)


class DownloadTests(unittest.TestCase):
    def test_redaction_keeps_auth_classification_and_partial_writes(self):
        redact = Redactor('http://user:secret@localhost:8080', extractor_args='youtube:po_token=web+mytoken')
        diagnostic = redact("Sign in to confirm you're not a bot. Use --cookies-from-browser chrome")
        self.assertIn('authorization', ' '.join(download.classify_download_error(diagnostic)))
        output = io.StringIO()
        stream = RedactedWriter(output, redact)
        stream.write('http://user:sec')
        stream.flush()
        self.assertEqual(output.getvalue(), '')
        stream.write('ret@localhost:8080 mytoken\n')
        stream.finish()
        self.assertNotIn('secret', output.getvalue())
        self.assertNotIn('mytoken', output.getvalue())

    def test_download_success_uses_fresh_info(self):
        def fake_run(cmd, **kwargs):
            staging = Path(cmd[cmd.index('-o') + 1]).parent
            (staging / 'video.mp4').write_bytes(b'new')
            (staging / 'video.info.json').write_text(json.dumps({'title': 'Fresh', 'duration': 4, 'url': 'signed-secret'}), encoding='utf-8')
        with tempfile.TemporaryDirectory() as tmp, patch.object(download, '_check_tool', return_value='fake'), patch.object(download, 'run_logged', side_effect=fake_run), patch.object(download, 'probe_media', return_value=MOCK_MEDIA):
            video, title, duration = download.download_video('https://youtu.be/test', Path(tmp))
            self.assertEqual(video.read_bytes(), b'new')
            self.assertEqual((title, duration), ('Fresh', '4'))
            self.assertEqual(list(Path(tmp).iterdir()), [video])

    def test_publication_without_hard_links_and_no_clobber(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, target = Path(tmp) / 'source', Path(tmp) / 'target'
            source.write_bytes(b'new')
            with patch('runtime_utils.os.link', side_effect=OSError('unsupported')):
                publish(source, target)
                self.assertEqual(target.read_bytes(), b'new')
                source.write_bytes(b'other')
                with self.assertRaises(FileExistsError):
                    publish(source, target)
                self.assertEqual(target.read_bytes(), b'new')

    def test_command_is_list_and_explicit_auth(self):
        with patch.object(download, '_check_tool', return_value='yt-dlp'):
            cmd = download.build_download_command('https://youtu.be/test', Path('output'))
            self.assertIn('--ignore-config', cmd)
            self.assertNotIn('--cookies', cmd)
            self.assertNotIn('--cookies-from-browser', cmd)
            for key, value, flag in [('cookies', 'some file.txt', '--cookies'),
                                     ('cookies_from_browser', 'chrome:Profile 1', '--cookies-from-browser'),
                                     ('extractor_args', 'youtube:po_token=web+secret;player_client=web', '--extractor-args')]:
                cmd = download.build_download_command('https://youtu.be/test', Path('out'), **{key: value})
                self.assertEqual(cmd[cmd.index(flag)+1], value)
            cmd = download.build_download_command('https://youtu.be/test', Path('out'), js_runtime='node', js_runtime_path='C:/node path/node.exe')
            self.assertIn('node:C:/node path/node.exe', cmd)

    def test_classification(self):
        cases = [('Sign in to confirm you’re not a bot', 'authorization'),
                 ('HTTP Error 403: Forbidden', 'HTTP 403'),
                 ('PO Token missing', 'provider'),
                 ('No supported JavaScript runtime / EJS', 'yt-dlp[default]')]
        for message, expected in cases:
            self.assertIn(expected, ' '.join(download.classify_download_error(message)))

    def test_live_logs_redacted_and_failure_retained(self):
        redact = Redactor('http://myuser:mypassword@proxy:8080', 'cookies-private.txt', 'chrome', 'youtube:po_token=web+secret-token')
        code = "import sys; print('progress 50%', flush=True); print('http://myuser:mypassword@proxy:8080 secret-token Cookie: SID=privatevalue'); print('ERROR: HTTP 403 PO Token missing'); sys.exit(1)"
        output = io.StringIO()
        with contextlib.redirect_stderr(output), self.assertRaisesRegex(RuntimeError, 'HTTP 403') as caught:
            run_logged([sys.executable, '-c', code], redact=redact)
        logs = output.getvalue() + str(caught.exception)
        self.assertIn('progress 50%', logs)
        for secret in ('myuser', 'mypassword', 'secret-token', 'privatevalue', 'cookies-private.txt'):
            self.assertNotIn(secret, logs)
        self.assertNotIn('import sys;', logs)

    def test_stale_output_and_failed_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            video = root / 'video.mp4'
            video.write_bytes(b'old')
            with self.assertRaises(FileExistsError):
                download.download_video('https://youtu.be/test', root)
            with patch.object(download, '_check_tool', return_value='fake'), patch.object(download, 'run_logged', side_effect=RuntimeError('HTTP 403')):
                with self.assertRaisesRegex(RuntimeError, '403'):
                    download.download_video('https://youtu.be/test', root, overwrite=True)
            self.assertEqual(video.read_bytes(), b'old')

    def test_no_result_does_not_reuse_old_video(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'video.mp4').write_bytes(b'old')
            with patch.object(download, '_check_tool', return_value='fake'), patch.object(download, 'run_logged'):
                with self.assertRaisesRegex(RuntimeError, 'without producing'):
                    download.download_video('https://youtu.be/test', root, overwrite=True)

    def test_main_error_json(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(sys, 'argv', ['download', 'https://youtu.be/test', tmp]), patch.object(download, 'download_video', side_effect=RuntimeError("ERROR: Sign in to confirm you're not a bot")):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = download.main()
            result = json.loads(output.getvalue())
            self.assertEqual(code, 1)
            self.assertEqual(result['stage'], 'download')
            self.assertIn('authorization', result['suggestions'][0])

    def test_metadata_and_publication_without_model(self):
        def fake_download(url, directory, *args, **kw):
            video = directory / 'video.mp4'
            video.write_bytes(b'new video')
            return video, 'Title', '2'
        def fake_audio(video, directory):
            audio = directory / 'audio.wav'
            audio.write_bytes(b'wav')
            return audio
        def fake_transcribe(audio, directory, *args):
            p = directory / 'en.srt'
            srt.write_srt([srt.Segment(1, 0, 2, 'Hello')], p)
            return p, 'en'
        with tempfile.TemporaryDirectory() as tmp, patch.object(sys, 'argv', ['download', 'https://youtu.be/test', tmp]), patch.object(download, 'download_video', side_effect=fake_download), patch.object(download, 'extract_audio', side_effect=fake_audio), patch.object(download, 'transcribe', side_effect=fake_transcribe), patch.object(download, 'probe_media', return_value=MOCK_MEDIA), patch.object(download, 'platform_subtitles', return_value=None):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(download.main(), 0)
            result = json.loads(output.getvalue())
            self.assertEqual(json.loads((Path(tmp)/'metadata.json').read_text(encoding='utf-8')), result)
            self.assertTrue(all(Path(p).is_file() for p in result['files'].values()))

    def test_cuda_warmup_consumes_lazy_segments(self):
        consumed = []
        def segments():
            consumed.append(True)
            yield None
        from unittest.mock import Mock
        fake_numpy = Mock()
        model = Mock()
        model.transcribe.return_value = (segments(), None)
        with patch.dict(sys.modules, {'numpy': fake_numpy}):
            download._warmup_cuda(model)
        self.assertEqual(consumed, [True])


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'ffmpeg/ffprobe not installed')
class FfmpegTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name) / "中文 space apostrophe' comma, semi;"
        cls.root.mkdir()
        cls.video = cls.root / "video' ,;.mp4"
        result = subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=black:s=640x360:d=2:r=12', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(cls.video)], capture_output=True)
        if result.returncode:
            raise RuntimeError(result.stderr.decode(errors='replace'))
        cls.en = cls.root / "en' ,;.srt"
        cls.zh = cls.root / "中文' ,;.srt"
        cls.bi = cls.root / "双语' ,;.srt"
        srt.write_srt([srt.Segment(1, 0, 2, 'English subtitle')], cls.en)
        srt.write_srt([srt.Segment(1, 0, 2, '中文字幕')], cls.zh)
        srt.create_bilingual_srt(cls.zh, cls.en, cls.bi, strict=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_all_modes_special_paths_and_visible_pixels(self):
        for mode, args in [('single', [self.zh]), ('bilingual', [self.bi, '--bilingual']), ('dual', ['--dual', self.en, self.zh])]:
            with self.subTest(mode=mode):
                output = self.root / "new directory' ,;" / f'{mode}.mp4'
                result = cli('burn_subtitles.py', self.video, *args, '-o', output, '--encoder', 'libx264', '--preset', 'ultrafast')
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(json.loads(result.stdout)['status'], 'ok')
                probe = subprocess.run(['ffmpeg', '-v', 'error', '-ss', '0.5', '-i', str(output), '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'gray', '-'], capture_output=True)
                self.assertEqual(probe.returncode, 0)
                self.assertGreater(sum(pixel > 60 for pixel in probe.stdout), 20, 'Subtitle pixels must be visible')
                self.assertNotEqual(cli('burn_subtitles.py', self.video, *args, '-o', output).returncode, 0)

    def test_legacy_output_and_overwrite(self):
        output = self.root / 'legacy.mp4'
        for extra in ([], ['--overwrite']):
            result = cli('burn_subtitles.py', self.video, self.zh, output, '--encoder', 'libx264', '--preset', 'ultrafast', *extra)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def test_invalid_parameters_and_same_path(self):
        for kwargs in ({'font_size': 0}, {'margin_v': -1}, {'crf': 52}, {'preset': 'invalid'}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                burn.burn_subtitles(self.video, self.zh, self.root / 'invalid.mp4', **kwargs)
        with self.assertRaisesRegex(ValueError, 'different paths'):
            burn.burn_subtitles(self.video, self.zh, self.video, overwrite=True)

    def test_ffmpeg_failure_no_traceback_or_partial_output(self):
        corrupt = self.root / 'broken.mp4'
        corrupt.write_bytes(b'not video')
        output = self.root / 'failed.mp4'
        result = cli('burn_subtitles.py', corrupt, self.zh, '-o', output, '--encoder', 'libx264')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout)['stage'], 'burn')
        self.assertNotIn('Traceback', result.stderr + result.stdout)
        self.assertFalse(output.exists())


class NetworkTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('YOUTUBE_TEST_URL'), 'Set YOUTUBE_TEST_URL for optional download-only E2E')
    def test_optional_youtube(self):
        with tempfile.TemporaryDirectory() as tmp:
            try:
                video, _, _ = download.download_video(os.environ['YOUTUBE_TEST_URL'], Path(tmp), '480p')
                self.assertGreater(video.stat().st_size, 0)
            except RuntimeError as exc:
                if 'not a bot' in str(exc).lower():
                    self.assertIn('authorization', ' '.join(download.classify_download_error(str(exc))))
                    self.skipTest('Controlled external YouTube authentication restriction; suggestions verified')
                raise


if __name__ == '__main__':
    unittest.main()
