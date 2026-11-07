import unittest
from unittest.mock import MagicMock

from framework.steps.base import StepContext


class StepContextSdkTest(unittest.TestCase):
    def test_step_context_exposes_the_domain_sdk(self):
        """步骤代码统一用 ctx.sdk.logger：StepContext 必须把它透出来。"""
        sdk = MagicMock()
        task_ctx = MagicMock()
        task_ctx.sdk = sdk
        context = StepContext(MagicMock(), task_ctx, 0.0, 1.0)
        self.assertIs(context.sdk, sdk)
        context.sdk.logger.info("ok", layer="PIPELINE")
        sdk.logger.info.assert_called_once()

    def test_step_context_forwards_progress_and_cancel(self):
        store = MagicMock()
        task_ctx = MagicMock()
        task_ctx.cancelled = True
        context = StepContext(store, task_ctx, 0.5, 1.0)
        context.update(0.5, "half")
        task_ctx.update.assert_called_once()
        self.assertAlmostEqual(task_ctx.update.call_args.kwargs["progress"], 0.75)
        self.assertTrue(context.cancelled)


if __name__ == "__main__":
    unittest.main()
