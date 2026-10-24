"""知识库枢纽访问(同步门面,镜像 CheckpointStore)——S04 术语层的 KB 读写。

读写通过本域 SDK 存储；频道领域通过 daemons.channels 消息查询。async→sync 经 wait 桥回主循环。
**多域聚合**:词条 ``domains`` 是多值(slug 列表);写入按 **(term, translation) 双一致** upsert——
命中则把新域/别名并进现有行、不新建;同词不同译名各自成条。域过滤在 Python 侧(domains 是列表,
不做列索引)。KB 从空起、前端维护。

聚合规则(纯决策 ``plan_term_upsert``)是 **单一逻辑**:本门面(管线 sync 写)与
``VideoKbService``(kb_service.py,前端命令 async 写)共用此函数,各自按自己的 I/O 上下文读取并 upsert,
不各写一遍。命中时保留 record_id 原位 upsert，不再删旧行后另插。
"""
from __future__ import annotations

from typing import Any
from uuid import uuid4
import asyncio

_TERMS = "pipelines_glossary_terms"
_WRITE_LOCK = asyncio.Lock()


def plan_term_upsert(rows: list[dict], term: str, translation: str, *,
                     domains: list | None, aliases: list | None,
                     status: str = "active", source: str = "curated",
                     context: str = "", gloss: str = "",
                     origin: dict | None = None) -> tuple[str | None, Any | None]:
    """纯决策(零 I/O):同 ``term`` 现有行 + 新词条 → ``(现有行 id, 待写记录)``。

    (term, translation) 双一致命中 → 把新 domains/aliases 并进该行(gloss 非空则更新、空则留旧):
    无变化 ``(None, None)``;有变化 ``(旧 id, 合并记录)``。未命中(同词不同译名=homonym,或全新词)
    → ``(None, 新记录)``。读取和原位 upsert 的 I/O 由调用方按其 async/sync 上下文执行——这是 KnowledgeStore
    与 VideoKbService 共用的单一聚合规则。"""
    from .schema import GlossaryTerm
    term, translation, gloss = str(term).strip(), str(translation).strip(), str(gloss or "").strip()
    for r in rows:
        d = r["data"]
        if str(d.get("translation", "")).strip() != translation:
            continue                              # 同 term 不同译名 = homonym,不并
        new_domains = list(dict.fromkeys([*(d.get("domains") or []), *(domains or [])]))
        new_aliases = list(dict.fromkeys([*(d.get("aliases") or []), *(aliases or [])]))
        new_gloss = gloss or str(d.get("gloss", "") or "")   # 新 gloss 优先,空则保留旧
        new_origin = dict(d.get("origin") or {}) or dict(origin or {})   # 首次来源为准,不被后续覆盖
        if (new_domains == list(d.get("domains") or []) and new_aliases == list(d.get("aliases") or [])
                and new_gloss == str(d.get("gloss", "") or "")):
            return None, None                     # 无变化,不动
        return r["id"], GlossaryTerm.model_validate(
            {**d, "domains": new_domains, "aliases": new_aliases, "gloss": new_gloss,
             "origin": new_origin})
    return None, GlossaryTerm(term=term, translation=translation, domains=list(domains or []),
                              aliases=list(aliases or []), status=status, source=source,
                              context=context, gloss=gloss, origin=dict(origin or {}))


class KnowledgeStore:
    """术语知识库仓(枢纽支撑)。同步方法,内部经 ``wait`` 桥到主循环。"""

    def __init__(self, sdk: Any, wait: Any) -> None:
        self._sdk = sdk
        self._wait = wait

    # ── 频道 → 领域(跨域读 daemons_channels;单一真相源)──────────────────────────
    def channel_domain(self, channel_id: str) -> str:
        """按频道 id 现查其领域 slug(读全局开放;无 channel_id / 无此频道 / 未设域 → 空=通用池)。

        单一 channel→domain 解析点:runner(按 job.channel_id)与 S04(按视频真实来源频道
        ``source_meta.channel_id``,手动任务也命中)共用——避免"域只有自动任务才生效"。"""
        cid = str(channel_id or "").strip()
        if not cid:
            return ""
        rows = self._wait(self._sdk.request('daemons.channels','Ephemeral',data={}))['data']
        matches = [r for r in rows if r.get('channel_id') == cid]
        return str(matches[0].get('domain') or '').strip() if matches else ''

    async def rows(self, **filters):
        limit = 500
        while True:
            result = await self._sdk.storage_query_async(category=_TERMS,filter=filters,limit=limit)
            if len(result['items']) < limit:
                break
            limit *= 2
        return [{'id':r['record_id'],'data':r['data']} for r in result['items']]

    # ── 载库(整步一次;域过滤由调用方 Python 侧做,domains 是多值)────────────────
    def load_terms(self, *, active_only: bool = True) -> list[dict]:
        """载术语行(供 term_match.KBIndex.from_rows)。active_only 只取 status=active(挡候选词)。"""
        rows = self._wait(self.rows(**({'status':'active'} if active_only else {})))
        return [{"id": r["id"], **r["data"]} for r in rows]

    # ── 写:B 路线云端译出的词写回(source=discovered;按 (term,译名) 聚合到多域)────
    async def upsert(self, term: str, translation: str, *, domains: list | None = None,
                     aliases: list | None = None, context: str = '', status: str = 'active',
                     gloss: str = '', origin: dict | None = None, source='curated'):
        async with _WRITE_LOCK:
            rows=await self.rows(term=str(term).strip())
            record_id,record=plan_term_upsert(rows,term,translation,domains=domains,aliases=aliases,
                status=status,source=source,context=context,gloss=gloss,origin=origin)
            if record is None:return {'changed':False}
            record_id=record_id or 'term:'+uuid4().hex
            await self._sdk.storage_insert_async(record_id,_TERMS,record.model_dump(mode='json'),upsert=True)
            return {'changed':True,'record_id':record_id}

    def add_discovered(self, term: str, translation: str, *, domains: list | None = None,
                       aliases: list | None = None, context: str = "", status: str = "active",
                       gloss: str = "", origin: dict | None = None) -> None:
        """B 路线:云端译出的词写回(source=discovered);按 (term,译名) 聚合到多域。gloss 可选。"""
        self._wait(self.upsert(term,translation,domains=domains,aliases=aliases,status=status,
            source='discovered',context=context,gloss=gloss,origin=origin))
