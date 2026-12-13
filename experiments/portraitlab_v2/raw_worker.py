"""One-shot, offline RAW decoder. Parent process owns timeout and process lifetime.

Invoke: python -B raw_worker.py --request /absolute/path/request.json
Request keys: source, output_dir, recipe (optional), max_pixels (optional),
dependency_root (optional). Outputs: linear.npy, proxy.npy, metadata.json.
Exit 0 means all three outputs were atomically committed; nonzero is an error.
Never treats a native crash or missing metadata.json as a successful decode.
SPDX-License-Identifier: AGPL-3.0-only
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

import numpy as np

if __package__:
    from .raw_processing import decode_source, MAX_PIXELS
else:
    # Windows embedded Python with python312._pth does not add the script's directory.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from raw_processing import decode_source, MAX_PIXELS


def run_request(request_path):
    request_path = Path(request_path)
    if request_path.stat().st_size > 65536:
        raise ValueError('RAW 显影请求过大。')
    request = json.loads(request_path.read_text(encoding='utf-8-sig'))
    allowed = {'source', 'output_dir', 'recipe', 'max_pixels', 'dependency_root'}
    if not isinstance(request, dict) or set(request) - allowed:
        raise ValueError('RAW 显影请求包含未知项目。')
    source = Path(request['source'])
    directory = Path(request['output_dir'])
    if not source.is_absolute() or not directory.is_absolute():
        raise ValueError('RAW 显影请求须使用绝对路径。')
    if request.get('dependency_root'):
        dependency = Path(request['dependency_root'])
        if not dependency.is_absolute() or not dependency.is_dir():
            raise ValueError('RAW 运行组件路径无效。')
        os.environ['PORTRAITLAB_RAW_DEPENDENCIES'] = str(dependency)
    targets = [directory / name for name in ('linear.npy', 'proxy.npy', 'metadata.json')]
    if source.resolve() in [p.resolve() for p in targets]:
        raise ValueError('显影输出不得覆盖原件。')
    # Each request must have its own newly allocated directory, preventing stale success.
    if any(p.exists() for p in targets):
        raise ValueError('显影输出目录已包含结果，请使用新的缓存目录。')
    result = decode_source(source, request.get('recipe'), max_pixels=request.get('max_pixels', MAX_PIXELS))
    directory.mkdir(parents=True, exist_ok=True)
    for target, array in zip(targets[:2], (result.linear, result.proxy)):
        temporary = target.with_suffix(target.suffix + '.part')
        with temporary.open('wb') as stream:
            np.save(stream, array, allow_pickle=False)
        os.replace(temporary, target)
    metadata = {**result.metadata, 'recipe': result.recipe, 'is_raw': result.is_raw,
        'linear_file': 'linear.npy', 'proxy_file': 'proxy.npy'}
    temporary = targets[2].with_suffix('.json.part')
    temporary.write_text(json.dumps(metadata, ensure_ascii=False, allow_nan=False, indent=2), encoding='utf-8')
    os.replace(temporary, targets[2])
    return {'ok': True, 'width': result.metadata['width'], 'height': result.metadata['height'],
        'is_raw': result.is_raw}


def main():
    parser = argparse.ArgumentParser(description='Offline, isolated RAW source decoder')
    parser.add_argument('--request', required=True)
    args = parser.parse_args()
    try:
        response = run_request(args.request)
    except Exception as error:
        message = str(error) if isinstance(error, ValueError) else '显影工作进程无法完成读取，请检查原件和缓存目录。'
        if isinstance(error, MemoryError):
            message = '显影所需内存不足，请关闭其他占用内存的任务后重试。'
        response = {'ok': False, 'code': type(error).__name__,
            'message': message}
        print(json.dumps(response, ensure_ascii=True))
        return 1
    print(json.dumps(response, ensure_ascii=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
