"""Small per-stage manifest; hashes bind artifacts to inputs and parameters."""
from pathlib import Path
import json
from runtime_utils import fingerprint, save_json


class State:
    def __init__(self, directory, identity, overwrite=False):
        self.directory = Path(directory)
        self.overwrite = overwrite
        self.path = self.directory / 'stages.json'
        self.data = {'version': 1, 'identity': identity, 'stages': {}}
        if self.path.exists():
            previous = json.loads(self.path.read_text(encoding='utf-8'))
            if previous.get('version') != 1 or previous.get('identity') != identity:
                if not overwrite:
                    raise ValueError(f'{self.path}: source/quality mismatch; choose another directory or explicitly --overwrite')
            else:
                self.data = previous

    def reuse(self, stage, params, validator):
        record = self.data['stages'].get(stage)
        if not record:
            return None
        if record['params'] != params:
            return None
        path = self.directory / record['file']
        if path.parent.resolve() != self.directory.resolve():
            raise ValueError('Invalid manifest artifact path')
        try:
            actual = fingerprint(path)
        except (FileNotFoundError, ValueError):
            if self.overwrite:
                return None
            raise
        if actual != record['fingerprint']:
            if self.overwrite:
                return None
            raise ValueError(f'{stage}: incomplete or changed artifact: {path}; no automatic redownload')
        validator(path)
        return path

    def complete(self, stage, path, params, **extra):
        self.data['stages'][stage] = {'status': 'complete', 'file': Path(path).name,
                                     'fingerprint': fingerprint(path), 'params': params, **extra}
        save_json(self.data, self.path)
