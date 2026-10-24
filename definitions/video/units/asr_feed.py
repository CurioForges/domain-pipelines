"""ASR 转换(S02 切单元 / S03 送识别用,纯逻辑):说话人的连续段按时长分两种送法(用户 10-04 定)。

- 连续段 = 某说话人自有声音在时间上连续的一段(模块②归属后按人拼回;另一条轨上的插话不切断本人的段)。
- **<ALONE_MAX 秒**:不拼接,单独成一个单元、单独送 ASR(单字插话单独识别才准)。
- **≥ALONE_MAX 秒**:该人所有长段按时间顺序拼成一条(``compress``:超过 MAX_GAP 的静音缩成 MAX_GAP,原时间轴上相接的地方
  不加间隔)→ S02 在拼接音频上做 SHAS 语义拆分,段经 ``comp_to_orig_span`` 映射回原轴成单元 → S03 每个单元经
  ``orig_to_comp_span`` 从拼接音频里切出自己那段、逐单元送 ASR,词经 ``word_to_orig`` 整词映射回原轴。
  (先语义拆分、再逐单元识别:每单元 ≤SHAS 上限,一个 Whisper 窗口识别完,不整条送、不滑窗。)
"""
from __future__ import annotations

import numpy as np

from .audio_unit import merge_spans
from .silence import frame_db

ALONE_MAX = 5.0     # 连续段短于此秒 → 单独识别(用户定的分界)
MAX_GAP = 0.5       # 拼接长段时静音缩到此秒(送 ASR 的格式参数,不参与任何判定)


def split_runs(runs: list[tuple[float, float]]) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    """连续段 → (单独识别的短段, 整条识别的长段),均升序。"""
    rs = merge_spans(runs)
    return [r for r in rs if r[1] - r[0] < ALONE_MAX], [r for r in rs if r[1] - r[0] >= ALONE_MAX]


def compress(track: np.ndarray, sr: int, runs: list[tuple[float, float]],
             silence_db: float) -> tuple[np.ndarray, list[tuple[float, float, float, float]]]:
    """单人轨 ``track``(原时间轴)上取 ``runs`` 内的声音拼成一条:有声 = 帧能量 ≥ ``silence_db``(整轨静音线);
    连续超过 MAX_GAP 的静音(段内停顿、段与段之间)缩成 MAX_GAP,不足的原样保留;原轴上相接处没有静音就不插。
    返回 (音频, 对照表 [(原轴起, 原轴止, 本条起, 本条止)])——表内各块在原轴与本条上都升序。"""
    keep = np.zeros(len(track), dtype=bool)
    for a, b in merge_spans(runs):
        keep[int(round(a * sr)):int(round(b * sr))] = True
    x = np.where(keep, track, 0.0).astype("float32")
    db, ft = frame_db(x, sr)
    if ft.size < 2:
        return np.zeros(0, "float32"), []
    hop = int(round(float(ft[1] - ft[0]) * sr))
    on = np.flatnonzero(db >= silence_db)
    if not on.size:
        return np.zeros(0, "float32"), []
    blocks, s0 = [], on[0]
    for a, b in zip(on[:-1], on[1:]):
        if (b - a) * hop > MAX_GAP * sr:                 # 中间静音超过 MAX_GAP → 断块,块间补 MAX_GAP
            blocks.append((s0, a)); s0 = b
    blocks.append((s0, on[-1]))
    gap = np.zeros(int(round(MAX_GAP * sr)), "float32")
    parts, table, pos = [], [], 0
    for k, (a, b) in enumerate(blocks):
        x0, x1 = a * hop, min(len(x), (b + 1) * hop)
        inside = np.flatnonzero(keep[x0:x1])             # 块边收进长段(跨在长段边界上的帧不带出段外)
        x0, x1 = x0 + int(inside[0]), x0 + int(inside[-1]) + 1
        if k:
            parts.append(gap); pos += len(gap)
        parts.append(x[x0:x1])
        table.append((x0 / sr, x1 / sr, pos / sr, (pos + x1 - x0) / sr))
        pos += x1 - x0
    return np.concatenate(parts), table


def _point(t: float, table: list[tuple[float, float, float, float]], src: int, dst: int, side: str) -> float:
    """``t``(``src`` 列坐标:0 = 原轴、2 = 本条)→ ``dst`` 列坐标。落在某块内 = 块内平移;落在块与块之间的静音里 →
    区间起点取后一块的起点、终点取前一块的终点(区间只收进有声块,不跨出去)。"""
    for r in table:
        if r[src] <= t <= r[src + 1]:
            return r[dst] + (t - r[src])
    if side == "start":
        nxt = next((r for r in table if r[src] > t), None)
        return nxt[dst] if nxt else table[-1][dst + 1]
    prv = next((r for r in reversed(table) if r[src + 1] < t), None)
    return prv[dst + 1] if prv else table[0][dst]


def comp_to_orig_span(cs: float, ce: float, table: list[tuple[float, float, float, float]]) -> tuple[float, float]:
    """拼接音频上的一段(SHAS 段)→ 原轴区间;整段落在缩出来的静音里时起点 ≥ 终点(调用方丢弃)。"""
    return _point(cs, table, 2, 0, "start"), _point(ce, table, 2, 0, "end")


def orig_to_comp_span(a: float, b: float, table: list[tuple[float, float, float, float]]) -> tuple[float, float]:
    """原轴上的一个单元 → 拼接音频上的区间(切该单元送 ASR 的 clip 用)。"""
    return _point(a, table, 0, 2, "start"), _point(b, table, 0, 2, "end")


def word_to_orig(start: float, end: float, table: list[tuple[float, float, float, float]]) -> tuple[float, float]:
    """一个词在本条上的 [start, end] → 原轴。**按词中点定它属于哪一块**(落在缩出来的静音里 = 离中点最近的块;识别的词戳常
    越出有声块零点几秒),再在这一块里整体映射、夹进块内——不让一个词的首尾分别落到两块、中点掉进原轴上两段之间的空隙。"""
    m = (start + end) / 2
    oa, ob, ca, cb = min(table, key=lambda r: 0.0 if r[2] <= m <= r[3] else min(abs(m - r[2]), abs(m - r[3])))
    to = lambda t: oa + (min(max(t, ca), cb) - ca)
    return to(start), to(end)
