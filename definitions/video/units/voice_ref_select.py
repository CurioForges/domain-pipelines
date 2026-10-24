"""声线参考选段(S04b 用;纯逻辑,声纹能力经 ``embed`` 回调注入,本模块不碰引擎)。链路与逐条决定:
docs/speaker_attribution_plan.md §10(用户 10-05 定)。每个说话人:

  1. 纯净区间 = 有原文的 SPEECH 单元 − 续接区(续接区里人声分离轨混着他人;扣完的全部能从全频带人声分离轨截)
  2. 停顿切分:整条单人轨过 engines ``media/pause_detect`` 的**音节路**(无阈值:无声核心 ≥ 本人音节周期),切出内部无停顿的段
  3. 足够长:每段去静音后的发音时长 > ``SEG_VOICED_MIN``(发音时长 = 段长 − 段内全部无声核心 ``Pauses.cores``)
  4. 音质:``audio_quality.voice_ref_components`` 的现有门(人声占比 / 削波)
  5. 语速:段内音节核个数 ÷ 段长 > ``RATE_MIN``(音节核 = ``engines/media/speech_rate``,De Jong & Wempe 2009)
  6. 够不够:入选段发音总时长 > ``ENOUGH`` → 拼接;否则本人全部有原文单元的发音总时长 < ``ENOUGH`` → 丢弃
     (调用方把其单元挂音乐轨当唱段);否则过渡期去掉语速条件重选(⚠ 待替换为资产库取声纹最近的参考),仍无段 → 丢弃
  7. 贪心拼接:每段声纹与本人归属声纹质心比余弦,最近优先;整段放入、放不下跳过,拼到 ``REF_MAX``;段间 ``GAP_SEC`` 静音;
     逐段截取(全频带音源)并降噪
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional, Sequence

import numpy as np
import soundfile as sf

from atelier_core.core import logger
from .audio_unit import merge_spans, subtract_spans

SEG_VOICED_MIN = 0.5   # 每段去静音后发音时长下限(秒,用户定)
RATE_MIN = 4.0         # 语速下限(音节/秒,用户定:观众对拖沓语速不适,参考要够快;= S05 配音目标语速)
ENOUGH = 10.0          # 素材够不够 / 说话人丢弃的发音总时长线(秒,用户定)
REF_MAX = 15.0         # 参考上限(秒):IndexTTS 只用参考前 15s(infer_v2_5 _load_and_cut_audio(…, 15))
GAP_SEC = 0.1          # 拼接段间静音(秒,用户定)

Span = tuple[float, float]
Embed = Callable[[list[np.ndarray], int], list[Optional[np.ndarray]]]


@dataclass
class Segment:
    """一段内部无停顿的候选(原轴)。"""
    start: float
    end: float
    voiced: float                      # 去静音后的发音时长(秒)
    gate_ok: bool = False              # 音质门(人声占比 / 削波)
    rate: float = 0.0                  # 音节核个数 / 段长(音节/秒)
    sim: Optional[float] = None        # 与本人声纹质心的余弦(拼接时才算)

    @property
    def dur(self) -> float:
        return self.end - self.start


@dataclass
class SpeakerRef:
    """一个说话人的选段结果。``status``:ok / relaxed(过渡期去掉语速条件)/ discard(丢弃,调用方挂音乐轨)。"""
    status: str
    audio: Optional[Path] = None
    seconds: float = 0.0
    spans: list[Span] = field(default_factory=list)     # 拼进参考的原轴区间(拼接序 = 声纹最近优先)
    stats: dict = field(default_factory=dict)           # 各级剩余(诊断)


def _voiced_seconds(p: dict, a: float, b: float) -> float:
    """去静音后的发音时长 = 区间长 − 区间内全部无声核心(含短于一个音节、不算停顿的音节间无声)。"""
    return (b - a) - sum(max(0.0, min(b, q) - max(a, s)) for s, q in p['cores'])


def _segments(y: np.ndarray, sr: int, pure: list[Span], p: dict, measure) -> list[Segment]:
    """2–5:停顿切分(音节路)→ 每段发音时长 / 音质门 / 语速。"""
    out: list[Segment] = []
    for a, b in subtract_spans(pure, p['syllable']):
        seg = Segment(a, b, _voiced_seconds(p, a, b))
        if seg.voiced > SEG_VOICED_MIN:                 # 只给够长的段算音质 / 语速(其余直接出局)
            x = y[int(a * sr):int(b * sr)]
            metrics = measure(x,sr)
            comp = metrics['components']
            seg.gate_ok = comp["gate_voice"] >= 0.5 and comp["gate_clip"] >= 0.5
            seg.rate = metrics['n_syllables'] / seg.dur
        out.append(seg)
    return out


def _greedy(segs: list[Segment], y: np.ndarray, sr: int, centroid: Optional[np.ndarray], embed: Embed) -> list[Segment]:
    """7:每段声纹 → 与质心余弦 → 最近优先,整段放入、放不下跳过,拼到 REF_MAX(含段间静音)。"""
    samples = [np.asarray(y[int(s.start * sr):int(s.end * sr)], dtype='float32') for s in segs]
    embs = embed(samples,sr)
    if len(embs)!=len(segs):raise ValueError('声纹批量结果与候选段数量不一致')
    if centroid is None:                                # 无归属质心(S02 无长段降级路径):以候选自身声纹均值代替
        valid = [e for e in embs if e is not None]
        centroid = np.mean(np.stack(valid), axis=0) if valid else None
    if centroid is None:
        return []
    c = np.asarray(centroid, dtype="float64")
    c = c / (np.linalg.norm(c) + 1e-12)
    for s, e in zip(segs, embs):
        if e is not None:
            e = np.asarray(e, dtype="float64")
            s.sim = float(np.dot(e / (np.linalg.norm(e) + 1e-12), c))
    chosen: list[Segment] = []
    total = 0.0
    for s in sorted((s for s in segs if s.sim is not None), key=lambda s: s.sim, reverse=True):
        need = s.dur + (GAP_SEC if chosen else 0.0)
        if total + need <= REF_MAX:
            chosen.append(s)
            total += need
    return chosen


def _write(chosen: list[Segment], source: Path, out: Path, extract) -> float:
    """逐段从 ``source`` 截取并降噪 → 段间 GAP_SEC 静音拼接 → 按 ``source`` 采样率写出;返回实长(秒)。"""
    sr = sf.info(str(source)).samplerate
    parts: list[np.ndarray] = []
    for k, s in enumerate(chosen):
        tp = out.parent / f"{out.stem}_p{k}.wav"
        extract(source=source, output=tp, span=(s.start, s.end), denoise=True)
        a, asr = sf.read(str(tp), dtype="float32", always_2d=True)
        tp.unlink(missing_ok=True)
        if asr != sr:
            raise ValueError(f"截取段采样率 {asr} 与音源 {sr} 不符:{source}")
        if parts:
            parts.append(np.zeros(int(round(GAP_SEC * sr)), dtype="float32"))
        parts.append(a.mean(axis=1))
    audio = np.concatenate(parts)
    sf.write(str(out), audio, sr)
    return len(audio) / float(sr)


def select_voice_ref(
    name: str,
    track_wav: Path,
    units: Sequence[Span],
    exclude: Optional[Sequence[Span]],
    centroid: Optional[Sequence[float]],
    embed: Embed,
    out_dir: Path,
    fullband: Optional[Path],
    *, pause_analysis: Callable, measure: Callable, extract: Callable,
) -> SpeakerRef:
    """一个说话人的声线参考。``units`` = 有原文的 SPEECH 单元区间;``exclude`` = 续接区(None = 旧检查点不知道,
    不扣);``fullband`` = 截取用的全频带音源(None = 从单人轨截,旧检查点降级用);``centroid`` = 归属声纹质心。"""
    y, sr = sf.read(str(track_wav), dtype="float32", always_2d=True)
    y = y.mean(axis=1)
    pauses = pause_analysis(track_wav)                  # 整条单人轨:停顿(音节路)+ 全部无声核心
    own = merge_spans(list(units))
    total_voiced = sum(_voiced_seconds(pauses, a, b) for a, b in own)
    pure = subtract_spans(own, merge_spans(list(exclude))) if exclude else own
    segs = _segments(y, sr, pure, pauses, measure)
    long_ = [s for s in segs if s.voiced > SEG_VOICED_MIN]
    good = [s for s in long_ if s.gate_ok]
    fast = [s for s in good if s.rate > RATE_MIN]
    stats = {"本人发音": round(total_voiced, 1), "纯净区间": round(sum(b - a for a, b in pure), 1),
             "停顿切分段": len(segs), "发音>0.5s": len(long_), "过音质门": len(good), "语速>4": len(fast),
             "入选发音": round(sum(s.voiced for s in fast), 1)}
    status = "ok"
    pool = fast
    if sum(s.voiced for s in fast) <= ENOUGH:
        if total_voiced < ENOUGH:
            return SpeakerRef("discard", stats=stats)
        # ⚠ 过渡期:碎但不短 → 去掉语速条件重选;待替换为从资产库取与本人声纹质心最近的参考(用户 10-05 定,资产库域在建)
        logger.warning("声线参考 %s:语速>4 的段发音共 %.1fs ≤ %.0fs(本人发音 %.1fs)→ 过渡期去掉语速条件重选"
                       "(待资产库兜底替换)", name, sum(s.voiced for s in fast), ENOUGH, total_voiced, layer="PIPELINE")
        status, pool = "relaxed", good
    chosen = _greedy(pool, y, sr, np.asarray(centroid) if centroid is not None else None, embed)
    if not chosen:
        logger.warning("声线参考 %s:放宽后仍无可用段 → 丢弃该说话人", name, layer="PIPELINE")
        return SpeakerRef("discard", stats=stats)
    out = Path(out_dir) / f"{name}.wav"
    out.parent.mkdir(parents=True, exist_ok=True)
    seconds = _write(chosen, Path(fullband) if fullband else Path(track_wav), out, extract)
    stats["声纹余弦"] = [round(s.sim, 3) for s in chosen]
    return SpeakerRef(status, out, seconds, [(s.start, s.end) for s in chosen], stats)
