"""S02 人声轨 → 每说话人一条(保留间隔的)单人轨 + 音乐轨 → 切成空单元。

流程(说话人部分的方案与逐条决定:docs/speaker_attribution_plan.md;算法在 units,本步只编排引擎):
  1. **分段判定**(``units.voice_segment.segment_voice``):人声轨整轨切成 说话 / 唱·音乐·说唱 / 分离遗漏,边界由
     能量 + MFCC 变化点决定,每段整段 BEATs 判类型 + VAD 预检;气声就近聚合。都进音乐轨(原声直通,不配音):
     唱/音乐/说唱 → SINGING 单元(可识别出 ♪ 字幕),分离遗漏 → DIRECT 直通单元(判过没有人声,不识别);
     唱歌检测开关关 → 唱/音乐/说唱改判说话(全当说话配音),分离遗漏照旧。
  2. **重叠区** = OSD(pyannote segmentation-3.0 官方 OSD)∪ Nemotron-3-Diarization(原始人声,同一帧 ≥2 人概率 >0.5)。
  3. **重叠区续接**(``units.overlap_stitch``):重叠区盲分离成两路、逐帧找接缝,与区外原轨接成物理连续的人声段,铺成输出轨;
     ``filled_lanes`` 把每条轨空着的时间用另一条轨同位置的段补齐(轨内无重叠,只在重叠处各轨不同)。
  4. **各轨逐帧说话人活动**:每条补齐后的轨跑一遍 Nemotron-3-Diarization。
  5. **声纹归属**(``units.speaker_attribution``,各轨独立):长段靠声纹聚类成全局声纹,短段只靠换人点奇偶排除。
  6. **连续段**:每个声纹的自有声音(补齐复制的不算)扣掉音乐 / 唱段区,首尾收到整轨静音线以上的帧(一帧有声都没有的
     不要——如扣掉音乐区后剩下的余音尾巴),在时间上连续的一段为一个连续段——段内停顿不切,另一条轨上的插话也不切断
     本人的段(分段判定的说话片段在停顿处是断开的,不能拿它取交集)→ 每人保留间隔单人轨(track 时间 == 原始时间)。
     声纹参考不在本步抽(10-05 起独立步骤 ``s04b_voice_ref``:候选取最终的、有原文的单元,见 docs §10)。
  7. **切单元**(``units.asr_feed``):连续段 <ALONE_MAX 秒 → 不拼接,单独一个单元(S03 单独识别);≥ALONE_MAX 秒 →
     该人所有长段拼成一条(静音缩到 MAX_GAP、原轴相接处不插)→ **在拼接音频上 SHAS 语义拆分** → 段映射回原轴 → 收口
     (只在这些长段内)→ 单元;拼接音频与对照表记到轨上(``asr_wav`` / ``asr_map`` / ``asr_runs``,S03 逐单元从中切片识别)。
     整形后产出 SpeakerTrack(pairs 由 S03 逐句 ASR 填)。

输出:
  - speaker_tracks (dict[track_id, SpeakerTrack.to_dict]) **每轨一个对象**:owner 声纹(embedding = 归属声纹质心 /
                   lang/total_speech;ref_audio 由 s04b 填;音乐轨 owner=SINGING 伪说话人)+ 单人轨 wav(音乐轨=vocals)+ 连续
                   AudioUnit 列(SPEECH/SINGING 空 pair + DIRECT + GAP)+ asr_runs / asr_wav / asr_map。
  - stitched_regions 续接区(人声分离轨在此混着他人;s04b 全频带截取参考时避开)。
  - no_speech      无有声轨(无人声视频)时置真,下游直通。
"""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf

from atelier_core.core import logger
from domains.pipelines.framework import PipelineStep, StepContext
from ..units import voice_segment as vseg
from ..units.asr_feed import comp_to_orig_span, compress, split_runs
from ..units.asr_units import UNIT_MAX_DUR, cut_tracks, refine_speaker_spans
from ..units.audio_unit import Speaker, UnitType, merge_spans, subtract_spans
from ..units.overlap_stitch import silence_line, stitch_overlaps
from ..units.silence import frame_db, trim_to_voice
from ..units.speaker_attribution import LaneActivity, attribute_speakers

_SR = 16000            # 分离/嵌入/单人轨统一采样率
_SHAS_MIN = 0.2        # SHAS pDAC 两侧最短(秒)= 官方默认;上限 UNIT_MAX_DUR 且 not_strict(无真段界宁超长不强切)
_ACTIVE = 0.5          # Nemotron 官方 extract_speaker_dict 的说话判定阈值(同帧 ≥2 人超过它 = 多人同时说)


def _all_speech(clips: list) -> list[dict]:
    """唱歌检测关时的判定替身:每段都给"说话"概率 1、其余 0 —— 免载 BEATs、免整遍 GPU 打标。
    分段/气声聚合/VAD 预检不受影响(它们不看四标签),故与"判完再全部改判说话"逐段等价。"""
    return [{lab: (1.0 if lab == vseg.SPEECH else 0.0) for lab in vseg.LABELS} for _ in clips]


def _intersect(a: list[tuple[float, float]], b: list[tuple[float, float]]) -> list[tuple[float, float]]:
    return subtract_spans(a, subtract_spans(a, b))


def _multi_talk(probs: np.ndarray, frame_sec: float) -> list[tuple[float, float]]:
    """Nemotron 逐帧活动 → 同一帧 ≥2 人在说的区间(秒)。"""
    m = (np.asarray(probs) > _ACTIVE).sum(axis=1) >= 2
    d = np.diff(np.r_[0, m.astype(int), 0])
    return [(float(a * frame_sec), float(b * frame_sec)) for a, b in zip(np.flatnonzero(d == 1), np.flatnonzero(d == -1))]


class SpeakerTracksStep(PipelineStep):
    """S02:分段判定 → 重叠区续接 + 补齐 → 各轨说话人活动 → 声纹归属 → 连续段 → 保留间隔单人轨 → 切空单元。"""

    PROGRESS_START = 0.20
    PROGRESS_END   = 0.40

    def run(self, ctx: StepContext) -> dict[str, Any]:
        import librosa

        vocals_path: Path = ctx.require("vocals_path", Path)
        speaker_dir: Path = ctx.dirs["speaker"]
        speaker_dir.mkdir(parents=True, exist_ok=True)
        y = np.asarray(librosa.load(str(vocals_path), sr=_SR, mono=True)[0], dtype="float32")
        total_dur = len(y) / _SR
        vsil = [(float(a), float(b)) for a, b in (ctx.get("track_silence") or {}).get("vocals", [])] \
            or ctx.call_engine('engines.detect_pauses', step='S02', kwargs={'path': str(vocals_path)})['syllable']
        line = silence_line(y, _SR)

        # 1) 分段判定
        ctx.update(0.0, "S02 分段判定")
        vad_probs, vad_fs = ctx.call_engine('engines.SileroVadEngine', step='S02', args=[], kwargs={'op': 'frame_probs', 'wav': y, 'sampling_rate': _SR})
        seg_stats: dict = {}
        segs: list[vseg.VoiceSegment] = []                # with 块内赋值;先声明(静态分析:with 可能吞异常致未绑定)
        sing_on = ctx.get("singing_detect", True)
        # **唱歌检测开关是参数不是步骤**:关掉时整轨分段照做(能量边界 + 变点 + 气声聚合 + VAD 预检
        # 都还要,单元边界靠它),只是不送 BEATs——直接给"全是说话"的概率,省掉整遍 GPU 打标
        # (实测本片 474 片约 100s)。结果与"先判后全部改判说话"等价:分离遗漏(RESIDUE)由 VAD 预检
        # 定、与四标签无关,仍照常进音乐轨直通。
        if sing_on:
            judge = lambda clips: ctx.call_engine('engines.SingingDetectEngine', step='S02',
                batch=[{'kwargs': {'input_data': c}} for c in clips]) if clips else []
            segs = vseg.segment_voice(y, _SR, judge=judge, vad_probs=vad_probs, vad_frame_sec=vad_fs,
                                      stats=seg_stats)
        else:
            segs = vseg.segment_voice(y, _SR, judge=_all_speech, vad_probs=vad_probs,
                                      vad_frame_sec=vad_fs, stats=seg_stats)
        talk_kinds = (vseg.SPEECH,) if sing_on else (vseg.SPEECH,) + vseg.PASSTHROUGH
        speech = merge_spans([(s.start, s.end) for s in segs if s.kind in talk_kinds])
        singing = merge_spans([(s.start, s.end) for s in segs if s.kind not in talk_kinds and s.kind != vseg.RESIDUE])
        residue = merge_spans([(s.start, s.end) for s in segs if s.kind == vseg.RESIDUE])
        music = merge_spans(singing + residue)               # 音乐轨占的时段:说话人的段扣掉它
        by_kind: dict[str, float] = defaultdict(float)
        for s in segs:
            by_kind[s.kind] += s.duration
        logger.info("S02 分段判定:%s → %s;说话 %.1fs / 音乐轨 %.1fs%s", seg_stats,
                    {k: round(v, 1) for k, v in by_kind.items()}, sum(b - a for a, b in speech),
                    sum(b - a for a, b in music), "" if sing_on else "(唱歌检测关:唱/音乐/说唱改判说话)",
                    layer="PIPELINE")
        if ctx.cancelled:
            return {}

        speakers: dict[str, Speaker] = {}
        runs: dict[str, list[tuple[float, float, int]]] = {}        # 声纹 → 自有声音区间 (起, 止, 输出轨)
        lane_paths: list[Path] = []
        lanes: list[np.ndarray] = []
        stitched: list[tuple[float, float]] = []          # 续接后的重叠区(lane 在此与原人声不同:各自是分离出的单人声)
        centroids: dict[str, np.ndarray] = {}             # 归属声纹质心(Speaker.embedding)
        if speech:
            # 2) 重叠区 = OSD ∪ Nemotron(原始人声)
            ctx.update(0.15, "S02 重叠区检测")
            osd_ov = ctx.call_engine('engines.OverlapDetectEngine', step='S02', args=[], kwargs={'input_data': str(vocals_path)})["overlaps"]
            act = ctx.call_engine('engines.Nemotron3DiarizationEngine', step='S02', args=[], kwargs={'input_data': str(vocals_path)})
            nemo_ov = _multi_talk(act["probs"], act["frame_sec"])
            overlaps = merge_spans([tuple(x) for x in osd_ov] + nemo_ov)
            logger.info("S02 重叠区:OSD %d 处 ∪ Nemotron %d 处 → %d 处 %.1fs", len(osd_ov), len(nemo_ov), len(overlaps),
                        sum(b - a for a, b in overlaps), layer="PIPELINE")
            if ctx.cancelled:
                return {}

            # 3) 重叠区续接 + 补齐输出轨
            ctx.update(0.3, "S02 重叠区续接")
            sep_dir = speaker_dir / "sep"
            sep_dir.mkdir(parents=True, exist_ok=True)
            n_win = {"k": 0}
            def separate(win: np.ndarray, sr: int) -> list[np.ndarray]:
                n_win["k"] += 1
                wp = sep_dir / f"win_{n_win['k']:03d}.wav"
                sf.write(str(wp), win, sr)
                out = []
                for tp in ctx.call_engine('engines.SpeechSeparationEngine', step='S02', args=[], kwargs={'mixture': wp, 'output_dir': sep_dir})["tracks"]:
                    a, asr = sf.read(str(tp))
                    a = a.mean(axis=1) if a.ndim > 1 else a
                    out.append(np.asarray(librosa.resample(a, orig_sr=asr, target_sr=sr) if asr != sr else a,
                                          dtype="float32"))
                return out
            st = stitch_overlaps(y, _SR, overlaps, separate)
            lanes, own = st.filled_lanes()
            stitched = [(float(a), float(b)) for a, b in st.regions]
            (speaker_dir / "lanes").mkdir(exist_ok=True)
            for i, b in enumerate(lanes):
                lane_paths.append(speaker_dir / "lanes" / f"{i}.wav")
                sf.write(str(lane_paths[-1]), b, _SR)
            logger.info("S02 续接:区 %d,接缝 %d(延续 %d),段 %d,输出轨 %d(已补齐)", len(st.regions), len(st.cuts),
                        sum(c["result"] == "延续" for c in st.cuts), len(st.segments), len(lanes), layer="PIPELINE")
            if ctx.cancelled:
                return {}

            # 4) 各轨逐帧说话人活动
            ctx.update(0.45, "S02 各轨说话人活动")
            acts = ctx.call_engine('engines.Nemotron3DiarizationEngine', step='S02',
                batch=[{'kwargs': {'input_data': str(p)}} for p in lane_paths])
            if ctx.cancelled:
                return {}

            # 5) 声纹归属(各轨独立;长段声纹 + 短段换人点奇偶)
            ctx.update(0.6, "S02 声纹归属")
            def embed_many(clips, sr):
                eligible = [i for i, x in enumerate(clips) if len(x) >= int(sr*.4)]
                results = ctx.call_engine('engines.SpeakerEmbeddingEngine', step='S02', batch=[
                    {'args':[np.asarray(clips[i], dtype='float32'), sr], 'kwargs':{'quiet':True}}
                    for i in eligible]) if eligible else []
                if len(results) != len(eligible):
                    raise ValueError('声纹批量结果数量不匹配')
                output = [None]*len(clips)
                for i, value in zip(eligible, results):
                    output[i] = value
                return output
            res = attribute_speakers(
                [LaneActivity(b, a["probs"], a["frame_sec"], [(float(s), float(e), int(k)) for s, e, k in a["segments"]],
                              own=own[i]) for i, (b, a) in enumerate(zip(lanes, acts))],
                _SR, line,
                lambda x, sr: ctx.call_engine('engines.SpeakerEmbeddingEngine', step='S02', args=[np.asarray(x, dtype='float32'), sr], kwargs={'quiet': True})
                if len(x) >= int(sr * .4) else None, embed_many=embed_many)
            centroids = res.voices
            lane_db = [frame_db(b, _SR) for b in lanes]   # 各轨逐帧能量:连续段首尾收到静音线以上的帧

            def voiced_part(ln: int, a: float, b: float):
                db, ft = lane_db[ln]
                on = np.flatnonzero((ft >= a) & (ft < b) & (db >= line))
                if not on.size:
                    return None                            # 一帧有声都没有(余音 / 静音)→ 不成段
                hop = float(ft[1] - ft[0]) if ft.size > 1 else 0.0
                return max(a, float(ft[on[0]])), min(b, float(ft[on[-1]]) + hop)

            for p in res.pieces:                           # 自有声音(补齐复制的不算)扣掉音乐 / 唱段区(停顿留在段内)
                if p.voice is None or p.own_voiced <= 0:
                    continue
                for a, b in subtract_spans(_intersect([(p.start, p.end)], own[p.lane]), music):
                    vp = voiced_part(p.lane, a, b)
                    if vp:
                        runs.setdefault(p.voice, []).append((vp[0], vp[1], p.lane))
            for c in res.conflicts:
                logger.info("S02 归属丢弃:%s", c, layer="PIPELINE")
            logger.info("S02 声纹归属:%s;误报换人点合并 %d 处;丢弃 %d 段", {v: round(sum(b - a for a, b, _ in rs), 1)
                        for v, rs in runs.items()}, len(res.false_switches), len(res.conflicts), layer="PIPELINE")
            if not runs:                                   # 全片没有一个长段 → 无声纹可分人(有意降级:全部说话归一人)
                logger.warning("S02 无长段可抽声纹 → 全部说话片段归一个说话人", layer="PIPELINE")
                runs = {"VOICE_00": [(vp[0], vp[1], 0) for a, b in subtract_spans(_intersect([(0.0, total_dur)], own[0]), music)
                                     if (vp := voiced_part(0, a, b))]}
        if ctx.cancelled:
            return {}

        # 6) 说话人对象 + 保留间隔单人轨(声纹参考不在此抽:独立步骤 s04b 从最终单元选段)
        ctx.update(0.75, "S02 单人轨")
        track_wavs: dict[str, Path] = {}
        if runs:
            for v in runs:
                speakers[v] = Speaker(id=v, embedding=centroids[v].tolist() if v in centroids else None)
            # 单人轨 = 本人所有段按原时间摆回去。同一轨上的段互不相交;两条轨同一时刻都归本人 = 同一个人被拆成两路,
            # 相加还原(不是取其一、更不是后写覆盖先写)
            for v, rs in runs.items():
                buf = np.zeros(len(y), dtype="float32")
                for a, b, ln in rs:
                    i0, i1 = int(round(a * _SR)), int(round(b * _SR))
                    buf[i0:i1] += lanes[ln][i0:i1]
                track_wavs[v] = speaker_dir / f"{v}.wav"
                sf.write(str(track_wavs[v]), buf, _SR)

        # 7) 切单元:连续段 <ALONE_MAX 单独成单元;≥ALONE_MAX 拼成一条 → 拼接音频上 SHAS 语义拆分 → 映射回原轴 + 收口
        ctx.update(0.85, "S02 切单元")
        cont = {v: merge_spans([(a, b) for a, b, _ in rs]) for v, rs in runs.items()}
        alone_units: dict[str, list[tuple[float, float]]] = {}
        long_units: dict[str, list[tuple[float, float]]] = {}
        long_runs: dict[str, list[tuple[float, float]]] = {}
        asr_wavs: dict[str, Path] = {}
        asr_maps: dict[str, list[tuple[float, float, float, float]]] = {}
        refine_stats: dict[str, float] = defaultdict(float)
        segmentation = []
        if track_wavs:
            for v, wav in track_wavs.items():
                alone, longs = split_runs(cont[v])
                arr = np.asarray(librosa.load(str(wav), sr=_SR, mono=True)[0], dtype="float32")
                own_sil = ctx.call_engine('engines.detect_pauses', step='S02', kwargs={'path': str(wav)})['syllable']
                alone_units[v] = trim_to_voice(alone, own_sil)
                long_runs[v] = longs
                audio, table = compress(arr, _SR, longs, line) if longs else (None, [])
                if not table:
                    continue
                asr_wavs[v], asr_maps[v] = speaker_dir / f"{v}_runs.wav", table
                sf.write(str(asr_wavs[v]), audio, _SR, subtype="FLOAT")
                segmentation.append((v, table, own_sil, alone, longs))
        if segmentation:
            results = ctx.call_engine('engines.SpeechSegmentEngine', step='S02', batch=[
                {'args':[str(asr_wavs[v])], 'kwargs':{'max_dur':UNIT_MAX_DUR,'min_dur':_SHAS_MIN,'not_strict':True}}
                for v, *_ in segmentation])
            if len(results) != len(segmentation):
                raise ValueError('语义拆分批量结果数量不匹配')
            for (v, table, own_sil, alone, longs), result in zip(segmentation, results):
                raw = [s for s in (comp_to_orig_span(float(a),float(b),table) for a,b in result) if s[1]>s[0]]
                # 收口只在本人长段内:他人的段、音乐区、本人的短段都算"段外"
                others = subtract_spans(merge_spans([s for k, c in cont.items() if k != v for s in c] + music + alone),
                                        longs)
                spans, stt = refine_speaker_spans(raw, own_sil, total_dur, others)
                for k, x in stt.items():
                    refine_stats[k] += x
                # **逐段**限制在长段内:区间相减会先合并基底,外扩后首尾相接的 SHAS 段会被整串并成超长单元
                long_units[v] = trim_to_voice([q for sp in spans for q in _intersect([sp], longs)], own_sil)
        logger.info("S02 连续段:%s;收口 %s", {v: f"单独 {len(alone_units.get(v, []))} / 长段 {len(long_runs.get(v, []))}"
                    for v in cont}, dict(refine_stats), layer="PIPELINE")
        for v, c in cont.items():
            if v in speakers:
                speakers[v].total_speech = round(sum(b - a for a, b in c), 3)   # 实说话时长(调试)
        singing = trim_to_voice(singing, vsil)               # 音乐区首尾静音剔除(人声轨)
        residue = trim_to_voice(residue, vsil)
        tracks = cut_tracks(long_units, singing, speakers, total_dur, silence=vsil, claims=cont,
                            alone=alone_units, asr_runs=long_runs, residue_segments=residue)
        for tid, t in tracks.items():                       # 挂轨 wav:说话轨=单人轨;音乐轨=vocals(唱在 vocals)
            t.wav = str(vocals_path) if t.is_music else (str(track_wavs[tid]) if tid in track_wavs else None)
            if tid in asr_wavs:                             # 长段拼接音频 + 对照表(S03 逐单元切片识别)
                t.asr_wav, t.asr_map = str(asr_wavs[tid]), asr_maps[tid]
            logger.info("S02 轨 %s(%s)单元=%d", tid, "音乐" if t.is_music else "说话",
                        sum(1 for u in t.units if u.kind is not UnitType.GAP), layer="PIPELINE")

        ctx.update(1.0, "S02 完成")
        if not tracks:                                      # 无有声轨(无人声视频)→ 下游直通
            logger.info("S02 无有声轨(无人声)→ 空,下游直通", layer="PIPELINE")
            return {"speaker_tracks": {}, "no_speech": True}
        return {"speaker_tracks": {tid: t.to_dict() for tid, t in tracks.items()},   # SpeakerTrack(owner+wav+units)
                "stitched_regions": [[round(a, 4), round(b, 4)] for a, b in stitched]}
