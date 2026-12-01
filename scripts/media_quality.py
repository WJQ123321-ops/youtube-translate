"""Check native resolution and full render before publishing a subtitled video."""
import argparse
import json
from pathlib import Path
import sys
import shutil
from runtime_utils import probe_media, fingerprint, publish

QUALITY_CHOICES = ('1080p', '720p', '480p', 'best', 'source')
MINIMUMS = {'1080p': (1080, 1920), 'best': (1080, 1920),
            '720p': (720, 1280), '480p': (480, 854)}


def media_details(data):
    video = next(s for s in data['streams'] if s.get('codec_type') == 'video')
    audio = next((s for s in data['streams'] if s.get('codec_type') == 'audio'), None)
    return {'width': int(video['width']), 'height': int(video['height']),
            'duration': float(data['format']['duration']),
            'video_codec': video.get('codec_name'),
            'audio_codec': audio.get('codec_name') if audio else None,
            'has_audio': audio is not None}


def require_quality(details, quality='1080p'):
    if quality not in QUALITY_CHOICES:
        raise ValueError(f'Unknown quality: {quality}')
    width, height = details['width'], details['height']
    if width <= 0 or height <= 0:
        raise ValueError('Invalid video dimensions')
    if quality != 'source':
        short, long = MINIMUMS[quality]
        # Accept native cropped widescreen (e.g. 1920x1012) and 4:3/portrait.
        if min(width, height) < short and max(width, height) < long:
            raise ValueError(f'Quality gate: actual {width}x{height} is below {quality}. '
                             'Obtain the requested native source; do not upscale or silently lower quality. '
                             'Use a lower --quality only when the user accepts it.')
    return details


def check_video(path, quality='1080p'):
    return require_quality(media_details(probe_media(path)), quality)


def verify_render(source, result, quality='1080p', preview_start=None):
    src, out = check_video(source, quality), media_details(probe_media(result))
    if (src['width'], src['height']) != (out['width'], out['height']):
        raise ValueError('Render dimensions differ from the native source; resizing/upscaling is not accepted')
    expected = src['duration'] if preview_start is None else min(5, src['duration'] - preview_start)
    if expected <= 0 or abs(out['duration'] - expected) > 0.5:
        raise ValueError(f'Render duration mismatch: expected {expected:.3f}s, actual {out["duration"]:.3f}s')
    if src['has_audio'] and not out['has_audio']:
        raise ValueError('Render lost the source audio stream')
    return {'requested_quality': quality, 'source': src, 'output': out,
            'native_dimensions_preserved': True, 'duration_verified': True}


def publish_video(source, result, output, quality='1080p', cleanup_work_dir=None):
    source, result, output = (Path(p).resolve() for p in (source, result, output))
    work = (Path.cwd() / 'work').resolve()
    if source == result or source.samefile(result):
        raise ValueError('Publication input must be a generated render, not the original video')
    if not result.is_relative_to(work):
        raise ValueError('Publish only a generated render inside workspace/work')
    if cleanup_work_dir:
        cleanup_work_dir = Path(cleanup_work_dir).resolve()
        if cleanup_work_dir.parent != work or not result.is_relative_to(cleanup_work_dir):
            raise ValueError('Cleanup must name the one work job containing the generated render')
        if output.is_relative_to(cleanup_work_dir):
            raise ValueError('Cleanup must not contain the final video')
    summary = verify_render(source, result, quality)
    identity = fingerprint(result)  # publish() consumes its temporary source.
    publish(result, output)
    if fingerprint(output) != identity:
        raise IOError('Published video hash mismatch')
    # Read and probe the actual delivery, not merely the staging file.
    verify_render(source, output, quality)
    summary.update(status='published', file=str(output), sha256=identity['sha256'],
                   access_verified='current process only; cross-session unverified')
    if cleanup_work_dir:
        # Paths were resolved and bounded to one workspace/work child above;
        # the actual published MP4 has already passed media validation.
        shutil.rmtree(cleanup_work_dir)
        summary['intermediates_cleaned'] = True
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['check', 'verify', 'publish'])
    parser.add_argument('source', type=Path)
    parser.add_argument('result', type=Path, nargs='?')
    parser.add_argument('output', type=Path, nargs='?')
    parser.add_argument('--quality', choices=QUALITY_CHOICES, default='1080p')
    parser.add_argument('--cleanup-work-dir', type=Path)
    args = parser.parse_args()
    try:
        if args.command == 'check':
            if args.result or args.output or args.cleanup_work_dir:
                raise ValueError('check takes only the source video')
            result = {'status': 'quality_passed', 'requested_quality': args.quality,
                      **check_video(args.source, args.quality)}
        elif args.command == 'verify':
            if not args.result or args.output or args.cleanup_work_dir:
                raise ValueError('verify requires SOURCE RESULT')
            result = {'status': 'render_verified', **verify_render(args.source, args.result, args.quality)}
        else:
            if not args.result or not args.output:
                raise ValueError('publish requires ORIGINAL_VIDEO GENERATED_RENDER FINAL_OUTPUT')
            result = publish_video(args.source, args.result, args.output, args.quality, args.cleanup_work_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, RuntimeError, KeyError, StopIteration) as exc:
        print(json.dumps({'status': 'error', 'stage': 'media_quality', 'message': str(exc)}, ensure_ascii=False))
        return 1


if __name__ == '__main__':
    sys.exit(main())
