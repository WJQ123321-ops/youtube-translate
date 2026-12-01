"""Regression tests for low-resolution delivery and incomplete renders."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
import wave
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import media_quality as quality
import review_workflow as review
import asr_preflight
import download_and_transcribe as download
import download_video as video_only
import check_deps


def media(width=1920, height=1012, duration=488.374, audio=True):
    streams = [{'codec_type': 'video', 'width': width, 'height': height, 'codec_name': 'h264'}]
    if audio:
        streams.append({'codec_type': 'audio', 'codec_name': 'aac'})
    return {'streams': streams, 'format': {'duration': str(duration)}}


class QualityGateTests(unittest.TestCase):
    def test_low_source_rejected_and_native_crop_accepted(self):
        with self.assertRaisesRegex(ValueError, '854x450.*below 1080p'):
            quality.require_quality(quality.media_details(media(854, 450)))
        self.assertEqual(quality.require_quality(quality.media_details(media()))['height'], 1012)
        quality.require_quality(quality.media_details(media(1080, 1920)))
        quality.require_quality(quality.media_details(media(1440, 1080)))

    def test_render_rejects_resizing_truncation_and_audio_loss(self):
        for bad, message in [(media(854, 450), 'dimensions'),
                             (media(duration=228.374), 'duration'),
                             (media(audio=False), 'audio')]:
            with self.subTest(message=message), patch.object(quality, 'probe_media', side_effect=[media(), bad]):
                with self.assertRaisesRegex(ValueError, message):
                    quality.verify_render('source.mp4', 'result.mp4')
        with patch.object(quality, 'probe_media', side_effect=[media(), media(duration=488.36)]):
            self.assertTrue(quality.verify_render('source.mp4', 'result.mp4')['duration_verified'])

    def test_low_source_cannot_enter_preview_encoder(self):
        with tempfile.TemporaryDirectory() as tmp:
            srt = Path(tmp) / 'reviewed.srt'
            srt.write_text('1\n00:00:00,000 --> 00:00:02,000\n中文\nEnglish\n', encoding='utf-8')
            args = SimpleNamespace(reviewed=True, skip_review=False, bilingual_input=True,
                                   chinese=None, mode='bilingual', source=srt,
                                   video=Path(tmp)/'low.mp4', quality='1080p')
            with patch.object(quality, 'probe_media', return_value=media(854, 450)), \
                 patch('burn_subtitles.burn_subtitles', side_effect=AssertionError('must not encode')):
                with self.assertRaisesRegex(ValueError, 'Quality gate'):
                    review.render(args)

    def test_publish_verifies_before_consuming_and_cleans_only_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job = root/'work'/'job'; job.mkdir(parents=True)
            neighbor = root/'work'/'neighbor'; neighbor.mkdir()
            marker = neighbor/'keep'; marker.write_bytes(b'unrelated')
            original = job/'video.mp4'; original.write_bytes(b'original')
            render = job/'render.mp4'; render.write_bytes(b'finished')
            final = root/'outputs'/'final.mp4'
            with patch.object(quality.Path, 'cwd', return_value=root), \
                 patch.object(quality, 'probe_media', return_value=media()):
                result = quality.publish_video(original, render, final, cleanup_work_dir=job)
            self.assertEqual(final.read_bytes(), b'finished')
            self.assertTrue(result['duration_verified'])
            self.assertFalse(job.exists())
            self.assertEqual(marker.read_bytes(), b'unrelated')

    def test_invalid_render_never_replaces_old_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); job=root/'work'/'job'; job.mkdir(parents=True)
            original=job/'video.mp4'; original.write_bytes(b'original')
            render=job/'render.mp4'; render.write_bytes(b'bad')
            final=root/'old.mp4'; final.write_bytes(b'old')
            with patch.object(quality.Path,'cwd',return_value=root), \
                 patch.object(quality,'probe_media',side_effect=[media(),media(duration=5)]):
                with self.assertRaisesRegex(ValueError,'duration'):
                    quality.publish_video(original,render,final,cleanup_work_dir=job)
            self.assertEqual(final.read_bytes(),b'old')
            self.assertTrue(render.exists())


class AsrReadinessTests(unittest.TestCase):
    def test_asr_dependency_is_only_required_for_asr_route(self):
        import contextlib, io
        for required, expected in [(False,0),(True,1)]:
            argv=['deps']+(['--require-asr'] if required else [])
            output=io.StringIO()
            with patch.object(sys,'argv',argv), patch.object(check_deps,'has_package',return_value=False), \
                 patch.object(check_deps,'check_runtime',return_value=True), \
                 patch.object(check_deps.shutil,'which',return_value='tool'), \
                 contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(check_deps.main(),expected)
            self.assertEqual(json.loads(output.getvalue())['asr_required'],required)

    def test_visible_gpu_with_missing_cublas_is_not_ready(self):
        ct=SimpleNamespace(__version__='test', get_cuda_device_count=lambda:1,
                           get_supported_compute_types=lambda device:{'int8_float16'})
        with patch.dict(sys.modules,{'ctranslate2':ct}), \
             patch.object(asr_preflight.sys,'platform','win32'), \
             patch.object(asr_preflight.ctypes,'WinDLL',side_effect=OSError('missing DLL'),create=True):
            with self.assertRaisesRegex(RuntimeError,'cublas64_12.dll'):
                asr_preflight.inspect_gpu()

    def test_missing_gpu_dependency_stops_before_model_download(self):
        constructor=MagicMock()
        with tempfile.TemporaryDirectory() as tmp:
            audio=Path(tmp)/'audio.wav'
            with wave.open(str(audio),'wb') as stream:
                stream.setnchannels(1); stream.setsampwidth(2); stream.setframerate(16000)
                stream.writeframes(bytes(32000))
            with patch.dict(sys.modules,{'faster_whisper':SimpleNamespace(WhisperModel=constructor),'numpy':MagicMock()}), \
                 patch.object(download,'_check_python_pkg'), \
                 patch.object(asr_preflight,'inspect_gpu',side_effect=RuntimeError('cublas missing')):
                with self.assertRaisesRegex(RuntimeError,'cublas missing'):
                    download.transcribe(audio,Path(tmp))
            constructor.assert_not_called()


class VideoOnlyTests(unittest.TestCase):
    def test_download_and_resume_do_not_recognize_or_fetch_subtitles(self):
        import contextlib,io
        def fetch(url,directory,*args,**kwargs):
            video=directory/'video.mp4'; video.write_bytes(b'video')
            return video,'Test','488.374'
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(sys,'argv',['video','https://youtu.be/test',tmp]), \
             patch.object(video_only,'download_video',side_effect=fetch) as downloader, \
             patch.object(quality,'probe_media',return_value=media()), \
             patch.object(download,'transcribe',side_effect=AssertionError('must not recognize')), \
             patch.object(download,'platform_subtitles',side_effect=AssertionError('must not fetch subtitles')):
            for _ in range(2):
                output=io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(video_only.main(),0)
                result=json.loads(output.getvalue())
                self.assertFalse(result['asr_run'])
                self.assertEqual(result['video_quality']['width'],1920)
            self.assertEqual(downloader.call_count,1)
            self.assertFalse(list(Path(tmp).glob('*.srt')))


if __name__ == '__main__':
    unittest.main()
