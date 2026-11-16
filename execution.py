"""All pipeline types share one execution slot; release only after the worker exits."""
import asyncio
import threading
from dataclasses import dataclass, field


class PipelineCancelled(Exception):
    pass


@dataclass
class Execution:
    job_id: str
    source: str
    pipeline: str
    message_id: str
    status: str = 'queued'
    cancel: threading.Event = field(default_factory=threading.Event)
    engine_message_id: str | None = None
    attempt: int = 1
    progress: float | None = None


class SerialExecutor:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.current = {}
        self.stopping = False

    def cancel(self, job_id):
        item = self.current.get(job_id)
        if item is not None and item.status not in ('queued', 'running'):
            return None
        if item is not None:
            item.cancel.set()
        return item

    async def execute(self, name, run, msg, context_factory):
        if self.stopping:
            raise RuntimeError('管线域正在关闭')
        job_id = msg.data['job_id']
        attempt = msg.data.get('attempt', 1)
        if not isinstance(job_id, str) or not job_id:
            raise ValueError('job_id 必须为非空字符串')
        if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
            raise ValueError('attempt 必须为正整数')
        if job_id in self.current:
            raise ValueError('该任务已在管线域排队或执行')
        item = Execution(job_id, msg.source_domain, name, msg.message_id, attempt=attempt)
        self.current[job_id] = item
        context = None
        outcome, error, result = 'failed', '', {}
        admitted = False
        finalization_attempted = False
        try:
            context = context_factory(item)
            await context.admit()
            admitted = True
            async with self.lock:
                try:
                    if item.cancel.is_set() or self.stopping:
                        raise PipelineCancelled('管线在排队期间取消')
                    await context.started()
                    item.status = 'running'
                    work = asyncio.create_task(asyncio.to_thread(run, dict(msg.data), context))
                    try:
                        result = await asyncio.shield(work)
                    except asyncio.CancelledError:
                        item.cancel.set()
                        while not work.done():
                            try:
                                await asyncio.shield(work)
                            except asyncio.CancelledError:
                                continue
                            except Exception:
                                break
                        if not work.cancelled():
                            work.exception()
                        raise
                    if item.cancel.is_set():
                        raise PipelineCancelled('管线已取消')
                    if not isinstance(result, dict):
                        raise TypeError('管线结果必须为对象')
                    outcome = 'succeeded'
                except PipelineCancelled as exc:
                    outcome, error, result = 'cancelled', str(exc), {}
                except asyncio.CancelledError:
                    outcome, error, result = 'cancelled', '执行请求被取消', {}
                    raise
                except Exception as exc:
                    outcome = 'cancelled' if item.cancel.is_set() else 'failed'
                    error, result = str(exc)[:2000], {}
                    # 上层只拿到 str(exc)。像 "'NoneType' object has no attribute 'endswith'"
                    # 这种报错，光看这一句定位不到行（栈多半落在第三方库里）。栈尾单独记一条
                    # ERROR 日志：用户看到的消息保持简短，排障时能看到真实位置。
                    try:
                        import traceback as _traceback
                        frames = _traceback.format_exc().strip().splitlines()
                        if context is not None and frames:
                            context.sdk.logger.error(
                                ('管线异常栈 job=%s:\n%s' % (job_id, '\n'.join(frames[-14:])))[:4000],
                                layer='PIPELINE')
                    except Exception:  # noqa: BLE001 - 诊断日志失败不能掩盖业务异常
                        pass
                finally:
                    if admitted:
                        item.status = outcome
                        finalization_attempted = True
                        await context.completed(outcome, result, error)
            return {'job_id': job_id, 'attempt': attempt, 'execution_id': item.message_id,
                    'outcome': outcome, 'error': error, 'result': result}
        except asyncio.CancelledError:
            item.cancel.set()
            outcome, error, result = 'cancelled', '执行请求被取消', {}
            raise
        finally:
            try:
                if admitted and not finalization_attempted:
                    await context.completed(outcome, result, error)
            finally:
                try:
                    if context is not None:
                        context.finish('completed' if outcome == 'succeeded' else outcome, error)
                finally:
                    self.current.pop(job_id, None)

    def shutdown(self):
        self.stopping = True
        for item in self.current.values():
            item.cancel.set()
