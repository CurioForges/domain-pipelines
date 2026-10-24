"""Shared sequential PipelineStep execution, independent of pipeline definitions."""
from .steps.base import PipelineStep, StepContext
from .fingerprint import canonical, fingerprint, file_inputs


class StepExecutor:
    def __init__(self, checkpoints=None, *, input_policy=None, resume=True):
        self.checkpoints = checkpoints
        self.input_policy = input_policy
        self.resume = resume
        self.reuse_enabled = resume

    @staticmethod
    def key(index, step):
        cls = type(step)
        return f'{index}:{cls.__module__}.{cls.__qualname__}'

    def run_steps(self, steps, store, ctx):
        steps = list(steps)
        classes = [step if isinstance(step, type) else type(step) for step in steps]
        plan = [f'{i}:{cls.__module__}.{cls.__qualname__}' for i, cls in enumerate(classes)]
        self.reuse_enabled = self.resume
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
        digest = None
        external = None
        if self.checkpoints is not None:
            if self.input_policy is None:
                values = {'data': file_inputs(store.snapshot()), 'dirs': store.dirs}
            else:
                external = self.input_policy.external(step, store, ctx)
                values = {'data': self.input_policy.project(step, store), 'external': external}
            digest = fingerprint(step, values)
            if ctx.cancelled:
                return False
            if self.reuse_enabled:
                outputs = self.checkpoints.load(index, key, digest)
                if outputs is not None:
                    store.put_many(outputs)
                    return False
            if self.reuse_enabled or index < len(self.checkpoints.snapshot['steps']):
                self.checkpoints.invalidate_from(index)
            self.reuse_enabled = False
        outputs = step.run(StepContext(store, ctx, step.PROGRESS_START, step.PROGRESS_END))
        if ctx.cancelled:
            return False
        if outputs is None:
            outputs = {}
        if not isinstance(outputs, dict):
            raise TypeError('步骤输出必须为对象')
        if self.checkpoints is not None:
            reusable = (self.input_policy is None or
                        canonical(external) == canonical(self.input_policy.external(step, store, ctx)))
            if ctx.cancelled:
                return False
            self.checkpoints.save(index, key, digest, outputs, reusable=reusable)
        if outputs:
            store.put_many(outputs)
        return True
