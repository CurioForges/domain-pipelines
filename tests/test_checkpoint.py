import asyncio
import copy
import math
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from domains.pipelines.framework import StepExecutor, StepDataStore, PipelineStep
from domains.pipelines.framework.checkpoint import CheckpointStore, CATEGORY, clear_checkpoint
from domains.pipelines.framework.fingerprint import step_source, pack, unpack


class MemorySDK:
    def __init__(self):
        self.rows = {}
        self.writes = []
        self.fail_writes = False
        self.logger = SimpleNamespace(progress=lambda *a, **k: None)

    async def storage_query_async(self, *, category, filter=None, domain=None, limit=10000):
        rows = [copy.deepcopy(row) for row in self.rows.values()
                if row['category'] == category and all(row['data'].get(k) == v for k, v in (filter or {}).items())]
        return {'items': rows[:limit]}

    async def storage_insert_async(self, record_id, category, data, upsert=False):
        if self.fail_writes:
            raise RuntimeError('disk unavailable')
        if record_id in self.rows and not upsert:
            raise ValueError('duplicate')
        self.rows[record_id] = {'record_id': record_id, 'category': category, 'data': copy.deepcopy(data)}
        self.writes.append(copy.deepcopy(self.rows[record_id]))
        return {'record_id': record_id}

    async def storage_update_async(self, record_id, values, patch=False):
        if self.fail_writes:
            raise RuntimeError('disk unavailable')
        if not patch:
            raise AssertionError('must patch execution audit')
        self.rows[record_id]['data'].update(copy.deepcopy(values))

    async def storage_delete_async(self, *, record_id):
        self.rows.pop(record_id, None)

    async def request(self, *args, **kwargs):
        return {'data': {'accepted': True}}


class First(PipelineStep):
    calls = 0
    def run(self, ctx):
        type(self).calls += 1
        return {'a': ctx.require('seed') + 1}


class Second(PipelineStep):
    calls = 0
    fail = False
    def run(self, ctx):
        type(self).calls += 1
        if type(self).fail:
            raise RuntimeError('interrupted')
        return {'b': ctx.require('a') * 2}


class Third(PipelineStep):
    calls = 0
    def run(self, ctx):
        type(self).calls += 1
        return {'c': ctx.require('b') + 10}


class Empty(PipelineStep):
    calls = 0
    def run(self, ctx):
        type(self).calls += 1
        return {}


class FileStep(PipelineStep):
    calls = 0
    def run(self, ctx):
        type(self).calls += 1
        path = ctx.dirs['work'] / 'artifact.txt'
        path.write_text('complete')
        return {'file': path}


class CancelStep(PipelineStep):
    def run(self, ctx):
        ctx._task_ctx.cancelled = True
        return {'incomplete': True}


class CheckpointTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sdk = MemorySDK()
        self.loop = asyncio.get_running_loop()
        self.ctx = SimpleNamespace(cancelled=False)
        self.wait = lambda coro: asyncio.run_coroutine_threadsafe(coro, self.loop).result(5)
        for cls in (First, Second, Third, Empty, FileStep):
            cls.calls = 0
        Second.fail = False
        tmp = Path(__file__).resolve().parents[3] / 'tmp'
        tmp.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=tmp)
        self.addCleanup(self.temp.cleanup)

    async def run_chain(self, steps=(First, Second, Third), seed=1, execution_id='run-1'):
        store = StepDataStore(dirs={'work': Path(self.temp.name)})
        store.put('seed', seed)
        checkpoints = CheckpointStore(self.sdk, 'job', self.wait, pipeline_id='test', execution_id=execution_id)
        executor = StepExecutor(checkpoints)
        await asyncio.to_thread(executor.run_steps, steps, store, self.ctx)
        return store, checkpoints

    async def test_contiguous_reuse_and_single_task_row(self):
        await self.run_chain()
        store, checkpoints = await self.run_chain(execution_id='run-2')
        self.assertEqual((First.calls, Second.calls, Third.calls), (1, 1, 1))
        self.assertEqual(store.require('c'), 14)
        rows = [row for row in self.sdk.rows.values() if row['category'] == CATEGORY]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['data']['execution_id'], 'run-2')
        self.assertEqual(len(checkpoints.snapshot['steps']), 3)

    async def test_source_mismatch_reexecutes_only_its_own_step(self):
        _, checkpoint = await self.run_chain()
        self.sdk.rows[checkpoint.record_id]['data']['steps'][1]['step_source'] = 'changed class'
        await self.run_chain()
        self.assertEqual((First.calls, Second.calls, Third.calls), (1, 2, 1))

    async def test_failed_reexecution_preserves_other_cached_stages(self):
        _, checkpoint = await self.run_chain()
        self.sdk.rows[checkpoint.record_id]['data']['steps'][1]['step_source'] = 'changed class'
        Second.fail = True
        with self.assertRaisesRegex(RuntimeError, 'interrupted'):
            await self.run_chain()
        self.assertEqual(len(self.sdk.rows[checkpoint.record_id]['data']['steps']), 3)
        Second.fail = False
        await self.run_chain(execution_id='run-3')
        self.assertEqual((First.calls, Second.calls, Third.calls), (1, 3, 1))

    async def test_inputs_do_not_gate_existing_stage_cache(self):
        await self.run_chain()
        store, _ = await self.run_chain(seed=5)
        self.assertEqual((First.calls, Second.calls, Third.calls), (1, 1, 1))
        self.assertEqual(store.require('c'), 14)

    async def test_empty_output_is_completed_and_reused(self):
        await self.run_chain((Empty,))
        await self.run_chain((Empty,))
        self.assertEqual(Empty.calls, 1)

    async def test_artifact_content_is_not_rehashed(self):
        store, _ = await self.run_chain((FileStep,))
        store.require('file').write_text('broken')
        await self.run_chain((FileStep,))
        self.assertEqual(FileStep.calls, 1)

    async def test_cancellation_does_not_save_incomplete_step(self):
        _, checkpoint = await self.run_chain((First, CancelStep, Third))
        self.assertEqual(len(checkpoint.snapshot['steps']), 1)
        self.assertEqual(Third.calls, 0)

    async def test_storage_failure_is_not_silently_treated_as_miss(self):
        await self.run_chain()
        self.sdk.fail_writes = True
        with self.assertRaisesRegex(RuntimeError, 'disk unavailable'):
            await self.run_chain()
        self.assertEqual((First.calls, Second.calls, Third.calls), (1, 1, 1))

    async def test_stale_cleanup_cannot_delete_new_execution(self):
        _, checkpoint = await self.run_chain(execution_id='new')
        result = await clear_checkpoint(self.sdk, 'job', execution_id='old')
        self.assertTrue(result['stale'])
        self.assertIn(checkpoint.record_id, self.sdk.rows)
        self.assertEqual((await clear_checkpoint(self.sdk, 'job', execution_id='new'))['deleted_checkpoints'], 1)
        self.assertEqual((await clear_checkpoint(self.sdk, 'job', execution_id='new'))['deleted_checkpoints'], 0)

    async def test_owner_view_unwraps_task_record_into_step_summaries(self):
        from domains.pipelines.checkpoint_views import checkpoint_summaries
        await self.run_chain()
        summaries = await checkpoint_summaries(self.sdk, 'job')
        self.assertEqual([row['step_name'] for row in summaries], ['First', 'Second', 'Third'])
        self.assertTrue(all('output_preview' not in row for row in summaries))
        selected = await checkpoint_summaries(self.sdk, 'job', 'Second')
        self.assertEqual(selected[0]['output_preview'], '{"b":4}')
        self.assertEqual(selected[0]['output_summary']['fields'], [{'name':'b','type':'number'}])

    async def test_unknown_schema_is_never_overwritten(self):
        await self.sdk.storage_insert_async('future', CATEGORY, {'job_id':'job','schema_version':999})
        with self.assertRaisesRegex(ValueError, '不支持的检查点版本'):
            await self.run_chain()
        self.assertIn('future', self.sdk.rows)

    async def test_existing_record_identity_is_preserved_without_hashing_job_id(self):
        _, checkpoint = await self.run_chain()
        row = self.sdk.rows.pop(checkpoint.record_id)
        row['record_id'] = 'existing-record'
        self.sdk.rows['existing-record'] = row
        _, restored = await self.run_chain()
        self.assertEqual(restored.record_id, 'existing-record')
        self.assertEqual(list(self.sdk.rows), ['existing-record'])
        self.assertEqual(First.calls, 1)

    async def test_cached_reuse_does_not_read_media_or_compute_sha256(self):
        store, _ = await self.run_chain((FileStep,))
        with patch('hashlib.sha256', side_effect=AssertionError('no hashing')), \
             patch.object(Path, 'open', side_effect=AssertionError('no artifact reads')):
            await self.run_chain((FileStep,))
        self.assertEqual(FileStep.calls, 1)

    async def test_missing_cache_reexecutes_only_that_stage(self):
        _, checkpoint = await self.run_chain()
        del self.sdk.rows[checkpoint.record_id]['data']['steps'][1]
        await self.run_chain()
        self.assertEqual((First.calls, Second.calls, Third.calls), (1, 2, 1))

    async def test_legacy_hash_is_not_misrepresented_as_a_source_match(self):
        _, checkpoint = await self.run_chain()
        row = self.sdk.rows[checkpoint.record_id]['data']['steps'][1]
        del row['step_source']
        row['fingerprint'] = 'old mixed hash'
        await self.run_chain()
        self.assertEqual((First.calls, Second.calls, Third.calls), (1, 2, 1))

    def test_source_identity_is_literal_class_source(self):
        old = step_source(First())
        with patch('domains.pipelines.framework.fingerprint.inspect.getsource', return_value='changed class'):
            self.assertEqual(step_source(First()), 'changed class')
            self.assertNotEqual(old, step_source(First()))

    def test_codec_roundtrip_and_rejects_opaque_values(self):
        value = {'kind': 'path', 'value': 'ordinary data', 'nested': (Path('a'), [b'bytes', {'x': 1}])}
        self.assertEqual(value, unpack(pack(value)))
        ordered = {'z': {'second': 2, 'first': 1}, 'a': 0}
        restored = unpack(pack(ordered))
        self.assertEqual(list(restored), ['z', 'a'])
        self.assertEqual(list(restored['z']), ['second', 'first'])
        with self.assertRaises(TypeError):
            pack(object())
        with self.assertRaises(ValueError):
            pack(math.nan)
