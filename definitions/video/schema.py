"""视频管线的术语业务数据模型。

由 pipelines 域经 SDK 存入本域 store_pipelines，类别 pipelines_glossary_terms。
模型只校验本管线业务数据，不声明旧 task 表或参与内核存储组装。
"""

from __future__ import annotations

from typing import Any

from pydantic import model_validator

from atelier_core.core.contracts import Record


class GlossaryTerm(Record):
    """知识库术语(一行=一个规范专名):供 S04 术语层逐句匹配纠错 + 生成 glossary。

    ``term`` 规范源词(canonical),``aliases`` 是已知 ASR 错拼变体(精确命中即纠到 term)。
    **``domains`` 多值**:一个词条可绑定多个领域/频道(slug 列表);空=通用池(对所有域生效)。
    **聚合键 = (term, translation) 双一致**:同一词条在多域出现,只把新域并进 ``domains``、不新建行;
    同词不同译名(homonym)则各自成条。``source=curated`` 人工 / ``discovered`` 云端带上下文发现
    (``context`` 留痕);``status=active`` 生效匹配 / ``pending`` 候选词(前端可一键清)。KB 从空起。"""

    term: str                            # 规范源词(canonical)
    translation: str                     # 规范译名
    domains: list = []                   # 领域 slug 列表(多值;空=通用池)
    aliases: list = []                   # 已知变体拼写(供精确纠错命中)
    status: str = "active"               # active | pending
    source: str = "curated"              # curated | discovered
    context: str = ""                     # discovered 时的上下文(复核留痕)
    gloss: str = ""                       # 可选:一句话"这是什么"(喂翻译当理解上下文,尤其保留原文的专名;不输出)
    # 发现来源留痕:{job_id, channel_id, video_url, at}。**排查译名错误时唯一的线索**——
    # 没有它,库里一条可疑词条无从回溯是哪个视频、哪一句话把它带进来的(2026-09-27 前就是这样,
    # active 词连原句都丢,只留 "[conf=0.95]",清理时只能靠猜)。curated 人工条目留空。
    origin: dict = {}

    @model_validator(mode="before")
    @classmethod
    def _drop_legacy_fields(cls, data: Any) -> Any:
        """剥离历史行里已移除的字段,免读旧行时撞 extra=forbid:
        - ``domain``:早期单值 → 多值 ``domains``;真 slug 且 domains 为空时迁入,``_auto``/空丢弃。
        - ``hits``:已废的命中计数字段,直接丢弃。

        **仍在生效,勿当死代码删**(2026-09-14 核实):dev 与生产库各存 1 行旧格式(``PVE``,带 ``hits``/``domain``),
        绕过本校验器读它即撞 extra=forbid → 知识库/S04 术语层载库失败。现已无代码写出旧字段;要删本校验器,
        须先加运行期自愈把存量行改写成新格式(禁止手改库),再删。"""
        if not isinstance(data, dict) or ("domain" not in data and "hits" not in data):
            return data
        data = dict(data)
        legacy = data.pop("domain", None)
        if (isinstance(legacy, str) and legacy and legacy != "_auto"
                and not data.get("domains")):
            data["domains"] = [legacy]
        data.pop("hits", None)
        return data


