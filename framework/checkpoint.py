"""断点续跑检查点 —— pipelines 域自有的步骤级检查点。

按步骤为粒度、供所有步骤化管线(video_translate / video / …)共用:一行 = 一个
(job_id, step_name) 的步骤输出，经 SDK 写本域 ``pipelines_job_checkpoints`` 分类。
媒体大文件仍在 data/jobs/(此处只存 ``{"__path__": ...}`` 标记的路径),续跑时校验路径存在性
——路径失效(文件被清)则判检查点无效、重跑该步。非媒体结构化数据(sentences/meta 等)直接 JSON 存。

orchestrator 在本域 worker 线程执行，经 ``wait`` 等待主事件循环的 SDK 存储方法；
save 使用稳定业务记录 ID upsert，保存输出与实际文件清单，不实现内核消息账本。
"""
from __future__ import annotations
import json
import time
from pathlib import Path
from typing import Any, Callable
_TABLE = 'pipelines_job_checkpoints'

def _dump(obj: Any) -> Any:
    """Path → {"__path__": ...},供 JSON 存储(与旧 _ckpt_dump 同)。"""
    if isinstance(obj, Path):
        return {'__path__': str(obj)}
    if isinstance(obj, dict):
        return {k: _dump(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_dump(v) for v in obj]
    return obj

def _load(obj: Any) -> Any:
    """{"__path__": ...} → Path 还原(与旧 _ckpt_load 同)。"""
    if isinstance(obj, dict):
        if tuple(obj.keys()) == ('__path__',):
            return Path(obj['__path__'])
        return {k: _load(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_load(v) for v in obj]
    return obj

def _valid(obj: Any) -> bool:
    """递归校验所有 Path 值对应文件仍存在(与旧 _ckpt_valid 同)。"""
    if isinstance(obj, Path):
        return obj.exists()
    if isinstance(obj, dict):
        return all((_valid(v) for v in obj.values()))
    if isinstance(obj, list):
        return all((_valid(v) for v in obj))
    return True

class CheckpointStore:
    """Original path-aware checkpoint semantics, persisted directly through the native SDK."""
    def __init__(self,sdk,job_id,wait):
        self.sdk,self.job_id,self.wait=sdk,job_id,wait

    async def rows(self,step=None):
        filters={'job_id':self.job_id}
        if step is not None:filters['step_name']=step
        result=await self.sdk.storage_query_async(category=_TABLE,filter=filters,limit=10000)
        if len(result['items'])>=10000:raise RuntimeError('检查点查询窗口已满')
        return result['items']

    def load(self,step_name):
        rows=self.wait(self.rows(step_name))
        if not rows:return None
        row=max(rows,key=lambda r:r['data'].get('created_at',0))['data']
        raw=row['outputs']
        outputs=_load(json.loads(raw) if isinstance(raw,str) else raw)
        files_valid=all(Path(path).is_file() for path in row.get('artifacts',[]))
        return outputs if files_valid and _valid(outputs) else None

    def save(self,step_name,outputs):
        artifacts=set()
        def collect(value):
            if isinstance(value,(str,Path)):
                try:
                    path=Path(value)
                    if path.is_file():artifacts.add(str(path.resolve()))
                except (OSError,ValueError):pass  # 普通长文本或非路径字符串不是文件引用
            elif isinstance(value,dict):
                for item in value.values():collect(item)
            elif isinstance(value,(list,tuple)):
                for item in value:collect(item)
        collect(outputs)
        async def write():
            import hashlib
            old=await self.rows(step_name)
            record_id=old[0]['record_id'] if old else 'checkpoint:'+hashlib.sha256((self.job_id+'\0'+step_name).encode()).hexdigest()
            await self.sdk.storage_insert_async(record_id,_TABLE,{'id':record_id,'job_id':self.job_id,
                    'step_name':step_name,'outputs':_dump(outputs),'artifacts':sorted(artifacts),
                    'created_at':time.time()},upsert=True)
            for row in old[1:]:await self.sdk.storage_delete_async(record_id=row['record_id'])
        self.wait(write())

    def clear(self):
        async def delete():
            rows=await self.rows()
            for row in rows:await self.sdk.storage_delete_async(record_id=row['record_id'])
            return len(rows)
        return self.wait(delete())
