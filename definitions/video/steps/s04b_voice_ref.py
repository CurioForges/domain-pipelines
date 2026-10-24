"""S04b 声线参考:每个说话人从**最终的、有原文的**说话单元里选段,拼一份声线克隆参考 → ``Speaker.ref_audio``(S05 用)。

独立成步(用户 10-05 定,docs/speaker_attribution_plan.md §10):参考原在 S02 归属之后、切单元之前,用归属中间产物选段——
看不到最终单元,也看不到 S03 判掉的无文字单元。参考的唯一使用方是 S05,故放在 S04 之后、S05 之前;独立成步 = 自己的
检查点(S05 重跑不必重抽,单独重选参考只重跑本步)。

本步只编排:开声纹引擎、经 ``embed`` 回调注入 ``units.voice_ref_select``(选段链路全在模块里:纯净区间 → 停顿切分 → 发音
>0.5s → 音质门 → 语速 >4 → 按与归属声纹质心的距离贪心拼到 15s),写回结果。
- **截取音源**:S01 人声分离轨(全频带);纯净区间已扣掉续接区(S02 输出 ``stitched_regions``),那里人声分离轨混着他人。
- **素材不够的说话人**:``units.asr_units.demote_to_music`` 把其单元挂音乐轨改 SINGING(不配音、原声直通、保留字幕)。
- 旧检查点续跑(S02 输出无 ``stitched_regions``):不知道哪里混着他人 → **有意降级**:不扣续接区、改从单人轨截(16kHz),告警。

输出:speaker_tracks(各说话人 owner 的 ``ref_audio`` 已填;被丢弃的说话人轨已移除、单元在音乐轨);
参考文件 ``speaker/_refs/<声纹>.wav``。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np

from atelier_core.core import logger
from domains.pipelines.framework import PipelineStep, StepContext
from ..units.asr_units import demote_to_music
from ..units.audio_unit import SpeakerTrack, UnitType
from ..units.voice_ref_select import ENOUGH, select_voice_ref


class VoiceRefStep(PipelineStep):
    """S04b:最终有原文的 SPEECH 单元 → 每说话人一份声线参考(或丢弃该说话人)→ Speaker.ref_audio。"""

    PROGRESS_START = 0.62
    PROGRESS_END = 0.63

    def run(self, ctx: StepContext) -> dict[str, Any]:
        raw_tracks: dict = ctx.require("speaker_tracks", dict)
        vocals_path: Path = ctx.require("vocals_path", Path)
        stitched = ctx.get("stitched_regions")
        tracks = {tid: SpeakerTrack.from_dict(d) for tid, d in raw_tracks.items()}
        voices = {tid: [(u.start, u.end) for u in t.units
                        if u.kind is UnitType.SPEECH and any(p.src_text.strip() for p in u.pairs)]
                  for tid, t in tracks.items() if not t.is_music and t.wav}
        voices = {tid: sp for tid, sp in voices.items() if sp}

        ctx.update(0.0, "S04b 声线参考")
        if voices and stitched is None:
            logger.warning("S04b 上游 S02 输出无续接区(旧检查点)→ 不扣续接区、参考从单人轨截(16kHz,无全频带)", layer="PIPELINE")
        discard: list[str] = []
        if voices:
            def embed(samples: list[np.ndarray], sr: int):
                valid=[i for i,x in enumerate(samples) if len(x)>=int(sr*.4)]
                results=[None]*len(samples)
                if valid:
                    batch=ctx.call_engine('engines.SpeakerEmbeddingEngine',step='S04b',batch=[
                        {'args':[np.asarray(samples[i],dtype='float32'),sr],'kwargs':{'quiet':True}} for i in valid])
                    if len(batch)!=len(valid):raise ValueError('声纹批次结果数量不符')
                    for i,value in zip(valid,batch):results[i]=value
                return results

            for tid, spans in voices.items():
                t = tracks[tid]
                r = select_voice_ref(tid, Path(t.wav), spans,
                                     [tuple(x) for x in stitched] if stitched is not None else None,
                                     t.speaker.embedding, embed, ctx.dirs["speaker"] / "_refs",
                                     vocals_path if stitched is not None else None,
                                     pause_analysis=lambda path:ctx.call_engine('engines.detect_pauses',step='S04b',kwargs={'path':path}),
                                     measure=lambda audio,sr:ctx.call_engine('engines.voice_ref_metrics',step='S04b',
                                         kwargs={'audio':audio,'sampling_rate':sr}),
                                     extract=lambda **kwargs:ctx.call_engine('engines.extract_audio_segment',step='S04b',kwargs=kwargs))
                if r.status == "discard":
                    discard.append(tid)
                    logger.info("S04b 声线参考 %s:素材不够(%s)→ 丢弃该说话人(单元挂音乐轨:不配音、原声直通、保留字幕)",
                                tid, r.stats, layer="PIPELINE")
                    continue
                t.speaker.ref_audio = str(r.audio)
                logger.info("S04b 声线参考 %s:%s拼接 %d 段共 %.1fs | %s", tid,
                            "(过渡期放宽语速)" if r.status == "relaxed" else "", len(r.spans), r.seconds, r.stats,
                            layer="PIPELINE")
        for tid, t in tracks.items():                       # 没有有原文单元的说话人(不配音)不出参考
            if not t.is_music and tid not in voices:
                t.speaker.ref_audio = None
        for tid in discard:
            n = demote_to_music(tracks, tid, str(vocals_path))
            logger.info("S04b 丢弃说话人 %s:%d 个单元挂音乐轨(发音总时长 < %.0fs 或放宽后仍无段)", tid, n, ENOUGH,
                        layer="PIPELINE")
        ctx.update(1.0, "S04b 声线参考")
        return {"speaker_tracks": {tid: t.to_dict() for tid, t in tracks.items()}}
