"""所有管线共享执行槽；旧工作真正退出后才允许下一条执行。"""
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

    def cancel(self, job_id, source):
        item = self.current.get(job_id)
        if item is not None and item.source != source:
            raise PermissionError('只能取消本来源域发起的管线')
        if item is not None:
            item.cancel.set()
        return item

    async def execute(self, name, run, msg, context_factory):
        if self.stopping:
            raise RuntimeError('管线域正在关闭')
        job_id = msg.data['job_id']
        if not isinstance(job_id, str) or not job_id:
            raise ValueError('job_id 必须为非空字符串')
        if job_id in self.current:
            raise ValueError('该任务已在管线域排队或执行')
        item = Execution(job_id, msg.source_domain, name, msg.message_id,attempt=msg.data.get('attempt',1))
        self.current[job_id] = item
        context = None
        terminal_state = 'failed'
        try:
            context = context_factory(item)
            async with self.lock:
                if item.cancel.is_set() or self.stopping:
                    raise PipelineCancelled('管线在排队期间取消')
                item.status = 'running'
                work = asyncio.create_task(asyncio.to_thread(run, dict(msg.data), context))
                try:
                    result = await asyncio.shield(work)
                    if item.cancel.is_set():
                        raise PipelineCancelled('管线已取消')
                    terminal_state = 'completed'
                    return result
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
        except PipelineCancelled:
            terminal_state = 'cancelled'
            raise
        except asyncio.CancelledError:
            terminal_state = 'cancelled'
            raise
        except BaseException:
            terminal_state = 'failed'
            raise
        finally:
            try:
                if context is not None:
                    context.finish(terminal_state)
            finally:
                self.current.pop(job_id, None)

    def shutdown(self):
        self.stopping = True
        for item in self.current.values():
            item.cancel.set()
