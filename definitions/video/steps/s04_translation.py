"""S04 术语矫正 + 翻译:先跑术语层(C+A+B)得 glossary,再逐句译(强捆绑,合成一步)。

术语层三路解耦(算法在 units/term_match,KB 归管线，云端能力经引擎消息查询):
- **C 转录内归一** ``normalize_intra``:统一同词变体拼写(无库也 work,任何视频保底);
- **A KB 匹配** 载库一次(``KnowledgeStore``)→ ``KBIndex`` 逐句 n-gram/模糊匹配 → 纠错 +
  glossary(**批前读取、批后检查变更并回填，无枚举上限**);
- **B 云端发现** 未命中 KB 的专名 → ``CloudTermTranslator`` 带上下文译 → 高置信入库 active
  并并入本轮 glossary、低置信入库 pending(待前端审核,后补)。

glossary **本步内建**(非外部 ctx 传入),喂翻译循环。KB 空 / 云端未配 → 自动降级(仅 C,或 C+A)。
"""
from __future__ import annotations

import datetime as _dt

from typing import Any

from atelier_core.core import logger
from domains.pipelines.framework import PipelineStep, StepContext
from ..units.audio_unit import SpeakerTrack, UnitType
from ..units.term_match import (KBIndex, apply_corrections, match_sentences,
                                normalize_intra, proper_noun_candidates)

# B 分级(不卡人工、任务自动完成):云端模型判 is_term(是否真专名)+ confidence。
#   真专名 + 高置信 → **确认词**(active,本轮即用);否则 → **候选词**(pending,入库但不使用,
#   前端可一键清理)。避免误检的普通词/人名污染生效库,又不阻塞任务。
_B_CONF_MIN = 0.85


class TranslationStep(PipelineStep):
    """S04 术语矫正(C+A+B)+ 逐句翻译(TranslationEngine 上下文滑窗)。"""

    PROGRESS_START = 0.55
    PROGRESS_END = 0.62

    def run(self, ctx: StepContext) -> dict[str, Any]:
        raw_tracks: dict = ctx.require("speaker_tracks", dict)
        target_language: str = ctx.get("target_lang") or "简体中文"      # 编排器存的键是 target_lang
        knowledge = ctx.get("knowledge")            # KnowledgeStore | None(runner 注入)
        context_guidance: str = ctx.get("context_guidance", "") or ""
        summary: str = ctx.get("summary", "") or ""

        # AudioUnit 连续列(声纹对象多对一挂载)。翻译对象=**每条内容 pair**(单元=配音/对齐原子,pair=
        # 字幕级内容):SPEECH 段内句 / SINGING 区内歌词;无文本的直通 pair / GAP 不翻。用 dict 视图跑术语层
        # (逻辑不变),完事回写 pair。跨说话人按时间排 → 上下文滑窗顺序正确。
        tracks = {tid: SpeakerTrack.from_dict(d) for tid, d in raw_tracks.items()}
        sentences: list[dict] = sorted(
            [{"text": p.src_text, "translation": p.translation, "speaker": u.speaker_id,
              "start": p.start, "end": p.end, "_p": p, "_u": u}
             for t in tracks.values() for u in t.units
             if u.kind in (UnitType.SPEECH, UnitType.SINGING)
             for p in u.pairs if p.src_text.strip()],
            key=lambda s: (s["start"], s["end"]))

        ctx.update(0.0, "S04 术语层")
        n = len(sentences)
        if not n:
            return {"speaker_tracks": raw_tracks}
        cloud_enabled = False
        if knowledge is not None:
            cloud_enabled = ctx.call_engine('engines.term_capabilities', step='S04')['enabled']

        # ── C 转录内归一(纯算法,统一同词变体拼写;整篇一次,与 KB 无关)──
        intra = normalize_intra(sentences)
        if intra:
            logger.info("S04 C 转录内归一=%d 项", len(intra), layer="PIPELINE")

        # 当前领域 = 频道 slug。runner 按 job.channel_id 现查透传;**手动任务 job 无 channel_id →
        # runner 域为空,这里用视频真实来源频道(S00 元数据 channel_id)兜底反查**——手动/自动建
        # 的任务只要视频属于受监控频道,发现的词都落到设定的域(而非全进通用池)。空=通用池。
        domain = str(ctx.get("domain") or "").strip()
        if not domain and knowledge is not None:
            src_cid = str((ctx.get("source_meta") or {}).get("channel_id") or "").strip()
            if src_cid:
                domain = knowledge.channel_domain(src_cid)
        dom_list = [domain] if domain else []

        def _applies(r: dict) -> bool:                     # 词条是否适用当前域(空 domains=通用,全域生效)
            ds = r.get("domains") or []
            return (not ds) or (domain in ds)

        def _load_kb() -> tuple[KBIndex, dict[str, tuple]]:  # 当前库 active+当前域 →(KBIndex, {term:变更签名})
            rows = [r for r in (knowledge.load_terms(active_only=True) if knowledge is not None else [])
                    if _applies(r)]
            # 变更签名 =(译名, 别名集, gloss):译名改 / 加别名 / 改 gloss 都算变更 → 触发按源文回填
            #   (别名新增 = 更多源文拼写能命中该词;gloss 改 = 术语理解上下文变,旧句需重译)。
            sig = {str(r["term"]): (str(r.get("translation", "")),
                                    tuple(sorted(str(a) for a in (r.get("aliases") or []))),
                                    str(r.get("gloss", "") or ""))
                   for r in rows if r.get("term")}
            return KBIndex.from_rows(rows), sig

        # ── B 云端发现当前域未知专名(判 is_term)→ **只写库,不动 in-run 状态**(读写解耦):
        #    确认词 active 落库后,下面逐句活取即取到;候选词 pending 入库不用。
        if cloud_enabled and knowledge is not None:
            all_rows = knowledge.load_terms(active_only=False)
            kb0 = KBIndex.from_rows([r for r in all_rows if r.get("status") == "active" and _applies(r)])
            # 排除 = 当前域适用的全状态词(active+pending);他域独有的不排除(cloud 验译名后经聚合并入当前域)
            known = set(KBIndex.from_rows([r for r in all_rows if _applies(r)]).exact)
            cands = proper_noun_candidates(sentences, kb0, known=known)
            if cands:
                ctx.update(0.1, f"S04 云端术语 {len(cands)}")
                res = ctx.call_engine('engines.translate_terms', step='S04', kwargs={
                    'items': cands, 'target_language': target_language})
                count_of = {c["term"]: c.get("count", 1) for c in cands}
                ctx_of = {c["term"]: c.get("context", "") for c in cands}
                # 发现来源留痕:词条日后被发现译错时,这是回溯"哪个视频、哪一句带进来的"的唯一线索。
                # 过去只写 "[conf=0.95]",active 词连原句都丢 → 清理库时只能靠猜(2026-09-27 实践)。
                _jr = ctx.get("job_ref") or {}
                _sm = ctx.get("source_meta") or {}
                origin = {k: v for k, v in (
                    ("job_id", str(_jr.get("job_id") or "")),
                    # channel_id 优先用视频真实来源(手动任务的 job 可能没有)
                    ("channel_id", str(_sm.get("channel_id") or _jr.get("channel_id") or "")),
                    ("video_url", str(_jr.get("video_url") or _sm.get("url") or "")),
                    ("title", str(_sm.get("title") or "")),
                    ("at", _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")),
                ) if v}
                # 同译名聚合:多源词 → 同一译名 = 同实体 ASR 变体,归并为一条(最高频=规范词,余作 aliases)
                by_tr: dict[str, list[str]] = {}
                for term, info in res.items():
                    by_tr.setdefault(info["translation"], []).append(term)
                confirmed = candidate = dropped = 0
                for tr, terms in by_tr.items():
                    terms.sort(key=lambda t: -count_of.get(t, 0))
                    canon, aliases = terms[0], terms[1:]
                    info = res[canon]
                    conf = float(info.get("confidence", 0.0))
                    is_term = bool(info.get("is_term", False))
                    gloss = str(info.get("gloss", "") or "")   # 云端顺带产的"这是什么"(专名理解上下文)
                    if is_term and conf >= _B_CONF_MIN:      # 确认词:真专名+高置信 → active(纳入领域库)
                        # 原句一并留痕:active 与 pending 一视同仁(过去只有 pending 留,
                        # 恰恰是 active 那批进了库、最需要复核时却无据可查)。
                        knowledge.add_discovered(
                            canon, tr, domains=dom_list, aliases=aliases,
                            context=f"[conf={conf:.2f}] {ctx_of.get(canon, '')}",
                            status="active", gloss=gloss, origin=origin)
                        confirmed += 1
                    elif is_term:                            # 真专名但低置信 → pending 候选(待前端审)
                        knowledge.add_discovered(
                            canon, tr, domains=dom_list, aliases=aliases,
                            context=f"[conf={conf:.2f}] {ctx_of.get(canon, '')}",
                            status="pending", gloss=gloss, origin=origin)
                        candidate += 1
                    else:                                    # is_term=false:非术语(日期/常见词)→ 丢弃,不污染库
                        dropped += 1
                logger.info("S04 B 云端发现(域=%s):候选=%d → 确认 active=%d,候选 pending=%d,丢弃非术语=%d",
                            domain or "通用", len(cands), confirmed, candidate, dropped, layer="PIPELINE")

        # ── 逐句翻译:**每批活取当前库**匹配纠错+术语(读写解耦——B 发现 / 用户中途编辑的名词,
        #    完整语义流共享一次模型加载；完成后读取跨进程编辑并批量回填)。
        ctx.update(0.2, "S04 翻译")
        a_hit = retro = done = 0
        cancelled = False

        history: list = []

        def _translate_many(items: list[dict], progress=None) -> list[str]:
            if not items:
                return []
            calls = [{'kwargs': {**item, 'return_context': True}} for item in items]
            # 后续项不重新注入历史：复用同一实例的滑窗，禁止并行打散语义流。
            calls[0]['kwargs']['history'] = list(history)
            results = ctx.call_engine('engines.TranslationEngine', step='S04', init={
                'target_language': target_language, 'glossary': {},
                'context_guidance': context_guidance, 'summary': summary}, batch=calls, progress=progress)
            if len(results) != len(items):
                raise ValueError('翻译批量结果数量不匹配')
            history[:] = results[-1]['history']
            return [result['text'] for result in results]

        def _translate_batch(batch: list[dict]) -> bool:
            """完整语义流一次加载；批后核对在线术语变更并按源文批量回填。"""
            nonlocal a_hit, retro, done
            if not batch:
                return True
            if ctx.cancelled:
                return False
            kb, previous = _load_kb()

            def prepare(selected):
                inputs = []
                for sent in selected:
                    cor, glo = match_sentences([sent], kb)
                    if cor:
                        sent['text'] = apply_corrections(sent.get('text', '') or '', cor)
                    inputs.append(dict(text=str(sent.get('text', '')).strip(),
                        speaker=sent.get('speaker', ''), terms=glo,
                        src_dur=max(0.0,float(sent.get('end',0))-float(sent.get('start',0)))))
                return inputs

            inputs = prepare(batch)
            a_hit += sum(bool(item['terms']) for item in inputs)
            results = _translate_many(inputs, progress=(0.2+0.8*done/n,0.2+0.8*(done+len(inputs))/n))
            if ctx.cancelled:
                return False
            for sent, text in zip(batch, results):
                sent['translation'] = text
                done += 1
                logger.progress(f"S04 翻译 {done}/{n} [{sent.get('speaker', '')}]:{sent.get('text', '')} → {text}",
                                layer='PIPELINE',key='s04:translate',frac=done/n)
            ctx.update(0.2+0.8*done/n, 'S04 翻译')

            # 推理期间用户仍可编辑术语；只因实际变更发起回填批次，不按句数重载模型。
            while True:
                if ctx.cancelled:
                    return False
                kb, current = _load_kb()
                changed = {term for term in current if current[term][0]
                           and (term not in previous or previous[term] != current[term])}
                previous = current
                repairs = [sent for sent in batch if match_sentences([sent],kb)[1].keys() & changed]
                if not repairs:
                    break
                results = _translate_many(prepare(repairs))
                if ctx.cancelled:
                    return False
                for sent, text in zip(repairs, results):
                    sent['translation'] = text
                retro += len(repairs)
                logger.info('S04 术语变更回填:%d 词变更 → 按源文重译 %d 句',
                            len(changed),len(repairs),layer='PIPELINE')
            return True

        # **先语言单元整批(顺序,上下文=说话流),再唱段单元(独立上下文)**——翻译引擎有跨片段
        # 滑窗上下文,唱段歌词穿进说话流会污染语义逻辑链;两批间 reset_context 彻底隔离。
        speech_b = [s for s in sentences if not s["_u"].is_singing]
        singing_b = [s for s in sentences if s["_u"].is_singing]
        cancelled = not _translate_batch(speech_b)
        if not cancelled and singing_b:
            history.clear()
            cancelled = not _translate_batch(singing_b)
        logger.progress("", layer="PIPELINE", key="s04:translate", done=True)
        if cancelled:
            return {}

        for s in sentences:                          # 回写 pair:术语纠错后的原文 + 译文
            p = s["_p"]
            p.src_text = str(s.get("text", "") or "")
            p.translation = str(s.get("translation", "") or "")

        logger.info("S04 完成 total=%d(目标语=%s,A 命中句=%d,术语变更回填=%d 句)",
                    n, target_language, a_hit, retro, layer="PIPELINE")
        ctx.update(1.0, "S04 完成")
        return {"speaker_tracks": {tid: t.to_dict() for tid, t in tracks.items()}}
