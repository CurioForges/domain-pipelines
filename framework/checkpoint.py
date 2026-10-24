"""One task snapshot, persisted exclusively through native Kernel storage methods."""
import copy
import hashlib
import time
from .fingerprint import pack, unpack, artifacts, valid_artifacts

CATEGORY = 'pipelines_job_checkpoints'
SCHEMA_VERSION = 2


def record_id(job_id):
    return 'checkpoint:' + hashlib.sha256(job_id.encode('utf-8')).hexdigest()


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
            if any(row['data'].get('schema_version') not in (None, SCHEMA_VERSION) for row in rows):
                raise ValueError('不支持的检查点版本，拒绝覆盖')
            modern = [row for row in rows if row['data'].get('schema_version') == SCHEMA_VERSION]
            if rows and not (len(rows) == 1 and modern and rows[0]['record_id'] == self.record_id):
                previous = await self.sdk.storage_query_async(category='pipelines_checkpoint_migrations',
                    filter={'job_id': self.job_id}, limit=1)
                if not previous['items']:
                    await self.sdk.storage_insert_async('migration:' + self.record_id,
                        'pipelines_checkpoint_migrations', {'job_id': self.job_id, 'rows': rows}, upsert=False)
                for row in rows:
                    await self.sdk.storage_delete_async(record_id=row['record_id'])
                modern = []
            data = copy.deepcopy(modern[0]['data']) if modern else {
                'schema_version': SCHEMA_VERSION, 'job_id': self.job_id,
                'pipeline_id': self.pipeline_id, 'plan': [], 'steps': []}
            if data['job_id'] != self.job_id:
                raise ValueError('检查点任务身份不一致')
            if data['pipeline_id'] != self.pipeline_id:
                data['steps'] = []
            common = 0
            for old, new in zip(data['plan'], plan):
                if old != new:
                    break
                common += 1
            data['steps'] = data['steps'][:common]
            data.update(plan=list(plan), pipeline_id=self.pipeline_id, execution_id=self.execution_id)
            await self._write(data)
        self.wait(initialize())

    async def _write(self, data):
        candidate = copy.deepcopy(data)
        candidate['updated_at'] = time.time()
        await self.sdk.storage_insert_async(self.record_id, CATEGORY, candidate, upsert=True)
        self.snapshot = candidate

    def load(self, index, step_key, digest):
        records = self.snapshot['steps']
        if index >= len(records):
            return None
        row = records[index]
        if (row['step_key'] != step_key or row['fingerprint'] != digest
                or not row['completed'] or not row.get('reusable', True)):
            return None
        if not valid_artifacts(row['artifacts']):
            return None
        outputs = unpack(row['outputs'])
        if not isinstance(outputs, dict):
            raise TypeError('检查点步骤输出必须为对象')
        return outputs

    def invalidate_from(self, index):
        data = copy.deepcopy(self.snapshot)
        data['steps'] = data['steps'][:index]
        self.wait(self._write(data))

    def save(self, index, step_key, digest, outputs, *, reusable=True):
        if not isinstance(outputs, dict):
            raise TypeError('步骤输出必须为对象')
        data = copy.deepcopy(self.snapshot)
        data['steps'] = data['steps'][:index] + [{
            'step_key': step_key, 'step_name': step_key.split(':', 1)[1].rsplit('.', 1)[-1],
            'fingerprint': digest, 'completed': True, 'reusable': reusable,
            'outputs': pack(outputs), 'artifacts': artifacts(outputs), 'completed_at': time.time()}]
        self.wait(self._write(data))


async def clear_checkpoint(sdk, job_id, *, execution_id=None):
    rows = await query_rows(sdk, job_id)
    if execution_id is not None and any(row['data'].get('execution_id') != execution_id for row in rows):
        return {'deleted_checkpoints': 0, 'stale': True}
    for row in rows:
        await sdk.storage_delete_async(record_id=row['record_id'])
    return {'deleted_checkpoints': len(rows)}
