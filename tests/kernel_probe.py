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
from domains.pipelines.handler_contracts import CONTRACTS, contract, execution_contract
from domains.pipelines.framework import PipelineStep, StepExecutor, StepDataStore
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
            rows = owner.wait(owner.sdk.storage_query(category='pipelines_job_checkpoints',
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
        sdk.handler('probe_video', execution_contract('probe_video', {}))(domain.register('probe_video', run_probe))
        sdk.handler('inspect', CONTRACTS['inspect'])(domain.inspect)
        sdk.handler('cleanup', CONTRACTS['cleanup'])(domain.cleanup)
        sdk.handler('ping', contract('Report checkpoint test probe readiness', 'Ephemeral',
            {'const': {}}, {'type': 'object', 'required': ['ready'], 'properties': {'ready': {'type': 'boolean'}}},
            {}, {'ready': True}))(lambda msg: {'ready': domain.ready})
        async def start():
            domain.owner_epoch = str((await sdk.query_runtime(domain='pipelines'))['domain']['instance_id'])
            await domain.records.recover(domain.owner_epoch)
            domain.ready = True
    else:
        sdk.handler('ping', contract('Report scheduler fixture transport readiness', 'Ephemeral',
            {'const': {}}, {'const': {'ready': True}}, {}, {'ready': True}))(lambda msg: {'ready': True})
        async def start():
            for _ in range(200):
                found = await sdk.query_handlers(target='pipelines.probe_video')
                if found.get('handlers'):
                    ready = (await sdk.request('pipelines.ping', 'Ephemeral', data={}))['data']
                    if ready['ready']:
                        break
                await asyncio.sleep(.05)
            else:
                raise RuntimeError('integration fixture handlers unavailable')
            await sdk.storage_insert('probe-job', 'scheduler_jobs', {
                'job_id':'probe-job','id':'probe-job','status':'running','task_type':'probe_video',
                'pipeline_params':{},'checkpoint_cleanup_pending':None}, upsert=True)
            scheduler = JobSchedulerService(sdk, {}, None)
            outcome = await scheduler._execute_pipeline({'job_id':'probe-job',
                'task_type':'probe_video','pipeline_params':{}})
            before = await sdk.storage_query(domain='pipelines',category='pipelines_job_checkpoints',
                filter={'job_id':'probe-job'})
            await scheduler.on_job_finished(outcome)
            after = await sdk.storage_query(domain='pipelines',category='pipelines_job_checkpoints',
                filter={'job_id':'probe-job'})
            job = await scheduler.get_job('probe-job')
            audit = await sdk.storage_query(domain='pipelines',category='pipelines_execution_runs',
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
