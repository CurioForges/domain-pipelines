"""声纹归属:续接后的输出轨 + 每轨逐帧说话人活动 → 每段归哪个声纹(纯逻辑,**不碰引擎**:声纹经回调注入)。

方案全文(含用户逐条定的原则):docs/speaker_attribution_plan.md(v5)。核心规则(用户原方案):
**长段逐段各自靠声纹定归属;短段不靠声纹、也不信逐帧模型的编号身份,只靠换人结构排除**——两人轨上,换人点之后的
短段 = 两人减去前一个人。短段因此只会在换人点漏/误检、前一段归属错、或轨上实际不止两人时出错。

  S1 每条输出轨:官方说话段覆盖的帧有编号(同帧多编号取概率最大者);相邻有编号帧编号不同 = 换人点,中间隔着未标记帧时
     落在两路概率曲线交叉处(后者首次超过前者的帧)。片段 = 相邻换人点之间。编号只界定结构(换人点、两人轨),不当身份。
  S2 两人轨:输出轨上长段的声纹恰两个 → 整条轨就是一条两人轨,这两个声纹就是轨上的两个人;轨上不足两个而全片恰两个声纹
     → 全片那两个(两人视频的任何一条轨上只可能是这两人)。轨上长段声纹 ≥3 个时尚未物理拆轨,暂按编号分组:每个换人对
     {X, Y} 一条(该轨上编号为 X 或 Y 的片段)。
  S3 长段(有声 ≥ ``LONG_MIN``)逐段抽声纹 → 平均连接凝聚聚类成全局声纹。参照对全部来自换人结构:异人 = 同一输出轨上
     隔一个换人点相邻的两个长段;同人 = 隔两个换人点且前后编号相同的长段对(X→Y→X,按排除规则必为同一人)。每次取最
     相似的两簇:相似度离同人参照中位数更近则合并,离异人参照中位数更近则停止;只有异人参照时须高于全部异人参照才合并;
     没有任何换人点 = 全片一个人。长段归属 = 所在簇。**相邻两个长段聚到同一声纹 = 声纹否定了中间的换人点(误报)→ 两段
     合并为一段(左端保留前段编号、右端保留后段编号,与左右邻段的换人关系不变)、重抽声纹,按新结构重算参照再聚类,
     至无新合并。**
  S4 短段排除(用户原规则,多轮扫描):每轮走一遍未归属的有声短段——往前跳过无归属的段找最近一个有归属的段,数两段之间
     隔了几个换人点(相邻段的每个段界都是一个换人点):两人轨上偶数次 = 同一个人,奇数次 = 两个人减去它。**不看编号身份**
     (Nemotron 给同一个人换编号不影响)。往前找不到再往后对称反推;本轮新判出的短段成为下一轮的已知段,扫到某轮无新判定
     为止。两人轨的两个人只认长段声纹(推出的短段不改变轨上是谁,误判不连锁扩散)。
     轨上 ≥3 人(按编号分组,见 S2):途中只许出现两个编号,编号相同 → 同一个人,不同 → 该编号对的长段两个声纹减去它;
     编号对的长段不足两个声纹或多于两个、或收敛后前后段仍无归属 → 记录并丢弃,不猜。
  各条输出轨独立处理(S1、S4 只看本轨;S3 长段声纹跨轨一起聚类),轨之间不做交叉校验(用户 10-04 定)。
  S5 聚合:``spans(声纹)`` 给出 (起, 止, 输出轨),只含有自有声音的段(输入为补齐后的轨时,复制部分是上下文,不重复输出);
     ``false_switches`` 记录被声纹否定而合并的换人点。

无固定阈值(P7):``LONG_MIN``(2s)= 用户定的"声纹匹配正确率足够高的长度";聚类合并界由本视频的同人 / 异人参照对自定。
输入轨的时间轴 = 原片时间轴;``LaneActivity.probs`` 逐帧(``frame_sec``)与音频同起点。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np

from .silence import frame_db

LONG_MIN = 2.0      # 长段(秒,有声时长):声纹匹配正确率足够高的长度(用户定),不是抽声纹的下限 EMB_MIN


@dataclass
class LaneActivity:
    """一条输出轨:整轨音频 + 逐帧说话人活动(概率 [帧数, 路数])+ 官方说话段 (起, 止, 编号)。
    ``own``:补齐后的轨上本轨自有段 [(起, 止)](``StitchResult.filled_lanes``);None = 整轨都是自有的(未补齐)。"""
    audio: np.ndarray
    probs: np.ndarray
    frame_sec: float
    segments: list[tuple[float, float, int]]
    own: Optional[list[tuple[float, float]]] = None


@dataclass
class Piece:
    """一个片段:输出轨 ``lane`` 上两个换人点之间;``label`` 只界定结构;``voice`` = 归属的全局声纹(None = 丢弃)。"""
    lane: int
    start: float
    end: float
    label: int
    voiced: float                  # 有声时长(秒)
    long: bool = False             # 有声 ≥ LONG_MIN:逐段靠声纹
    voice: Optional[str] = None
    how: str = ""                  # 声纹 / 排除 / 排除·反向 / 丢弃:<原因> / 无声
    label_end: Optional[int] = None    # 右端编号:误报换人点合并的段两端编号不同;None = 同 label
    own_voiced: float = 0.0            # 有声帧中本轨自有的时长(其余是补齐复制来的同一段声音)

    @property
    def right(self) -> int:
        return self.label if self.label_end is None else self.label_end

    def has(self, x: int) -> bool:
        return x in (self.label, self.right)


@dataclass
class AttributionResult:
    voices: dict[str, np.ndarray]                       # 全局声纹 → 质心(L2 归一)
    pieces: list[Piece]
    refs: dict = field(default_factory=dict)            # 聚类参照:同人 / 异人相似度、合并记录
    conflicts: list[str] = field(default_factory=list)  # 排除失败等记录
    false_switches: list[tuple[int, float]] = field(default_factory=list)   # 判为误报而合并的换人点 (轨, 时刻)
    switches: list[list[tuple[float, int, int]]] = field(default_factory=list)   # 每轨换人点 (时刻, 前, 后)

    def spans(self, voice: str) -> list[tuple[float, float, int]]:
        return [(p.start, p.end, p.lane) for p in self.pieces if p.voice == voice and p.own_voiced > 0]


def _norm(v: np.ndarray) -> np.ndarray:
    return v / (np.linalg.norm(v) + 1e-12)


def _frame_labels(lane: LaneActivity) -> np.ndarray:
    """每帧编号:官方说话段覆盖的帧取覆盖编号中概率最大者;未覆盖 = -1。"""
    t, k = lane.probs.shape
    cov = np.zeros((t, k), dtype=bool)
    for a, b, s in lane.segments:
        cov[int(round(a / lane.frame_sec)):int(round(b / lane.frame_sec)), int(s)] = True
    lab = np.full(t, -1, dtype=int)
    hit = cov.any(axis=1)
    lab[hit] = np.argmax(np.where(cov[hit], lane.probs[hit], -np.inf), axis=1)
    return lab


def _switches(lab: np.ndarray, probs: np.ndarray) -> list[tuple[int, int, int]]:
    """换人点 (帧, 前编号, 后编号):相邻有编号帧编号不同;中间隔着未标记帧时取后者概率首次超过前者的帧。"""
    idx = np.flatnonzero(lab >= 0)
    out = []
    for i in np.flatnonzero(lab[idx[1:]] != lab[idx[:-1]]):
        a, b = int(idx[i]), int(idx[i + 1])
        x, y = int(lab[a]), int(lab[b])
        f = b
        if b > a + 1:
            cross = np.flatnonzero(probs[a + 1:b + 1, y] > probs[a + 1:b + 1, x])
            if cross.size:
                f = a + 1 + int(cross[0])
        out.append((f, x, y))
    return out


def _voiced_mask(audio: np.ndarray, sr: int, frame_sec: float, n: int, silence_db: float) -> np.ndarray:
    """每个活动帧是否有声:能量帧(frame_db)≥ 整轨静音线。"""
    db, ft = frame_db(audio, sr)
    out = np.zeros(n, dtype=bool)
    k = np.minimum((ft / frame_sec).round().astype(int), n - 1)
    out[k[db >= silence_db]] = True
    return out


def _voiced_audio(audio: np.ndarray, sr: int, frame_sec: float, mask: np.ndarray, a: int, b: int) -> np.ndarray:
    """片段 [a, b) 帧内有声帧对应的样本拼接(抽声纹用,去掉静音)。"""
    hop = int(round(frame_sec * sr))
    keep = np.flatnonzero(mask[a:b]) + a
    if not keep.size:
        return np.zeros(0, dtype="float32")
    return np.concatenate([audio[f * hop:(f + 1) * hop] for f in keep]).astype("float32")


def _cluster(embs: list[np.ndarray], same: list[float], diff: list[float]) -> tuple[list[int], list[tuple[float, bool]]]:
    """平均连接凝聚聚类(余弦)→ 每个元素的簇号;合并界见模块文档 S3。返回 (簇号, 每步 (相似度, 是否合并))。"""
    n = len(embs)
    if n == 0:
        return [], []
    sim = np.array([[float(a @ b) for b in embs] for a in embs])
    clusters = [[i] for i in range(n)]
    steps: list[tuple[float, bool]] = []

    def merge_ok(s: float) -> bool:
        if not diff:                                    # 没有任何换人点:全片一个人
            return True
        if not same:                                    # 只有异人参照:须高于全部异人参照
            return s > max(diff)
        return abs(s - float(np.median(same))) < abs(s - float(np.median(diff)))

    while len(clusters) > 1:
        best, bi, bj = -9.0, -1, -1
        for i in range(len(clusters)):
            for j in range(i + 1, len(clusters)):
                s = float(np.mean(sim[np.ix_(clusters[i], clusters[j])]))
                if s > best:
                    best, bi, bj = s, i, j
        ok = merge_ok(best)
        steps.append((round(best, 3), ok))
        if not ok:
            break
        clusters[bi] += clusters.pop(bj)
    lab = [0] * n
    for c, members in enumerate(clusters):
        for i in members:
            lab[i] = c
    return lab, steps


def attribute_speakers(
    lanes: list[LaneActivity],
    sr: int,
    silence_db: float,
    embed: Callable[[np.ndarray, int], Optional[np.ndarray]],
    *,
    long_min: float = LONG_MIN,
    embed_many: Callable | None = None,
) -> AttributionResult:
    """见模块文档。``embed(有声音频, sr) → L2 归一声纹 | None``;``silence_db`` = 整轨静音线(overlap_stitch.silence_line)。"""
    # S1 片段
    per_lane: list[list[Piece]] = []
    switches_all: list[list[tuple[float, int, int]]] = []
    masks: list[np.ndarray] = []
    owns: list[np.ndarray] = []                                 # 每帧是否本轨自有(补齐复制来的 = False)
    for li, lane in enumerate(lanes):
        n = lane.probs.shape[0]
        lab = _frame_labels(lane)
        sw = _switches(lab, lane.probs)
        switches_all.append([(f * lane.frame_sec, x, y) for f, x, y in sw])
        mask = _voiced_mask(lane.audio, sr, lane.frame_sec, n, silence_db)
        masks.append(mask)
        own = np.ones(n, dtype=bool)
        if lane.own is not None:
            own[:] = False
            for s0, s1 in lane.own:
                own[int(round(s0 / lane.frame_sec)):int(round(s1 / lane.frame_sec))] = True
        owns.append(own)
        ps: list[Piece] = []
        if (lab >= 0).any():
            bounds = [0] + [f for f, _x, _y in sw] + [n]
            for a, b in zip(bounds, bounds[1:]):
                labs = np.unique(lab[a:b][lab[a:b] >= 0])
                if labs.size != 1:                              # P3:片段内恰一个编号,否则是代码错误
                    raise RuntimeError(f"片段 [{a * lane.frame_sec:.2f}, {b * lane.frame_sec:.2f}) 轨{li} 编号 {labs.tolist()} 不唯一")
                v = float(mask[a:b].sum()) * lane.frame_sec
                ps.append(Piece(li, a * lane.frame_sec, b * lane.frame_sec, int(labs[0]), v, long=v >= long_min,
                                own_voiced=float((mask[a:b] & own[a:b]).sum()) * lane.frame_sec))
        per_lane.append(ps)
    pieces = [p for ps in per_lane for p in ps]

    # S3 长段逐段声纹 → 聚类;相邻长段聚到同一声纹 = 误报换人点 → 两段合并、重抽声纹、再聚类,至无新合并
    emb_of: dict[int, np.ndarray] = {}

    def embed_piece(p: Piece) -> None:
        lane = lanes[p.lane]
        a, b = int(round(p.start / lane.frame_sec)), int(round(p.end / lane.frame_sec))
        e = embed(_voiced_audio(lane.audio, sr, lane.frame_sec, masks[p.lane], a, b), sr)
        if e is not None:
            emb_of[id(p)] = _norm(np.asarray(e, dtype="float64"))

    initial = [p for p in pieces if p.long]
    if embed_many is None:
        for p in initial:
            embed_piece(p)
    elif initial:
        clips = []
        for p in initial:
            lane = lanes[p.lane]
            a, b = int(round(p.start/lane.frame_sec)), int(round(p.end/lane.frame_sec))
            clips.append(_voiced_audio(lane.audio, sr, lane.frame_sec, masks[p.lane], a, b))
        embeddings = embed_many(clips, sr)
        if len(embeddings) != len(initial):
            raise ValueError('声纹批量结果数量不匹配')
        for p, e in zip(initial, embeddings):
            if e is not None:
                emb_of[id(p)] = _norm(np.asarray(e, dtype='float64'))
    false_switches: list[tuple[int, float]] = []
    while True:
        longs = [p for ps in per_lane for p in ps if id(p) in emb_of]
        embs = [emb_of[id(p)] for p in longs]
        same, diff = [], []
        for ps in per_lane:                                     # 参照对:全部来自(当前的)换人结构
            for i in range(len(ps)):
                if i + 1 < len(ps) and id(ps[i]) in emb_of and id(ps[i + 1]) in emb_of:
                    diff.append(float(emb_of[id(ps[i])] @ emb_of[id(ps[i + 1])]))
                if (i + 2 < len(ps) and ps[i].right == ps[i + 2].label
                        and id(ps[i]) in emb_of and id(ps[i + 2]) in emb_of):
                    same.append(float(emb_of[id(ps[i])] @ emb_of[id(ps[i + 2])]))
        clab, steps = _cluster(embs, same, diff)
        dur: dict[int, float] = {}
        for p, c in zip(longs, clab):
            dur[c] = dur.get(c, 0.0) + p.voiced
        name = {c: f"VOICE_{k:02d}" for k, c in enumerate(sorted(dur, key=lambda c: -dur[c]))}
        for k, p in enumerate(longs):
            p.voice, p.how = name[clab[k]], "声纹"
        merged = False
        for li, ps in enumerate(per_lane):
            out: list[Piece] = []
            for p in ps:
                q = out[-1] if out else None
                if q is not None and id(q) in emb_of and id(p) in emb_of and q.voice == p.voice:
                    m = Piece(li, q.start, p.end, q.label, q.voiced + p.voiced, long=True, label_end=p.right,
                              own_voiced=q.own_voiced + p.own_voiced)
                    false_switches.append((li, round(q.end, 2)))
                    embed_piece(m)
                    out[-1] = m
                    merged = True
                else:
                    out.append(p)
            per_lane[li] = out
        if not merged:
            break
    pieces = [p for ps in per_lane for p in ps]
    voices: dict[str, np.ndarray] = {}
    for vid in sorted({p.voice for p in pieces if id(p) in emb_of}):
        voices[vid] = _norm(np.mean([emb_of[id(p)] for p in pieces if id(p) in emb_of and p.voice == vid], axis=0))
    for p in pieces:
        if p.long and id(p) not in emb_of:
            p.voice, p.how = None, "丢弃:长段抽不出声纹"

    # S4 短段排除(只靠换人结构;多轮扫描到不再有新判定)
    conflicts: list[str] = []
    pending = [(li, i) for li, ps in enumerate(per_lane) for i, p in enumerate(ps) if not p.long and p.voiced > 0]
    reason: dict[tuple[int, int], str] = {}

    def pair_voices(ps: list[Piece], x: int, y: int) -> set:
        """(≥3 人的轨)按编号分组的两人轨 {x, y} 上的两个人 = 该输出轨上编号为 x / y 的长段出现过的声纹。"""
        return {q.voice for q in ps if q.long and q.voice and (q.has(x) or q.has(y))}

    def lane_people(ps: list[Piece]) -> set:
        """S2:这条输出轨上的人 = 轨上长段的声纹(只认长段,推出的短段不改变轨上是谁);不足两个而全片恰两个声纹 = 全片两个。"""
        vs = {q.voice for q in ps if q.long and q.voice}
        return set(voices) if len(vs) < 2 and len(voices) == 2 else vs

    rounds = 0
    while pending:
        rounds += 1
        left = []
        for li, i in pending:
            ps, p = per_lane[li], per_lane[li][i]
            people = lane_people(ps)
            done = False
            for step, tag in ((-1, "排除"), (1, "排除·反向")):
                j, mids = i + step, []                          # 跳过无归属的段,找最近一个有归属的段
                while 0 <= j < len(ps) and ps[j].voice is None:
                    mids.append(ps[j].label)
                    j += step
                if not 0 <= j < len(ps):
                    continue
                ref = ps[j]
                hops = abs(i - j)                               # 两段之间的换人点数(每个段界都是一个换人点)
                if len(people) == 2:                            # 两人轨:只数换人点,偶数同一人、奇数另一人,不看编号
                    if ref.voice not in people:
                        reason[(li, i)] = f"丢弃:参照段声纹 {ref.voice} 不在本轨两人 {sorted(people)} 中"
                        continue
                    p.voice = ref.voice if hops % 2 == 0 else next(iter(people - {ref.voice}))
                    p.how = f"{tag}·隔{hops}个换人点·{'同一人' if hops % 2 == 0 else '另一人'}·第{rounds}轮"
                    done = True
                    break
                rl = ref.right if step < 0 else ref.label       # ≥3 人的轨:按编号分组;参照段靠本段那一端的编号
                if len({p.label, rl, *mids}) > 2:               # 途中出现第三个编号:不在同一条两人轨上
                    reason[(li, i)] = f"丢弃:与最近有归属段之间不止两个编号 {sorted({p.label, rl, *mids})}"
                    continue
                hop = f"(跳过 {len(mids)} 段)" if mids else ""
                if rl == p.label:                               # 两人轨上偶数次换人:同一个人
                    p.voice, p.how = ref.voice, f"{tag}·同编号{hop}·第{rounds}轮"
                    done = True
                    break
                two = pair_voices(ps, rl, p.label)
                if len(two) != 2 or ref.voice not in two:
                    reason[(li, i)] = f"丢弃:两人轨({rl},{p.label})长段声纹 {sorted(two)}"
                    continue
                p.voice, p.how = next(iter(two - {ref.voice})), f"{tag}{hop}·第{rounds}轮"
                done = True
                break
            if not done:
                left.append((li, i))
        if len(left) == len(pending):                       # 本轮无新判定:收敛
            break
        pending = left
    for li, i in pending:
        per_lane[li][i].how = reason.get((li, i), "丢弃:前后段均无归属")

    for li, ps in enumerate(per_lane):
        for p in ps:
            if p.voiced == 0:
                p.how = "无声"
    for p in pieces:
        if p.voice is None and p.how.startswith("丢弃"):
            conflicts.append(f"轨{p.lane} [{p.start:.2f},{p.end:.2f}] 编号{p.label} 有声 {p.voiced:.1f}s {p.how}")
    refs = {"同人参照": sorted(round(x, 3) for x in same), "异人参照": sorted(round(x, 3) for x in diff), "合并步": steps}
    return AttributionResult(voices=voices, pieces=pieces, refs=refs, conflicts=conflicts, switches=switches_all,
                             false_switches=false_switches)
