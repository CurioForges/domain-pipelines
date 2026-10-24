"""S06 时间轴对齐规划器:只规划、不执行。

根据每段 TTS 的时长与原始位置、背景音乐轨,**规划**音频与视频的对齐,输出三份**计划数据**:
- ``video_adjust_plan``:每段视频变速(setpts)+ RIFE 兜底因子(下游 S07 执行)。
- ``audio_adjust_plan``:按说话人轨组织的配音摆位/atempo + BGM 分段拉伸(下游 S08 合成)。
- ``segment_map``:段映射(ASR原文 ↔ 译文 ↔ 最终段 + 精确 out_start/out_end),字幕(S09)直读。

模型 = 单一累积 warp W 作唯一真相源(治旧管线"单步耦合六事"与"字幕累加漂移")。算法逐条落码于
``units/alignment.py``,规格见 ``docs/s06_alignment_report.md``(旧 Architecture 单体遗留文档,未随本仓迁移)。
本步纯 CPU 规划、不碰 GPU/模型。
"""
from __future__ import annotations

from typing import Any

from atelier_core.core import logger
from domains.pipelines.framework import PipelineStep, StepContext
from ..units.alignment import plan_alignment
from ..units.audio_unit import SpeakerTrack, UnitType

_DUP_EPS = 0.02   # 同人配音重叠告警阈(秒):高于计划时间的舍入噪音,远低于真失效时的量级(几百毫秒起)


def _intersect(a: list[tuple[float, float]], b: list[tuple[float, float]]
               ) -> list[tuple[float, float]]:
    """两个有序区间集的交集(双指针扫描)。"""
    out: list[tuple[float, float]] = []
    i = j = 0
    while i < len(a) and j < len(b):
        lo = max(a[i][0], b[j][0])
        hi = min(a[i][1], b[j][1])
        if hi > lo:
            out.append((lo, hi))
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return out


def _bgm_common_silence(track_silence: dict, stem_paths: dict
                        ) -> list[tuple[float, float]] | None:
    """非人声 stem(stem_paths 的键,如 drums/bass/other)**同时**静音的区间 = 配乐可切点。

    取各 stem 静音区间的交集(全静音才是配乐静音)。任一 stem 无静音数据 → 无共同静音;
    stem 缺失 → None(plan 退全局缩放)。区间按起点排序后逐一求交。
    """
    stems = [s for s in stem_paths if s in track_silence]
    if not stems:
        return None
    common = sorted((float(a), float(b)) for a, b in track_silence[stems[0]] if b > a)
    for name in stems[1:]:
        ivs = sorted((float(a), float(b)) for a, b in track_silence[name] if b > a)
        common = _intersect(common, ivs)
        if not common:
            break
    return common


class AlignmentStep(PipelineStep):
    """S06 对齐规划:读 speaker_tracks(SPEECH 带 TTS 时长/SINGING 直通)+ 源时长 → 三份计划。"""

    PROGRESS_START = 0.82
    PROGRESS_END = 0.84

    def run(self, ctx: StepContext) -> dict[str, Any]:
        raw_tracks: dict = ctx.require("speaker_tracks", dict)
        tracks = {tid: SpeakerTrack.from_dict(d) for tid, d in raw_tracks.items()}
        speaker_units = {tid: t.units for tid, t in tracks.items()}   # plan_alignment 吃 {id: [AudioUnit]}
        ctx.update(0.0, "S06 时间轴对齐规划")

        # 无人声直通:全是 GAP(无 SPEECH/SINGING 有声单元)→ 空计划(S07/S08 据此原样直出)
        if not any(u.kind is not UnitType.GAP for us in speaker_units.values() for u in us):
            logger.info("S06 无有声单元(无人声)→ 空对齐计划,视频/音频原样直通", layer="PIPELINE")
            return {"video_adjust_plan": [], "audio_adjust_plan": {}, "segment_map": [],
                    "speaker_tracks": raw_tracks}

        # 源总时长:用于插尾部 gap 段(让输出末尾静音跟随)。探测失败则不插尾 gap(非致命)。
        source_duration: float | None = None
        video_path = ctx.get("video_path")
        if video_path is not None:
            try:
                source_duration = ctx.call_engine('engines.probe_media', step='S06',
                    kwargs={'path': str(video_path)})['duration']
            except Exception as exc:  # noqa: BLE001 — 尾部 gap 可缺,不拖垮规划
                logger.warning("S06 源时长探测失败,跳过尾部 gap err=%s", exc, layer="PIPELINE")

        # BGM 共同静音:非人声 stem(drums/bass/other)**同时**静音处才是配乐可切点(交集)。
        # 缺 track_silence(旧数据/无分离)→ None,plan 退全局缩放。
        bgm_silence = _bgm_common_silence(
            ctx.get("track_silence") or {}, ctx.get("stem_paths") or {})

        # 唱段原声直通由 plan_alignment 内部从 SINGING 单元融合(替代 S03b);此处只传 units + 源时长 + BGM 静音
        video_plan, audio_plan, segment_map = plan_alignment(
            speaker_units, source_duration=source_duration, bgm_silence=bgm_silence)

        # 自检:**一个说话人不可能同时说两句** —— 同人配音条目在输出轴上不得交叠。由 plan_alignment 的
        # 每说话人全局游标保证;这里每次运行都复核一遍,回归立刻现形(曾因子段化丢过这条:18 处、最长 2.6s)。
        # 看**单对最大**而非总和:计划里的时间四舍五入到 0.1ms,几百条累加起来的舍入噪音能到毫秒级,
        # 拿总和判会恒误报;真失效时单对必然是几百毫秒起。
        worst, n_dup = 0.0, 0
        for entries in audio_plan["voice"].values():
            es = sorted(entries, key=lambda e: e["out_start"])
            for a, b in zip(es, es[1:]):
                ov = a["out_start"] + a["out_dur"] - b["out_start"]
                if ov > _DUP_EPS:
                    n_dup += 1
                    worst = max(worst, ov)
        if n_dup:
            logger.warning("S06 同人配音重叠 %d 处,最长 %.2fs —— 摆位游标失效,下游会听到两个声音叠在一起",
                           n_dup, worst, layer="PIPELINE")

        # 自检②:源片先后、输出相撞的跨轨假重叠(源上无交集的不同说话人配音不得交叠)
        fake_worst, n_fake = 0.0, 0
        all_speech = sorted((r for r in segment_map if not r.get("is_singing")), key=lambda r: r["out_start"])
        for i, a in enumerate(all_speech):
            for b in all_speech[i + 1:]:
                if b["out_start"] >= a["out_end"] - _DUP_EPS:
                    break
                if a["speaker"] != b["speaker"] and min(a["src_end"], b["src_end"]) <= max(a["src_start"], b["src_start"]) + _DUP_EPS:
                    ov = a["out_end"] - b["out_start"]
                    if ov > _DUP_EPS:
                        n_fake += 1
                        fake_worst = max(fake_worst, ov)
        if n_fake:
            logger.warning("S06 跨说话人假重叠 %d 处,最长 %.2fs —— 顺序接话相撞,下游会听到人声打架",
                           n_fake, fake_worst, layer="PIPELINE")

        out_total = sum(row["out_dur"] for row in video_plan)
        rife_used = sum(1 for r in segment_map if abs(r["rife_factor"] - 1.0) > 1e-3)
        bgm = audio_plan["bgm"]
        bgm_scaled = sum(1 for b in bgm if b["mode"] == "scale")
        n_pass = len(audio_plan.get("passthrough") or [])
        logger.info(
            "S06 对齐规划完成 段=%d(含gap) 说话人轨=%d out_total=%.2fs 配音段=%d RIFE兜底=%d "
            "配乐段=%d(缩放%d/偏移%d) 直通段=%d",
            len(video_plan), len(audio_plan["voice"]), out_total,
            len(segment_map), rife_used, len(bgm), bgm_scaled, len(bgm) - bgm_scaled, n_pass,
            layer="PIPELINE")

        ctx.update(1.0, "S06 完成")
        return {
            "video_adjust_plan": video_plan,
            "audio_adjust_plan": audio_plan,
            "segment_map": segment_map,
            # plan_alignment 已把对齐(out_start/out_end/atempo/rife)回写到单元 → 重发带对齐的 speaker_tracks
            # (S07-S09 仍读上面三份计划执行;此份供单元自描述 + 监控台"对齐out"列 + 后续单元级消费)。
            "speaker_tracks": {tid: t.to_dict() for tid, t in tracks.items()},
        }
