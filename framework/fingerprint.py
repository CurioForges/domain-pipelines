"""Deterministic, reversible values and local PipelineStep source fingerprints."""
import base64
import hashlib
import inspect
import json
import math
from pathlib import Path


def pack(value, *, sort_dicts=False):
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError('检查点不接受非有限浮点数')
        return value
    if isinstance(value, Path):
        return {'kind': 'path', 'value': str(value)}
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise TypeError('检查点字典键必须是字符串')
        keys = sorted(value) if sort_dicts else value
        return {'kind': 'dict', 'items': [[key, pack(value[key], sort_dicts=sort_dicts)] for key in keys]}
    if isinstance(value, (list, tuple)):
        return {'kind': 'tuple' if isinstance(value, tuple) else 'list',
                'items': [pack(x, sort_dicts=sort_dicts) for x in value]}
    if isinstance(value, bytes):
        return {'kind': 'bytes', 'value': base64.b64encode(value).decode('ascii')}
    raise TypeError(f'检查点不支持的值类型: {type(value).__module__}.{type(value).__qualname__}')


def unpack(value):
    if not isinstance(value, dict):
        return value
    kind = value.get('kind')
    if kind == 'path':
        return Path(value['value'])
    if kind == 'dict':
        return {key: unpack(x) for key, x in value['items']}
    if kind in ('list', 'tuple'):
        items = [unpack(x) for x in value['items']]
        return tuple(items) if kind == 'tuple' else items
    if kind == 'bytes':
        return base64.b64decode(value['value'], validate=True)
    raise ValueError(f'未知检查点编码: {kind}')


def canonical(value):
    return json.dumps(pack(value, sort_dicts=True), ensure_ascii=False, sort_keys=True,
                      separators=(',', ':'), allow_nan=False).encode('utf-8')


def file_digest(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def file_inputs(value):
    if isinstance(value, Path):
        return {'path': str(value.resolve()), 'sha256': file_digest(value) if value.is_file() else None}
    if isinstance(value, str):
        try:
            path = Path(value)
            if path.is_file():
                return {'path': str(path.resolve()), 'sha256': file_digest(path)}
        except (OSError, ValueError):
            pass
        return value
    if isinstance(value, dict):
        return {key: file_inputs(x) for key, x in value.items()}
    if isinstance(value, (list, tuple)):
        items = [file_inputs(x) for x in value]
        return tuple(items) if isinstance(value, tuple) else items
    return value


def fingerprint(step, inputs):
    source = inspect.getsource(type(step)).replace('\r\n', '\n')
    return hashlib.sha256(canonical({'step_source': source, 'effective_inputs': inputs})).hexdigest()


def artifacts(outputs):
    paths = set()
    path_fields = {'wav', 'asr_wav', 'ref_audio', 'audio', 'video_path', 'final_video',
                   'final_audio', 'adjusted_video', 'orig_video'}
    def visit(value, key=None):
        if isinstance(value, Path):
            paths.add(value.resolve())
        elif isinstance(value, str):
            try:
                path = Path(value)
                if value and (path.is_file() or key in path_fields):
                    paths.add(path.resolve())
            except (OSError, ValueError):
                pass
        elif isinstance(value, dict):
            for name, item in value.items():
                visit(item, name)
        elif isinstance(value, (list, tuple)):
            for item in value:
                visit(item, key)
    visit(outputs)
    return [{'path': str(path), 'sha256': file_digest(path) if path.is_file() else None}
            for path in sorted(paths)]


def valid_artifacts(items):
    for item in items:
        path = Path(item['path'])
        if not path.is_file() or item['sha256'] is None or file_digest(path) != item['sha256']:
            return False
    return True
