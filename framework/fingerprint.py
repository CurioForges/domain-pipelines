"""Reversible cached values and the corresponding PipelineStep class source."""
import base64
import inspect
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


def step_source(step):
    return inspect.getsource(type(step)).replace('\r\n', '\n')
