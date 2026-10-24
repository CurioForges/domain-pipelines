"""自动发现本域管线；不导入 task 或其他域实现。"""
import importlib
from pathlib import Path


def discover():
    found = {}
    for path in sorted((Path(__file__).parent / 'definitions').glob('*/pipeline.py')):
        module = importlib.import_module(f'{__package__}.definitions.{path.parent.name}.pipeline')
        declaration = dict(module.DEFINITION)
        name = declaration['id']
        if not isinstance(name, str) or not name or '.' in name or name in {'ping', 'describe', 'inspect', 'cancel', 'validate','engine_progress','cleanup'}:
            raise ValueError(f'非法管线处理器名: {name!r}')
        if name in found:
            raise ValueError(f'重复管线处理器: {name}')
        if not callable(getattr(module, 'run', None)):
            raise TypeError(f'管线 {name} 缺少真实 run 函数')
        found[name] = (declaration, module.run)
    return found
