"""单条人声轨 → 重叠区盲分离 → 逐帧找接缝续接成连续人声轨(纯逻辑,**不碰引擎**:分离经回调注入)。

**单一算法,数据灌入一次产出;判定零固定阈值**(用户 2026-10-01 定:与物理世界相关的处理逻辑不得有固定阈值,
让数据自己找):
  1. 重叠区由调用方给出(``overlaps``,如独立重叠检测)。时间轴是 [单人段][重叠区][单人段][重叠区]… 交替。
  2. 每个重叠区连同两侧各 ``max_push``(X)秒送 ``separate`` 盲分离成两路流(**每区只分离一次**),两路按最小二乘
     各自定增益,使 ``g0·s0 + g1·s1`` 最贴近原混合(分离输出的整体响度/极性任意)。
  3. **接缝**:每帧归属由 ``frame_owner`` 一处判定(可整体替换):每一路本帧能量各自与**整轨静音线**比,线上 = 在说;
     恰一路在说 → 归该路,否则为静音 / 双人同说。静音线 = 整条音轨多帧平均能量的动态范围(最大−最小,全轨必覆盖
     静音区间),最大值往下 25%(语音动态范围 30 dB 占人耳 120 dB 的比例)。从检测区外第一帧起往外推,最多推 X
     (往右以本区分离窗为界;往左不越过上一区的接缝):开头不满足条件(不是恰一路在说)的帧跳过,从第一个满足的
     帧起只要仍是同一路在说就继续推,推到**静音点**(或换人 / 双人同说 / 范围尽头)为止;再**往回退到这段连续人声的
     中点**作接缝——接缝必落在连续人声上,该路即外侧原轨的延续。范围内没有满足条件的帧 → 该侧不接。
     每区左右各一个接缝。两区之间没有恰一路在说的帧时,往右自然推过下一个检测区(它就在本区分离窗里、本区分离
     流已连续穿过它),右接缝之前开始的检测区并入本区、不再单独分离——并入只由接缝推进决定,最远 X,不连锁。
  4. 续接:左侧原轨 → 左接缝延续那一路;右接缝延续那一路 → 右侧原轨。两侧是同一路 → 它是主线穿过重叠区,
     另一路是插话(自成一段);不是同一路 → 重叠区里换了人:左段在左延续那一路上结束,右段从另一路开头。
     轨首/轨尾就是重叠区时该侧没有单人段,不续接。
  5. 区内连续性靠分离模型自身的通道(同一路 = 同一声音),不逐段拼。

``max_push``(X):往外推的范围(用户定 1 秒),也是分离窗两侧的长度;不参与任何对错判断。
帧分辨率沿用共享能量原语 ``frame_db``(分析分辨率,非判定门限)。

输出 ``StitchResult``:``segments``(时间序,每段若干 ``Piece``,``Piece.src`` 标明取原轨还是哪路分离流;**段 =
物理上连续的一条人声轨,段内可含静音与说话人切换**,按静音切单元、判谁是谁由下游做)、``streams``(分离流
在 [左接缝, 右接缝] 上的音频,已乘增益)、``cuts``(每个接缝:时刻、延续那一路、结果)、
``regions``(各重叠区最终的 [左接缝, 右接缝])。``render(seg)`` 按 pieces 取音频拼接;``lanes()`` 把段铺成与原片等长的
输出轨(时间重叠的段分到不同轨);``filled_lanes()`` 再把每条轨空着的时间用其它轨同位置的段补齐(用户 10-04 定),
使每条轨都是完整的对话轨、轨内无重叠,只在重叠处各轨不同——供逐轨说话人活动与声纹归属使用。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np

from .audio_unit import merge_spans
from .silence import frame_db

BASE = "base"                  # Piece.src:取自原轨


@dataclass(frozen=True)
class Piece:
    """一个片段:原轨或某路分离流上的 ``[start, end)``(秒,原轴)。"""
    start: float
    end: float
    src: str                   # BASE 或 "ov{i}s{j}"(第 i 个重叠区第 j 路分离流)


@dataclass
class Segment:
    """一段物理上连续的人声:若干 Piece 按时间序首尾相接。"""
    pieces: list[Piece]

    @property
    def start(self) -> float:
        return self.pieces[0].start

    @property
    def end(self) -> float:
        return self.pieces[-1].end


@dataclass
class StitchResult:
    segments: list[Segment]
    streams: dict[str, tuple[float, np.ndarray]]      # src → (起点秒, 音频)
    cuts: list[dict] = field(default_factory=list)
    regions: list[tuple[float, float]] = field(default_factory=list)
    y: Optional[np.ndarray] = None
    sr: int = 16000

    def render(self, seg: Segment) -> np.ndarray:
        return _render(seg.pieces, self.y, self.sr, self.streams)

    def lanes(self) -> tuple[list[np.ndarray], list[int]]:
        """把段铺成**与原片等长的输出轨**(原时间轴):按起点依次放进第一条已空出的轨(该轨上一段已在本段起点前结束),
        都放不下就另起一条——时间不重叠的段同轨,重叠的(主线与插话)分到不同轨。
        返回 (各轨音频, 每段所在轨号);轨号与 ``segments`` 同序。"""
        n = len(self.y)
        ends: list[float] = []
        seg_lane: list[int] = []
        for seg in self.segments:
            ln = next((i for i, e in enumerate(ends) if e <= seg.start + 1e-6), None)   # 1e-6:浮点比较容差
            if ln is None:
                ends.append(0.0)
                ln = len(ends) - 1
            ends[ln] = seg.end
            seg_lane.append(ln)
        bufs = [np.zeros(n, dtype="float32") for _ in ends]
        for seg, ln in zip(self.segments, seg_lane):
            a = self.render(seg)
            i0 = int(round(seg.start * self.sr))
            bufs[ln][i0:i0 + len(a)] = a[:n - i0]
        return bufs, seg_lane

    def filled_lanes(self) -> tuple[list[np.ndarray], list[list[tuple[float, float]]]]:
        """``lanes()`` 的每条轨,把自己空着的时间用其它轨同位置的段补齐(多条时取轨号最小的那条),轨内无重叠:
        补齐后每条轨都是完整的对话轨,不重叠处各轨相同,只在重叠处各轨装着不同的人(用户 10-04 定)。
        返回 (各轨音频, 各轨自有段 [(起, 止)])——自有段之外的音频是从其它轨复制来的同一段声音。"""
        bufs, seg_lane = self.lanes()
        own = [[(s.start, s.end) for s, ln in zip(self.segments, seg_lane) if ln == li] for li in range(len(bufs))]
        n = len(self.y)
        mask = []
        for spans in own:
            m = np.zeros(n, dtype=bool)
            for a, b in spans:
                m[int(round(a * self.sr)):int(round(b * self.sr))] = True
            mask.append(m)
        out = []
        for li, b in enumerate(bufs):
            f = b.copy()
            gap = ~mask[li]
            for lj in range(len(bufs)):
                if lj == li:
                    continue
                take = gap & mask[lj]
                f[take] = bufs[lj][take]
                gap &= ~take
            out.append(f)
        return out, own


def _render(pieces: list[Piece], y: np.ndarray, sr: int,
            streams: dict[str, tuple[float, np.ndarray]]) -> np.ndarray:
    parts = []
    for p in pieces:
        if p.src == BASE:
            parts.append(y[int(round(p.start * sr)):int(round(p.end * sr))])
        else:
            off, a = streams[p.src]
            parts.append(a[int(round((p.start - off) * sr)):int(round((p.end - off) * sr))])
    parts = [np.asarray(x, dtype="float32") for x in parts if len(x)]
    return np.concatenate(parts) if parts else np.zeros(0, dtype="float32")


def _gains(mix: np.ndarray, outs: list[np.ndarray]) -> np.ndarray:
    """最小二乘:各路增益使 Σ g_j·s_j 最贴近原混合。"""
    a = np.stack([o.astype("float64") for o in outs], axis=1)
    g, *_ = np.linalg.lstsq(a, mix.astype("float64"), rcond=None)
    return g


SILENT = -1                    # 帧归属:两路都在静音线下(无资格被接)
BOTH = -2                      # 帧归属:两路都在静音线上(双人同说,不是恰一路在说)
SPEECH_SHARE = 30.0 / 120.0    # 语音动态范围 30 dB(ANSI S3.5-1997 SII:峰值在长时 RMS 上 15 dB、谷底下 15 dB)
                               # 占人耳动态范围 120 dB(听阈→痛阈)的比例 = 25%


def _mean_power(db: np.ndarray, span: float) -> np.ndarray:
    """逐帧 dB → 以每帧为中心 ``span`` 秒区间的平均功率(线性;边缘按实际帧数取平均)。"""
    k = max(1, int(round(span / 0.010)))                    # 区间帧数(frame_db 帧步 10ms)
    ker = np.ones(k)
    norm = np.convolve(np.ones(db.size), ker, mode="same")
    return np.convolve(10.0 ** (db / 10.0), ker, mode="same") / norm


def silence_line(y: np.ndarray, sr: int, *, span: float = 0.1) -> float:
    """**静音线(dB)**:整条音轨多帧平均能量的全局最大−最小 = 动态范围(全轨必覆盖静音区间,短窗不一定),
    最大值往下 ``SPEECH_SHARE`` 个动态范围即静音。"""
    e = 10.0 * np.log10(_mean_power(frame_db(y, sr)[0], span) + 1e-12)
    top, bot = float(e.max()), float(e.min())
    return top - SPEECH_SHARE * (top - bot)


def frame_owner(streams: list[np.ndarray], sr: int, line: float) -> np.ndarray:
    """**每帧归属判定(可替换的唯一一处)**:各路音频 → 每帧归哪一路(路序号);两路都不在说 = ``SILENT``,
    两路都在说 = ``BOTH``。

    现行:每一路**本帧原始能量**各自与整轨静音线 ``line``(见 ``silence_line``)比——在线上 = 在说;恰一路在说
    → 归该路。不平滑(平滑会把重叠区内的归属抹到区外)。"""
    db = [frame_db(o, sr)[0] for o in streams]
    m = min(x.size for x in db)
    on = np.stack([x[:m] for x in db]) >= line
    n_on = on.sum(axis=0)
    own = np.where(n_on == 0, SILENT, BOTH)
    one = n_on == 1
    own[one] = np.argmax(on[:, one], axis=0)
    return own


def _seam(own: np.ndarray, order: np.ndarray) -> tuple[Optional[int], Optional[int]]:
    """按 ``order``(从检测区外第一帧往外、到推进范围尽头为止的帧序)逐帧推 → (接缝帧, 延续那一路)。

    开头不满足条件(不是恰一路在说:静音或双人同说)的帧跳过,直到第一个满足的帧;从它起只要仍是同一路在说就
    继续推,推到**静音点**、换路、双人同说或范围尽头为止;
    **往回退到这段连续人声的中点**作接缝(接缝必落在连续人声上)。范围内没有满足条件的帧 → ``(None, None)``(该侧不接)。"""
    lab = own[order] if order.size else own[:0]
    hit = np.flatnonzero(lab >= 0)
    if not hit.size:
        return None, None
    i0 = int(hit[0])
    j = int(lab[i0])
    end = i0
    while end + 1 < order.size and int(lab[end + 1]) == j:
        end += 1
    return int(order[(i0 + end) // 2]), j


def stitch_overlaps(
    y: np.ndarray,
    sr: int,
    overlaps: list[tuple[float, float]],
    separate: Callable[[np.ndarray, int], list[np.ndarray]],
    *,
    max_push: float = 1.0,
) -> StitchResult:
    """见模块文档。``separate(窗口音频, sr) → [两路同长音频]``。"""
    y = np.asarray(y, dtype="float32")
    total = len(y) / sr
    db, ft = frame_db(y, sr)
    hop = int(round(float(ft[1] - ft[0]) * sr)) if ft.size > 1 else len(y)   # 帧步长(样本),全程同一帧格
    nf = db.size
    sec = hop / sr
    line = silence_line(y, sr)                   # 整轨一次:静音线
    tight = [(max(0.0, a), min(total, b)) for a, b in merge_spans(overlaps) if min(total, b) > max(0.0, a)]

    streams: dict[str, tuple[float, np.ndarray]] = {}
    cuts: list[dict] = []
    regions: list[tuple[float, float]] = []
    spans: list[tuple[int, int, list[Piece], Optional[int], Optional[int]]] = []   # (起帧, 止帧, 两路片段, 左延续, 右延续)
    reach = int(round(max_push / sec))           # 往外推的范围 X(帧):检测区外最多推这么远,分离窗即检测区两侧各 X
    i, prev = 0, 0                               # prev = 上一区右接缝帧,左推不越过它
    while i < len(tight):
        fa, fb = int(tight[i][0] / sec), min(nf, int(np.ceil(tight[i][1] / sec)))
        lo_f, hi_f = max(prev, fa - reach), min(nf, fb + reach)
        win = y[lo_f * hop:hi_f * hop]
        outs = [np.asarray(o, dtype="float32") for o in separate(win, sr)]          # 每区只分离一次
        n = min([len(win)] + [len(o) for o in outs])
        g = _gains(win[:n], [o[:n] for o in outs])
        outs = [o[:n] * np.float32(gj) for o, gj in zip(outs, g)]
        own = frame_owner(outs, sr, line)                                                # 每帧归属;局部帧 k ↔ 全局帧 lo_f+k
        top = lo_f + own.size
        # 左:检测区外第一帧起往前推到范围尽头(不越过上一区接缝);右:往后推到本区分离窗尽头(可穿过下一个检测区)
        ks, kl = (_seam(own, np.arange(fa - 1, lo_f - 1, -1) - lo_f) if fa > 0 else (None, None))
        ke, kr = (_seam(own, np.arange(fb, top) - lo_f) if fb < nf else (None, None))
        nxt = int(tight[i + 1][0] / sec) if i + 1 < len(tight) else nf
        cl_f = lo_f + ks if ks is not None else lo_f                                 # 两路片段 = [cl_f, cr_f)
        cr_f = lo_f + ke + 1 if ke is not None else min(top, nxt)
        det = [i]                                    # 右接缝之前开始的检测区已在本区分离流里:并入,不再单独分离
        while ke is not None and i + 1 < len(tight) and int(tight[i + 1][0] / sec) < cr_f:
            i += 1
            det.append(i)
        ri = len(regions)
        regions.append((cl_f * sec, cr_f * sec))
        for side, f_, k_ in (("左", cl_f, kl), ("右", cr_f, kr)):
            cuts.append({"region": ri, "side": side, "t": round(f_ * sec, 3), "detected": det,
                         "owner": f"ov{ri}s{k_}" if k_ is not None else None,
                         "result": "延续" if k_ is not None else (("轨首" if fa == 0 else "范围内无连续人声")
                                                                  if side == "左" else ("轨尾" if fb >= nf else "范围内无连续人声"))})
        names = [f"ov{ri}s{jj}" for jj in range(len(outs))]
        for jj, o in enumerate(outs):
            streams[names[jj]] = (cl_f * sec, o[(cl_f - lo_f) * hop:(cr_f - lo_f) * hop])
        spans.append((cl_f, cr_f, [Piece(cl_f * sec, cr_f * sec, nm) for nm in names], kl, kr))
        prev, i = cr_f, i + 1

    # 续接:原轨两接缝之间整段保留(段内停顿、换人都不切);左延续那一路接左侧原轨,右延续那一路接右侧原轨
    segs: list[list[Piece]] = []
    cur: list[Piece] = []          # 正在延续的那一段(承载原轨)
    pos = 0                        # 原轨已消费到的帧
    for cl_f, cr_f, sp, kl, kr in spans:
        if cl_f > pos:
            cur.append(Piece(pos * sec, cl_f * sec, BASE))
        if kl is not None:
            cur.append(sp[kl])
        if cur and (kr is None or kr != kl):                         # 未穿过重叠区:当前段在此结束
            segs.append(cur)
            cur = []
        if kr is not None and kr != kl:
            cur = [sp[kr]]                                           # 右侧原轨由右延续那一路开头
        segs += [[sp[j]] for j in range(len(sp)) if j not in (kl, kr)]   # 插话 / 两侧都没接上的那一路
        pos = cr_f
    if nf > pos:
        cur.append(Piece(pos * sec, total, BASE))
    if cur:
        segs.append(cur)
    out = sorted((Segment(x) for x in segs), key=lambda x: x.start)
    return StitchResult(segments=out, streams=streams, cuts=cuts, regions=regions, y=y, sr=sr)
