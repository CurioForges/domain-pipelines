"""管线步骤基类(自 src/task/steps/base.py 逐行移植,仅换 import)。

步骤（Step）是管线中的一个同步执行单元，在父任务的线程内顺序运行。
与 BaseTask 的区别：Step 不启动线程，只定义输入/输出契约和进度映射。

── 用法 ────────────────────────────────────────────────────────────

    class MyStep(PipelineStep):
        # 声明此步骤在全局进度中占用的区间
        PROGRESS_START = 0.10
        PROGRESS_END   = 0.20

        def run(self, ctx: StepContext) -> dict:
            ctx.update(0.0, "开始处理")
            data = ctx.get("asr_segments")       # 读取上游数据
            ...
            ctx.update(1.0, "完成")
            return {"my_output": result}         # 写入共享数据

    store = StepDataStore(dirs=dirs)
    store.put("asr_segments", asr_result)

    step = MyStep()
    step.execute(store, task_ctx)                # 阻塞直到完成
    result = store.get("my_output")

── 进度映射 ────────────────────────────────────────────────────────

    步骤内 ctx.update(0.5) → 全局进度 = PROGRESS_START + 0.5 * (PROGRESS_END - PROGRESS_START)

── 数据传递 ────────────────────────────────────────────────────────

    StepDataStore 是步骤间共享的键值仓库，支持强类型读取（get/require）。
    步骤只能通过 StepContext 访问，不直接操作 StepDataStore。
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

from ..task_base import RunCtx

T = TypeVar("T")


class StepDataStore:
    """步骤间共享数据仓库。

    线程安全不是此类的目标——步骤顺序执行，无并发写入需求。
    """

    def __init__(self, dirs: dict[str, Path] | None = None) -> None:
        self._data: dict[str, Any] = {}
        self.dirs: dict[str, Path] = dirs or {}

    def put(self, key: str, value: Any) -> None:
        """写入数据。"""
        self._data[key] = value

    def put_many(self, mapping: dict[str, Any]) -> None:
        """批量写入，通常用于接收步骤 run() 的返回值。"""
        self._data.update(mapping)

    def get(self, key: str, default: Any = None) -> Any:
        """读取数据，键不存在时返回 default。"""
        return self._data.get(key, default)

    def require(self, key: str, type_: type[T] | None = None) -> T:
        """读取数据，键不存在时抛出 KeyError；可选类型断言。"""
        if key not in self._data:
            raise KeyError(f"StepDataStore 中找不到必要键: {key!r}")
        value = self._data[key]
        if type_ is not None and not isinstance(value, type_):
            raise TypeError(
                f"键 {key!r} 期望类型 {type_.__name__}，实际为 {type(value).__name__}"
            )
        return value  # type: ignore[return-value]

    def has(self, key: str) -> bool:
        return key in self._data

    def snapshot(self) -> dict[str, Any]:
        """返回当前数据的浅拷贝（用于调试/日志）。"""
        return dict(self._data)


class StepContext:
    """步骤执行上下文：进度映射 + 数据访问 + 取消信号。

    步骤内部使用 [0.0, 1.0] 描述自身进度，StepContext 将其线性映射到
    全局进度区间 [progress_start, progress_end]。
    """

    def __init__(
        self,
        store: StepDataStore,
        task_ctx: RunCtx,
        progress_start: float,
        progress_end: float,
    ) -> None:
        self._store = store
        self._task_ctx = task_ctx
        self._p0 = float(progress_start)
        self._p1 = float(progress_end)

    # ── 进度 / 取消 ───────────────────────────────────────────────────────

    def update(self, step_progress: float, message: str = "") -> None:
        """上报步骤内进度（0.0–1.0），自动映射到全局区间。"""
        clamped = max(0.0, min(1.0, float(step_progress)))
        global_progress = self._p0 + clamped * (self._p1 - self._p0)
        self._task_ctx.update(progress=global_progress, message=message)

    @property
    def progress_key(self) -> str:
        return self._task_ctx.progress_key

    @property
    def cancelled(self) -> bool:
        """父任务是否已请求取消。"""
        return self._task_ctx.cancelled

    # ── 数据访问（委托 StepDataStore）────────────────────────────────────

    def get(self, key: str, default: Any = None) -> Any:
        return self._store.get(key, default)

    def require(self, key: str, type_: type[T] | None = None) -> T:
        return self._store.require(key, type_)

    def has(self, key: str) -> bool:
        return self._store.has(key)

    @property
    def sdk(self):
        """步骤使用的域 SDK：与 RunContext 同一个实例，日志/引擎调用都从这里走。"""
        return self._task_ctx.sdk

    @contextmanager
    def engine_session(self,target,*,step,init=None,system=None):
        """会话上下文：块内引擎调用复用同一个已载模型，退出时释放。"""
        with self._task_ctx.engine_session(target,step=step,init=init,system=system):
            yield

    def call_engine(self,target,*,step,kwargs=None,init=None,args=None,batch=None,parallel=False,collect_errors=False,timeout=None):
        """通过管线域自己的 SDK 连接调用引擎处理器。"""
        return self._task_ctx.call_engine(target,step=step,kwargs=kwargs,init=init,args=args,batch=batch,parallel=parallel,collect_errors=collect_errors,timeout=timeout)

    def call_tool(self,target,*,step,data=None,timeout=None):
        """通过管线域自己的 SDK 连接调用 Tools 处理器，边界上自动转换 C4 文件对象。"""
        return self._task_ctx.call_tool(target,step=step,data=data,timeout=timeout)

    # ── C4 文件对象（委托给 RunContext）────────────────────────────────
    def vdir(self, name: str):
        """本任务工作子目录的逻辑路径。"""
        return self._task_ctx.vdir(name)

    def path(self, value):
        return self._task_ctx.path(value)

    def ref(self, value):
        return self._task_ctx.ref(value)

    def native(self, value):
        return self._task_ctx.native(value)

    def exists(self, value):
        return self._task_ctx.exists(value)

    def stat(self, value):
        return self._task_ctx.stat(value)

    def unlink(self, value):
        return self._task_ctx.unlink(value)

    def replace(self, source, target):
        return self._task_ctx.replace(source, target)

    def copy(self, source, target):
        return self._task_ctx.copy(source, target)

    def scratch(self, name: str):
        return self._task_ctx.scratch(name)

    def vfs_ops(self):
        return self._task_ctx.vfs_ops()

    @property
    def dirs(self) -> dict[str, Path]:
        """管线工作目录映射（final / segments / asr 等）。"""
        return self._store.dirs


class PipelineStep:
    """管线步骤基类(自 src/task/steps/base.py 逐行移植,仅换 import)。

    子类必须：
    - 设置 PROGRESS_START / PROGRESS_END 声明此步骤的全局进度区间
    - 实现 run(ctx) 返回要写入 StepDataStore 的键值对
    """

    PROGRESS_START: float = 0.0
    PROGRESS_END: float = 0.0

    def run(self, ctx: StepContext) -> dict[str, Any]:
        """执行步骤逻辑。返回的 dict 会自动合并到 StepDataStore。"""
        raise NotImplementedError(f"{type(self).__name__} 未实现 run()")

    def execute(self, store: StepDataStore, task_ctx: RunCtx) -> None:
        """由管线调用：构建 StepContext、执行 run()、将结果写回 store。"""
        ctx = StepContext(
            store=store,
            task_ctx=task_ctx,
            progress_start=self.PROGRESS_START,
            progress_end=self.PROGRESS_END,
        )
        outputs = self.run(ctx)
        if outputs:
            store.put_many(outputs)
