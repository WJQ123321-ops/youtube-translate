#!/usr/bin/env python3
"""Check dependencies; --install upgrades only yt-dlp[default] and faster-whisper.

Deno is the recommended EJS runtime, not a PO Token generator.
No models or PO Token providers are installed.
"""
from __future__ import annotations
import argparse
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
from runtime_utils import run_logged, Redactor


def has_package(name):
    return importlib.util.find_spec(name) is not None


def check_runtime(name, path=None):
    executable = path or shutil.which('qjs' if name == 'quickjs' else name)
    if executable and Path(executable).is_dir():
        executable = str(Path(executable) / (('qjs' if name == 'quickjs' else name) + ('.exe' if sys.platform == 'win32' else '')))
    if not executable:
        return False
    try:
        cmd = [executable, 'eval', 'console.log(1)'] if name == 'deno' else [executable, '-e', 'console.log(1)']
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return r.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--install', action='store_true', help='Explicitly upgrade pip packages; no models/providers')
    ap.add_argument('--require-asr', action='store_true',
                    help='Require faster-whisper only when speech recognition is actually needed')
    ap.add_argument('--js-runtime', choices=['deno', 'node', 'quickjs', 'bun'], default='deno')
    ap.add_argument('--js-runtime-path', help='Runtime executable or directory')
    args = ap.parse_args()
    try:
        if args.install:
            run_logged([sys.executable, '-m', 'pip', 'install', '-U', 'yt-dlp[default]', 'faster-whisper'])
        state = {'yt-dlp': bool(shutil.which('yt-dlp')), 'ffmpeg': bool(shutil.which('ffmpeg')),
                 'ffprobe': bool(shutil.which('ffprobe')), 'faster-whisper': has_package('faster_whisper'),
                 'js-runtime': check_runtime(args.js_runtime, args.js_runtime_path)}
        for name, ok in state.items():
            print(f'{name}: {"OK" if ok else "MISSING"}', file=sys.stderr)
        print('EJS: pip install -U "yt-dlp[default]" includes matching challenge scripts; official standalone binaries bundle EJS. Runtime probe checks executability, not version compatibility.', file=sys.stderr)
        print('Deno is recommended for EJS; Node/QuickJS are alternatives. Bun is deprecated. PO Token is separate: explain a provider and obtain user approval before installation.', file=sys.stderr)
        print('Current runtime versions/setup: https://github.com/yt-dlp/yt-dlp/wiki/EJS', file=sys.stderr)
        required = [ok for name, ok in state.items() if name != 'faster-whisper' or args.require_asr]
        ready = all(required)
        print(json.dumps({'status': 'ok' if ready else 'error', 'dependencies': state,
                          'asr_required': args.require_asr, 'runtime': args.js_runtime}))
        return 0 if ready else 1
    except Exception as exc:
        print(json.dumps({'status': 'error', 'stage': 'dependencies', 'message': Redactor()(exc)}))
        return 1


if __name__ == '__main__':
    sys.exit(main())
