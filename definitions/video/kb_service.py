"""视频术语维护处理器；与运行中的翻译共享原生 SDK 存储和聚合规则。"""
from .knowledge_store import KnowledgeStore, _TERMS, _WRITE_LOCK
from .schema import GlossaryTerm


class VideoKbService:
    EDITABLE = frozenset({'domains','term','translation','aliases','status','gloss'})

    def __init__(self,sdk):
        self.sdk=sdk
        self.store=KnowledgeStore(sdk,None)

    async def add(self,msg):
        """新增人工确认术语。data: term、translation，可选 domains、aliases、gloss。按词与译名双键聚合。"""
        data=msg.data
        return await self.store.upsert(data['term'],data['translation'],domains=data.get('domains'),
            aliases=data.get('aliases'),gloss=data.get('gloss',''),status='active',source='curated')

    async def edit(self,msg):
        """原位修改术语白名单字段。data: row_id、values；不存在显式失败。"""
        async with _WRITE_LOCK:
            rows=await self.sdk.storage_query_async(category=_TERMS,record_id=msg.data['row_id'],limit=1)
            if not rows['items']:raise ValueError('术语不存在')
            patch=dict(msg.data['values'])
            if set(patch)-self.EDITABLE:raise ValueError('包含不可编辑的术语字段')
            record=GlossaryTerm.model_validate({**rows['items'][0]['data'],**patch})
            await self.sdk.storage_insert_async(msg.data['row_id'],_TERMS,record.model_dump(mode='json'),upsert=True)
            return {'updated':True}

    async def remove(self,msg):
        """按 row_id 幂等删除指定术语。"""
        async with _WRITE_LOCK:
            await self.sdk.storage_delete_async(record_id=msg.data['row_id'])
        return {'removed':True}

    async def clear(self,msg):
        """删除 pending 候选词，可按内容领域 domain 筛选；保留 active 词条。"""
        async with _WRITE_LOCK:
            rows=await self.store.rows(status='pending')
            selected=[r for r in rows if not msg.data.get('domain') or msg.data['domain'] in r['data'].get('domains',[])]
            for row in selected:await self.sdk.storage_delete_async(record_id=row['id'])
            return {'removed':len(selected)}
