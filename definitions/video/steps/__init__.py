"""video 管线步骤。

每个步骤 = 一个 PipelineStep 子类(本域 ``framework``):声明 PROGRESS_START/END、实现
``run(ctx)`` 读 StepDataStore 上游键、返回要写回的键值。步序在 ``orchestrator.VideoTask.STEPS``
声明(S00 采集 … S13 收尾)。
"""
