#!/usr/bin/env python3
"""Download YouTube, extract audio and transcribe source SRT.

Uses isolated staging, explicit authentication options and redacted live logs.
Deno is the recommended EJS runtime, not a PO Token generator.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import wave
from contextlib import redirect_stdout, redirect_stderr
from urllib.parse import urlsplit
from runtime_utils import Redactor, RedactedWriter, run_logged, publish, reject_existing, check_directory, probe_media, fingerprint, save_json
from stage_state import State
from srt_utils import validate_srt, parse_srt_file, write_srt
from pathlib import Path
from media_quality import media_details, require_quality
from asr_preflight import load_asr_config

# Fix Windows console encoding so ✓/✗/⚠/→/— don't crash on GBK terminals.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


# ── proxy & environment helpers ────────────────────────────────────

def _normalise_proxy_server(server: str) -> str | None:
    """Normalise a WinINET ProxyServer value into a proxy URL.

    Handles both registry forms:
      "host:port"                            → http://host:port
      "http=h:p;https=h:p;socks=host:port"   → first of https / http / socks

    SOCKS addresses get a socks5:// scheme (WinINET only says "socks", which
    in practice is SOCKS5 for tools like Clash) so yt-dlp and requests can
    actually use them.
    """
    server = server.strip()
    if not server:
        return None

    is_socks = False
    if '=' in server:
        addr_by_proto: dict[str, str] = {}
        for part in server.split(';'):
            if '=' in part:
                proto, addr = part.split('=', 1)
                addr_by_proto[proto.strip().lower()] = addr.strip()
        addr = (addr_by_proto.get('https') or addr_by_proto.get('http')
                or addr_by_proto.get('socks'))
        if not addr:
            return None
        is_socks = not (addr_by_proto.get('https') or addr_by_proto.get('http'))
    else:
        addr = server
        if addr.lower().startswith(('socks5://', 'socks4://', 'socks://')):
            if addr.lower().startswith('socks://'):
                addr = 'socks5://' + addr[len('socks://'):]
            return addr

    if addr.lower().startswith(('http://', 'https://', 'socks4://', 'socks5://')):
        return addr
    return ('socks5://' if is_socks else 'http://') + addr


def detect_system_proxy() -> str | None:
    """Detect system proxy (Windows registry, then env vars)."""
    # 1. Windows registry
    if sys.platform == 'win32':
        try:
            import winreg
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r'Software\Microsoft\Windows\CurrentVersion\Internet Settings',
            )
            enable, _ = winreg.QueryValueEx(key, 'ProxyEnable')
            if enable:
                server, _ = winreg.QueryValueEx(key, 'ProxyServer')
                winreg.CloseKey(key)
                return _normalise_proxy_server(server)
            winreg.CloseKey(key)
        except Exception:
            pass

    # 2. Environment variables
    for var in ('HTTPS_PROXY', 'https_proxy', 'HTTP_PROXY', 'http_proxy'):
        val = os.environ.get(var)
        if val:
            return val

    return None


def ensure_deno_on_path(deno_path: str | None = None) -> str | None:
    """Ensure deno is available on PATH. Returns deno version or None.

    If deno_path points to a directory, that directory is added to PATH.
    If it points to a file, its parent directory is added.
    """
    if deno_path:
        p = Path(deno_path).expanduser().resolve()
        if p.is_dir():
            deno_dir = str(p)
            # Check for deno binary in this directory (account for .exe on Windows)
            exe_name = 'deno.exe' if sys.platform == 'win32' else 'deno'
            if not (p / exe_name).exists() and not (p / 'deno').exists():
                print(f"  WARNING: deno binary not found in directory: {p}", file=sys.stderr)
        elif p.is_file():
            deno_dir = str(p.parent)
        else:
            # Path doesn't exist; use parent as directory and warn
            deno_dir = str(p.parent)
            print(f"  WARNING: --deno-path does not exist: {p}", file=sys.stderr)

        # Add to PATH using proper path-segment comparison (not substring match)
        path_dirs = os.environ.get('PATH', '').split(os.pathsep)
        if deno_dir not in path_dirs:
            os.environ['PATH'] = deno_dir + os.pathsep + os.environ.get('PATH', '')

    if shutil.which('deno'):
        try:
            r = subprocess.run(['deno', '--version'], capture_output=True, text=True, timeout=10)
            return r.stdout.split('\n')[0] if r.stdout else 'found'
        except Exception:
            return 'found'
    return None


def set_proxy_env(proxy: str | None):
    """Set proxy environment variables for Python (HuggingFace downloads)."""
    if proxy:
        os.environ['HTTPS_PROXY'] = proxy
        os.environ['HTTP_PROXY'] = proxy
        os.environ['https_proxy'] = proxy
        os.environ['http_proxy'] = proxy


# ── helpers ────────────────────────────────────────────────────────

def _run(cmd: list[str], **kw):
    run_logged(cmd, **kw)


def _check_tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        hint = 'pip install -U "yt-dlp[default]"' if name == 'yt-dlp' else 'Install ffmpeg and add it to PATH'
        raise RuntimeError(f'{name} not found. {hint}')
    return path


def _check_python_pkg(pkg: str, pip_name: str | None = None):
    try:
        __import__(pkg)
    except ImportError as exc:
        raise RuntimeError(f'Install Python dependency: pip install {pip_name or pkg}') from exc


# ── step 1: download ───────────────────────────────────────────────

# Format selectors that prefer H.264 (avc1) over AV1 (av01).
# H.264 is preferred for playback compatibility, not as a bypass for HTTP 403.
# Audio: prefer MP4 (mp4a) audio tracks for best compatibility.
# Note: we do NOT select a specific language track; yt-dlp picks the
# default/best audio track. Fallbacks retain both separate and combined formats.
def quality_format(quality):
    limit = '' if quality == 'best' else f'[height<={quality[:-1]}]'
    # Prefer H.264/AAC but retain separate best-video/audio alternatives.
    return (f'bestvideo{limit}[vcodec^=avc1]+bestaudio[acodec^=mp4a]/'
            f'bestvideo{limit}+bestaudio/best{limit}')


_QUALITY_FORMATS = {quality: quality_format(quality) for quality in ('best', '1080p', '720p', '480p')}


def build_download_command(url, out_dir, quality='best', proxy=None,
                           cookies=None, cookies_from_browser=None,
                           extractor_args=None, js_runtime=None, js_runtime_path=None):
    if cookies and cookies_from_browser:
        raise ValueError('--cookies and --cookies-from-browser are mutually exclusive')
    cmd = [_check_tool('yt-dlp'), '--ignore-config', '--no-playlist',
           '--newline', '--progress', '--no-simulate',
           '--merge-output-format', 'mp4', '--remux-video', 'mp4',
           '-f', _QUALITY_FORMATS[quality], '-o', str(out_dir / 'video.%(ext)s'),
           '--write-info-json', '--retries', '2', '--fragment-retries', '2',
           '--socket-timeout', '30']
    for flag, value in (('--proxy', proxy), ('--cookies', cookies),
                        ('--cookies-from-browser', cookies_from_browser),
                        ('--extractor-args', extractor_args)):
        if value:
            cmd.extend([flag, str(value)])
    if js_runtime_path and not js_runtime:
        raise ValueError('--js-runtime-path requires --js-runtime')
    if js_runtime:
        runtime = js_runtime + (':' + str(js_runtime_path) if js_runtime_path else '')
        cmd.extend(['--no-js-runtimes', '--js-runtimes', runtime])
    cmd.extend(['--', url])
    return cmd


def classify_download_error(message):
    lower = message.lower().replace('’', "'")
    suggestions = []
    if 'not a bot' in lower or 'sign in to confirm' in lower:
        suggestions.append('YouTube requires authentication. Only with explicit user authorization, retry using --cookies FILE or --cookies-from-browser BROWSER; never read browser cookies automatically.')
    if '403' in lower:
        suggestions.append('HTTP 403 can have several causes: update yt-dlp, check network/proxy and review the accompanying authentication, EJS or PO Token diagnostics.')
    if any(x in lower for x in ('po token', 'po_token', 'po-token')):
        suggestions.append('Review the official PO Token Guide. Deno does not generate PO Tokens by itself. Explain any third-party provider and let the user decide before installing it; --extractor-args accepts authorized configuration.')
    if any(x in lower for x in ('javascript', 'js runtime', 'ejs', 'challenge', 'nsig')):
        suggestions.append('Install/update with pip install -U "yt-dlp[default]" and configure a supported EJS runtime: Deno (recommended), Node or QuickJS via --js-runtime [--js-runtime-path PATH].')
    return suggestions or ['Check the retained yt-dlp diagnostic and network access; update with pip install -U "yt-dlp[default]". No automatic authentication or unbounded retry is performed.']


def download_video(url, out_dir, quality='1080p', proxy=None, *, overwrite=False,
                   cookies=None, cookies_from_browser=None, extractor_args=None,
                   js_runtime=None, js_runtime_path=None):
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    check_directory(out_dir)
    target = out_dir / 'video.mp4'
    reject_existing([target], overwrite)
    redact = Redactor(proxy, cookies, cookies_from_browser, extractor_args)
    print('[1/3] Downloading video (bounded retries)...', file=sys.stderr, flush=True)
    if proxy:
        print('Proxy: [provided; credentials hidden]', file=sys.stderr)
    if cookies or cookies_from_browser:
        print('Authentication: [provided]', file=sys.stderr)
    with tempfile.TemporaryDirectory(prefix='.download-', dir=out_dir) as tmp:
        staging = Path(tmp)
        cmd = build_download_command(url, staging, quality, proxy, cookies,
                                     cookies_from_browser, extractor_args,
                                     js_runtime, js_runtime_path)
        run_logged(cmd, redact=redact)
        video = staging / 'video.mp4'
        if not video.is_file() or not video.stat().st_size:
            raise RuntimeError('yt-dlp finished without producing a nonempty video.mp4')
        info_path = staging / 'video.info.json'
        info = json.loads(info_path.read_text(encoding='utf-8'))
        require_quality(media_details(probe_media(video)), quality)
        publish(video, target, overwrite)
        probe_media(target)
        # Never publish raw info JSON: it may contain signed media URLs/tokens.
        return target, redact(info.get('title', 'Unknown')), str(info.get('duration', 0))


# ── step 2: extract audio ──────────────────────────────────────────

def extract_audio(video_path: Path, out_dir: Path) -> Path:
    """Extract 16 kHz mono WAV from video using ffmpeg."""
    ffmpeg = _check_tool('ffmpeg')
    audio_path = out_dir / 'audio.wav'

    print("\n[2/3] Extracting audio...", file=sys.stderr)
    cmd = [
        ffmpeg, '-y',
        '-i', str(video_path),
        '-vn',                    # no video
        '-acodec', 'pcm_s16le',   # 16-bit PCM
        '-ar', '16000',           # 16 kHz (whisper requirement)
        '-ac', '1',               # mono
        '-nostats',               # suppress progress stats (avoids log spam)
        '-loglevel', 'error',     # only show errors
        str(audio_path),
    ]
    _run(cmd)

    print(f"  ✓ Audio: {audio_path.name}  ({audio_path.stat().st_size // 1024} KB)", file=sys.stderr)
    return audio_path


# ── step 3: transcribe ─────────────────────────────────────────────

def _is_cuda_init_error(exc: Exception) -> bool:
    """Heuristic: does this exception look like a CUDA initialization /
    runtime-library error (safe to fall back to CPU), rather than a
    wrong model name, download failure, or permission error (which should
    be surfaced to the user)?"""
    msg = str(exc).lower()
    keywords = [
        'cuda', 'cudnn', 'cublas', 'cufft', 'curand', 'cusolver', 'cusparse',
        'nvidia', 'gpu', 'could not load library', 'no kernel image',
        'device-side assert', 'not compiled with cuda', 'no cuda-capable',
        'cuda-capable device', 'driver version', 'nvrtc',
    ]
    return any(kw in msg for kw in keywords)


def _warmup_cuda(model) -> None:
    """Force CUDA runtime libraries to load by transcribing 1s of silence.

    CTranslate2 loads CUDA libs lazily — a model constructed with
    device='cuda' succeeds even when e.g. cublas64_12.dll is missing, and
    only fails later inside the real transcribe() call. Running this
    warmup inside the try block makes such errors surface early so the
    CPU fallback can actually trigger.
    """
    import numpy as np
    segments, _ = model.transcribe(np.zeros(16000, dtype=np.float32), beam_size=1)
    list(segments)


def transcribe(
    audio_path: Path,
    out_dir: Path,
    model_size: str = 'large-v3-turbo',
    language: str = 'en',
    device: str = 'cuda',
    model_dir: str | None = None,
) -> tuple[Path, str]:
    """Transcribe audio with faster-whisper, output SRT named <lang>.srt."""
    _check_python_pkg('faster_whisper', 'faster-whisper')
    from faster_whisper import WhisperModel
    import numpy as np
    runtime_config = load_asr_config()
    if model_size == runtime_config['model_name']:
        model_size = runtime_config['model']

    # The extractor produces mono 16 kHz PCM WAV. Reading it directly avoids
    # coupling transcription to PyAV's changing open() API.
    with wave.open(str(audio_path), 'rb') as stream:
        if (stream.getframerate(), stream.getnchannels(), stream.getsampwidth()) != (16000, 1, 2):
            raise ValueError('ASR input must be mono 16 kHz signed 16-bit PCM WAV')
        samples = np.frombuffer(stream.readframes(stream.getnframes()), dtype=np.int16).astype(np.float32) / 32768

    if device != 'cpu':
        from asr_preflight import inspect_gpu
        inspect_gpu('cuda')  # Fail before downloading weights when CUDA libraries are unavailable.

    print(f"\n[3/3] Transcribing (model={model_size}, lang={language}, device={device})...", file=sys.stderr)
    print(f"  (first run downloads the model — this may take a moment)", file=sys.stderr)

    # A CUDA failure stops this stage. CPU and smaller models are explicit choices.
    device = 'cpu' if device == 'cpu' else 'cuda'
    compute_type = 'int8' if device == 'cpu' else runtime_config['compute_type']
    model = WhisperModel(model_size, device=device, compute_type=compute_type, download_root=model_dir)
    if device == 'cuda':
        _warmup_cuda(model)

    segments_gen, info = model.transcribe(
        samples,
        language=language if language != 'auto' else None,
        beam_size=5,
        vad_filter=True,
        vad_parameters=dict(
            min_silence_duration_ms=500,
            speech_pad_ms=200,
        ),
    )

    print(f"  Detected language: {info.language} (prob: {info.language_probability:.2f})", file=sys.stderr)
    print(f"  Duration: {info.duration:.1f}s", file=sys.stderr)

    # Name the SRT after the actual source language — requested code, or the
    # detected one for --language auto — so a Japanese transcription isn't
    # misleadingly called en.srt. (--language en keeps the common en.srt.)
    lang_code = language if language != 'auto' else (info.language or 'unknown')
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,30}', lang_code):
        raise ValueError('Invalid source language code')
    srt_path = out_dir / ('zh.source.srt' if lang_code == 'zh' else f'{lang_code}.srt')

    # Build SRT
    import srt_utils
    segments: list[srt_utils.Segment] = []
    for i, seg in enumerate(segments_gen, 1):
        text = seg.text.strip()
        if text:
            segments.append(srt_utils.Segment(
                index=i,
                start=seg.start,
                end=seg.end,
                text=text,
            ))
            if i % 100 == 0:
                print(f"  ...{i} segments transcribed", file=sys.stderr)

    srt_utils.write_srt(segments, srt_path)
    print(f"  ✓ SRT: {srt_path.name}  ({len(segments)} segments)", file=sys.stderr)

    return srt_path, info.language


# ── main ───────────────────────────────────────────────────────────


def platform_subtitles(args, staging, proxy, redact):
    """Fetch a selected language track without downloading media again."""
    if args.language == 'auto':
        return None  # No safe track selection until actual language is known.
    cmd = build_download_command(args.url, staging, args.quality, proxy,
                                 args.cookies, args.cookies_from_browser,
                                 args.extractor_args, args.js_runtime, args.js_runtime_path)
    cmd[-2:-2] = ['--skip-download', '--write-subs', '--write-auto-subs',
                  '--sub-langs', args.language, '--sub-format', 'srt/vtt/best',
                  '--convert-subs', 'srt']
    run_logged(cmd, redact=redact)
    candidate = staging / f'video.{args.language}.srt'
    if not candidate.exists():
        return None
    # Preserve the converted platform source verbatim; never silently drop blocks.
    target = staging / ('zh.source.srt' if args.language == 'zh' else f'{args.language}.srt')
    shutil.copyfile(candidate, target)
    try:
        validate_srt(target)
    except ValueError as exc:
        print(f'Platform subtitles unusable ({exc}); using speech recognition.', file=sys.stderr)
        return None
    return target


def run_pipeline(args, out_dir, proxy, redact, set_stage):
    check_directory(out_dir)
    if not (out_dir / 'stages.json').exists():
        reject_existing([out_dir / 'metadata.json', out_dir / 'video.mp4',
                         out_dir / 'audio.wav', *out_dir.glob('*.srt')], args.overwrite)
    state = State(out_dir, {'url': args.url, 'quality': args.quality}, args.overwrite)
    set_stage('download')
    video = state.reuse('download', {}, probe_media)
    if video is None:
        video, title, duration = download_video(
            args.url, out_dir, args.quality, proxy, overwrite=args.overwrite,
            cookies=args.cookies, cookies_from_browser=args.cookies_from_browser,
            extractor_args=args.extractor_args, js_runtime=args.js_runtime,
            js_runtime_path=args.js_runtime_path)
        require_quality(media_details(probe_media(video)), args.quality)
        state.complete('download', video, {}, title=title, duration=duration)
    video_quality = require_quality(media_details(probe_media(video)), args.quality)
    record = state.data['stages']['download']
    if not (out_dir / 'metadata.json').exists() or args.overwrite:
        save_json({'status': 'video_ready', 'url': args.url, 'title': record['title'],
                   'duration': record['duration'], 'video_quality': video_quality,
                   'requested_quality': args.quality, 'files': {'video': str(video)},
                   'access_verified': 'current process only; cross-session unverified'},
                  out_dir / 'metadata.json')
    base = {'video': fingerprint(video), 'language': args.language}
    params = {**base, 'model': args.model, 'device': args.device, 'model_dir': args.model_dir,
              'source_srt': fingerprint(args.source_srt) if args.source_srt else None,
              'origin': args.subtitle_origin, 'platform': not args.no_platform_subtitles}
    set_stage('source_subtitles')
    source = state.reuse('source_subtitles', params, validate_srt)
    audio = None
    if source is None:
        if args.language != 'auto':
            reject_existing([out_dir / ('zh.source.srt' if args.language == 'zh' else f'{args.language}.srt')], args.overwrite)
        with tempfile.TemporaryDirectory(prefix='.source-', dir=out_dir) as tmp:
            staging = Path(tmp)
            origin = None
            if args.source_srt:
                if args.language == 'auto':
                    raise ValueError('--source-srt requires the actual --language code')
                source = staging / ('zh.source.srt' if args.language == 'zh' else f'{args.language}.srt')
                validate_srt(args.source_srt)
                shutil.copyfile(args.source_srt, source)
                origin = args.subtitle_origin
            elif not args.no_platform_subtitles:
                source = platform_subtitles(args, staging, proxy, redact)
                if source:
                    origin = 'platform (manual or automatic caption track)'
            if source is None:
                set_stage('extract_audio')
                audio_params = {'video': fingerprint(video), 'rate': 16000, 'channels': 1}
                audio = state.reuse('extract_audio', audio_params, lambda p: probe_media(p, 'audio'))
                if audio is None:
                    reject_existing([out_dir / 'audio.wav'], args.overwrite)
                    extracted = extract_audio(video, staging)
                    probe_media(extracted, 'audio')
                    audio = out_dir / 'audio.wav'
                    publish(extracted, audio, args.overwrite)
                    probe_media(audio, 'audio')
                    state.complete('extract_audio', audio, audio_params)
                set_stage('transcribe')
                logs = RedactedWriter(sys.stderr, redact)
                try:
                    with redirect_stdout(logs), redirect_stderr(logs):
                        source, _ = transcribe(audio, staging, args.model, args.language, args.device, args.model_dir)
                finally:
                    logs.finish()
                origin = 'speech_recognition (faster-whisper)'
            validate_srt(source)
            target = out_dir / source.name
            publish(source, target, args.overwrite)
            source = target
            validate_srt(source)
            if origin.startswith('speech_recognition'):
                state.complete('transcribe', source, params)
            state.complete('source_subtitles', source, params, origin=origin)
    set_stage('handoff_source')
    files = {'video': str(video), 'srt_source': str(source), 'metadata': str(out_dir / 'metadata.json')}
    audio_record = state.data['stages'].get('extract_audio')
    if audio_record and audio_record['params']['video'] == fingerprint(video):
        audio = state.reuse('extract_audio', audio_record['params'], lambda p: probe_media(p, 'audio'))
        files['audio'] = str(audio)
    summary = {'status': 'ok', 'stage': 'source_ready', 'url': args.url,
               'title': record['title'], 'duration': record['duration'],
               'requested_quality': args.quality, 'video_quality': video_quality,
               'detected_language': source.stem.removesuffix('.source'), 'model': args.model,
               'subtitle_origin': state.data['stages']['source_subtitles']['origin'],
               'access_verified': 'current process only; ordinary-user/cross-session access unverified',
               'files': files, 'output_dir': str(out_dir)}
    save_json(summary, out_dir / 'metadata.json')
    return summary

def main():
    asr_config = load_asr_config()
    ap = argparse.ArgumentParser(
        description='Download YouTube video → extract audio → transcribe to SRT',
    )
    ap.add_argument('url', help='YouTube video URL')
    ap.add_argument('output_dir', nargs='?', default='outputs/youtube-translate',
                    help='Output directory (default: ./outputs/youtube-translate)')
    ap.add_argument('--model', default=asr_config['model'],
                    help='Whisper model (default: large-v3-turbo; smaller models only when explicitly selected)')
    ap.add_argument('--model-dir', default=asr_config['model_dir'],
                    help='Shared model cache (not a disposable task directory)')
    ap.add_argument('--language', default='en',
                    help='Source language code (default: en)')
    ap.add_argument('--device', default=asr_config['device'], choices=['cpu', 'cuda', 'auto'],
                    help='cpu | cuda | auto (default: cuda; GPU errors stop, CPU is an explicit choice)')
    ap.add_argument('--quality', default='1080p',
                    choices=['best', '1080p', '720p', '480p'],
                    help='best | 1080p | 720p | 480p (default: 1080p; actual resolution is checked)')
    ap.add_argument('--proxy', default=None,
                    help='HTTP/SOCKS proxy URL (auto-detected from system if omitted)')
    ap.add_argument('--deno-path', default=None,
                    help='Path to deno executable directory or binary (auto-detected if omitted)')
    auth = ap.add_mutually_exclusive_group()
    auth.add_argument('--cookies', metavar='FILE', help='Explicitly authorized Netscape cookie file')
    auth.add_argument('--cookies-from-browser', metavar='BROWSER', help='Only after user authorization; never used by default')
    ap.add_argument('--extractor-args', metavar='VALUE', help='Explicit yt-dlp extractor configuration; may contain secrets')
    ap.add_argument('--js-runtime', choices=['deno', 'node', 'quickjs', 'bun'])
    ap.add_argument('--js-runtime-path', help='Runtime executable or directory')
    ap.add_argument('--overwrite', action='store_true', help='Replace generated artifacts only after successful processing')
    ap.add_argument('--source-srt', type=Path, help='Existing usable subtitle; skips platform fetch and ASR')
    ap.add_argument('--subtitle-origin', choices=['platform', 'speech_recognition', 'user_supplied'], default='user_supplied')
    ap.add_argument('--no-platform-subtitles', action='store_true', help='Explicitly use ASR when no local source SRT is supplied')
    args = ap.parse_args()
    stage = 'setup'
    proxy = args.proxy or detect_system_proxy()
    redact = Redactor(proxy, args.cookies, args.cookies_from_browser, args.extractor_args)
    try:
        host = (urlsplit(args.url).hostname or '').lower()
        if urlsplit(args.url).scheme not in ('http', 'https') or not (host in ('youtu.be', 'youtube.com') or host.endswith('.youtube.com')):
            raise ValueError('Provide an HTTP(S) YouTube URL')
        if args.language != 'auto' and not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,30}', args.language):
            raise ValueError('Invalid source language code')
        if args.deno_path:
            if args.js_runtime or args.js_runtime_path:
                raise ValueError('--deno-path cannot be combined with --js-runtime or --js-runtime-path')
            args.js_runtime, args.js_runtime_path = 'deno', args.deno_path
        if args.js_runtime_path and not args.js_runtime:
            raise ValueError('--js-runtime-path requires --js-runtime')
        if args.cookies and not Path(args.cookies).is_file():
            raise ValueError('The provided cookie file does not exist')
        out_dir = Path(args.output_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        set_proxy_env(proxy)
        def set_stage(value):
            nonlocal stage
            stage = value
        summary = run_pipeline(args, out_dir, proxy, redact, set_stage)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        message = redact(str(exc))
        suggestions = (['Inspect the named file and parent permissions with icacls; test read access from the intended ordinary-user session. No elevation, ACL reset or automatic redownload.'] if isinstance(exc, PermissionError) else classify_download_error(message) if stage == 'download' else ['Retry with the same source and parameters to reuse verified stages. Changed or untracked outputs require a new directory or explicit --overwrite.'])
        print(json.dumps({'status': 'error', 'stage': stage, 'message': message,
                          'suggestions': suggestions}, ensure_ascii=False))
        return 1


if __name__ == '__main__':
    sys.exit(main())
