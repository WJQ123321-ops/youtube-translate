"""Download only the requested native video; never fetch subtitles or run ASR."""
import argparse
import json
from pathlib import Path
import sys
from urllib.parse import urlsplit
from download_and_transcribe import download_video, detect_system_proxy
from media_quality import check_video
from runtime_utils import save_json, Redactor
from stage_state import State


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('url')
    parser.add_argument('output_dir', type=Path)
    parser.add_argument('--quality', choices=['1080p', '720p', '480p', 'best'], default='1080p')
    parser.add_argument('--proxy')
    auth = parser.add_mutually_exclusive_group()
    auth.add_argument('--cookies')
    auth.add_argument('--cookies-from-browser')
    parser.add_argument('--extractor-args')
    parser.add_argument('--js-runtime', choices=['deno', 'node', 'quickjs', 'bun'])
    parser.add_argument('--js-runtime-path')
    args = parser.parse_args()
    proxy = args.proxy or detect_system_proxy()
    redact = Redactor(proxy, args.cookies, args.cookies_from_browser, args.extractor_args)
    try:
        parsed = urlsplit(args.url)
        host = (parsed.hostname or '').lower()
        if parsed.scheme not in ('http', 'https') or not (host in ('youtu.be', 'youtube.com') or host.endswith('.youtube.com')):
            raise ValueError('Provide an HTTP(S) YouTube URL')
        job = args.output_dir.resolve()
        job.mkdir(parents=True, exist_ok=True)
        state = State(job, {'url': args.url, 'quality': args.quality})
        video = state.reuse('download', {}, lambda p: check_video(p, args.quality))
        if video is None:
            video, title, duration = download_video(args.url, job, args.quality, proxy,
                cookies=args.cookies, cookies_from_browser=args.cookies_from_browser,
                extractor_args=args.extractor_args, js_runtime=args.js_runtime, js_runtime_path=args.js_runtime_path)
            state.complete('download', video, {}, title=title, duration=duration)
        record = state.data['stages']['download']
        result = {'status': 'video_ready', 'url': args.url, 'title': record['title'],
                  'requested_quality': args.quality, 'video_quality': check_video(video, args.quality),
                  'files': {'video': str(video)}, 'asr_run': False}
        save_json(result, job / 'metadata.json')
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({'status': 'error', 'stage': 'download_video', 'message': redact(str(exc)),
                          'asr_run': False}, ensure_ascii=False))
        return 1


if __name__ == '__main__':
    sys.exit(main())
