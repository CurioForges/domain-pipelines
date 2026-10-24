"""Pipeline-owned execution audit. Kernel owns delivery identity and process lifecycle."""
import time

CATEGORY = 'pipelines_execution_runs'


class ExecutionRecords:
    def __init__(self, sdk):
        self.sdk = sdk

    async def rows(self, job_id=None, status=None):
        filters = {}
        if job_id is not None:
            filters['job_id'] = job_id
        if status is not None:
            filters['status'] = status
        result = await self.sdk.storage_query_async(category=CATEGORY, filter=filters or None, limit=10000)
        if len(result['items']) >= 10000:
            raise RuntimeError('管线执行审计查询窗口已满')
        return result['items']

    async def create(self, item, owner_epoch):
        await self.sdk.storage_insert_async('execution:' + item.message_id, CATEGORY, {
            'job_id': item.job_id, 'pipeline': item.pipeline, 'attempt': item.attempt,
            'execution_id': item.message_id, 'owner_epoch': owner_epoch,
            'source_domain': item.source, 'status': 'queued', 'created_at': time.time()}, upsert=False)

    async def update(self, item, **values):
        await self.sdk.storage_update_async('execution:' + item.message_id, values, patch=True)

    async def recover(self, owner_epoch):
        """Before admission is enabled, all persisted in-flight rows are from an old process.

        Runtime epoch values may repeat after a whole Kernel restart; equality is not
        evidence that a Python worker survived the process boundary.
        """
        for status in ('queued', 'running'):
            for row in await self.rows(status=status):
                await self.sdk.storage_update_async(row['record_id'], {
                    'status': 'failed', 'error': '管线进程中断；检查点保留，可重新启动任务',
                    'finished_at': time.time(), 'recovered_by_epoch': owner_epoch}, patch=True)
