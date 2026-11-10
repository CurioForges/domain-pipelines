"""C4 存储枢纽接入：域根工作目录 + 交付物对象化。

工作目录：``<project_root>/pipelines/jobs/<job_id>/``（域根下的原生临时区）。
交付物：以 ``vfs://jobs/<job_id>/<字段>/<文件名>`` 写入域根（内核平铺为
``<project_root>/pipelines/<object_id>``），经 ``kernel.storage`` 登记对象，
下游只按 ``{object_id,size}`` 取用，不再依赖跨域路径。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any



#: 需要进入存储枢纽的交付物字段（与 orchestrator 的 outputs 键一致）。
ARTIFACT_FIELDS = (
    'final_video',
    'orig_video',
    'target_subtitle',
    'source_subtitle',
    'orig_target_subtitle',
    'orig_source_subtitle',
    'cover_image',
    'cover_image_4_3',
    'cover_image_1_1',
    'cover_image_3_4',
    'orig_cover',
    'energy',
)

#: 交付物在索引里的逻辑文件名（源是 C4 对象物理路径时用它还原后缀，file_type 才能按后缀映射）。
FIELD_NAMES = {
    'final_video': 'final.mp4',
    'orig_video': 'orig.mp4',
    'target_subtitle': 'target.srt',
    'source_subtitle': 'source.srt',
    'orig_target_subtitle': 'target_orig.srt',
    'orig_source_subtitle': 'source_orig.srt',
    'cover_image': 'cover.jpg',
    'cover_image_4_3': 'cover_4_3.jpg',
    'cover_image_1_1': 'cover_1_1.jpg',
    'cover_image_3_4': 'cover_3_4.jpg',
    'orig_cover': 'cover.jpg',
    'energy': 'energy.json',
}

_HEX_NAME = __import__('re').compile(r'^[0-9a-f]{32}$')

_enabled = False


def runtime_root() -> Path:
    raw = os.environ.get('ATELIER_ROOT', '').strip()
    return Path(raw).expanduser().resolve() if raw else Path.cwd()


def project_root() -> Path:
    return runtime_root() / 'data'


def domain_root() -> Path:
    return project_root() / 'pipelines'


def jobs_root() -> Path:
    return domain_root() / 'jobs'


def job_dir(job_id: str) -> Path:
    path = jobs_root() / job_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def scratch_dir(job_id: str) -> Path:
    """任务原生临时区：域根之外（C4 允许的 temp），供只认原生目录的旧接口使用。"""
    path = project_root() / '.work' / job_id / 'pipeline'
    path.mkdir(parents=True, exist_ok=True)
    return path


def enable(sdk: Any) -> None:
    """进程内开启一次 vfs:// 拦截；暂存目录由内核注入的 ATELIER_FILES_ROOT 推导。"""
    global _enabled
    if _enabled:
        return
    domain_root().mkdir(parents=True, exist_ok=True)
    sdk.enable_file_interception()
    _enabled = True


def _copy_into(src: Path, virtual_path: str) -> None:
    with open(virtual_path, 'wb') as target, open(src, 'rb') as source:
        while True:
            chunk = source.read(4 * 1024 * 1024)
            if not chunk:
                break
            target.write(chunk)


async def commit(sdk: Any, job_id: str, field: str, src) -> dict[str, Any]:
    """把交付物写入 vfs（close 时自动归档），返回内核文件对象。

    ``src`` 可以是原生路径，也可以是文件对象引用（对象化步骤的返回值）。
    """
    logical_name = None
    if isinstance(src, dict) and 'virtual_path' in src:
        meta = await sdk.get_object(src['virtual_path'], src.get('owner'))
        logical_name = Path(src['virtual_path']).name
        source = Path(meta['physical_path'])
    else:
        source = Path(src)
    if not source.is_file():
        raise FileNotFoundError(f'交付物不存在: {source}')
    name = logical_name or source.name
    if logical_name is None and (_HEX_NAME.match(source.stem) or not source.suffix):
        name = FIELD_NAMES.get(field, name)
    virtual_path = f'jobs/{job_id}/{field}/{name}'
    _copy_into(source, f'vfs://{virtual_path}')
    meta = dict(await sdk.get_object(virtual_path))
    meta['field'] = field
    meta['name'] = name
    meta['legacy_path'] = str(source)
    return meta


def commit_all(sdk: Any, job_id: str, outputs: dict[str, Any], wait) -> dict[str, dict[str, Any]]:
    """按字段提交全部交付物；缺文件跳过，登记失败显式抛出。"""
    objects: dict[str, dict[str, Any]] = {}
    for field in ARTIFACT_FIELDS:
        value = outputs.get(field)
        if not value:
            continue
        if isinstance(value, dict) and 'virtual_path' in value:
            path = value
        else:
            path = Path(str(value))
            if not path.is_file():
                continue
        objects[field] = wait(commit(sdk, job_id, field, path), 300)
    return objects
