"""Shared subprocess, redaction and output publication helpers (stdlib only)."""
from __future__ import annotations

from collections import deque
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from urllib.parse import unquote, urlsplit


class Redactor:
    def __init__(self, proxy=None, cookies=None, browser=None, extractor_args=None):
        self.secrets = set()
        for value in (proxy, cookies, browser, extractor_args):
            if value:
                self.secrets.add(str(value))
        if proxy:
            try:
                parsed = urlsplit(proxy)
                for value in (parsed.username, parsed.password):
                    if value:
                        self.secrets.update((value, unquote(value)))
            except ValueError:
                pass  # Still redact the full value when reporting malformed input.
        if extractor_args:
            for value in re.findall(r'(?i)po_token=([^;\s]+)', extractor_args):
                self.secrets.add(value)
                self.secrets.update(part.split('+', 1)[-1] for part in value.split(','))

    def __call__(self, text):
        text = str(text)
        # A diagnostic containing cookie data is not safe to retain verbatim.
        if re.search(r'(?i)cookie|authorization\s*:', text):
            categories = []
            if re.search(r'(?i)not a bot|sign in to confirm', text):
                categories.append('Sign in to confirm you are not a bot')
            if '403' in text:
                categories.append('HTTP 403')
            if re.search(r'(?i)po[_ -]?token', text):
                categories.append('PO Token diagnostic')
            if re.search(r'(?i)javascript|ejs', text):
                categories.append('JavaScript/EJS diagnostic')
            return '; '.join(categories + ['[cookie/auth diagnostic redacted; credentials only used if explicitly provided]'])
        for secret in sorted(self.secrets, key=len, reverse=True):
            if secret:
                text = text.replace(secret, '[REDACTED]')
        text = re.sub(r'(\w+://)[^\s/@]+@', r'\1[REDACTED]@', text)
        text = re.sub(r'(?i)(po[_ -]?token\s*[=:]\s*)[^\s;]+', r'\1[REDACTED]', text)
        return text


class RedactedWriter:
    """Line-buffered adapter for Python library logs, including partial writes."""
    def __init__(self, stream, redact):
        self.stream, self.redact, self.pending = stream, redact, ''

    def write(self, text):
        self.pending += text.replace('\r', '\n')
        while '\n' in self.pending:
            line, self.pending = self.pending.split('\n', 1)
            self.stream.write(self.redact(line) + '\n')
            self.stream.flush()
        return len(text)

    def flush(self):
        # Do not flush partial secrets: Python print may write a line in chunks.
        self.stream.flush()

    def finish(self):
        if self.pending:
            self.stream.write(self.redact(self.pending) + '\n')
            self.pending = ''
        self.flush()


def run_logged(cmd, *, redact=None, cwd=None):
    """Stream combined child output to stderr; retain bounded useful errors."""
    redact = redact or Redactor()
    tail, errors = deque(maxlen=16), deque(maxlen=8)
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, encoding='utf-8', errors='replace',
                          bufsize=1, cwd=cwd) as proc:
        try:
            for line in proc.stdout:
                safe = redact(line.rstrip())
                print(safe, file=sys.stderr, flush=True)
                tail.append(safe)
                if re.search(r'(?i)error|403|not a bot|po.token|javascript|ejs', safe):
                    errors.append(safe)
            code = proc.wait()
        except BaseException:
            proc.terminate()
            proc.wait()
            raise
    if code:
        raise RuntimeError('\n'.join(errors or tail)[-4000:] or f'Process exited with code {code}')


def publish(source: Path, target: Path, overwrite=False):
    """Publish completed artifacts; exclusive creation prevents silent clobbering."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if overwrite:
        os.replace(source, target)
    else:
        # Staging is on the same filesystem; hard-link publication is atomic.
        try:
            os.link(source, target)
        except FileExistsError:
            raise
        except OSError:
            # FAT/network filesystems may not support links. Exclusive create
            # still prevents overwrites; remove our partial file on copy failure.
            with target.open('xb') as dst:
                try:
                    with source.open('rb') as src:
                        shutil.copyfileobj(src, dst)
                except BaseException:
                    dst.close()
                    target.unlink()
                    raise
        source.unlink()


def reject_existing(paths, overwrite=False):
    if not overwrite:
        for path in paths:
            if path.exists():
                raise FileExistsError(f'Output exists: {path}. Choose another output or use --overwrite.')
