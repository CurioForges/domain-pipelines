"""Shared sequential PipelineStep execution, independent of pipeline definitions."""
from .steps.base import PipelineStep, StepContext
from .fingerprint import step_source


class StepExecutor:
    def __init__(self, checkpoints=None, *, resume=True):
        self.checkpoints = checkpoints
        self.resume = resume

    @staticmethod
    def key(index, step):
        cls = type(step)
        return f'{index}:{cls.__module__}.{cls.__qualname__}'

    def run_steps(self, steps, store, ctx):
        steps = list(steps)
        classes = [step if isinstance(step, type) else type(step) for step in steps]
        plan = [f'{i}:{cls.__module__}.{cls.__qualname__}' for i, cls in enumerate(classes)]
        if self.checkpoints is not None and not ctx.cancelled:
            self.checkpoints.begin(plan)
        for index, candidate in enumerate(steps):
            if ctx.cancelled:
                return False
            self.run_step(index, candidate() if isinstance(candidate, type) else candidate, store, ctx)
        return not ctx.cancelled

    def run_step(self, index, step, store, ctx):
        if not isinstance(step, PipelineStep):
            raise TypeError('步骤必须继承 PipelineStep')
        if ctx.cancelled:
            return False
        key = self.key(index, step)
        source = step_source(step) if self.checkpoints is not None else None
        if self.checkpoints is not None and self.resume:
            outputs = self.checkpoints.load(index, key, source)
            if outputs is not None:
                store.put_many(outputs)
                return False
        outputs = step.run(StepContext(store, ctx, step.PROGRESS_START, step.PROGRESS_END))
        if ctx.cancelled:
            return False
        if outputs is None:
            outputs = {}
        if not isinstance(outputs, dict):
            raise TypeError('步骤输出必须为对象')
        if self.checkpoints is not None:
            self.checkpoints.save(index, key, source, outputs)
        if outputs:
            store.put_many(outputs)
        return True
