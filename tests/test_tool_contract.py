"""Public step entry point for Tools-domain C4 calls."""
import asyncio
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from domains.pipelines.context import RunContext
from domains.pipelines.execution import PipelineCancelled
from domains.pipelines.framework.steps.base import StepContext, StepDataStore
from domains.pipelines.vfs import VPath


class ToolContractTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sdk = SimpleNamespace(
            logger=Mock(), send=AsyncMock(return_value='receipt'),
            wait_result=AsyncMock(), forget_result=Mock(),
        )
        item = SimpleNamespace(
            job_id='job', message_id='execution', pipeline='fixture',
            cancel=Event(), engine_message_id=None,
        )
        self.run_context = RunContext(self.sdk, item, asyncio.get_running_loop(), 2)
        self.ctx = StepContext(StepDataStore(), self.run_context, 0, 1)

    async def test_tool_call_wraps_c4_files_and_unwraps_returned_files(self):
        image = {'owner': 'engines', 'virtual_path': 'image.png'}
        self.sdk.wait_result.return_value = {'data': {
            'ok': True,
            'file': {'__atelier_file__': {'owner': 'tools', 'virtual_path': 'processed/out.png'}},
            'results': [{'ok': True, 'file': {'__atelier_file__': {'owner': 'tools', 'virtual_path': 'processed/part.png'}}}],
        }}
        result = await asyncio.to_thread(
            self.ctx.call_tool, 'tools.image_tool', step='S11',
            data={'operation': 'convert', 'file': image, 'files': [VPath('part.png')], 'virtual_path': 'processed/out.png'},
        )

        self.sdk.send.assert_awaited_once_with('tools.image_tool', 'Durable', timeout=30, data={
            'operation': 'convert',
            'file': {'__atelier_file__': image},
            'files': [{'__atelier_file__': {'owner': 'pipelines', 'virtual_path': 'part.png'}}],
            'virtual_path': 'processed/out.png',
        })
        self.assertEqual(result['file'], {'owner': 'tools', 'virtual_path': 'processed/out.png'})
        self.assertEqual(result['results'][0]['file'], {'owner': 'tools', 'virtual_path': 'processed/part.png'})
        self.sdk.forget_result.assert_called_once_with('receipt')
        self.assertIsNone(self.run_context.item.engine_message_id)

    async def test_tool_execution_failure_carries_tools_error_message(self):
        class ToolRequestError(Exception):
            status = 'execution_failed'
            data = {'code': 'EXTRACT_AUDIO_FAILED', 'message': 'ffmpeg exploded'}

        self.sdk.wait_result.side_effect = ToolRequestError()
        with self.assertRaisesRegex(RuntimeError, 'tools.extract_audio 执行失败: ffmpeg exploded'):
            await asyncio.to_thread(
                self.ctx.call_tool, 'tools.extract_audio', step='S01',
                data={'file': {'owner': 'engines', 'virtual_path': 'source.mp4'}, 'virtual_path': 'audio.wav'},
            )
        self.sdk.forget_result.assert_called_once_with('receipt')

    async def test_cancelled_call_does_not_send(self):
        self.run_context.item.cancel.set()
        with self.assertRaises(PipelineCancelled):
            await asyncio.to_thread(
                self.ctx.call_tool, 'tools.probe_media', step='S10',
                data={'file': {'owner': 'engines', 'virtual_path': 'final.mp4'}},
            )
        self.sdk.send.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
