"""Isolated native-Kernel integration fixture; never loaded by pipeline discovery."""
import asyncio
import json
import sys
import time
from pathlib import Path

from atelier_sdk import AtelierDomain
from domains.pipelines.domain import PipelineDomain
from domains.pipelines.execution import SerialExecutor
from domains.pipelines.execution_records import ExecutionRecords
from domains.pipelines.framework import PipelineStep, StepExecutor, StepDataStore
from domains.task.impl.runner_service import TaskRunnerService
from domains.scheduler.impl.service import JobSchedulerService

ROLE, PHASE, ROOT = sys.argv[1], int(sys.argv[2]), Path(sys.argv[3])
CALLS = []


class ProbeFirst(PipelineStep):
    def run(self, ctx):
        CALLS.append('first')
        artifact = ctx.dirs['work'] / 'artifact.txt'
        artifact.write_text('native kernel artifact')
        return {'a': ctx.require('seed') + 1, 'artifact': artifact}


class ProbeSecond(PipelineStep):
    def run(self, ctx):
        CALLS.append('second')
        return {'b': ctx.require('a') * 2}


class ProbeThird(PipelineStep):
    def run(self, ctx):
        CALLS.append('third')
        if PHASE == 1:
            owner = ctx._task_ctx
            rows = owner.wait(owner.sdk.storage_query_async(category='pipelines_job_checkpoints',
                filter={'job_id': 'probe-job'}))['items']
            (ROOT / 'result-1.json').write_text(json.dumps({
                'before_count':len(rows),'before_steps':len(rows[0]['data']['steps']),
                'status':'running'}))
            # The harness terminates this Kernel and its child processes mid-step.
            while not ctx.cancelled:
                time.sleep(.02)
            return {}
        return {'c': ctx.require('b') + 1}


def run_probe(data, ctx):
    store = StepDataStore(dirs={'work': ROOT})
    store.put('seed', 7)
    StepExecutor(ctx.checkpoints).run_steps((ProbeFirst, ProbeSecond, ProbeThird), store, ctx)
    return {'value': store.require('c'), 'calls': list(CALLS)}


async def main():
    sdk = AtelierDomain(domain=ROLE)
    start = None
    if ROLE == 'pipelines':
        domain = object.__new__(PipelineDomain)
        domain.sdk = sdk
        domain.executor = SerialExecutor()
        domain.records = ExecutionRecords(sdk)
        domain.pipeline_handlers = {}
        domain.ready = False
        domain.cleaning = set()
        domain.registered_pipeline_handlers = {'probe_video'}
        domain.owner_epoch = None
        sdk.handler('probe_video')(domain.register('probe_video', run_probe))
        sdk.handler('inspect')(domain.inspect)
        sdk.handler('cleanup')(domain.cleanup)
        sdk.handler('ping')(lambda msg: {'ready': domain.ready})
        async def start():
            domain.owner_epoch = str((await sdk.runtime.get_domain('pipelines'))['instance_id'])
            await domain.records.recover(domain.owner_epoch)
            domain.ready = True
    elif ROLE == 'task':
        service = TaskRunnerService(sdk)
        async def run(msg):
            return await service.execute(msg.data)
        async def progress(msg):
            return {'accepted': True}
        sdk.handler('run')(run)
        sdk.handler('progress')(progress)
    else:
        async def start():
            for _ in range(200):
                found = await sdk.query_handlers_async(target='pipelines.probe_video')
                task = await sdk.query_handlers_async(target='task.run')
                if found.get('handlers') and task.get('handlers'):
                    ready = (await sdk.request('pipelines.ping', 'Ephemeral', data={}))['data']
                    if ready['ready']:
                        break
                await asyncio.sleep(.05)
            else:
                raise RuntimeError('integration fixture handlers unavailable')
            await sdk.storage_insert_async('probe-job', 'scheduler_jobs', {
                'job_id':'probe-job','id':'probe-job','status':'running','task_type':'probe_video',
                'pipeline_params':{},'checkpoint_cleanup_pending':None}, upsert=True)
            outcome = (await sdk.request('task.run','Durable',data={
                'job_id':'probe-job','task_type':'probe_video','row':{'pipeline_params':{}}},timeout=20))['data']
            before = await sdk.storage_query_async(domain='pipelines',category='pipelines_job_checkpoints',
                filter={'job_id':'probe-job'})
            scheduler = JobSchedulerService(sdk, {}, None)
            await scheduler.on_job_finished(outcome)
            after = await sdk.storage_query_async(domain='pipelines',category='pipelines_job_checkpoints',
                filter={'job_id':'probe-job'})
            job = await scheduler.get_job('probe-job')
            audit = await sdk.storage_query_async(domain='pipelines',category='pipelines_execution_runs',
                filter={'job_id':'probe-job'})
            report = {'outcome':outcome,'before_count':len(before['items']),
                      'before_steps':len(before['items'][0]['data']['steps']),
                      'after_count':len(after['items']),'status':job['status'],
                      'pending':job.get('checkpoint_cleanup_pending'),
                      'audit_statuses':sorted(row['data']['status'] for row in audit['items'])}
            if PHASE != 1:
                (ROOT / f'result-{PHASE}.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
    await sdk.run_async(on_start=start)


if __name__ == '__main__':
    asyncio.run(main())
