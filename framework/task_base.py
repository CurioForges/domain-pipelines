"""通用子线程任务单元(自 src/task/task_base.py 移植,业务语义零改动;
横幅从旧 logger 刷新槽降为普通开始/收口行)。

── 函数式用法 ──────────────────────────────────────────────────────
    task = Task(fn)          # 传入可调用对象，立即启动
    task.wait()
    print(task.snapshot())

── 基类用法 ────────────────────────────────────────────────────────
    class MyTask(Task):
        def __init__(self, path: str) -> None:
            self.path = path          # 先设置自身状态
            super().__init__()        # 再启动线程

        def run(self, ctx: TaskContext) -> str:
            ctx.update(progress=0.5, message="处理中...")
            if ctx.cancelled:
                return ""
            return "done"

    with MyTask("/tmp/file") as t:
        t.wait()
        print(t.snapshot())

── 任务函数签名 ────────────────────────────────────────────────────
    def fn(ctx: TaskContext) -> Any:
        ctx.update(progress=0.3, message="处理中...")
        if ctx.cancelled:
            return
        return result
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Protocol, runtime_checkable


class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class TaskSnapshot:
    """任务状态快照（只读）。"""

    status: TaskStatus
    progress: float          # 0.0 – 1.0
    message: str
    error: str | None
    result: Any
    started_at: datetime | None
    finished_at: datetime | None


@runtime_checkable
class RunCtx(Protocol):
    """任务运行上下文**契约**(结构类型):进度上报 + 取消探测。

    ``run(ctx)`` / 任务函数只依赖这两件事。线程内的 ``TaskContext`` 与 runner 里桥接
    scheduler.RunContext 的 ``_TaskCtxAdapter`` **都结构满足**它——故 ``run`` 等形参标注为
    ``RunCtx`` 而非具体 ``TaskContext``,两者皆可传入且类型检查通过(消除鸭子适配的 reportArgumentType)。
    """

    def update(self, *, progress: float, message: str = "") -> None: ...
    @property
    def cancelled(self) -> bool: ...


class TaskContext:
    """注入给任务函数的上下文,用于上报进度和检测取消信号(``RunCtx`` 的线程内具体实现)。"""

    def __init__(self, task: "BaseTask") -> None:
        self._task = task

    def update(self, *, progress: float, message: str = "") -> None:
        """上报当前进度（0.0–1.0）和可选描述。"""
        self._task._set_progress(progress, message)

    @property
    def cancelled(self) -> bool:
        """任务是否已被外部取消，函数内应定期检查并提前返回。"""
        return self._task.status == TaskStatus.CANCELLED


class BaseTask:
    """通用子线程任务单元(自 src/task/task_base.py 移植,业务语义零改动;
横幅从旧 logger 刷新槽降为普通开始/收口行)。

    - 直接使用：``Task(fn)``，传入可调用对象。
    - 继承使用：子类重写 ``run(ctx)``，在 ``super().__init__()`` 前完成自身初始化。
    """

    def __init__(
        self,
        fn: Callable[[RunCtx], Any] | None = None,
        *,
        name: str | None = None,
        auto_start: bool = True,
    ) -> None:
        self._fn = fn
        self._status = TaskStatus.PENDING
        self._progress = 0.0
        self._message = ""
        self._error: str | None = None
        self._result: Any = None
        self._started_at: datetime | None = None
        self._finished_at: datetime | None = None
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._thread = threading.Thread(
            target=self._run,
            name=name or getattr(fn, "__name__", None) or type(self).__name__,
            daemon=True,
        )
        if auto_start:
            self._thread.start()

    # ── 内部 ──────────────────────────────────────────────────────────────

    def run(self, ctx: RunCtx) -> Any:
        """子类重写此方法以实现任务逻辑。函数式用法时无需重写。"""
        raise NotImplementedError(f"{type(self).__name__} 未实现 run()，请重写或传入 fn")

    def _run(self) -> None:
        with self._lock:
            self._status = TaskStatus.RUNNING
            self._started_at = datetime.now(timezone.utc)
        ctx = TaskContext(self)
        try:
            result = self._fn(ctx) if self._fn is not None else self.run(ctx)
            with self._lock:
                if self._status == TaskStatus.RUNNING:
                    self._status = TaskStatus.SUCCEEDED
                    self._result = result
                    self._progress = 1.0
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                if self._status == TaskStatus.RUNNING:
                    self._status = TaskStatus.FAILED
                    self._error = str(exc)
        finally:
            with self._lock:
                if self._finished_at is None:
                    self._finished_at = datetime.now(timezone.utc)
            self._done.set()

    def _set_progress(self, progress: float, message: str) -> None:
        with self._lock:
            self._progress = max(0.0, min(1.0, float(progress)))
            self._message = message

    # ── 任务概览横幅(开始行 + 带耗时收口行;新 logger 为纯行式,无刷新槽)──────
    def _banner_start(self, label: str) -> None:
        import time

        from atelier_core.core import logger
        self._task_start = time.monotonic()
        logger.info("任务 ▶ %s  [运行中]", label, layer="TASK", component=type(self).__name__)

    def _banner_done(self, label: str) -> None:
        """任务正常结束封口横幅行([运行中] → [完成 Xs])。"""
        import time

        from atelier_core.core import logger
        elapsed = time.monotonic() - getattr(self, "_task_start", time.monotonic())
        es = f"{int(elapsed // 60)}m{int(elapsed % 60)}s" if elapsed >= 60 else f"{elapsed:.1f}s"
        logger.info("任务 ▶ %s  [完成 %s]", label, es, layer="TASK", component=type(self).__name__)

    # ── 公开接口 ──────────────────────────────────────────────────────────

    @property
    def status(self) -> TaskStatus:
        with self._lock:
            return self._status

    @property
    def done(self) -> bool:
        """任务已结束（成功 / 失败 / 取消）。"""
        return self.status in (
            TaskStatus.SUCCEEDED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        )

    def snapshot(self) -> TaskSnapshot:
        """返回当前状态的只读快照（线程安全）。"""
        with self._lock:
            return TaskSnapshot(
                status=self._status,
                progress=self._progress,
                message=self._message,
                error=self._error,
                result=self._result,
                started_at=self._started_at,
                finished_at=self._finished_at,
            )

    def cancel(self) -> None:
        """请求取消任务。任务函数需自行检查 ctx.cancelled 并提前返回。"""
        with self._lock:
            if self._status in (TaskStatus.PENDING, TaskStatus.RUNNING):
                self._status = TaskStatus.CANCELLED
                self._finished_at = datetime.now(timezone.utc)
        self._done.set()

    def wait(self, timeout: float | None = None) -> bool:
        """阻塞直到任务完成，返回是否在超时前结束。"""
        return self._done.wait(timeout=timeout)

    def result(self) -> Any:
        """等待任务完成并返回结果；失败或取消时抛出 RuntimeError。"""
        self._done.wait()
        snap = self.snapshot()
        if snap.status == TaskStatus.FAILED:
            raise RuntimeError(snap.error or "任务执行失败")
        if snap.status == TaskStatus.CANCELLED:
            raise RuntimeError("任务已取消")
        return snap.result

    # ── 上下文管理器 ──────────────────────────────────────────────────────

    def __enter__(self) -> "BaseTask":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.cancel()
        self._thread.join(timeout=5.0)
