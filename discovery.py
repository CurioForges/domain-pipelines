"""自动发现本域管线；插件可以是源码模块，也可以是外部 .pyd。

源码插件用于开发；发布形态由 manifest 指向外部 CPython 扩展。
"""
import importlib
import importlib.util
import json
import os
from pathlib import Path

PLUGIN_ABI = 1


def _valid_name(name):
    return (isinstance(name, str) and name and '.' not in name
            and name not in {'ping', 'describe', 'inspect', 'cancel', 'validate', 'cleanup'})


def _source_plugins():
    found = {}
    for path in sorted((Path(__file__).parent / 'definitions').glob('*/pipeline.py')):
        module = importlib.import_module(f'{__package__}.definitions.{path.parent.name}.pipeline')
        declaration = dict(module.DEFINITION)
        name = declaration['id']
        if not _valid_name(name):
            raise ValueError(f'非法管线处理器名: {name!r}')
        if name in found:
            raise ValueError(f'重复管线处理器: {name}')
        if not callable(getattr(module, 'run', None)):
            raise TypeError(f'管线 {name} 缺少真实 run 函数')
        found[name] = (declaration, module.run)
    return found


def _plugin_root():
    raw = os.environ.get('ATELIER_ROOT', '').strip()
    return (Path(raw).expanduser().resolve() / 'pipeline-plugins') if raw else None


def _load_plugin(manifest_path, found, root):
    manifest = json.loads(manifest_path.read_text(encoding='utf-8-sig'))
    if not isinstance(manifest, dict):
        raise ValueError(f'{manifest_path}: manifest 必须是对象')
    name = manifest.get('id')
    if not _valid_name(name):
        raise ValueError(f'{manifest_path}: 非法管线 id: {name!r}')
    if manifest.get('abi') != PLUGIN_ABI:
        raise ValueError(f'{manifest_path}: 插件 ABI {manifest.get("abi")!r} != {PLUGIN_ABI}')
    filename = manifest.get('file')
    if not isinstance(filename, str) or not filename:
        raise ValueError(f'{manifest_path}: 缺少插件文件')
    path = (manifest_path.parent / filename).resolve()
    # 允许的发布形态：
    #   .pyd/.so —— Cython 原生扩展（纯机器码，体积大、绑 MSVC 与 CPython ABI）
    #   .pyc     —— 纯字节码（无源码、无编译器，绑 CPython 小版本，体积小一个量级）
    # 两者对装载方完全等价：都要求导出 PLUGIN_ABI / DEFINITION / run。
    if not path.is_relative_to(root) or path.suffix.lower() not in ('.pyd', '.so', '.pyc'):
        raise ValueError(f'{manifest_path}: 插件文件必须位于插件根内且为 .pyd/.so/.pyc')
    module_name = manifest.get('module') or f'atelier_pipeline_{name}'
    if not isinstance(module_name, str) or not module_name.isidentifier():
        raise ValueError(f'{manifest_path}: 非法模块名')
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f'{path}: 无法创建扩展模块加载器')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if getattr(module, 'PLUGIN_ABI', None) != PLUGIN_ABI:
        raise ValueError(f'{path}: 插件未声明兼容的 PLUGIN_ABI')
    declaration = dict(module.DEFINITION)
    if declaration.get('id') != name:
        raise ValueError(f'{path}: DEFINITION.id 与 manifest 不一致')
    if not callable(getattr(module, 'run', None)):
        raise TypeError(f'{path}: 缺失真实 run 函数')
    if name in found:
        raise ValueError(f'重复管线处理器: {name}')
    found[name] = (declaration, module.run)


def _external_plugins(found):
    root = _plugin_root()
    if root is None:
        return
    if not root.is_dir():
        raise RuntimeError(f'管线插件目录不存在: {root}')
    for manifest in sorted(root.glob('*/manifest.json')):
        _load_plugin(manifest, found, root)


def discover():
    found = _source_plugins()
    _external_plugins(found)
    return found
