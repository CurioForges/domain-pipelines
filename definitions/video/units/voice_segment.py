"""人声轨**整轨分段判定**(纯算法;不含引擎生命周期——模型判定经回调注入,由步骤编排)。

目标:决定人声轨上每一段"是不是正常说话"——只有说话送去识别/翻译/配音,唱/说唱/音乐原声直通,
分离遗漏(既非说也非唱)不配音。**边界由本算法自己决定**,不依赖 VAD 切段 / 固定窗平滑概率曲线。

流程(原型 tmp/langid_quality/seg_classify.py 定稿,7 样本 38 真值段检出 33、边界中位偏差 0.19s):
  ① **静音↔有声**:人声轨能量(``silence.frame_db``),低于本轨 p95 电平 ``SILENCE_DB`` 为静音;
     <``BRIDGE`` 的静音缝桥接(词间停顿不切),<``MIN_VOICED`` 的有声段丢弃。
  ② **类别切换点**:每个有声段内 KernelCPD(rbf 核,ruptures 官方实现)+ MFCC(全轨有声帧统计标准化),
     **低罚项多切**——多切的碎段由 ⑥ 同类合并收回;罚项是切点的唯一有效因素(最短时长/核宽实测无影响),
     且弱切换(有声→有声,如说话中插入短音乐)恰在长段里,故不按段长自适应罚项。
     >``MAX_CPD`` 的有声段先在能量最低点预切(控 O(n²))。
  ③ **气声**:≤``BREATH_MAX`` 的片段 pyin 浊音占比 <``VOICED_MIN`` → 气声(吸气/换气等无内容声;
     实测浊音 0~0.19、过零率 ~0.33、质心 ~3kHz,唱/说浊音 ≥0.68),不送模型判定。
  ④ **类型**:其余片段**整段**送 BEATs(官方 forward);先按"特化人声 ⊆ 说话"抑制大类说话
     (说话概率 ×(1 − max(唱, 说唱))),再对 speech/singing/rapping/music 四标签比大小。
     ⚠ 实测(2026-10-09,12 样本 1425 段 + 29 条人工漏判片段):该抑制在真实概率上近乎不动 ——
     失败样本里唱/说唱中位仅 0.005,抑制因子 ≥0.95;唱/说的真实分界在 **speech↔music**
     (同一段两值常 0.5~0.9 并存,余量 0.001~0.4)。**勿据本式宣称已解决"唱被判说"**。
  ⑤ **VAD 预检**:判 speech 但 silero 说话帧(≥``VAD_ON``)占比 <``VAD_MIN`` → ``RESIDUE``(分离遗漏)。
     唱歌本身 VAD 也低,故只否决 speech、不动唱/音乐判定。
     **气声就近聚合**:气声归时间上最近的非气声片段(等距归后段——吸气为下一句预备)。
  ⑥ **合并**:首尾相接的同类片段合并。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np

from .silence import frame_db

SR = 16000

# 片段类型
SPEECH, SINGING, RAPPING, MUSIC = "speech", "singing", "rapping", "music"
LABELS = (SPEECH, SINGING, RAPPING, MUSIC)       # ④ 参与比大小的四标签(引擎另出 choir,未纳入判定)
RESIDUE = "residue"                              # 分离遗漏:判 speech 但几乎无说话帧
BREATH = "breath"                                # 气声(中间态,⑤ 聚合后不再出现)
PASSTHROUGH = (SINGING, RAPPING, MUSIC)          # 原声直通类

# ① 静音↔有声
WIN, HOP = 0.025, 0.010      # 能量帧窗/步(秒)= silence.frame_db 默认
SILENCE_DB = 30.0            # 低于本轨 p95 电平此 dB = 静音
BRIDGE = 0.30                # 有声段间 <此秒的静音缝桥接(词间停顿不切)
MIN_VOICED = 0.20            # 有声段最短(秒)
# ② 类别切换点
N_MELS, N_MFCC = 40, 13
CPD_SUB = 3                  # CPD 特征降采样(×10ms = 30ms 分辨率)
MIN_SEG = 1.0                # CPD 片段最短(秒)= BEATs 最小安全输入
PEN = 3.0                    # KernelCPD 罚项(扫 11/8/5/3/2:3 检出最多且不过切,2 开始过切)
MAX_CPD = 120.0              # 单次 CPD 最长(秒),更长的有声段先在能量最低点预切
# ③ 气声
BREATH_MAX = 2.0             # 只对 ≤此秒的片段做气声判定(实测吸气 0.57~0.99s)
VOICED_MIN = 0.20            # pyin 浊音占比 <此 = 气声
# ⑤ VAD 预检
VAD_ON = 0.5                 # silero 逐帧概率 ≥此 = 说话帧(官方默认阈值)
VAD_MIN = 0.10               # 说话帧占比 <此 → RESIDUE(与 S03 VAD 门同值)


@dataclass
class VoiceSegment:
    """一段判定结果(原时间轴)。``probs`` = 四标签整段概率 + ``vad``(说话帧占比)/``voiced``(浊音占比)诊断;
    由气声聚合而来的片段带 ``breath=True``。"""
    start: float
    end: float
    kind: str
    probs: dict = field(default_factory=dict)

    @property
    def duration(self) -> float:
        return self.end - self.start


# ── ① 静音↔有声 ──────────────────────────────────────────────────────────────
def voiced_regions(energy: tuple) -> list[tuple[float, float]]:
    """``energy`` = ``frame_db`` 产的 ``(db, ft)`` → 有声段 ``[(s, e)]``(秒,帧中心时刻)。"""
    db, ft = energy
    if db.size == 0:
        return []
    on = np.convolve(db > np.percentile(db, 95) - SILENCE_DB, np.ones(5) / 5, "same") > 0.5
    ctr = ft + WIN / 2
    regs, s = [], None
    for i, v in enumerate(list(on) + [False]):
        if v and s is None:
            s = i
        if not v and s is not None:
            regs.append([float(ctr[s]), float(ctr[i]) if i < ctr.size else float(ctr[-1] + HOP)])
            s = None
    merged: list[list[float]] = []
    for a, b in regs:
        if merged and a - merged[-1][1] < BRIDGE:
            merged[-1][1] = b
        else:
            merged.append([a, b])
    return [(a, b) for a, b in merged if b - a >= MIN_VOICED]


# ── ② 类别切换点 ──────────────────────────────────────────────────────────────
def _mfcc(y: "np.ndarray", sr: int) -> "np.ndarray":
    import librosa
    mel = librosa.power_to_db(librosa.feature.melspectrogram(
        y=y, sr=sr, n_fft=int(WIN * sr), hop_length=int(HOP * sr), n_mels=N_MELS))
    return librosa.feature.mfcc(S=mel, n_mfcc=N_MFCC)


def mfcc_norm(y: "np.ndarray", sr: int, regions: list[tuple[float, float]]) -> tuple:
    """全轨**有声帧**的 MFCC 均值/标准差 ``(mu, sd)``——各有声段用同一尺度标准化,罚项跨段可比。"""
    m = _mfcc(y, sr)
    mask = np.zeros(m.shape[1], bool)
    for a, b in regions:
        mask[int(a / HOP):int(b / HOP)] = True
    if not mask.any():
        mask[:] = True
    return m[:, mask].mean(1, keepdims=True), m[:, mask].std(1, keepdims=True) + 1e-8


def change_points(y: "np.ndarray", sr: int, a: float, b: float, norm: tuple,
                  db: "np.ndarray") -> list[float]:
    """有声段 ``[a, b]`` 内的类别切换点(秒,升序)。超 ``MAX_CPD`` 先在 ``db`` 能量最低点预切(预切点本身也是切点)。"""
    import ruptures as rpt

    if b - a < 2 * MIN_SEG:
        return []
    if b - a > MAX_CPD:
        lo, hi = int((a + MAX_CPD * 0.4) / HOP), int((a + MAX_CPD * 0.9) / HOP)
        cut = (lo + int(np.argmin(db[lo:hi]))) * HOP
        return change_points(y, sr, a, cut, norm, db) + [cut] + change_points(y, sr, cut, b, norm, db)
    mu, sd = norm
    x = ((_mfcc(y[int(a * sr):int(b * sr)], sr) - mu) / sd).T[::CPD_SUB]
    ms = int(MIN_SEG / HOP / CPD_SUB)
    if len(x) < 2 * ms:
        return []
    bk = rpt.KernelCPD(kernel="rbf", min_size=ms).fit(x).predict(pen=PEN)
    return [a + i * CPD_SUB * HOP for i in bk[:-1]]


# ── ③ 气声 ────────────────────────────────────────────────────────────────────
def voiced_ratio(seg: "np.ndarray", sr: int) -> float:
    """片段有声帧(段内峰值 −30dB 以上)中 pyin 判浊音的比例;过短(<1024 样本)视为 0。"""
    import librosa

    if len(seg) < 1024:
        return 0.0
    _f0, vf, _ = librosa.pyin(seg, fmin=60, fmax=1000, sr=sr, frame_length=1024, hop_length=320)
    db = librosa.amplitude_to_db(librosa.feature.rms(y=seg, frame_length=1024, hop_length=320)[0] + 1e-6)
    n = min(len(vf), len(db))
    act = db[:n] > db[:n].max() - 30
    return float(vf[:n][act].mean()) if act.any() else 0.0


# ── ⑤ VAD 预检 ───────────────────────────────────────────────────────────────
def speech_frame_ratio(vad_probs: "np.ndarray", frame_sec: float, s: float, e: float) -> float:
    """``[s, e]`` 内 silero 说话帧(≥VAD_ON)占比。``vad_probs`` = 整轨逐帧概率(``engines.media.vad.SileroVadEngine.frame_probs``)。"""
    i0 = int(s / frame_sec)
    seg = vad_probs[i0:max(i0 + 1, int(e / frame_sec))]
    return float((seg >= VAD_ON).mean()) if seg.size else 0.0


# ── 单段判定规则(整轨分段与分离流再分类共用,单一逻辑)──────────────────────────
EMPTY = "empty"                                  # 分离流无内容(无浊音:残响/噪声/气声)——仅分离流再分类用


def decide_kind(probs: dict, vad: float) -> str:
    """④⑤:先按"特化人声 ⊆ 说话"抑制大类说话(说话 ×(1 − max(唱, 说唱))),再四标签比大小;
    判 SPEECH 但说话帧占比 <VAD_MIN → RESIDUE。"""
    singing = probs.get(SINGING, 0.0)
    rapping = probs.get(RAPPING, 0.0)
    # 抑制只落在大类"说话"上:唱歌/说唱是说话的子类,同段两者都高时 argmax 会把唱判成说。
    # (引擎另出 ``choir``,但两个调用点只把 ``LABELS`` 四键装进 dict,取不到;纳入需先改调用点契约。)
    adjusted = {
        SPEECH: probs.get(SPEECH, 0.0) * (1.0 - max(singing, rapping)),
        SINGING: singing,
        RAPPING: rapping,
        MUSIC: probs.get(MUSIC, 0.0),
    }
    kind = max(LABELS, key=lambda k: adjusted[k])
    return RESIDUE if (kind == SPEECH and vad < VAD_MIN) else kind


def classify_clip(clip: "np.ndarray", sr: int, *, judge: Callable[[list["np.ndarray"]], list[dict]],
                  vad_probs: "np.ndarray", vad_frame_sec: float) -> tuple[str, dict]:
    """单段音频(如重叠区分离出的一路)→ ``(类型, 诊断)``:无浊音 → EMPTY;否则整段 BEATs + VAD 预检。
    ``vad_probs`` 为**该段自身**的逐帧概率(``SileroVadEngine.frame_probs(clip)``)。与整轨分段同一套阈值与规则。"""
    vr = voiced_ratio(clip, sr)
    if vr < VOICED_MIN:
        return EMPTY, {"voiced": round(vr, 3)}
    p = {lab: round(float(judge([clip])[0][lab]), 4) for lab in LABELS}
    p["vad"] = round(speech_frame_ratio(vad_probs, vad_frame_sec, 0.0, len(clip) / sr), 3)
    p["voiced"] = round(vr, 3)
    return decide_kind(p, p["vad"]), p


# ── 整轨入口 ──────────────────────────────────────────────────────────────────
def segment_voice(y: "np.ndarray", sr: int, *,
                  judge: Callable[[list["np.ndarray"]], list[dict]],
                  vad_probs: "np.ndarray", vad_frame_sec: float,
                  stats: Optional[dict] = None) -> list[VoiceSegment]:
    """人声轨(16k 单声道 float32)→ 分段判定结果(升序、互不重叠;静音处无片段)。

    ``judge(clips)`` → 每段 ``{speech, singing, rapping, music: 概率}``(整段 BEATs,步骤注入引擎调用);
    ``vad_probs`` / ``vad_frame_sec`` = 整轨 silero 逐帧概率及帧长。``stats`` 给则写入计数诊断。"""
    energy = frame_db(y, sr, WIN, HOP)
    regions = voiced_regions(energy)
    if not regions:
        return []
    norm = mfcc_norm(y, sr, regions)
    raw: list[tuple[float, float]] = []
    for a, b in regions:
        cuts = [a] + change_points(y, sr, a, b, norm, energy[0]) + [b]
        raw += list(zip(cuts[:-1], cuts[1:]))
    # ③ 气声(不送模型)
    vr = [voiced_ratio(y[int(s * sr):int(e * sr)], sr) if e - s <= BREATH_MAX else 1.0 for s, e in raw]
    todo = [k for k, v in enumerate(vr) if v >= VOICED_MIN]
    probs = judge([y[int(raw[k][0] * sr):int(raw[k][1] * sr)] for k in todo]) if todo else []
    by_k = dict(zip(todo, probs))
    segs: list[VoiceSegment] = []
    for k, (s, e) in enumerate(raw):
        if k not in by_k:
            segs.append(VoiceSegment(round(s, 2), round(e, 2), BREATH, {"voiced": round(vr[k], 3), "breath": True}))
            continue
        p = {lab: round(float(by_k[k][lab]), 4) for lab in LABELS}
        p["vad"] = round(speech_frame_ratio(vad_probs, vad_frame_sec, s, e), 3)
        p["voiced"] = round(vr[k], 3)
        kind = decide_kind(p, p["vad"])                   # ④⑤ 条件抑制后比大小 + VAD 预检
        segs.append(VoiceSegment(round(s, 2), round(e, 2), kind, p))
    # ⑤' 气声就近聚合(等距归后段);无邻可归则保留 BREATH
    real = [x for x in segs if x.kind != BREATH]
    for x in segs:
        if x.kind != BREATH:
            continue
        prv = max((r for r in real if r.end <= x.start + 1e-6), key=lambda r: r.end, default=None)
        nxt = min((r for r in real if r.start >= x.end - 1e-6), key=lambda r: r.start, default=None)
        if nxt is not None and (prv is None or nxt.start - x.end <= x.start - prv.end):
            x.kind = nxt.kind
        elif prv is not None:
            x.kind = prv.kind
    # ⑥ 首尾相接同类合并(合并段的诊断概率取首个非气声片段的)
    out: list[VoiceSegment] = []
    for x in segs:
        if out and out[-1].kind == x.kind and abs(out[-1].end - x.start) < 1e-6:
            out[-1].end = x.end
            if out[-1].probs.get("breath") and not x.probs.get("breath"):
                out[-1].probs = x.probs
        else:
            out.append(VoiceSegment(x.start, x.end, x.kind, dict(x.probs)))
    if stats is not None:
        stats.update(regions=len(regions), pieces=len(raw), breath=len(raw) - len(todo),
                     judged=len(todo), segments=len(out))
    return out
