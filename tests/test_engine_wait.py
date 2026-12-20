"""Pipeline engine calls await terminal receipts without an implicit execution deadline."""
import asyncio
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import AsyncMock
from domains.pipelines.context import RunContext
from domains.pipelines.engine_values import EngineValues

class EngineWaitTests(unittest.IsolatedAsyncioTestCase):
 async def test_default_wait_has_no_execution_deadline(self):
  ctx=RunContext.__new__(RunContext)
  ctx.loop=asyncio.get_running_loop();ctx.attempt=1
  ctx.item=SimpleNamespace(job_id='fixture',cancel=threading.Event(),engine_message_id=None)
  admitted=asyncio.Event();release=asyncio.Event();seen=[]
  async def wait_result(mid,timeout):
   seen.append(timeout);admitted.set();await release.wait();return {'data':{'done':True}}
  ctx.sdk=SimpleNamespace(send=AsyncMock(return_value='message'),wait_result=wait_result,forget_result=lambda mid:None)
  ctx.values=EngineValues(ctx.sdk,ctx.item.job_id)
  task=asyncio.create_task(asyncio.to_thread(ctx.call_engine,'engines.fixture',step='test'))
  await asyncio.wait_for(admitted.wait(),1)
  self.assertEqual(seen,[None]);self.assertFalse(task.done())
  self.assertEqual(ctx.item.engine_message_id,'message')
  release.set();self.assertEqual(await task,{'done':True})
  self.assertIsNone(ctx.item.engine_message_id)
  self.assertEqual(ctx.sdk.send.call_args.kwargs['timeout'],30)

if __name__=='__main__':unittest.main()
