import asyncio
import threading
import time
import unittest
from types import SimpleNamespace

from domains.pipelines.context import RunContext
from domains.pipelines.execution import SerialExecutor
from domains.pipelines.execution_records import CATEGORY
from .test_checkpoint import MemorySDK


class ExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sdk = MemorySDK()
        self.executor = SerialExecutor()
        self.loop = asyncio.get_running_loop()
        for job in ('one', 'two'):
            await self.sdk.storage_insert_async('scheduler:' + job, 'scheduler_jobs',
                {'job_id': job, 'status': 'running', 'pipeline_params': {}})

    def execute(self, job, pipeline, run):
        msg = SimpleNamespace(data={'job_id': job}, source_domain='scheduler', message_id='message:' + job)
        return self.executor.execute(pipeline, run, msg,
            lambda item: RunContext(self.sdk, item, self.loop, 1, 'epoch'))

    async def wait_flag(self, flag):
        async with asyncio.timeout(3):
            while not flag.is_set():
                await asyncio.sleep(.005)

    async def test_different_pipeline_types_share_one_worker_slot(self):
        entered, release, second = threading.Event(), threading.Event(), threading.Event()
        def run_one(data, ctx):
            entered.set()
            if not release.wait(3):
                raise TimeoutError('test gate')
            return {'value': 1}
        def run_two(data, ctx):
            second.set()
            return {'value': 2}
        first = asyncio.create_task(self.execute('one', 'video', run_one))
        await self.wait_flag(entered)
        other = asyncio.create_task(self.execute('two', 'digest', run_two))
        await asyncio.sleep(.03)
        self.assertFalse(second.is_set())
        release.set()
        self.assertEqual((await first)['outcome'], 'succeeded')
        self.assertEqual((await other)['result'], {'value': 2})
        self.assertTrue(second.is_set())
        self.assertFalse(self.executor.current)

    async def test_cancelled_waiter_keeps_slot_until_real_worker_exits(self):
        entered, cancel_seen, release, second = [threading.Event() for _ in range(4)]
        def run_one(data, ctx):
            entered.set()
            deadline = time.monotonic() + 3
            while not ctx.cancelled and time.monotonic() < deadline:
                time.sleep(.005)
            cancel_seen.set()
            if not release.wait(3):
                raise TimeoutError('test gate')
            return {}
        def run_two(data, ctx):
            second.set()
            return {}
        first = asyncio.create_task(self.execute('one', 'video', run_one))
        await self.wait_flag(entered)
        other = asyncio.create_task(self.execute('two', 'digest', run_two))
        first.cancel()
        await self.wait_flag(cancel_seen)
        self.assertFalse(second.is_set())
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await first
        await other
        self.assertEqual(self.sdk.rows['execution:message:one']['data']['status'], 'cancelled')

    async def test_queued_cancellation_never_enters_worker_and_is_audited(self):
        entered, release, second = [threading.Event() for _ in range(3)]
        def run_one(data, ctx):
            entered.set()
            release.wait(3)
            return {}
        def run_two(data, ctx):
            second.set()
            return {}
        first = asyncio.create_task(self.execute('one', 'video', run_one))
        await self.wait_flag(entered)
        other = asyncio.create_task(self.execute('two', 'digest', run_two))
        await asyncio.sleep(.02)
        other.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await other
        release.set()
        await first
        self.assertFalse(second.is_set())
        self.assertEqual(self.sdk.rows['execution:message:two']['data']['status'], 'cancelled')

    async def test_context_factory_failure_does_not_leak_admission(self):
        msg = SimpleNamespace(data={'job_id':'one'},source_domain='scheduler',message_id='call')
        def broken(item):
            raise RuntimeError('factory failed')
        with self.assertRaisesRegex(RuntimeError, 'factory failed'):
            await self.executor.execute('video', lambda d, c: {}, msg, broken)
        self.assertFalse(self.executor.current)

    async def test_business_failure_is_recorded_and_returns_pipeline_result_envelope(self):
        def broken(data, ctx):
            raise RuntimeError('step failed')
        result = await self.execute('one', 'video', broken)
        self.assertEqual(result['outcome'], 'failed')
        self.assertEqual(result['execution_id'], 'message:one')
        self.assertEqual(self.sdk.rows['execution:message:one']['data']['status'], 'failed')
        self.assertEqual(result['error'], 'step failed')

    async def test_cancel_is_not_bound_to_dispatch_source(self):
        entered=threading.Event()
        def run(data,ctx):
            entered.set()
            deadline=time.monotonic()+3
            while not ctx.cancelled and time.monotonic()<deadline:time.sleep(.005)
            return {}
        work=asyncio.create_task(self.execute('one','video',run))
        await self.wait_flag(entered)
        self.assertEqual(self.executor.current['one'].source,'scheduler')
        self.assertIsNotNone(self.executor.cancel('one'))
        self.assertEqual((await work)['outcome'],'cancelled')
