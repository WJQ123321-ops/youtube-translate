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
from contextlib import redirect_stdout, redirect_stderr
from urllib.parse import urlsplit
from runtime_utils import Redactor, RedactedWriter, run_logged, publish, reject_existing
from pathlib import Path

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


def download_video(url, out_dir, quality='best', proxy=None, *, overwrite=False,
                   cookies=None, cookies_from_browser=None, extractor_args=None,
                   js_runtime=None, js_runtime_path=None):
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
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
        publish(video, target, overwrite)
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
    model_size: str = 'base',
    language: str = 'en',
    device: str = 'auto',
) -> tuple[Path, str]:
    """Transcribe audio with faster-whisper, output SRT named <lang>.srt."""
    _check_python_pkg('faster_whisper', 'faster-whisper')
    from faster_whisper import WhisperModel

    print(f"\n[3/3] Transcribing (model={model_size}, lang={language}, device={device})...", file=sys.stderr)
    print(f"  (first run downloads the model — this may take a moment)", file=sys.stderr)

    # If auto, try CUDA first and fall back to CPU only for CUDA init errors
    if device == 'auto':
        try:
            compute_type = 'default'
            model = WhisperModel(model_size, device='cuda', compute_type=compute_type)
            _warmup_cuda(model)
            device = 'cuda'
            print(f"  Using CUDA GPU", file=sys.stderr)
        except Exception as e:
            if _is_cuda_init_error(e):
                print("  CUDA unavailable; falling back to CPU", file=sys.stderr)
                device = 'cpu'
                compute_type = 'int8'
                model = WhisperModel(model_size, device='cpu', compute_type=compute_type)
            else:
                # Not a CUDA init error (wrong model name, download failure, etc.)
                raise
    else:
        compute_type = 'int8' if device == 'cpu' else 'default'
        model = WhisperModel(model_size, device=device, compute_type=compute_type)

    segments_gen, info = model.transcribe(
        str(audio_path),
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
    srt_path = out_dir / f'{lang_code}.srt'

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

def main():
    ap = argparse.ArgumentParser(
        description='Download YouTube video → extract audio → transcribe to SRT',
    )
    ap.add_argument('url', help='YouTube video URL')
    ap.add_argument('output_dir', nargs='?', default='outputs/youtube-translate',
                    help='Output directory (default: ./outputs/youtube-translate)')
    ap.add_argument('--model', default='base',
                    help='Whisper model size (default: base)')
    ap.add_argument('--language', default='en',
                    help='Source language code (default: en)')
    ap.add_argument('--device', default='auto', choices=['cpu', 'cuda', 'auto'],
                    help='cpu | cuda | auto (default: auto)')
    ap.add_argument('--quality', default='best',
                    choices=['best', '1080p', '720p', '480p'],
                    help='best | 1080p | 720p | 480p (default: best)')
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
        existing = [out_dir / name for name in ('video.mp4', 'audio.wav', 'metadata.json')]
        existing += list(out_dir.glob('*.srt')) if args.language == 'auto' else [out_dir / f'{args.language}.srt']
        reject_existing(existing, args.overwrite)
        set_proxy_env(proxy)
        with tempfile.TemporaryDirectory(prefix='.pipeline-', dir=out_dir) as tmp:
            staging = Path(tmp)
            stage = 'download'
            video_path, title, duration = download_video(
                args.url, staging, args.quality, proxy, cookies=args.cookies,
                cookies_from_browser=args.cookies_from_browser, extractor_args=args.extractor_args,
                js_runtime=args.js_runtime, js_runtime_path=args.js_runtime_path)
            stage = 'extract_audio'
            audio_path = extract_audio(video_path, staging)
            stage = 'transcribe'
            # Third-party Python progress must not corrupt the final JSON.
            logs = RedactedWriter(sys.stderr, redact)
            try:
                with redirect_stdout(logs), redirect_stderr(logs):
                    srt_path, language = transcribe(audio_path, staging, args.model, args.language, args.device)
            finally:
                logs.finish()
            stage = 'publish'
            files = {'video': str(out_dir / video_path.name), 'audio': str(out_dir / audio_path.name),
                     'srt_source': str(out_dir / srt_path.name), 'metadata': str(out_dir / 'metadata.json')}
            summary = {'status': 'ok', 'url': args.url, 'title': title, 'duration': duration,
                       'detected_language': language, 'model': args.model,
                       'files': files, 'output_dir': str(out_dir)}
            metadata = staging / 'metadata.json'
            metadata.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
            artifacts = [video_path, audio_path, srt_path, metadata]
            reject_existing([out_dir / p.name for p in artifacts], args.overwrite)
            for path in artifacts:
                publish(path, out_dir / path.name, args.overwrite)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        message = redact(str(exc))
        suggestions = classify_download_error(message) if stage == 'download' else ['Correct the reported issue and retry. Existing outputs require --overwrite.']
        print(json.dumps({'status': 'error', 'stage': stage, 'message': message,
                          'suggestions': suggestions}, ensure_ascii=False))
        return 1


if __name__ == '__main__':
    sys.exit(main())
