"""Public step entry points for Engines C4 calls."""
import asyncio
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import numpy as np
from PIL import Image

from domains.pipelines.context import RunContext
from domains.pipelines.framework.steps.base import StepContext, StepDataStore
from domains.pipelines.vfs import VPath


class EngineContractTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sdk = SimpleNamespace(
            logger=Mock(), send=AsyncMock(return_value='receipt'),
            wait_result=AsyncMock(), forget_result=Mock(), get_object=AsyncMock(),
        )
        item = SimpleNamespace(
            job_id='job', message_id='execution', pipeline='fixture',
            cancel=Event(), engine_message_id=None,
        )
        self.run_context = RunContext(self.sdk, item, asyncio.get_running_loop(), 2)
        self.ctx = StepContext(StepDataStore(), self.run_context, 0, 1)

    async def test_single_call_preserves_nested_c4_and_non_file_parameters(self):
        image = {'owner': 'engines', 'virtual_path': 'image.png'}
        history = [{'role': 'user', 'content': 'image.png',
                    'images': [image, 'https://example.test/frame.png']}]
        init = {'model': 'test/model', 'host': 'https://example.test/v1'}
        kwargs = {'history': history, 'images': ['aGVsbG8='], 'num_predict': 128}
        self.sdk.wait_result.return_value = {'data': 'described'}
        result = await asyncio.to_thread(
            self.ctx.call_engine, 'engines.LLMGeneralEngine', step='S11',
            args=['describe /tmp/file'], init=init, kwargs=kwargs,
        )
        self.assertEqual(result, 'described')
        self.sdk.send.assert_awaited_once_with(
            'engines.LLMGeneralEngine', 'Durable', timeout=30, data={
                'op': 'infer', 'job_id': 'job', 'attempt': 2, 'step': 'S11',
                'args': ['describe /tmp/file'], 'init': init, 'collect_errors': False, 'kwargs': kwargs,
            },
        )
        self.sdk.get_object.assert_not_awaited()

    async def test_fixed_tool_sends_ordered_clips_and_returns_c4_receipt(self):
        clips = [{'owner': 'engines', 'virtual_path': 'part1.mp4'}, VPath('part2.mp4')]
        target = {'owner': 'engines', 'virtual_path': 'combined.mp4'}
        receipt = {'path': {**target, 'size': 16, 'file_type': 'video/mp4'}}
        self.sdk.wait_result.return_value = {'data': receipt}
        result = await asyncio.to_thread(
            self.ctx.call_engine, 'engines.concat_videos', step='S07',
            kwargs={'clips': clips, 'output_path': target, 'output_format': 'mp4'},
        )
        self.assertEqual(self.sdk.send.call_args.kwargs['data']['kwargs'], {
            'clips': [clips[0], clips[1].as_ref()], 'output_path': target, 'output_format': 'mp4',
        })
        self.assertEqual(result, receipt)
        self.sdk.get_object.assert_not_awaited()

    async def test_batch_archives_local_arrays_and_reads_only_local_values(self):
        class SavedBytes(BytesIO):
            def close(self):
                self.saved = self.getvalue()
                super().close()

        data = np.array([1, 2, 3], dtype=np.float32)
        bulk = {'owner': 'engines', 'virtual_path': 'vectors.npy', '$engine_data': 'numpy',
                'version': 1, 'dtype': 'float32', 'shape': [3]}
        failed = {'ok': False, 'error': 'fixture failure'}
        self.sdk.wait_result.return_value = {'data': [{'ok': True, 'data': bulk}, failed]}
        tmp = Path(__file__).resolve().parents[1] / 'tmp'
        tmp.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=tmp) as folder:
            output = Path(folder) / 'native-output.npy'
            np.save(output, data)
            self.sdk.get_object.return_value = {'physical_path': str(output)}
            written = SavedBytes()
            with patch.object(VPath, 'open', autospec=True, return_value=written) as archive:
                result = await asyncio.to_thread(
                    self.ctx.call_engine, 'engines.SpeakerEmbeddingEngine', step='S02',
                    batch=[{'args': [data], 'kwargs': {'sampling_rate': np.int64(16000)}},
                           {'kwargs': {'audio': bulk}}], collect_errors=True,
                )

        virtual_file, mode = archive.call_args.args
        archive.assert_called_once()
        self.assertEqual(mode, 'wb')
        self.assertTrue(virtual_file.virtual_path.startswith('jobs/job/engine_data/'))
        self.assertEqual(virtual_file.suffix, '.npy')
        np.testing.assert_array_equal(np.load(BytesIO(written.saved), allow_pickle=False), data)
        payload = self.sdk.send.call_args.kwargs['data']
        self.assertEqual(payload['op'], 'batch')
        self.assertTrue(payload['collect_errors'])
        self.assertEqual(payload['items'], [
            {'args': [{**bulk, **virtual_file.as_ref()}], 'kwargs': {'sampling_rate': 16000}},
            {'kwargs': {'audio': bulk}},
        ])
        self.sdk.get_object.assert_awaited_once_with('vectors.npy', 'engines')
        np.testing.assert_array_equal(result[0]['data'], data)
        self.assertEqual(result[1], failed)

    async def test_session_load_infer_unload_preserves_owner_and_file_receipt(self):
        warmup = VPath('warmup.mp4')
        output = {'owner': 'engines', 'virtual_path': 'rife.mp4'}
        result = {'output': {**output, 'size': 10, 'file_type': 'video/mp4'}}
        self.sdk.wait_result.side_effect = [
            {'data': {'op': 'load', 'session_id': 'session'}},
            {'data': result}, {'data': {'op': 'unload'}},
        ]

        def run():
            with self.ctx.engine_session('engines.RifeEngine', step='S07',
                                         init={'warmup_video': warmup}, system='system'):
                return self.ctx.call_engine('engines.RifeEngine', step='S07', args=[warmup, output])

        self.assertEqual(await asyncio.to_thread(run), result)
        load, infer, unload = [call.kwargs['data'] for call in self.sdk.send.call_args_list]
        self.assertEqual([load['op'], infer['op'], unload['op']], ['load', 'infer', 'unload'])
        self.assertEqual(load['init'], {'warmup_video': warmup.as_ref()})
        self.assertEqual(load['system'], 'system')
        self.assertEqual(infer['args'], [warmup.as_ref(), output])
        self.assertEqual(unload['init'], {})
        self.sdk.get_object.assert_not_awaited()
        self.assertEqual(self.sdk.forget_result.call_count, 3)
        self.assertIsNone(self.run_context.item.engine_message_id)

    async def test_dynamic_results_can_keep_tensor_references_and_decode_images(self):
        tensor = {'owner': 'engines', 'virtual_path': 'latents.pt', '$engine_data': 'torch',
                  'version': 1, 'shape': [1, 4, 16, 16], 'dtype': 'torch.float32'}
        image = {'owner': 'engines', 'virtual_path': 'decoded.png', '$engine_data': 'image',
                 'version': 1}
        self.sdk.wait_result.side_effect = [
            {'data': {'latents': tensor}}, {'data': {'image': image}},
        ]
        denoised = await asyncio.to_thread(
            self.ctx.call_engine, 'engines.QwenImage21DenoiseEngine', step='image',
        )
        tmp = Path(__file__).resolve().parents[1] / 'tmp'
        tmp.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=tmp) as folder:
            output = Path(folder) / 'native-image.png'
            Image.new('RGB', (2, 3), 'red').save(output)
            self.sdk.get_object.return_value = {'physical_path': str(output)}
            decoded = await asyncio.to_thread(
                self.ctx.call_engine, 'engines.QwenImage21DecodeEngine', step='image',
                kwargs={'latents': denoised['latents']},
            )
        self.assertEqual(self.sdk.send.call_args.kwargs['data']['kwargs'], {'latents': tensor})
        self.sdk.get_object.assert_awaited_once_with('decoded.png', 'engines')
        self.assertEqual(decoded['image'].size, (2, 3))
        self.assertEqual(decoded['image'].getpixel((0, 0)), (255, 0, 0))
