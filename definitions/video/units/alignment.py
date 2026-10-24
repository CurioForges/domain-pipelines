"""S06 时间轴对齐规划(纯函数,无 I/O,无引擎)。

核心模型:**单一累积 warp W**(src_time → out_time,单调递增、分段线性)作唯一真相源——
所有段的输出位置、视频变速、字幕位都由它派生,零累加漂移;任一段被拉长 Δ,其后**所有轨**一律同量后移。

**调速原子 = 音频单元内的文本子段,且一句一段**:每句的起点严格 = W(该句源起点),句与画面的对应关系
逐句成立。这是硬约束——教程类视频里画面动作常与某一句百分之百对应(用户定的指标优先级:
**画面拉伸可接受,位置漂移不可接受**)。故一句配音再长也只拉画面、不挪起点。

每句的时长需求 ``r = tts_dur / src_dur`` 按**四级级联**消化(前三级都不动本句起点):
  ① **向后借停顿** —— 配音尾部溢进紧随其后的 gap 段(句间停顿/单元间空隙,绝不穿过唱段直通);
     借够了就完全不变速(零失真);
  ② **拉画面 + 压配音** —— 按 JND 科学比例(对数空间 β_video)分给「视频 setpts」与「音频 atempo」;
  ③ **RIFE 兜底** —— 两级 clamp 都触顶的残差;
  ④ **向前借停顿**(提前起播)—— 唯一会制造漂移的手段,故只在画面已被拉到 ``rife > RIFE_MAX`` 的
     极端处才动用。
多说话人**源重叠**聚成 overlap_group 共享一个 f_v,各成员起点 = W(src_start) 摆各自说话人轨
(下游 amix 天然叠);重叠区是唯一可能残留少量漂移的地方(两人同时说,本无唯一锚点)。

产出三份**计划数据**(不执行):视频调整 / 音频调整 / 段映射。执行交下游 S07/S08/S09。
逐条落码于 ``docs/s06_alignment_report.md``——该报告是本模块的规格(旧 Architecture 单体遗留文档,未随本仓迁移)。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .audio_unit import AudioUnit, TranslationPair, UnitType

# ── 参数(全部可调;由 JND 推出,见报告 §8)────────────────────────────────────
# 差值分给「视频」的份额(对数空间)。语音变速 JND≈5%(敏感)、画面变速 JND≈12%(迟钝),
# β_video = 12/(12+5) ≈ 0.70:越不敏感的通道吃越多 → 视频吃大头(≈7:3)。
BETA_VIDEO: float = 0.70
F_MIN, F_MAX = 0.90, 1.15   # 视频时长因子 clamp(0.9=加速到9成时长, 1.15=放慢到1.15倍)
A_MIN, A_MAX = 0.90, 1.25   # 音频 atempo clamp(不变调):0.9=拉长, 1.25=压缩

# gap 借用(级联第①级):说话子段配音比源长时,**配音尾部溢出到紧随其后的 gap 段**——gap 视频原速播
# (不压不拉),配音越过静音继续播,本句起点不动。子段化后"句间停顿"本身就是 gap 段,于是同一单元内
# 前句可占后句前的停顿。**停顿够用就完全不变速**(零失真),借尽才轮到视频拉伸 + RIFE。
# GAP_ABSORB_MAX = 单个 gap 最多被占用的比例(1.0=可占满整段静音;<1 保留部分自然停顿)。
GAP_ABSORB: bool = True
GAP_ABSORB_MAX: float = 1.0

# BGM 对齐(报告 §7):**相对位置恒定是第一指标**——每个乐段起点严格 = warp 位置 W(cs),原速播。
# 背景音乐**可重叠、绝不硬切**(任何情况都不截断音乐);只允许**小比例双向调速**(≤JND)贴合:
#   - |warped/natural - 1| ≤ BGM_SCALE_MAX → scale 微调速正好贴合(免留缝/免重叠);
#   - 否则 → shift 原速播满:撑长则尾部留白、压缩则尾部**重叠**进下一乐段(不裁)。
# 所有 stem 共用同一拆分/偏移/缩放 → 相位锁定。
BGM_SCALE_MAX: float = 0.06   # 配乐最大容许 tempo 变化(±6%,music JND);超此不调速,改留白/重叠(不硬切)

# **向前借停顿的触发线**(级联最后一级):向前借 = 本句提前起播 = 制造位置漂移,而**漂移不可接受、
# 画面拉伸可接受**(用户定),故只在画面已被拉到"慢放超过 1/RIFE_MAX"这种极端处才动用它。
# 设得越大越少触发(设 inf = 永不向前借,一切交画面)。
RIFE_MAX: float = 3.0

_EPS = 1e-6
_GAP_MIN = 0.02             # 短于此的间隙不单独成 gap 段(视为相邻)
_BGM_MIN_CHUNK = 0.12       # 短于此的配乐乐段视为静音碎屑丢弃(相邻静音间的极短缝,非乐句)
DEBT_REPAY_RHO = 0.05       # 欠账偿还限速(语音JND≈5%, 单段额外压缩atempo上限, 避免急促)


def clamp(x: float, lo: float, hi: float) -> float:
    return lo if x < lo else hi if x > hi else x


# ── 数据结构 ──────────────────────────────────────────────────────────────────
# 段成员 = **子段**(``TranslationPair``,SPEECH 单元内的 TEXT 文本句)直接充当:src 时间 = p.start/p.end,
# 配音 = p.tts_duration/p.tts_path,说话人 = p.speaker_id(不再有 _Member 包装层)。
# **调速原子 = 子段**(用户定):一句一算 atempo/f_v,视频也按句切;句间停顿(PLACEHOLDER 子段)与单元间
# 空隙(GAP 单元)同等成为 gap 段——配音撑不下时先占用它们,占尽才动视频变速 + RIFE;唱段(passthrough)刚性不可占。


@dataclass
class _Segment:
    kind: str                # "speech" | "overlap" | "gap" | "passthrough"
    src_start: float
    src_end: float
    members: list[TranslationPair] = field(default_factory=list)
    group_id: int | None = None   # overlap 段的组号(segment_map.overlap_group)

    @property
    def src_dur(self) -> float:
        return max(self.src_end - self.src_start, _EPS)


# ── 逐段比例分配 + 三级级联(报告 §3)─────────────────────────────────────────
def solve(tts_dur: float, src_dur: float) -> tuple[float, float, float, float]:
    """把时长需求 r=tts/src 按 JND 比例分给 视频f_v + 音频atempo,两级 clamp 触顶残差交 RIFE。

    返回 ``(f_v, atempo, rife_factor, out_dur)``。恒等式:``out_dur = src·f_v·rife = tts/atempo``。
    无配音(tts≤0)时不变速:原速原时长。
    """
    src_dur = max(src_dur, _EPS)
    if tts_dur <= 0:
        return 1.0, 1.0, 1.0, src_dur
    r = tts_dur / src_dur
    f_v = clamp(r ** BETA_VIDEO, F_MIN, F_MAX)
    atempo = clamp(r ** (1.0 - BETA_VIDEO), A_MIN, A_MAX)
    residual = r / (f_v * atempo)
    if abs(residual - 1.0) > _EPS:            # 一方触顶 → 残差挪另一方(先音频、后视频)
        atempo = clamp(atempo * residual, A_MIN, A_MAX)
        residual = r / (f_v * atempo)
        f_v = clamp(f_v * residual, F_MIN, F_MAX)
        residual = r / (f_v * atempo)
    rife_factor = residual                    # 两级都吃满仍有残差 → RIFE 兜底(绝大多数=1)
    out_dur = tts_dur / atempo                # = src·f_v·rife
    return f_v, atempo, rife_factor, out_dur


# ── 建段:排序 → 源重叠聚类 → 插 gap(报告 §4/§5)────────────────────────────
def _cluster(members: list[TranslationPair]) -> list[_Segment]:
    """说话子段 → 段(= warp 断点之间的一块)。**默认一句一段**:每句的起点因此严格 = W(该句源起点),
    句和画面的对应关系逐句成立——教程类视频里画面动作常与某一句百分之百对应,这是硬约束(用户定)。

    **只有真源重叠**(多说话人同时说)才并成一段(``overlap`` 组,共享 f_v、各摆各轨)。其余一律一句一段
    —— 哪怕这一句的配音比它自己长好几倍(``"Yeah." 0.10s → 「是啊。」0.67s``),也**只拉画面、不挪起点**:
    **画面拉伸可接受,位置漂移不可接受**(用户定的指标优先级)。"""
    segs: list[_Segment] = []
    group_id = 0
    for m in members:
        if segs and m.start < segs[-1].src_end - _EPS:       # 真源重叠 → 并成 overlap 组
            grp = segs[-1]
            grp.src_end = max(grp.src_end, m.end)
            grp.members.append(m)
        else:
            segs.append(_Segment("speech", m.start, m.end, [m]))
    for seg in segs:                                          # 真源重叠才算 overlap 组
        ms = sorted(seg.members, key=lambda p: p.start)
        if any(b.start < a.end - _EPS for a, b in zip(ms, ms[1:])):
            group_id += 1
            seg.kind = "overlap"
            seg.group_id = group_id
    return segs


def _build_segments(members: list[TranslationPair], source_duration: float | None,
                    passthrough_units: list[tuple[float, float]] | None = None) -> list[_Segment]:
    """聚类成说话段 + passthrough 段(§5b,非说话原声直通,刚性),二者按 src_start 排,再在**既非
    speech 又非 passthrough** 的真空隙(及首/尾)插 gap 段——gap 承载"无人说话间隙"、原速。

    ``members`` 只含**说话子段**(文本句;唱句已在 plan_alignment 里排除、音频走 passthrough),故 speech 段与
    passthrough 段(is_singing 唱段)互不相交;唯一可能相交是"说话叠唱"的并发重叠区,遇与前段重叠的
    passthrough 直接跳过(不破坏单调 warp)。
    **句间停顿**(单元内 PLACEHOLDER 子段)不作 member,于是自动落在这里的 gap 段里——与单元间空隙同等,
    都是配音撑不下时可占用的时间。
    """
    speech = _cluster(members)
    anchored: list[_Segment] = list(speech)
    for ps, pe in (passthrough_units or []):
        if pe - ps > _GAP_MIN:
            anchored.append(_Segment("passthrough", float(ps), float(pe), []))
    anchored.sort(key=lambda s: (s.src_start, s.src_end))

    segs: list[_Segment] = []
    cursor = 0.0
    for seg in anchored:
        if seg.src_start < cursor - _EPS:            # 与前段重叠(理论不该有)→ 跳过,保 warp 单调
            continue
        if seg.src_start > cursor + _GAP_MIN:        # 前置/段间真空隙 → gap 段
            segs.append(_Segment("gap", cursor, seg.src_start, []))
        segs.append(seg)
        cursor = max(cursor, seg.src_end)
    if source_duration and source_duration > cursor + _GAP_MIN:   # 尾部静音 → gap 段
        segs.append(_Segment("gap", cursor, float(source_duration), []))
    return segs


def _fuse_singing(singing: list[AudioUnit], speech_spans: list[tuple[float, float]]
                  ) -> list[tuple[float, float]]:
    """跨说话人 SINGING 单元 → 连续原声直通段:两唱段间**无 SPEECH**则融合(器乐间奏可很长也连续,
    遇说话句断开)——原 S03b 的唱段融合搬到此处。SINGING 单元含"判唱句 + ASR 未成句的直通覆盖"。"""
    sing = sorted((u.start, u.end) for u in singing)
    sp = sorted(speech_spans)

    def speech_free(g0: float, g1: float) -> bool:
        if g1 <= g0 + _EPS:
            return True
        return not any(se > g0 and ss < g1 for ss, se in sp)

    out: list[tuple[float, float]] = []
    for a, b in sing:
        if out and speech_free(out[-1][1], a):
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


# ── 主入口:规划三份计划(报告 §附 端到端伪代码)──────────────────────────────
def plan_alignment(
    speaker_units: dict[str, list[AudioUnit]], *, source_duration: float | None = None,
    gap_absorb: bool = GAP_ABSORB, gap_absorb_max: float = GAP_ABSORB_MAX,
    bgm_silence: list[tuple[float, float]] | None = None,
    bgm_scale_max: float = BGM_SCALE_MAX,
    debt_repay: bool = True, fix_a: bool = True, rho: float = DEBT_REPAY_RHO,
) -> tuple[list[dict], dict[str, Any], list[dict]]:
    """规划音频↔视频对齐,返回 ``(video_adjust_plan, audio_adjust_plan, segment_map)``。
    输入=每说话人 ``AudioUnit`` 连续列(S03–S05 产)。**调速原子 = 单元内的文本子段**(一句一算):
    SPEECH 单元展开成句、每句带自己的 tts_duration/tts_path;句间停顿(占位子段)与单元间空隙同等成 gap 段;
    SINGING 单元整体 passthrough 直通(刚性,不参与借时间)。

    - **video_adjust_plan**:``[{src_start, src_end, out_dur, speed, rife_factor}]``(全段,含 gap)。
    - **audio_adjust_plan**:``{voice: {speaker: [{tts_path, out_start, out_dur, atempo}]}, bgm: [...],
      passthrough: [{src_start, src_end, out_start, out_dur}]}``(passthrough=唱段/直通原声,§5b,刚性)。
    - **segment_map**:``[{seg_id, speaker, overlap_group, src_start, src_end, asr_text,
      translation, out_start, out_end, atempo, f_v, rife_factor}]``(串 ASR↔译文↔最终段;字幕直读)。

    单一累积游标 ``out_cursor`` 即 warp W 的输出坐标:任一段拉长,其后所有段(含别的说话人)
    随之后移 → 顺序接话永不误变重叠(报告 §2/§4.3)。

    ``gap_absorb`` 开启时(报告 §5),单说话段配音溢出的尾部摊进紧邻下一个 gap(gap 视频原速播、
    配音尾越过静音),说话段视频少拉伸 → 降 RIFE 触发、总长回落。overlap 段不参与(语义复杂,罕见)。

    ``bgm_silence``(BGM 各 stem 的**共同静音**区间,秒)决定配乐对齐(报告 §7):按静音把配乐拆成
    乐段,每段起点 = warp 位置;速差 ≤ ``bgm_scale_max`` → 双向微调速贴合,超出 → 原速播满(撑长留白、压缩
    则尾部重叠进下一乐段),**绝不截断**。传 None/空 → 整条配乐当一个乐段。stem 共用 → 相位锁定。
    """
    all_units = [u for us in speaker_units.values() for u in us]
    # **调速原子 = 文本子段**:SPEECH 单元展开成句;句间停顿(占位子段)不入 member → 自动成 gap 段可被占用
    real: list[TranslationPair] = []
    for u in all_units:
        if u.kind is not UnitType.SPEECH:
            continue
        for p in u.pairs:
            if p.is_text and p.end > p.start:
                p.speaker_id = u.speaker_id                   # 子段自描述归属(派生自父单元)
                real.append(p)
    real.sort(key=lambda p: (p.start, p.end))
    singing = [u for u in all_units if u.kind in (UnitType.SINGING, UnitType.DIRECT) and u.end > u.start]  # 原声直通单元
    # segment_map.seg_id 现为逐子段追加时的运行序号(len(smap))。
    # 原声直通段 = SINGING / DIRECT 单元跨"无说话"间隔融合(替代 S03b 的 passthrough_units);DIRECT 无子段,不出字幕
    passthrough_units = _fuse_singing(singing, [(p.start, p.end) for p in real])
    segs = _build_segments(real, source_duration, passthrough_units)
    # 每个 gap 段还剩多少可借(向后借 / 向前借共用这一份台账,借过的不再重复借给别人)
    free = [(s_.src_dur * gap_absorb_max if s_.kind == "gap" else 0.0) for s_ in segs]

    video: list[dict] = []
    voice: dict[str, list[dict]] = {}
    passthrough: list[dict] = []               # §5b 非说话原声直通段(刚性,S08 切 vocals 逐字摆位)
    smap: list[dict] = []
    warp_pts: list[tuple[float, float]] = []   # (src_start, out_start) 断点 → 事后建 warp W
    out_cursor = 0.0
    # **每说话人的全局摆位游标**(跨段,不是段内):一个人不可能同时说两句——任何一句的配音只要溢出
    # (借停顿仍不够、或本段非绑定说话人),后面那句就顺延到它说完为止。不设这条,溢出会直接压在自己
    # 下一句上(实测某片 SPEAKER_01 18 处同人重叠、最长 2.6s)。顺延量在下一个够长的停顿处自动消解
    # (那里 warp 锚点已经晚于游标,max 取锚点 → 漂移归零),故不会一路累积。
    spk_end: dict[str, float] = {}
    # 全局配音尾:此前所有段(源上互不相交)配音实际播到的最晚时刻 → 全局欠账 = prev_tail - 锚点
    prev_tail = 0.0

    for j, seg in enumerate(segs):
        warp_pts.append((seg.src_start, out_cursor))
        if seg.kind == "gap":                        # gap:原速,无配音
            out_dur = seg.src_dur
            video.append(_video_row(seg, out_dur, 1.0))
            out_cursor += out_dur
            continue

        if seg.kind == "passthrough":                # §5b:刚性(out_dur=src_dur,不变速),原声直通
            out_dur = seg.src_dur                    # 局部 warp 斜率=1 → BGM 自动同相;不进 segment_map
            video.append(_video_row(seg, out_dur, 1.0))
            passthrough.append({
                "src_start": round(seg.src_start, 4), "src_end": round(seg.src_end, 4),
                "out_start": round(out_cursor, 4), "out_dur": round(out_dur, 4)})
            out_cursor += out_dur
            continue

        # 绑定说话人 = 段内**源跨度合计最大**的那位(视频对齐他、定 f_v/rife);其余(插话/另一轨)
        # 各摆各的,不主导时间线。need/span 取该说话人段内**全部子段**的合计——连续说的几句一起算,
        # 比值稳(单句比值噪声大,短句 tts/src 可到 2+,会把整段拉成慢放)。
        by_spk: dict[str, list[TranslationPair]] = {}
        for m in seg.members:
            by_spk.setdefault(m.speaker_id, []).append(m)
        binding = max(by_spk.values(),
                      key=lambda ms: (sum(m.tts_duration for m in ms) > 0, sum(m.duration for m in ms)))
        # **可借的停顿**:向后 = 紧随其后的 gap 段(句间停顿与单元间空隙同等,一个不够吃下一个,
        # 遇 passthrough 唱段或下一句即停);向前 = 紧邻前面的 gap 段(已被别人借走的部分不再计)。
        room = 0.0
        fwd: list[int] = []
        if gap_absorb:
            for k in range(j + 1, len(segs)):
                if segs[k].kind != "gap":
                    break
                fwd.append(k)
                room += free[k]
        back = free[j - 1] if (gap_absorb and j > 0 and segs[j - 1].kind == "gap") else 0.0
        # **四级级联**(用户定的优先级:能不动就不动,动画面也不动本句起点,最后才动起点):
        # ① 配音不比源长 → 原 JND 比例分配(视频吃大头,音频微调);
        # ② **向后借停顿**够用 → 零失真:视频原速、配音不压,尾巴溢进后面的静音播;
        # ③ 借尽仍不够 → **拉伸画面 + 压配音**(JND 比例分配,超出 clamp 的残差交 RIFE),**起点不动**;
        # ④ 画面已拉到极端(rife > RIFE_MAX)→ 才**向前借停顿**(提前起播=制造漂移,故是最后手段)。
        need = sum(m.tts_duration for m in binding)
        span = sum(m.duration for m in binding)
        lead = 0.0                                    # 向前借到的时长(本句提前起播)
        if need <= span + _EPS or (room <= _EPS and back <= _EPS):
            f_v_base, _a, rife, _d = solve(need, span)
        elif need <= span + room:
            f_v_base, rife = 1.0, 1.0
        else:
            f_v_base, _a, rife, _d = solve(need - room, span)
            if rife > RIFE_MAX and back > _EPS:       # ③ 画面已拉到极端(慢放超 1/RIFE_MAX)→ ④ 才向前借
                lead = min(back, span * f_v_base * (rife - 1.0))
                f_v_base, _a, rife, _d = solve(need - room - lead, span)
        f_v_video = f_v_base
        vscale = f_v_base * rife                      # 视频实际时长因子(含 RIFE 残差)
        out_dur = seg.src_dur * vscale                # 视频整段 warp 到此
        # 段级 atempo:段内各句**同一语速**(连续说的一口气里逐句变速会听出忽快忽慢),且这样各句配音
        # 之和恰好 = 段占位(+借到的停顿),摆位天然首尾相接、不溢出也不留洞。
        # 配音比占位长 → 先用借到的停顿(room)再压;比占位短 → 按 JND 拉伸(行为同旧)。
        span_v = span * vscale
        if need <= 0 or span_v <= _EPS:
            atempo = 1.0
        elif need > span_v:
            atempo = clamp(need / (span_v + room + lead), 1.0, A_MAX)
        else:
            atempo = clamp(need / span_v, A_MIN, 1.0)

        bind_spk = binding[0].speaker_id
        members = sorted(seg.members, key=lambda p: (p.start, p.end))

        def _place(atempo_: float, out_dur_: float):
            """纯函数摆位(不回写):返回 (seg_tail, [(m, out_start, dub_dur)], spk_end')。
            起播受全局配音尾与段内源序约束(杜绝跨轨相撞);非绑定成员按自身需要加速(杜绝被动放慢)。"""
            tail = out_cursor
            recs = []
            pos: dict[str, float] = {}
            prev_src: dict[str, float] = {}
            se = dict(spk_end)
            limit = out_cursor + out_dur_ + room          # 本段可用到的最晚时刻(含向后借的停顿)
            for m in members:
                if m.speaker_id not in pos or m.start - prev_src.get(m.speaker_id, m.start) > _GAP_MIN:
                    pos[m.speaker_id] = (out_cursor + (m.start - seg.src_start) / seg.src_dur * out_dur_
                                         - (lead if not pos else 0.0))
                prev_src[m.speaker_id] = m.end
                floor = prev_tail if debt_repay else 0.0
                if debt_repay:                            # 段内源上已结束的他人句,其配音也须先播完
                    for pm, ps, pd in recs:
                        if pm.speaker_id != m.speaker_id and pm.end <= m.start + _EPS:
                            floor = max(floor, ps + pd)
                out_start = max(pos[m.speaker_id], se.get(m.speaker_id, 0.0), floor)
                if m.tts_duration <= 0:
                    dub = m.duration / seg.src_dur * out_dur_
                else:
                    a_m = atempo_
                    if fix_a and m.speaker_id != bind_spk:  # 缺陷A:非绑定成员不吃绑定人的放慢,按需加速到 A_MAX
                        vis_dur = m.duration * (out_dur_ / max(seg.src_dur, _EPS))
                        need_a = m.tts_duration / max(vis_dur, _EPS)
                        # 自身配音紧则按自身需要加速(最高 A_MAX);自身充裕则原速 1.0,绝不吃主说话人放慢
                        a_m = clamp(need_a, 1.0, A_MAX)
                    dub = m.tts_duration / a_m
                pos[m.speaker_id] = se[m.speaker_id] = out_start + dub
                tail = max(tail, out_start + dub)
                recs.append((m, out_start, dub))
            return tail, recs, se

        def _over(tail: float, out_dur_: float) -> float:
            return tail - (out_cursor + out_dur_ + room)

        vs0 = vscale
        tail, recs, se = _place(atempo, out_dur)
        if debt_repay and _over(tail, out_dur) > _EPS and need > 0:
            # 下一个非 gap 段:是否换人/唱段/片尾 → 边界(必须清零,不把欠账交给别人)
            nxt = next((k for k in range(j + 1, len(segs)) if segs[k].kind != "gap"), None)
            boundary = (nxt is None or segs[nxt].kind == "passthrough"
                        or any(mm.speaker_id != bind_spk for mm in segs[nxt].members))
            tail_is_bind = lambda recs_: max(recs_, key=lambda r: r[1] + r[2])[0].speaker_id == bind_spk  # noqa: E731
            # ② 免费 a:欠账时取消放慢,够还即止
            O = _over(tail, out_dur)
            if O > _EPS and atempo < 1.0 and tail_is_bind(recs):
                cur = need / atempo
                atempo = min(1.0, need / max(cur - O, _EPS))
                tail, recs, se = _place(atempo, out_dur)
            # ② 免费 V:视频回到原速(不超过原速),够还即止
            for _ in range(4):
                O = _over(tail, out_dur)
                if O <= _EPS or vscale >= 1.0 - _EPS or not tail_is_bind(recs):
                    break
                vscale = min(1.0, vscale + O / seg.src_dur)
                out_dur = seg.src_dur * vscale
                tail, recs, se = _place(atempo, out_dur)
            # ③ 限速有失真:配音再压 ≤ (1+ρ)·a,上限 A_MAX,够还即止
            O = _over(tail, out_dur)
            if O > _EPS and atempo < A_MAX and tail_is_bind(recs):
                cur = need / atempo
                atempo = min(A_MAX, atempo * (1.0 + rho), need / max(cur - O, _EPS))
                tail, recs, se = _place(atempo, out_dur)
            # ⑤ 边界:仅当溢出来自绑定人自己的连续发言时,剩余交画面拉伸(二分求最小 vscale 清零)
            if boundary and _over(tail, out_dur) > 1e-4 and tail_is_bind(recs):
                lo_v, hi_v = vscale, vscale * 20.0
                if _over(_place(atempo, seg.src_dur * hi_v)[0], seg.src_dur * hi_v) <= 1e-4:
                    for _ in range(40):
                        mid = (lo_v + hi_v) / 2
                        if _over(_place(atempo, seg.src_dur * mid)[0], seg.src_dur * mid) <= 1e-4:
                            hi_v = mid
                        else:
                            lo_v = mid
                    vscale = hi_v
                    out_dur = seg.src_dur * vscale
                    tail, recs, se = _place(atempo, out_dur)
            if vscale != vs0:                              # 视频因子重分解:f_v 吃到 clamp,残差交 RIFE
                f_v_video = clamp(vscale, F_MIN, F_MAX)
                rife = vscale / f_v_video

        seg_tail = tail
        spk_end.clear(); spk_end.update(se)
        for m, out_start, dub_dur in recs:
            m.set_alignment(out_start, dub_dur, rife)  # 回写子段(out_end/atempo 对象内部自算)
            if m.tts_path and m.tts_duration > 0:
                voice.setdefault(m.speaker_id, []).append({
                    "tts_path": m.tts_path,
                    "out_start": round(out_start, 4),
                    "out_dur": round(dub_dur, 4),
                    "atempo": round(m.atempo, 4),
                })
            smap.append({
                "seg_id": len(smap), "speaker": m.speaker_id, "overlap_group": seg.group_id,
                "src_start": round(m.start, 4), "src_end": round(m.end, 4),
                "asr_text": m.src_text, "translation": m.translation, "is_singing": False,
                "out_start": round(out_start, 4), "out_end": round(out_start + dub_dur, 4),
                "atempo": round(m.atempo, 4), "f_v": round(f_v_video, 4),
                "rife_factor": round(rife, 4),
            })

        if lead > _EPS:                               # 向前借:扣前一个 gap 的剩余容量
            free[j - 1] = max(0.0, free[j - 1] - lead)
        spill = max(0.0, seg_tail - (out_cursor + out_dur))
        for k in fwd:                                 # 向后借:按序扣后面各 gap 的容量
            take = min(free[k], spill)
            free[k] -= take
            spill -= take
            if spill <= _EPS:
                break
        prev_tail = max(prev_tail, seg_tail)
        video.append(_video_row(seg, out_dur, rife))
        out_cursor += out_dur

    # 收尾断点 → 建 warp W(src→out,单调分段线性);BGM 按静音拆段 + 偏移/缩放
    src_end = segs[-1].src_end if segs else 0.0
    warp_pts.append((src_end, out_cursor))
    warp = _Warp(warp_pts)
    bgm = _plan_bgm(warp, bgm_silence or [], src_end, bgm_scale_max)

    # 回写对齐:文本子段已在段循环内写;其余(占位子段 / 唱句 / SINGING、GAP 单元)原速直通 → 出轴 = warp 区间。
    # SPEECH 单元级 out_* = 段内子段的**外包络**(汇总口径,非执行参数:执行读子段)。
    for u in all_units:
        for p in u.pairs:
            if u.kind is not UnitType.SPEECH or not p.is_text:
                o = warp(p.start)
                p.set_alignment(o, max(warp(p.end) - o, _EPS), 1.0)
        if u.kind in (UnitType.SINGING, UnitType.DIRECT, UnitType.GAP) or not u.pairs:
            os_ = warp(u.start)
            u.set_alignment(os_, max(warp(u.end) - os_, _EPS), 1.0)
        else:
            os_ = min(p.out_start for p in u.pairs)
            u.set_alignment(os_, max(max(p.out_end for p in u.pairs) - os_, _EPS),
                            max((p.rife_factor for p in u.pairs if p.is_text), default=1.0))

    # 唱段字幕(♪+译文)**逐 pair**(逐句歌词):音频已由(融合的)passthrough 段连续直通,此处只补
    # segment_map 出字幕。passthrough 区局部 warp 斜率=1,故每句 pair 的出轴 = warp(pair 原轴)**精确保时**
    # (与原声同步)。无文本的直通覆盖单元(ASR 未转出)无 pair → 不出字幕。
    for m in singing:
        for p in m.pairs:
            if not (p.src_text.strip() or p.translation.strip()):
                continue
            out_start, out_end = warp(p.start), warp(p.end)
            smap.append({
                "seg_id": len(smap), "speaker": m.speaker_id, "overlap_group": 0,
                "src_start": round(p.start, 4), "src_end": round(p.end, 4),
                "asr_text": p.src_text, "translation": p.translation, "is_singing": True,
                "out_start": round(out_start, 4), "out_end": round(out_end, 4),
                "atempo": 1.0, "f_v": 1.0, "rife_factor": 1.0,
            })
    smap.sort(key=lambda r: r["out_start"])

    return _coalesce_video(video), {"voice": voice, "bgm": bgm, "passthrough": passthrough}, smap


def _coalesce_video(rows: list[dict]) -> list[dict]:
    """相邻且**变速系数完全相同**的视频段合并成一段(源上连续 + 同 speed/rife = 同一次 retime,数学等价)。
    调速原子改成子段后段数成倍增长(每句一段、句间停顿一段),绝大多数是 speed=1 的原速段;不合并则
    S07 要多跑几倍次编码。合并只减少段数,不改任何时间。"""
    out: list[dict] = []
    for r in rows:
        p = out[-1] if out else None
        if (p and abs(p["src_end"] - r["src_start"]) < 1e-4
                and abs(p["speed"] - r["speed"]) < 1e-4
                and abs(p["rife_factor"] - r["rife_factor"]) < 1e-4):
            p["src_end"] = r["src_end"]
            p["out_dur"] = round(p["out_dur"] + r["out_dur"], 4)
            continue
        out.append(dict(r))
    return out


def _video_row(seg: _Segment, out_dur: float, rife: float) -> dict:
    return {
        "src_start": round(seg.src_start, 4), "src_end": round(seg.src_end, 4),
        "out_dur": round(out_dur, 4),
        "speed": round(seg.src_dur / max(out_dur, _EPS), 4),   # 播放速度 = src/out(>1=加速)
        "rife_factor": round(rife, 4),
    }


class _Warp:
    """单调分段线性 warp W:src_time → out_time。由段断点 ``[(src, out), …]`` 构成,
    bisect 定区间线性插值;越界钳到端点。BGM 拆段用它把乐段边界映到输出坐标。"""

    def __init__(self, pts: list[tuple[float, float]]) -> None:
        # 去重 + 按 src 单调(段连续,天然有序;防同 src 断点)
        seen: dict[float, float] = {}
        for s, o in pts:
            seen[round(s, 6)] = o
        items = sorted(seen.items())
        self._src = [s for s, _ in items]
        self._out = [o for _, o in items]

    def __call__(self, t: float) -> float:
        src, out = self._src, self._out
        if not src:
            return 0.0
        if t <= src[0]:
            return out[0]
        if t >= src[-1]:
            return out[-1]
        lo, hi = 0, len(src) - 1
        while lo + 1 < hi:                      # bisect 找区间 [src[lo], src[lo+1])
            mid = (lo + hi) // 2
            if src[mid] <= t:
                lo = mid
            else:
                hi = mid
        span = src[lo + 1] - src[lo]
        if span <= _EPS:
            return out[lo]
        return out[lo] + (t - src[lo]) / span * (out[lo + 1] - out[lo])


def _complement(intervals: list[tuple[float, float]], lo: float, hi: float
                ) -> list[tuple[float, float]]:
    """``[lo, hi]`` 去掉 ``intervals`` 覆盖的部分 → 补集(= 有声乐段的源区间)。"""
    ivs = sorted((max(lo, s), min(hi, e)) for s, e in intervals if e > s and e > lo and s < hi)
    out: list[tuple[float, float]] = []
    cur = lo
    for s, e in ivs:
        if s > cur:
            out.append((cur, s))
        cur = max(cur, e)
    if cur < hi - _EPS:
        out.append((cur, hi))
    return out


def _plan_bgm(warp: _Warp, silence: list[tuple[float, float]], src_end: float,
              scale_max: float) -> list[dict]:
    """配乐计划(报告 §7):按共同静音拆乐段,逐段起点严格 = warp 位置 ``W(cs)``(**相对位置第一指标**)。

    输出需覆盖跨度 ``warped = W(ce)-W(cs)`` vs 自然长 ``natural = ce-cs``:
    - ``|warped/natural - 1| ≤ scale_max``:**scale**,小比例双向调速正好贴合(≤JND);
    - 否则:**shift**,原速播满——撑长则尾部留白,压缩则尾部**重叠**进下一乐段。
    **绝不硬切**(任何情况不截断音乐);乐段可重叠(背景音乐允许,S08 可交叉淡化)。
    返回 ``[{src_start, src_end, out_start, out_dur, stretch, mode}]``。
    """
    chunks = _complement(silence, 0.0, src_end)
    rows: list[dict] = []
    for cs, ce in chunks:
        os_ = warp(cs)
        warped = warp(ce) - os_
        natural = ce - cs
        if natural < _BGM_MIN_CHUNK or warped <= _EPS:   # 极短乐段=静音碎屑,丢弃
            continue
        ratio = warped / natural
        if _EPS < abs(ratio - 1.0) <= scale_max:         # 小比例双向调速贴合(≤JND, 且确有速差)
            out_dur, stretch, mode = warped, ratio, "scale"
        else:                                            # ≈1 或超 JND → 原速播满(撑长留白 / 压缩重叠)
            out_dur, stretch, mode = natural, 1.0, "shift"
        rows.append({
            "src_start": round(cs, 4), "src_end": round(ce, 4),
            "out_start": round(os_, 4), "out_dur": round(out_dur, 4),
            "stretch": round(stretch, 4), "mode": mode,
        })
    return rows
