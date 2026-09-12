#!/usr/bin/env python3
"""SRT subtitle utilities: parse, write, merge bilingual.

Works standalone on any Python 3.8+. No external dependencies.
Used by download_and_transcribe.py, burn_subtitles.py, and by the
agent directly when creating translated / bilingual SRT files.
"""

from __future__ import annotations

import argparse
import json
import warnings
import locale
import math
import re
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import List, Optional


@dataclass
class Segment:
    """One subtitle entry."""
    index: int
    start: float          # seconds
    end: float            # seconds
    text: str
    secondary: Optional[str] = None  # second language line (bilingual)

    @property
    def start_ts(self) -> str:
        return _seconds_to_ts(self.start)

    @property
    def end_ts(self) -> str:
        return _seconds_to_ts(self.end)


# ── timestamp helpers ──────────────────────────────────────────────

def _seconds_to_ts(seconds: float) -> str:
    """float seconds → 'HH:MM:SS,mmm'

    Uses total milliseconds so cascading carries (ms→s→m→h) are always
    correct, e.g. 59.9996 → 00:01:00,000 rather than 00:00:60,000.
    """
    if seconds is None or (isinstance(seconds, float) and (math.isnan(seconds) or math.isinf(seconds))):
        seconds = 0.0
    if seconds < 0:
        seconds = 0.0
    total_ms = int(round(seconds * 1000))
    h = total_ms // 3600000
    total_ms %= 3600000
    m = total_ms // 60000
    total_ms %= 60000
    s = total_ms // 1000
    ms = total_ms % 1000
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _ts_to_seconds(ts: str) -> float:
    """'HH:MM:SS,mmm' or 'HH:MM:SS.mmm' → float seconds"""
    ts = ts.strip().replace(',', '.')
    parts = ts.split(':')
    if len(parts) == 3:
        h, m, s = parts
        return int(h) * 3600 + int(m) * 60 + float(s)
    elif len(parts) == 2:
        m, s = parts
        return int(m) * 60 + float(s)
    else:
        return float(ts)


# ── parse ──────────────────────────────────────────────────────────

def parse_srt(content: str) -> List[Segment]:
    """Parse SRT text into a list of Segment objects.

    Handles multi-line text, BOM, CRLF, and extra blank lines.
    """
    # strip BOM
    content = content.lstrip('\ufeff')
    # normalise line endings
    content = content.replace('\r\n', '\n').replace('\r', '\n')

    blocks = re.split(r'\n\s*\n', content.strip())
    segments: List[Segment] = []

    for block in blocks:
        block = block.strip()
        if not block:
            continue

        lines = block.split('\n')

        # first line might be index, or might be timestamp if index missing
        idx = 1
        ts_line_idx = 0
        if lines[0].strip().isdigit():
            idx = int(lines[0].strip())
            ts_line_idx = 1

        if ts_line_idx >= len(lines):
            continue

        ts_line = lines[ts_line_idx].strip()
        m = re.match(
            r'(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})',
            ts_line,
        )
        if not m:
            continue

        # Validate minute/second ranges
        try:
            sh, sm, ss = int(m.group(1)), int(m.group(2)), int(m.group(3))
            eh, em, es = int(m.group(5)), int(m.group(6)), int(m.group(7))
        except ValueError:
            continue
        if not (0 <= sm < 60 and 0 <= ss < 60 and 0 <= em < 60 and 0 <= es < 60):
            continue

        # zfill: SRT ms field is an integer count of milliseconds, so ",5" → 5ms
        start = _ts_to_seconds(f"{sh}:{sm}:{ss}.{m.group(4).zfill(3)}")
        end = _ts_to_seconds(f"{eh}:{em}:{es}.{m.group(8).zfill(3)}")
        if start > end:
            continue
        text_lines = lines[ts_line_idx + 1:]
        text = '\n'.join(t.rstrip() for t in text_lines if t.strip())

        segments.append(Segment(
            index=idx,
            start=start,
            end=end,
            text=text,
        ))

    # re-number sequentially
    for i, seg in enumerate(segments, 1):
        seg.index = i

    return segments


def _get_system_encoding() -> str | None:
    """Best-effort detection of the system's legacy encoding.

    On Windows, uses GetACP() (returns e.g. 936 for GBK, 1252 for Latin-1)
    because locale.getpreferredencoding() may return 'utf-8' under Python's
    UTF-8 mode. On other platforms, falls back to locale.
    """
    if sys.platform == 'win32':
        try:
            import ctypes
            cp = ctypes.windll.kernel32.GetACP()
            return f'cp{cp}'
        except Exception:
            pass
    try:
        enc = locale.getpreferredencoding(False)
        return enc if enc else None
    except Exception:
        return None


def parse_srt_file(path: str | Path) -> List[Segment]:
    """Read an SRT file and parse it.

    Encoding detection strategy:
      1. If the file has a UTF-16 BOM (FF FE / FE FF), decode as utf-16.
      2. If the file has a UTF-8 BOM (EF BB BF), decode as utf-8-sig.
      3. Otherwise try utf-8-sig (handles BOM-less UTF-8), then the
         system default encoding (e.g. GBK on Chinese Windows).
      4. UTF-16 without BOM is not auto-detected (ambiguous); add a BOM
         or convert to UTF-8 if you have such a file.
    """
    p = Path(path)
    raw = p.read_bytes()

    if raw.startswith(b'\xff\xfe') or raw.startswith(b'\xfe\xff'):
        encodings = ['utf-16']
    elif raw.startswith(b'\xef\xbb\xbf'):
        encodings = ['utf-8-sig']
    else:
        encodings = ['utf-8-sig', 'utf-8']
        sys_enc = _get_system_encoding()
        if sys_enc and sys_enc.lower() not in ('utf-8', 'utf-8-sig'):
            encodings.append(sys_enc)

    content = None
    for enc in encodings:
        try:
            content = raw.decode(enc)
            break
        except (UnicodeDecodeError, LookupError):
            continue

    if content is None:
        raise ValueError('Cannot decode SRT: use UTF-8 or UTF-16 with BOM')
    if '\x00' in content:
        raise ValueError('UTF-16 without BOM is unsupported; add a BOM or convert to UTF-8')

    return parse_srt(content)


def validate_srt(path):
    """Strict UTF-8 delivery validator: never silently discard malformed blocks."""
    content = Path(path).read_text(encoding='utf-8-sig').replace('\r\n', '\n').strip()
    blocks = re.split(r'\n\s*\n', content)
    result = []
    for i, block in enumerate(blocks, 1):
        lines = block.splitlines()
        if len(lines) < 3 or lines[0] != str(i) or not re.fullmatch(
                r'\d{2}:\d{2}:\d{2},\d{3} --> \d{2}:\d{2}:\d{2},\d{3}', lines[1]):
            raise ValueError(f'{path}: malformed/nonsequential SRT entry {i}')
        parsed = parse_srt(block)
        if len(parsed) != 1 or not parsed[0].text.strip() or parsed[0].end <= parsed[0].start:
            raise ValueError(f'{path}: invalid SRT entry {i}')
        seg = replace(parsed[0], index=i)
        if result and seg.start < result[-1].end:
            raise ValueError(f'{path}: overlapping/out-of-order entry {i}; review timing separately')
        result.append(seg)
    return result


def validate_pair(source, chinese):
    source, chinese = validate_srt(source), validate_srt(chinese)
    if len(source) != len(chinese):
        raise ValueError('Source/Chinese entry counts differ')
    for a, b in zip(source, chinese):
        if (a.index, a.start, a.end) != (b.index, b.start, b.end):
            raise ValueError(f'Source/Chinese timeline differs at entry {a.index}')
    return source, chinese


# ── write ──────────────────────────────────────────────────────────

def format_srt(segments: List[Segment]) -> str:
    """Render segments to SRT text. Segments are re-numbered sequentially."""
    parts: List[str] = []
    for i, seg in enumerate(segments, 1):
        seg.index = i
        block = f"{seg.index}\n"
        block += f"{seg.start_ts} --> {seg.end_ts}\n"
        if seg.secondary:
            block += f"{seg.text}\n{seg.secondary}\n"
        else:
            block += f"{seg.text}\n"
        parts.append(block)
    return '\n'.join(parts)


def write_srt(segments: List[Segment], path: str | Path) -> Path:
    """Write segments to an SRT file. Returns the path."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(format_srt(segments), encoding='utf-8')
    return p


# ── bilingual merge ────────────────────────────────────────────────

def merge_bilingual(primary: List[Segment], secondary: List[Segment],
                    time_threshold: float = 2.0, strict: bool = False) -> List[Segment]:
    """One-to-one matching by BOTH endpoints, even when counts are equal.

    Closest endpoint distance wins. Ambiguity/reuse/unmatched entries warn,
    or fail in strict mode. Inputs are not mutated.
    """
    if not math.isfinite(time_threshold) or time_threshold < 0:
        raise ValueError('time_threshold must be finite and nonnegative')
    issues, used, result = [], set(), []
    if len(primary) != len(secondary):
        issues.append(f'Entry counts differ: {len(primary)} vs {len(secondary)}')
    for p in primary:
        candidates = sorted((max(abs(p.start-s.start), abs(p.end-s.end)), i)
                            for i, s in enumerate(secondary))
        eligible = [(diff, i) for diff, i in candidates if diff <= time_threshold]
        if eligible and eligible[0][1] in used:
            issues.append(f'Duplicate match requested for primary {p.index}')
        available = [(diff, i) for diff, i in eligible if i not in used]
        selected = None
        if available:
            distance, selected = available[0]
            if len(available) > 1 and abs(available[1][0] - distance) < 0.001:
                issues.append(f'Ambiguous/duplicate timestamps for primary {p.index}')
            used.add(selected)
        else:
            issues.append(f'Unmatched primary {p.index}; missing, reused or endpoint difference exceeds {time_threshold}s')
        result.append(replace(p, secondary=secondary[selected].text if selected is not None else None))
    if len(used) != len(secondary):
        issues.append(f'{len(secondary) - len(used)} unmatched secondary entries')
    if issues:
        message = '; '.join(issues)
        if strict:
            raise ValueError(message)
        warnings.warn(message, UserWarning, stacklevel=2)
    return result


def create_bilingual_srt(
    primary_path: str | Path,
    secondary_path: str | Path,
    output_path: str | Path,
    time_threshold: float = 2.0,
    strict: bool = False,
) -> Path:
    """Create a bilingual SRT from two SRT files."""
    primary = parse_srt_file(primary_path)
    secondary = parse_srt_file(secondary_path)
    merged = merge_bilingual(primary, secondary, time_threshold, strict)
    return write_srt(merged, output_path)


# ── CLI ────────────────────────────────────────────────────────────

def _cli():
    ap = argparse.ArgumentParser(description='Parse and merge SRT (UTF-8 or BOM-marked UTF-16)')
    commands = ap.add_subparsers(dest='command', required=True)
    parse = commands.add_parser('parse', help='Print parsed entries')
    parse.add_argument('file')
    bilingual = commands.add_parser('bilingual', help='Merge by one-to-one timestamp correspondence')
    bilingual.add_argument('primary')
    bilingual.add_argument('secondary')
    bilingual.add_argument('output')
    bilingual.add_argument('--strict', action='store_true', help='Fail on unmatched or ambiguous entries')
    bilingual.add_argument('--time-threshold', type=float, default=2.0, help='Maximum difference for BOTH endpoints in seconds (default: 2)')
    bilingual.add_argument('--overwrite', action='store_true')
    bilingual.add_argument('--order', choices=['zh-first', 'source-first'], default='zh-first',
                           help='Inputs are SOURCE ZH; default Chinese above source')
    args = ap.parse_args()
    try:
        if args.command == 'parse':
            for s in parse_srt_file(args.file):
                print(f'[{s.index}] {s.start_ts} --> {s.end_ts}\n    {s.text}\n')
        else:
            from runtime_utils import publish, reject_existing
            import tempfile
            output = Path(args.output).resolve()
            for source in (args.primary, args.secondary):
                if Path(source).resolve() == output or (output.exists() and Path(source).samefile(output)):
                    raise ValueError('Output must not replace an input SRT')
            reject_existing([output], args.overwrite)
            output.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='.srt-', dir=output.parent) as tmp:
                staged = Path(tmp) / 'merged.srt'
                first, second = (args.secondary, args.primary) if args.order == 'zh-first' else (args.primary, args.secondary)
                create_bilingual_srt(first, second, staged, args.time_threshold, args.strict)
                publish(staged, output, args.overwrite)
            print(json.dumps({'status': 'ok', 'output': str(output)}, ensure_ascii=False))
        return 0
    except (OSError, ValueError) as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(_cli())
