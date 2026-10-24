"""管线域自己的运行上下文；传输、回执与结果释放由内核 SDK 提供。"""
import asyncio
from .execution import PipelineCancelled
from .engine_values import EngineValues


async def report_progress(sdk,item,attempt,progress,message):
    item.progress = float(progress)
    sdk.logger.progress(message,key=f'pipeline:{item.job_id}',frac=item.progress)
    return await sdk.request('task.progress','Volatile',data={'job_id':item.job_id,'attempt':attempt,
        'percent':float(progress)*100,'message':message[:128]})


class RunContext:
    def __init__(self, sdk, item, loop, attempt):
        self.sdk, self.item, self.loop, self.attempt = sdk, item, loop, attempt
        self.values = EngineValues()

    def wait(self, coroutine, timeout=300):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(timeout)

    @property
    def cancelled(self):
        return self.item.cancel.is_set()

    def update(self, *, progress, message=''):
        self.wait(report_progress(self.sdk,self.item,self.attempt,progress,message),30)

    def finish(self, state):
        message = {
            'completed': '管线已完成',
            'failed': '管线失败',
            'cancelled': '管线已取消',
        }[state]
        self.sdk.logger.progress(
            message,
            key=f'pipeline:{self.item.job_id}',
            frac=self.item.progress,
            state=state,
        )

    def call_engine(self, target, *, step, kwargs=None, init=None, args=None, batch=None, parallel=False, collect_errors=False, progress=None, timeout=3600):
        async def invoke():
            if self.cancelled:
                raise PipelineCancelled('管线已取消')
            mid = await self.sdk.send(target, 'Durable', data={
                'job_id': self.item.job_id, 'attempt': self.attempt, 'step': step,
                'kwargs': self.values.encode(kwargs or {}), 'init': self.values.encode(init or {}),
                'args': self.values.encode(args or []), 'batch': self.values.encode(batch),
                'execution': 'map_concurrent' if parallel else 'infer', 'collect_errors':collect_errors,
                'progress': {'target':'pipelines.engine_progress','start':progress[0],'end':progress[1]}
                            if progress is not None else None}, timeout=30)
            self.item.engine_message_id = mid
            try:
                if self.cancelled:
                    await self.sdk.request('engines.cancel', 'Durable', data={'call_id': mid})
                return self.values.decode((await self.sdk.wait_result(mid, timeout=timeout))['data'])
            except Exception as exc:
                if self.cancelled or getattr(exc, 'status', None) == 'timeout':
                    await self.sdk.request('engines.cancel', 'Durable', data={'call_id': mid})
                if self.cancelled:
                    raise PipelineCancelled('管线已取消') from exc
                raise
            finally:
                self.sdk.forget_result(mid)
                self.item.engine_message_id = None
        return self.wait(invoke(), timeout + 60)
