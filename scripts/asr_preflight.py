"""Check GPU libraries and optionally a cached model; never download a model."""
import argparse
import ctypes
import json
import subprocess
import sys
import os
from pathlib import Path

_DLL_HANDLES = []


def load_asr_config():
    return json.loads((Path(__file__).resolve().parents[1] / 'asr_runtime.json').read_text(encoding='utf-8'))


def configure_runtime():
    config = load_asr_config()
    if sys.platform == 'win32':
        directories = config['dll_directories']
        for directory in directories:
            if not Path(directory).is_dir():
                raise RuntimeError(f'Configured GPU library directory missing: {directory}')
            _DLL_HANDLES.append(os.add_dll_directory(directory))
        os.environ['PATH'] = os.pathsep.join(directories + [os.environ.get('PATH', '')])
    return config


def inspect_gpu(device='cuda', probe_model=None, model_dir=None):
    config = configure_runtime() if device == 'cuda' else load_asr_config()
    import ctranslate2
    result = {'device': device, 'ctranslate2': ctranslate2.__version__,
              'gpu_execution_verified': False, 'models_downloaded': False}
    if device == 'cuda':
        if ctranslate2.get_cuda_device_count() < 1:
            raise RuntimeError('No CUDA device visible to CTranslate2')
        result['compute_types'] = sorted(ctranslate2.get_supported_compute_types('cuda'))
        if config['compute_type'] not in result['compute_types']:
            raise RuntimeError('GPU does not support the configured compute type: ' + config['compute_type'])
        if sys.platform == 'win32':
            # Device detection/model construction alone does not load these libraries.
            for dll in ('cublas64_12.dll', 'cublasLt64_12.dll', 'cudnn64_9.dll'):
                try:
                    ctypes.WinDLL(dll)
                except OSError as exc:
                    raise RuntimeError(f'{dll} missing or unloadable in this Python process; '
                                       'configure CUDA 12 cuBLAS and cuDNN 9 before GPU recognition') from exc
        hardware = subprocess.run(['nvidia-smi', '--query-gpu=name,memory.total,memory.free',
                                   '--format=csv,noheader'], capture_output=True, text=True, timeout=10)
        if hardware.returncode == 0:
            result['gpu'] = hardware.stdout.strip()
    if probe_model:
        if probe_model == config['model_name']:
            probe_model = config['model']
        import numpy as np
        from faster_whisper import WhisperModel
        model = WhisperModel(probe_model, device=device,
                             compute_type=config['compute_type'] if device == 'cuda' else 'int8',
                             download_root=model_dir, local_files_only=True)
        # Synthetic silence forces lazy CUDA dependencies to load; no real audio is recognized.
        segments, _ = model.transcribe(np.zeros(16000, dtype=np.float32), beam_size=1)
        list(segments)
        result['probe_model'] = probe_model
        result['gpu_execution_verified'] = device == 'cuda'
        result['model_execution_verified'] = True
    result['status'] = 'execution_ready' if probe_model else 'libraries_ready'
    return result


def main():
    config = load_asr_config()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--device', choices=['cuda', 'cpu'], default='cuda')
    parser.add_argument('--probe-model', help='An already cached model/path for an actual synthetic warmup')
    parser.add_argument('--model-dir', default=config['model_dir'],
                        help='Shared Whisper model cache; use the same path for transcription')
    args = parser.parse_args()
    try:
        print(json.dumps(inspect_gpu(args.device, args.probe_model, args.model_dir), ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({'status': 'error', 'stage': 'asr_preflight', 'message': str(exc),
                          'models_downloaded': False, 'gpu_execution_verified': False,
                          'next': 'Repair the named dependency or cached model. Do not switch models or start a new download loop.'}, ensure_ascii=False))
        return 1


if __name__ == '__main__':
    sys.exit(main())
