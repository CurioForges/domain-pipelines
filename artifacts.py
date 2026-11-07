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

PROJECT_ROOT_ENV = 'ATELIER_PROJECT_ROOT'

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

_enabled = False


def project_root() -> Path:
    """内核启动配置里的 project_root；未注入环境变量时按变体约定取 ``./data``。"""
    return Path(os.environ.get(PROJECT_ROOT_ENV) or 'data').resolve()


def domain_root() -> Path:
    return project_root() / 'pipelines'


def jobs_root() -> Path:
    return domain_root() / 'jobs'


def job_dir(job_id: str) -> Path:
    path = jobs_root() / job_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def enable(sdk: Any) -> None:
    """进程内开启一次 ``vfs://`` 拦截；根目录必须是内核记录物理文件的位置。"""
    global _enabled
    if _enabled:
        return
    domain_root().mkdir(parents=True, exist_ok=True)
    sdk.enable_file_interception(root=str(domain_root()))
    _enabled = True


def _copy_into(src: Path, virtual_path: str) -> None:
    with open(virtual_path, 'wb') as target, open(src, 'rb') as source:
        while True:
            chunk = source.read(4 * 1024 * 1024)
            if not chunk:
                break
            target.write(chunk)


async def commit(sdk: Any, job_id: str, field: str, src: Path) -> dict[str, Any]:
    """把一个交付物复制进存储枢纽并登记对象；返回 ``{object_id,size,...}``。"""
    source = Path(src)
    if not source.is_file():
        raise FileNotFoundError(f'交付物不存在: {source}')
    virtual_path = f'vfs://jobs/{job_id}/{field}/{source.name}'
    _copy_into(source, virtual_path)
    object_id = sdk.file_object_id(virtual_path)
    if not object_id:
        raise RuntimeError(f'C4 对象未登记: {virtual_path}')
    size = int(source.stat().st_size)
    await sdk.request('kernel.storage', 'StorageObjectCommit',
                      {'object_id': object_id, 'size': size}, timeout=30)
    return {'field': field, 'name': source.name, 'object_id': object_id,
            'virtual_path': virtual_path, 'size': size, 'legacy_path': str(source)}


def commit_all(sdk: Any, job_id: str, outputs: dict[str, Any], wait) -> dict[str, dict[str, Any]]:
    """按字段提交全部交付物；缺文件跳过，登记失败显式抛出。"""
    objects: dict[str, dict[str, Any]] = {}
    for field in ARTIFACT_FIELDS:
        value = outputs.get(field)
        if not value:
            continue
        path = Path(str(value))
        if not path.is_file():
            continue
        objects[field] = wait(commit(sdk, job_id, field, path), 300)
    return objects
