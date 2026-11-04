"""One task snapshot, persisted exclusively through native Kernel storage methods."""
import copy
import time
from .fingerprint import pack, unpack

CATEGORY = 'pipelines_job_checkpoints'
SCHEMA_VERSION = 2


def record_id(job_id):
    return 'checkpoint:' + job_id


async def query_rows(sdk, job_id):
    result = await sdk.storage_query_async(category=CATEGORY, filter={'job_id': job_id}, limit=10000)
    if len(result['items']) >= 10000:
        raise RuntimeError('检查点查询窗口已满')
    return result['items']


class CheckpointStore:
    def __init__(self, sdk, job_id, wait, *, pipeline_id='', execution_id=''):
        self.sdk, self.job_id, self.wait = sdk, job_id, wait
        self.pipeline_id, self.execution_id = pipeline_id, execution_id
        self.record_id = record_id(job_id)
        self.snapshot = None

    def begin(self, plan):
        async def initialize():
            rows = await query_rows(self.sdk, self.job_id)
            if any(row['data'].get('schema_version') != SCHEMA_VERSION for row in rows):
                raise ValueError('不支持的检查点版本，拒绝覆盖')
            if len(rows) > 1:
                raise ValueError('每个任务只能有一份规范检查点记录')
            if rows:
                self.record_id = rows[0]['record_id']
            data = copy.deepcopy(rows[0]['data']) if rows else {
                'schema_version': SCHEMA_VERSION, 'job_id': self.job_id,
                'pipeline_id': self.pipeline_id, 'plan': [], 'steps': []}
            if data['job_id'] != self.job_id:
                raise ValueError('检查点任务身份不一致')
            if data['pipeline_id'] != self.pipeline_id:
                data['steps'] = []
            data.update(plan=list(plan), pipeline_id=self.pipeline_id, execution_id=self.execution_id)
            await self._write(data)
        self.wait(initialize())

    async def _write(self, data):
        candidate = copy.deepcopy(data)
        candidate['updated_at'] = time.time()
        await self.sdk.storage_insert_async(self.record_id, CATEGORY, candidate, upsert=True)
        self.snapshot = candidate

    def load(self, index, step_key, source):
        row = next((row for row in self.snapshot['steps'] if row['step_key'] == step_key), None)
        if row is None or row.get('step_source') != source:
            return None
        outputs = unpack(row['outputs'])
        if not isinstance(outputs, dict):
            raise TypeError('检查点步骤输出必须为对象')
        return outputs

    def save(self, index, step_key, source, outputs):
        if not isinstance(outputs, dict):
            raise TypeError('步骤输出必须为对象')
        data = copy.deepcopy(self.snapshot)
        rows = [row for row in data['steps'] if row['step_key'] != step_key]
        rows.append({
            'step_key': step_key, 'step_name': step_key.split(':', 1)[1].rsplit('.', 1)[-1],
            'step_source': source, 'completed': True,
            'outputs': pack(outputs), 'completed_at': time.time()})
        order = {key: position for position, key in enumerate(data['plan'])}
        data['steps'] = sorted(rows, key=lambda row: order.get(row['step_key'], len(order)))
        self.wait(self._write(data))


async def clear_checkpoint(sdk, job_id, *, execution_id=None):
    rows = await query_rows(sdk, job_id)
    if execution_id is not None and any(row['data'].get('execution_id') != execution_id for row in rows):
        return {'deleted_checkpoints': 0, 'stale': True}
    for row in rows:
        await sdk.storage_delete_async(record_id=row['record_id'])
    return {'deleted_checkpoints': len(rows)}
