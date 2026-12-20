"""管线域自己的运行上下文；传输、回执与结果释放由内核 SDK 提供。"""
import asyncio
import time
from contextlib import contextmanager
from .execution import PipelineCancelled
from .engine_values import EngineValues
from .execution_records import ExecutionRecords
from .framework.checkpoint import CheckpointStore


class _PipelineLogger:
    """管线任务日志：自动挂到当前 execution 的聚合卡，并补齐 PIPELINE 层。"""

    def __init__(self, logger, execution_id):
        self._logger = logger
        self._execution_id = execution_id

    def _emit(self, method, message, fields):
        fields.setdefault('layer', 'PIPELINE')
        fields.setdefault('phase', f'scope:step:{self._execution_id}')
        getattr(self._logger, method)(message, **fields)

    def debug(self, message, **fields): self._emit('debug', message, fields)
    def info(self, message, **fields): self._emit('info', message, fields)
    def warn(self, message, **fields): self._emit('warn', message, fields)
    def error(self, message, **fields): self._emit('error', message, fields)


class _PipelineSDK:
    """委托真 SDK，只把 logger 换成管线任务作用域的包装。"""

    def __init__(self, sdk, execution_id):
        self._sdk = sdk
        self._logger = _PipelineLogger(sdk.logger, execution_id)

    def __getattr__(self, name):
        return getattr(self._sdk, name)

    @property
    def logger(self):
        return self._logger


async def report_progress(sdk,item,attempt,progress,message):
    if item.cancel.is_set() or item.status != 'running' or item.attempt != attempt:
        return {'data': {'ignored': True}}
    item.progress = float(progress)
    sdk.logger.info(message, ephemeral=True, layer='PIPELINE',
                    component=item.pipeline, key=f'pipeline:{item.message_id}',
                    frac=item.progress)
    return await sdk.request('scheduler.progress','Volatile',data={'job_id':item.job_id,'attempt':attempt,
        'percent':float(progress)*100,'message':message[:128]})


class RunContext:
    def __init__(self, sdk, item, loop, attempt, owner_epoch=None):
        self.sdk, self.item, self.loop, self.attempt = _PipelineSDK(sdk, item.message_id), item, loop, attempt
        self.values = EngineValues(self.sdk, item.job_id)
        self.owner_epoch = owner_epoch
        self.records = ExecutionRecords(sdk)
        self.checkpoints = CheckpointStore(sdk, item.job_id, self.wait,
            pipeline_id=item.pipeline, execution_id=item.message_id)

    async def _validate_dispatch(self):
        latest = await self.sdk.storage_query(domain='scheduler', category='scheduler_jobs',
            filter={'job_id': self.item.job_id}, limit=1)
        if not latest['items']:
            raise ValueError('拒绝陈旧执行请求：任务不存在')
        job = latest['items'][0]['data']
        if job['status'] != 'running' or (job.get('pipeline_params') or {}).get('attempt', 1) != self.attempt:
            raise ValueError('拒绝陈旧执行请求：状态或 attempt 已变化')

    async def admit(self):
        await self._validate_dispatch()
        await self.records.create(self.item, self.owner_epoch)

    async def started(self):
        await self._validate_dispatch()
        await self.records.update(self.item, status='running', started_at=time.time())
        self.sdk.logger.info(f'管线开始 {self.item.pipeline}', component=self.item.pipeline,
                             phase=f'call:start:{self.item.message_id}')

    async def completed(self, outcome, result, error):
        await self.records.update(self.item, status=outcome, output=result, error=error, finished_at=time.time())

    def wait(self, coroutine, timeout=300):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(timeout)

    @property
    def progress_key(self):
        """当前管线执行的聚合卡 key（job 的一次 execution）。"""
        return f'pipeline:{self.item.message_id}'

    @property
    def cancelled(self):
        return self.item.cancel.is_set()

    def update(self, *, progress, message=''):
        self.wait(report_progress(self.sdk,self.item,self.attempt,progress,message),30)

    def finish(self, state, error: str = ''):
        message = {
            'completed': '管线已完成',
            'failed': '管线失败',
            'cancelled': '管线已取消',
        }[state]
        detail = str(error or '').strip()
        text = f'{message}: {detail}' if (state == 'failed' and detail) else message
        text = text[:800]
        phase = {'completed': 'finish', 'failed': 'fail', 'cancelled': 'cancel'}[state]
        log = self.sdk.logger.error if state == 'failed' else self.sdk.logger.info
        log(text, component=self.item.pipeline,
            phase=f'call:{phase}:{self.item.message_id}')
        self.sdk.logger.info(
            text,
            ephemeral=True,
            layer='PIPELINE',
            component=self.item.pipeline,
            key=f'pipeline:{self.item.message_id}',
            frac=self.item.progress,
            state=state,
        )

    # ── C4 文件对象 ───────────────────────────────────────────────────────
    def vdir(self, name):
        """本任务的工作子目录（逻辑路径，不是原生目录）。"""
        from .vfs import VPath
        return VPath(f'jobs/{self.item.job_id}/{str(name).strip("/")}')

    def path(self, value):
        """VPath / 文件对象引用 / 逻辑路径 → VPath。"""
        from .vfs import to_vpath
        return to_vpath(value)

    def ref(self, value):
        """逻辑路径 → 文件对象引用（``{owner, virtual_path}``）。"""
        return self.path(value).as_ref()

    def native(self, value):
        """逻辑路径 → 物理路径（soundfile/librosa/ffmpeg 等本地库用）。"""
        from pathlib import Path
        from .vfs import is_ref, to_vpath
        if isinstance(value, Path):
            return value
        if isinstance(value, str) and not value.startswith('vfs://') and '/' not in value[:1]:
            candidate = Path(value)
            if candidate.exists():
                return candidate
        owner = value['owner'] if is_ref(value) else 'pipelines'
        virtual_path = to_vpath(value).virtual_path
        meta = self.sdk._sync_request('kernel.storage', 'StorageObjectGet',
                                      {'virtual_path': virtual_path, 'owner': owner}, None, 30)
        return Path(meta['physical_path'])

    def exists(self, value):
        """逻辑路径是否存在（同步内核查询）。"""
        from .vfs import is_ref, to_vpath
        owner = value['owner'] if is_ref(value) else 'pipelines'
        virtual_path = to_vpath(value).virtual_path
        try:
            self.sdk._sync_request('kernel.storage', 'StorageObjectGet',
                                   {'virtual_path': virtual_path, 'owner': owner}, None, 30)
            return True
        except Exception:
            return False

    def stat(self, value):
        """逻辑路径 → 文件对象元数据。"""
        from .vfs import is_ref, to_vpath
        owner = value['owner'] if is_ref(value) else 'pipelines'
        virtual_path = to_vpath(value).virtual_path
        return self.sdk._sync_request('kernel.storage', 'StorageObjectGet',
                                      {'virtual_path': virtual_path, 'owner': owner}, None, 30)

    def unlink(self, value):
        """删除对象（逻辑路径）。"""
        from .vfs import is_ref, to_vpath
        owner = value['owner'] if is_ref(value) else 'pipelines'
        virtual_path = to_vpath(value).virtual_path
        try:
            self.sdk._sync_request('kernel.storage', 'StorageObjectDelete',
                                   {'virtual_path': virtual_path, 'owner': owner}, None, 30)
        except Exception:
            return False
        return True

    def scratch(self, name: str):
        """任务级临时目录（域根之外，C4 允许的 temp）；用于只认原生目录的第三方库。"""
        import os
        from pathlib import Path
        root = Path(os.environ.get('ATELIER_ROOT') or Path.cwd()).resolve()
        project_root = root / 'data'
        path = project_root / '.work' / self.item.job_id / str(name).strip('/')
        path.mkdir(parents=True, exist_ok=True)
        return path

    def copy(self, source, target):
        """把 source 对象复制一份到 target 对象（保留 source）。"""
        from .vfs import to_vpath
        target_vp = to_vpath(target)
        target_vp.write_bytes(self.native(source).read_bytes())
        return target_vp

    def vfs_ops(self):
        from .vfs import VfsOps
        return VfsOps(self)

    def replace(self, source, target):
        """把 source 对象复制成 target 对象并删除 source（同卷没有内核 rename）。"""
        from .vfs import to_vpath
        target_vp = to_vpath(target)
        target_vp.write_bytes(self.native(source).read_bytes())
        if to_vpath(source).virtual_path != target_vp.virtual_path:
            self.unlink(source)
        return target_vp

    def _engine_session_control(self, target, *, step, op, init=None, system=None, force=False):
        """发送 load/unload 会话控制消息；会话模型由引擎域持有，不随单次 infer 卸载。"""
        if self.cancelled and not force:
            raise PipelineCancelled('会话控制前管线已取消')
        async def invoke():
            payload = {
                'op': op, 'job_id': self.item.job_id, 'attempt': self.attempt, 'step': step,
                'kwargs': {}, 'init': self.values.encode(init or {}),
                'args': [], 'collect_errors': False}
            if system is not None:
                payload['system'] = system
            mid = await self.sdk.send(target, 'Durable', data=payload, timeout=30)
            self.item.engine_message_id = mid
            try:
                return await self.values.decode((await self.sdk.wait_result(mid))['data'])
            finally:
                self.sdk.forget_result(mid)
                self.item.engine_message_id = None
        return self.wait(invoke(), None)

    def open_engine_session(self, target, *, step, init=None, system=None):
        """打开一个引擎会话并占用执行槽位；同来源域/引擎重复 load 会复用。"""
        return self._engine_session_control(target, step=step, op='load', init=init, system=system)

    def close_engine_session(self, target, *, step):
        """提交 unload；即使管线已取消也尽量释放会话槽位。"""
        return self._engine_session_control(target, step=step, op='unload', force=True)

    @contextmanager
    def engine_session(self, target, *, step, init=None, system=None):
        """会话上下文：块内 ctx.call_engine 自动复用已载模型，退出时 unload。"""
        self.open_engine_session(target, step=step, init=init, system=system)
        try:
            yield self
        finally:
            try:
                self.close_engine_session(target, step=step)
            except Exception as exc:  # noqa: BLE001 — 清理失败不能覆盖块内业务结果
                self.sdk.logger.warn(f'引擎会话卸载失败 {target}: {exc}', layer='PIPELINE')

    def call_engine(self, target, *, step, kwargs=None, init=None, args=None, batch=None, parallel=False, collect_errors=False, timeout=None):
        """调用引擎。batch 非空即批量模式：并发宽度由引擎按显存声明与硬件决定；parallel 仅为兼容旧调用点保留。

        需要同一模型连续推理时，用 ``with engine_session(target, step=...):`` 打开会话，
        块内的 call_engine 自动复用已载模型，退出时 unload。
        """
        async def invoke():
            if self.cancelled:
                raise PipelineCancelled('管线已取消')
            payload = {
                'op': 'batch' if batch is not None else 'infer',
                'job_id': self.item.job_id, 'attempt': self.attempt, 'step': step,
                'kwargs': self.values.encode(kwargs or {}), 'init': self.values.encode(init or {}),
                'args': self.values.encode(args or []), 'collect_errors': bool(collect_errors)}
            if batch is not None:
                payload['items'] = self.values.encode(batch)
            mid = await self.sdk.send(target, 'Durable', data=payload, timeout=30)
            self.item.engine_message_id = mid
            try:
                if self.cancelled:
                    await self.sdk.request('engines.cancel', 'Durable', data={'call_id': mid})
                result = (await self.sdk.wait_result(mid, timeout=timeout))['data']
            except Exception as exc:
                if self.cancelled or getattr(exc, 'status', None) == 'timeout':
                    await self.sdk.request('engines.cancel', 'Durable', data={'call_id': mid})
                if self.cancelled:
                    raise PipelineCancelled('管线已取消') from exc
                # 把引擎回执里的错误细节带出来，否则任务只会显示 execution_failed。
                detail = getattr(exc, 'data', None)
                if getattr(exc, 'status', None) == 'execution_failed' and detail:
                    reason = detail.get('reason') or detail.get('error') if isinstance(detail, dict) else detail
                    raise RuntimeError(f'{target} 执行失败: {reason}') from exc
                raise
            finally:
                self.sdk.forget_result(mid)
                self.item.engine_message_id = None
            return await self.values.decode(result)
        return self.wait(invoke(), None if timeout is None else timeout + 60)

    @staticmethod
    def _tool_file_values(value):
        """管线里的 C4 引用/VPath → Tools 域约定的 ``__atelier_file__`` 包装。"""
        from .vfs import VPath, is_ref
        if isinstance(value, VPath):
            return {'__atelier_file__': value.as_ref()}
        if is_ref(value):
            return {'__atelier_file__': {'owner': value['owner'], 'virtual_path': value['virtual_path']}}
        if isinstance(value, dict):
            if isinstance(value.get('__atelier_file__'), dict):
                return value
            return {key: RunContext._tool_file_values(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [RunContext._tool_file_values(item) for item in value]
        return value

    @staticmethod
    def _tool_result_values(value):
        """Tools 返回的 C4 包装 → 管线统一使用的平面 ``{owner, virtual_path}`` 引用。"""
        if isinstance(value, list):
            return [RunContext._tool_result_values(item) for item in value]
        if isinstance(value, dict):
            wrapped = value.get('__atelier_file__')
            if isinstance(wrapped, dict) and isinstance(wrapped.get('owner'), str) and isinstance(wrapped.get('virtual_path'), str):
                return {'owner': wrapped['owner'], 'virtual_path': wrapped['virtual_path']}
            return {key: RunContext._tool_result_values(item) for key, item in value.items()}
        return value

    def call_tool(self, target, *, step, data=None, timeout=None):
        """调用 Tools 域的 Durable 处理器，并转换边界上的 C4 文件对象。

        Tools 的普通文件参数使用 ``{__atelier_file__: {owner, virtual_path}}``，返回文件
        也使用同一包装；管线内部统一使用 ``VPath``/平面引用，因此边界转换只在本方法内完成。
        Tools 没有 ``cancel`` 处理器：已发出的工具调用不会被主动撤回，由其自身的
        ``timeout_sec`` 约束。
        """
        async def invoke():
            if self.cancelled:
                raise PipelineCancelled('管线已取消')
            payload = self._tool_file_values(data or {})
            mid = await self.sdk.send(target, 'Durable', data=payload, timeout=30)
            try:
                result = (await self.sdk.wait_result(mid, timeout=timeout))['data']
            except Exception as exc:
                detail = getattr(exc, 'data', None)
                if getattr(exc, 'status', None) == 'execution_failed' and detail:
                    reason = (detail.get('reason') or detail.get('message') or detail.get('error')
                              if isinstance(detail, dict) else detail)
                    raise RuntimeError(f'{target} 执行失败: {reason}') from exc
                raise
            finally:
                self.sdk.forget_result(mid)
            return self._tool_result_values(result)
        return self.wait(invoke(), None if timeout is None else timeout + 60)
