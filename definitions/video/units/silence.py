"""专用静音检测算法(能量/RMS 法,**轨道无关**:人声/鼓/贝斯/伴奏皆可)。

与 silero VAD 的区别:VAD 检的是"**语音**"(只对人声成立),音乐轨上不适用;这里检的是"**能量
静音**"——逐帧 RMS 低于阈值且持续足够久即判静音,对任何音轨都成立。用途:给每条轨标出静音区间,
供后续"统一 clip 切分"选切点(切点落在各轨都静的位置 → 切口无咔哒、人声不切词)。

纯 numpy + soundfile,无重依赖、无引擎。返回静音**区间** ``[(start,end)]``(秒);同一份帧能量
(``frame_db``)还供谷底吸附 ``nearest_trough`` / ``snap_spans_to_trough`` 复用。
"""
from __future__ import annotations

from pathlib import Path
from typing import Union

import numpy as np
import soundfile as sf


def detect_silence(
    audio_path: Union[str, Path],
    *,
    threshold_db: float = -40.0,
    min_silence: float = 0.30,
    win: float = 0.025,
    hop: float = 0.010,
    relative: bool = True,
) -> list[tuple[float, float]]:
    """检测一条音轨(文件)的静音区间,返回 ``[(start, end)]``(秒)。见 ``detect_silence_array``。"""
    data, sr = sf.read(str(audio_path), dtype="float32")
    if getattr(data, "ndim", 1) > 1:
        data = data.mean(axis=1)
    return detect_silence_array(data, sr, threshold_db=threshold_db, min_silence=min_silence,
                               win=win, hop=hop, relative=relative)


def frame_db(data: "np.ndarray", sr: int, win: float = 0.025, hop: float = 0.010):
    """**共享能量原语**:逐帧(``win`` 窗、``hop`` 步)算 RMS→dB 能量曲线。返回 ``(db, ft)``——
    ``db``=每帧 dB 数组,``ft``=每帧起始时刻(秒)。``detect_silence_array``(划静音区间)与
    ``snap_spans_to_trough``(找谷底)共用它:一份能量算一次、两处复用,零重复计算。整轨短于一帧
    时退化成单帧(``ft=[0]``)。"""
    x = np.asarray(data, dtype=np.float64)
    if x.ndim > 1:
        x = x.mean(axis=1)
    n = x.size
    fl = max(1, int(win * sr)); hp = max(1, int(hop * sr))
    if n < fl:                                   # 整轨短于一帧:单帧整体 RMS
        d = 10.0 * np.log10((float(np.mean(x ** 2)) if n else 0.0) + 1e-12)
        return np.array([d]), np.array([0.0])
    # O(n) 逐帧能量:平方前缀和 → 每帧 power = 均方 → dB(10·log10(power)=20·log10(rms))
    csq = np.concatenate(([0.0], np.cumsum(x ** 2)))
    starts = np.arange(0, n - fl + 1, hp)
    db = 10.0 * np.log10((csq[starts + fl] - csq[starts]) / fl + 1e-12)
    return db, starts / sr


def detect_silence_array(
    data: "np.ndarray",
    sr: int,
    *,
    threshold_db: float = -40.0,
    min_silence: float = 0.30,
    win: float = 0.025,
    hop: float = 0.010,
    relative: bool = True,
    ref_pct: float | None = None,
    energy: "tuple | None" = None,
) -> list[tuple[float, float]]:
    """检测一段音频(内存数组)的静音区间,返回 ``[(start, end)]``(秒,升序、不重叠)。

    算法:逐帧(``win`` 窗、``hop`` 步)算 RMS→dB,低于阈值的连续帧合成一段,保留时长
    ≥``min_silence`` 的。``relative=True`` 时阈值 = **参考响度** + ``threshold_db``(自适应响度);
    ``relative=False`` 时 ``threshold_db`` 为绝对 dBFS。

    Args:
        threshold_db: 静音判定阈(相对参考响度或绝对 dBFS,见 relative)。越低越严。
        min_silence:  最短静音时长(秒),滤掉字间微顿(S02 用较大值只切"大静音")。
        win / hop:    分析窗 / 步长(秒)。
        ref_pct:      ``relative`` 的参考响度分位(0–100);缺省 None = 用峰值帧(等价 100)。峰值受单个
                      爆音/笑声支配 → 整轨阈值被抬高、句间小停顿检不出;取 p95 更贴该轨常态响度
                      (S03 句边界用 p95−30dB:句间分界可对齐率 15–19% → 75–78%)。
        energy:       可选**预算好的 ``(db, ft)``**(``frame_db`` 产)——传则复用、跳过重算(调用方同一轨
                      要既划区间又找谷底时,``frame_db`` 算一次喂两处,零重复)。缺则内部算。
    """
    x = np.asarray(data, dtype=np.float64)
    n = x.size if x.ndim == 1 else (x.mean(axis=1).size if x.ndim > 1 else x.size)
    if n == 0 and energy is None:
        return []
    db, ft = energy if energy is not None else frame_db(data, sr, win, hop)
    if db.size == 0:
        return []
    ref = float(db.max()) if ref_pct is None else float(np.percentile(db, ref_pct))
    thr = (ref + threshold_db) if relative else threshold_db
    win_s = max(1, int(win * sr)) / sr
    total = ft[-1] + win_s                        # 近似总时长(末帧末)

    silent = db < thr                            # 逐帧静音布尔;帧 k 覆盖 [ft[k], ft[k]+win_s)
    intervals: list[tuple[float, float]] = []
    k, m = 0, silent.size
    while k < m:
        if not silent[k]:
            k += 1
            continue
        j = k
        while j < m and silent[j]:
            j += 1
        s = float(ft[k])
        e = float(ft[j - 1]) + win_s
        if e - s >= min_silence:
            intervals.append((round(s, 3), round(min(e, total), 3)))
        k = j
    return intervals


def smooth_energy(energy: "tuple", smooth_sigma: float = 3.0) -> "tuple":
    """能量曲线高斯平滑(σ 帧),防连续音里的高频伪谷。无 scipy 则原样返回(算法照常,只是少一层平滑)。
    谷底吸附前做一次即可——同一轨多次吸附应复用这一份,不要每次重算。"""
    db, ft = energy
    db = np.asarray(db, dtype=np.float64)
    if smooth_sigma and smooth_sigma > 0 and db.size > 1:
        try:
            from scipy.ndimage import gaussian_filter1d
            db = gaussian_filter1d(db, sigma=float(smooth_sigma))
        except Exception:  # noqa: BLE001 — 无 scipy 则不平滑,算法照常
            pass
    return db, np.asarray(ft, dtype=np.float64)


def nearest_trough(t: float, energy: "tuple", window: float = 0.5,
                   lo: float | None = None, hi: float | None = None) -> float:
    """**谷底吸附原语**:把时刻 ``t`` 吸到 ±``window`` 秒内**最深的局部极小**(同深取距 ``t`` 最近)。
    窗内无局部极小 → 原值返回(有界矫正)。``lo``/``hi`` 再把搜索与结果夹在指定区间内(句间分界不得越过
    相邻句)。``energy`` 须是 ``smooth_energy`` 平滑过的 ``(db, ft)``。**无固定阈值**:谷底由局部极小定。"""
    db, ft = energy
    m = db.size
    if m < 2:
        return t
    hop = float(ft[1] - ft[0]) if m > 1 else 0.01
    wf = max(1, int(window / max(hop, 1e-6)))
    c = int(round((t - float(ft[0])) / max(hop, 1e-6)))
    a, b = max(0, c - wf), min(m - 1, c + wf)
    if lo is not None:
        a = max(a, int(np.searchsorted(ft, lo)))
    if hi is not None:
        b = min(b, max(int(np.searchsorted(ft, hi)) - 1, 0))
    if b <= a:
        return t
    loc = [i for i in range(a, b + 1)
           if db[i] <= db[max(i - 1, 0)] and db[i] <= db[min(i + 1, m - 1)]]
    if not loc:
        return t
    deepest = min(db[i] for i in loc)
    best = min((i for i in loc if db[i] == deepest), key=lambda i: abs(float(ft[i]) - t))
    return float(ft[best])


def snap_spans_to_trough(spans: list[tuple[float, float]], energy: "tuple",
                         window: float = 0.5, smooth_sigma: float = 3.0,
                         ) -> list[tuple[float, float]]:
    """把每个 ``[start,end]`` 边界**就近吸附到 ±window 秒内的能量最深谷(局部极小)**——**无固定阈值**:
    谷底由局部极小定,不靠"低于峰值-40dB"那条线。取代旧"吸到阈值穿越点"(实测切点普遍停在谷肩、比谷底
    响 ~36dB、系统性削掉前句 ~0.35s 尾巴):切点落真谷底=尾音衰减到底才切、相邻句在谷底相接、最干净。

    输入 ``energy=(db, ft)``(``frame_db`` 产的**共享能量数组**,和 ``detect_silence_array`` 同一份、零重复算)。
    算法(用户"最深谷"方案):高斯平滑 → 每个边界经 ``nearest_trough`` 吸到 ±window 内最深局部极小。
    吸附后退化(end≤start)则回退原值。窗**须 ≥~0.5s**(太小会吸到连续说话伪谷)。"""
    if not spans:
        return []
    sm = smooth_energy(energy, smooth_sigma)
    if sm[0].size < 2:
        return [(round(a, 3), round(b, 3)) for a, b in spans]
    out: list[tuple[float, float]] = []
    for a, b in spans:
        na = nearest_trough(float(a), sm, window)
        nb = nearest_trough(float(b), sm, window)
        if nb <= na:                               # 退化 → 回退原值
            na, nb = float(a), float(b)
        out.append((round(na, 3), round(nb, 3)))
    return out


def extend_to_silence(spans: list[tuple[float, float]], silence: list[tuple[float, float]],
                      total_dur: float) -> list[tuple[float, float]]:
    """段边界**沿能量外扩到静音点**(补 SHAS trim 漏掉的话头/尾帧):段首退到其左侧最近静音区的终点、段尾进到
    右侧最近静音区的起点;边界本就落在静音区内则不动;**只外扩不内缩**,且不越相邻段(升序处理:下限=前段外扩后
    末端,上限=后段原始起点)。``silence``=**该说话人单人轨**的静音区间(升序不重叠,``detect_silence_array`` 产)
    ——单人轨在非本人时段恒为 0,外扩天然止于他人时段,无需另判归属。"""
    import bisect

    sil = sorted((float(s), float(e)) for s, e in silence)
    starts = [s for s, _ in sil]
    ends = [e for _, e in sil]

    def in_silence(t: float) -> bool:
        j = bisect.bisect_right(starts, t) - 1
        return j >= 0 and sil[j][0] <= t <= sil[j][1]

    src = sorted((float(a), float(b)) for a, b in spans)
    out: list[tuple[float, float]] = []
    for i, (a, b) in enumerate(src):
        lo = out[-1][1] if out else 0.0
        hi = src[i + 1][0] if i + 1 < len(src) else float(total_dur)
        if in_silence(a):
            na = a
        else:
            j = bisect.bisect_right(ends, a) - 1
            na = ends[j] if j >= 0 else 0.0
        if in_silence(b):
            nb = b
        else:
            k = bisect.bisect_left(starts, b)
            nb = starts[k] if k < len(starts) else float(total_dur)
        na = min(max(na, lo), a)
        nb = max(min(nb, hi), b)
        out.append((round(na, 3), round(max(nb, na), 3)))
    return out


def trim_to_voice(spans: list[tuple[float, float]], silence: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """段首尾**静音剔除**(``extend_to_silence`` 的另一半):段首落在静音区内 → 收到该静音区终点(有声起点);
    段尾落在静音区内 → 收到该静音区起点(有声终点)。只内缩不外扩、不动段内静音;全程静音的段丢弃。
    ``silence`` = 判定所用音轨的静音区间(升序不重叠,``detect_silence_array`` 产)。"""
    import bisect

    sil = sorted((float(s), float(e)) for s, e in silence)
    starts = [s for s, _ in sil]
    out: list[tuple[float, float]] = []
    for a, b in spans:
        j = bisect.bisect_right(starts, a) - 1
        if j >= 0 and sil[j][0] <= a < sil[j][1]:
            a = sil[j][1]
        k = bisect.bisect_left(starts, b) - 1
        if k >= 0 and sil[k][0] < b <= sil[k][1]:
            b = sil[k][0]
        if b - a > 1e-3:
            out.append((round(a, 3), round(b, 3)))
    return out
