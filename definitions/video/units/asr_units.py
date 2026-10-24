"""video 管线 SpeakerTrack 材料化 + ASR 纯逻辑(边界吸附 / 句拼装 / 过长句语法二分)。

- cut_tracks(S02 用):SHAS 段/唱段区/分离遗漏区 → 空单元 SpeakerTrack(能量校验① + tile)。
- place_sentences(S03 用):ASR 的句 → 单元内**子段**落轴(贴有声区边缘 + 同区分界吸谷底 + 占位铺满)。
- finalize_tracks(S03 用):ASR 后丢无文本子段的 SPEECH(不补直通)+ 重 tile。
- refine_speaker_spans(S02 用):未覆盖有声的收口(沿单人轨能量外扩补 trim 漏帧 + 孤岛成段/并入/丢弃)。
- flatten_units_to_sentences:speaker_tracks → 逐 pair 扁平句视图(S11/S12 用)。
- make_sentence:一组词 → 句 dict;split_by_pause_grammar:停顿+依存句法递归二分(whisper 漏切过长兜底)。
话语单元切分在 SHAS `SpeechSegmentEngine`(S02);区间/能量运算 span_is_silent/tile 在 audio_unit。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from typing import Optional

from atelier_core.core import logger
from .audio_unit import (AudioUnit, OverlappingAudioUnits, Speaker, SpeakerTrack, UnitType, merge_spans, span_is_silent,
                         subtract_spans, tile)

_SONG = "SINGING"           # 唱段/直通流 owner(与 S03 同名):所有 SINGING 型非归属内容归此一条流


def make_sentence(ws: list) -> dict:
    """一组词 → 句 dict。``text`` 用 whisper 原词元拼接(自带空格/CJK 无空格);
    ``words`` 存去空白的词元 + 原时间戳。"""
    return {
        "start": float(ws[0]["start"]),
        "end": float(ws[-1]["end"]),
        "text": "".join(str(w["word"]) for w in ws).strip(),
        "words": [{"word": str(w["word"]).strip(),
                   "start": float(w["start"]), "end": float(w["end"])} for w in ws],
    }


def split_by_pause_grammar(words: list, scores: Optional[list], *,
                           sent_floor: float = 0.55, pause_ref: float = 0.5, pause_wt: float = 0.4,
                           min_words: int = 3, max_words: int = 25) -> list[dict]:
    """**递归取最高分二分切句** —— 停顿(韵律)+ 依存句法,标点完全不参与。

    综合分 ``comb[i] = grammar_score[i] + 停顿加成``(停顿**加强**语法点、不覆盖它:
    ``min(gap/pause_ref,1)*pause_wt``)。每段在**综合分最高**的边界二分,直到:
    最高分 <sent_floor(无更强句界)**且** 段 ≤max_words 才停。这样真句界(CCONJ/SCONJ/新
    ROOT + 停顿)先切,弱点(主谓/子句中)仅在段过长被迫时才切,自然免掉贪心逐点的乱切。

    ``scores[i]``=第 i 词后切的语法安全度(SplitPredictor,len=len(words)-1);``None``(评分器
    不可用)→ comb 退化为纯停顿加成(仅长段在最长停顿处切)。两侧各 ≥min_words。
    """
    if not words:
        return []
    n = len(words)
    if n <= min_words:
        return [make_sentence(words)]
    pauses = [float(words[i + 1]["start"]) - float(words[i]["end"]) for i in range(n - 1)]

    def comb(i: int) -> float:
        g = scores[i] if scores else 0.0
        pb = min(max(pauses[i], 0.0) / pause_ref, 1.0) * pause_wt
        return g + pb

    out: list[tuple[int, int]] = []

    def rec(a: int, b: int) -> None:
        best_i, best_s = -1, -1e9
        for i in range(a, b - 1):
            if (i + 1 - a) >= min_words and (b - (i + 1)) >= min_words and comb(i) > best_s:
                best_s, best_i = comb(i), i
        if best_i < 0:                                    # 无合法切点(太短)→ 成段
            out.append((a, b))
            return
        if best_s >= sent_floor or (b - a) > max_words:   # 有强句界,或段过长被迫 → 在最高点二分
            rec(a, best_i + 1)
            rec(best_i + 1, b)
        else:
            out.append((a, b))

    rec(0, n)
    return [make_sentence(words[a:b]) for a, b in out]


_IV_EPS = 1e-3
# 区间/能量运算 span_is_silent/tile 在 audio_unit.py(单元层单一真相源),此处复用。

# ── 句 → 子段落轴(S03;**子段=调速原子**,见 audio_unit.PairKind)────────────────────────
SENT_MIN = 0.12    # 文本子段最短(秒):同一有声区内相邻两句的分界不得把任一句压到此秒以下(保单调、免零长段)
MISS_MIN = 2.0     # 连续"有声却无词"≥此秒 = **ASR 漏转候选**(句内空白 / 整个有声区无句),只告警不改数据


def place_sentences(unit: AudioUnit, sents: list[dict], voiced: list[tuple[float, float]],
                    snap, *, lang: str = "") -> dict[str, float]:
    """**把 ASR 的句落成单元内的子段**(就地建 ``unit.pairs`` 并 ``tile_pairs`` 铺满),纯逻辑:
    引擎不参与,能量谷底吸附经 ``snap(t, lo, hi)→t'`` 回调注入(``silence.nearest_trough``)。

    ``voiced`` = 本单元内**该说话人单人轨**的有声区间(= 单元区间减该轨静音;口径 p95−30dB / ≥0.1s,
    比人声轨整轨口径细得多——句间小停顿才检得出)。规则(用户定):
    - **句按重叠归属有声区**(ASR 戳只作参考,不直接当边界:实测 77–100% 的句间间隔其实是有声的);
    - **外侧边界贴有声区边缘**(句首/句末对齐到该区起/止,不把话头话尾留在区外);
    - **同一有声区内的句间分界**保留 ASR 戳、**吸附到能量最深谷**(``snap``),两侧各留 ``SENT_MIN``;
    - **一句跨多个有声区**(句内停顿):中间静音**并入该句**,不单独成占位;
    - 句与句之间剩下的时间(含"有声但无句"的区)交 ``tile_pairs`` 成**占位子段**(原速直通、可被借用)。
    - **漏转检测**:句内(按词级戳)或整区出现 ≥``MISS_MIN`` 秒的连续有声无词 → 计 ``漏转候选``(告警口径)。

    ``sents``=``[{start,end,text,words}]``(原轴、已 clamp 在单元内);返回统计。"""
    st: dict[str, float] = {"文本子段": 0, "占位子段": 0, "边界吸附": 0, "贴区间边缘": 0,
                            "漏转候选": 0, "漏转秒数": 0.0}
    ss = [s for s in sorted(sents, key=lambda x: float(x["start"])) if str(s.get("text", "")).strip()]
    if not ss:
        return st
    lang = lang or unit.lang
    if not voiced:                     # 无有声区参照(整单元低于该轨 p95−30dB)→ 退回 ASR 原戳,只保单调
        cur = unit.start
        for s in ss:
            a = min(max(float(s["start"]), cur), unit.end - _IV_EPS)
            b = min(max(float(s["end"]), a + _IV_EPS), unit.end)
            unit.add_pair(round(a, 3), round(b, 3), str(s["text"]).strip(), "", lang)
            cur = b
        st["文本子段"] = len(ss)
        st["占位子段"] = sum(1 for p in unit.tile_pairs() if p.is_placeholder)
        return st

    n = len(ss)
    first_r, last_r = [], []                                   # 每句覆盖的首/末有声区下标
    for s in ss:
        a, b = float(s["start"]), float(s["end"])
        ov = [k for k, (x, y) in enumerate(voiced) if min(y, b) - max(x, a) > _IV_EPS]
        if not ov:                                             # 整句落在静音里(戳偏)→ 归最近的区
            ov = [min(range(len(voiced)),
                      key=lambda k: abs((voiced[k][0] + voiced[k][1]) / 2 - (a + b) / 2))]
        first_r.append(ov[0])
        last_r.append(ov[-1])
    for i in range(1, n):                                      # 单调化:句序与区序一致(ASR 戳交叠时)
        first_r[i] = max(first_r[i], first_r[i - 1])
        last_r[i] = max(last_r[i], first_r[i])
    for i in range(n - 2, -1, -1):
        last_r[i] = min(last_r[i], last_r[i + 1])
        first_r[i] = min(first_r[i], last_r[i])

    shared: list[Optional[float]] = [None] * max(n - 1, 0)     # 同区句间分界(吸附后的点);跨区为 None
    prev = unit.start
    for i in range(n - 1):
        if last_r[i] != first_r[i + 1]:                        # 跨区:各自贴边,中间留占位
            prev = voiced[first_r[i + 1]][0]
            st["贴区间边缘"] += 2
            continue
        ra, rb = voiced[last_r[i]]
        lo, hi = max(ra, prev) + SENT_MIN, rb - SENT_MIN
        t = (float(ss[i]["end"]) + float(ss[i + 1]["start"])) / 2.0
        if hi <= lo:                                           # 区太短容不下两句 → 取中点(不吸附)
            b = (max(ra, prev) + rb) / 2.0
        else:
            b = snap(min(max(t, lo), hi), lo, hi)
            st["边界吸附"] += 1
        shared[i] = prev = b

    cur = unit.start
    for i, s in enumerate(ss):
        a = shared[i - 1] if (i > 0 and shared[i - 1] is not None) else voiced[first_r[i]][0]
        b = shared[i] if (i < n - 1 and shared[i] is not None) else voiced[last_r[i]][1]
        a = min(max(round(a, 3), cur), unit.end - _IV_EPS)
        b = min(max(round(b, 3), a + _IV_EPS), unit.end)
        unit.add_pair(a, b, str(s["text"]).strip(), "", lang)
        cur = b
        blank = _voiced_blank([(a, b)], voiced, [(float(w["start"]), float(w["end"]))
                                                 for w in (s.get("words") or [])])
        if blank >= MISS_MIN:                                  # 句内有声却无词 → 漏转候选
            st["漏转候选"] += 1
            st["漏转秒数"] += round(blank, 2)
    st["文本子段"] = n
    covered = merge_spans([(p.start, p.end) for p in unit.pairs])
    for x, y in voiced:                                        # 整个有声区没被任何句覆盖 → 也是漏转
        gap = sum(e - s for s, e in subtract_spans([(x, y)], covered))
        if gap >= MISS_MIN:
            st["漏转候选"] += 1
            st["漏转秒数"] += round(gap, 2)
    st["占位子段"] = sum(1 for p in unit.tile_pairs() if p.is_placeholder)
    return st


def _voiced_blank(spans: list[tuple[float, float]], voiced: list[tuple[float, float]],
                  words: list[tuple[float, float]]) -> float:
    """``spans`` 内**有声却无词**的最长连续时长(秒):区间与有声区求交、再减词级戳覆盖。"""
    vin = [(max(x, a), min(y, b)) for a, b in spans for x, y in voiced if min(y, b) > max(x, a)]
    if not vin:
        return 0.0
    holes = subtract_spans(vin, merge_spans(words)) if words else merge_spans(vin)
    return max((b - a for a, b in holes), default=0.0)

# ── 语言单元形状约束(用户定两条绝对目标:①语义不断=绝对前提;②无 ≤1s 极短单元、单元在最大长度内尽可能长)──
UNIT_MAX_DUR = 26.0  # 单元最大长度(秒):SHAS pDAC 上限 + 合并上限;SHAS 走 not_strict,无真段界时宁超长不强切
FRAGMENT_MAX = 1.0   # ≤此秒的单元若**紧贴**同说话人相邻单元 = 碎片,必须并入(可越过 UNIT_MAX_DUR:语义>长度)
JOIN_GAP = 0.3       # 本说话人轨上相邻单元间隙 <此 且间隙内无他轨内容 = "紧贴"(同一语流);≥此 = 真停顿、保持独立
                     #   (隔长静音合并会降 ASR 精度)。0.3 = 系统 VAD 约定(vad.py min_silence 300ms:<300ms 为句内换气)

# ── 残渣收口(熵增整理:每个"没被单元覆盖的有声"只在 S02 按唯一证据处理一次;见 memory project_video_pipeline_entropy_reorg)──
EDGE_FRAG_MAX = 0.15     # 边缘碎片上限(秒):更短的有声块基本无有效内容 → 贴近(≤JOIN_GAP)单元则并入,否则丢弃


def refine_speaker_spans(raw: list[tuple[float, float]], own_silence: list[tuple[float, float]],
                         total_dur: float, others: list[tuple[float, float]]
                         ) -> tuple[list[tuple[float, float]], dict[str, int]]:
    """单说话人轨的段边界收口(纯函数):``raw``=SHAS 原始段,``own_silence``=该人**单人轨**静音区间,
    ``others``=他人独占归属区(已扣本人认领)。
    ① **外扩补 trim 漏帧**:``extend_to_silence``(沿单人轨能量外扩到静音点);② **逐段**减他人归属区(不先合并基底);
    ③ **孤岛**(单人轨有声 − 段 − 他人区,SHAS 整段判"段外"的真发言):≥EDGE_FRAG_MAX 自成一段(交整形判碎片/真极短发言),
    更短的贴近(≤JOIN_GAP)本人段则并入该段、否则丢弃。返回 (升序段列, 统计)。"""
    from .silence import extend_to_silence

    spans = [p for sp in extend_to_silence(raw, own_silence, total_dur) for p in subtract_spans([sp], others)]
    voiced = subtract_spans([(0.0, float(total_dur))], own_silence)
    islands = [(a, b) for a, b in subtract_spans(subtract_spans(voiced, spans), others) if b - a > _IV_EPS]
    stats = {"孤岛成段": 0, "孤岛碎片并入": 0, "孤岛碎片丢弃": 0}
    for a, b in islands:
        if b - a >= EDGE_FRAG_MAX:
            spans.append((a, b))
            stats["孤岛成段"] += 1
            continue
        i, g = _nearest_span(spans, a, b)
        if i is not None and g <= JOIN_GAP:
            spans[i] = (min(spans[i][0], a), max(spans[i][1], b))
            stats["孤岛碎片并入"] += 1
        else:
            stats["孤岛碎片丢弃"] += 1
    return sorted(spans), stats


def _nearest_span(spans: list[tuple[float, float]], a: float, b: float) -> tuple[Optional[int], float]:
    """``[a,b]`` 到 ``spans`` 中最近一段的下标与间隙(相交=0);空列表 → (None, inf)。"""
    best, bg = None, float("inf")
    for i, (s, e) in enumerate(spans):
        g = (a - e) if e <= a else ((s - b) if s >= b else 0.0)
        if g < bg:
            best, bg = i, g
    return best, bg


def _shape_speech_units(per: dict[str, list[AudioUnit]],
                        claims: Optional[dict[str, list[tuple[float, float]]]] = None,
                        fixed: Optional[dict[str, list[tuple[float, float]]]] = None) -> tuple[int, int, int]:
    """**单元整形**(就地改 ``per`` 各说话人轨,音乐轨不动):只**合并**、从不切分(合并不产生新边界 → 不破坏语义)。
    相邻两单元(同说话人、升序)当 **紧贴**(间隙 <JOIN_GAP 且间隙与他轨内容无交叠)时:
    - 合并后 ≤UNIT_MAX_DUR → 合并(单元在上限内尽可能长);
    - 任一方 ≤FRAGMENT_MAX(碎片)→ **必合并**,可越过上限(语义 > 长度)。
    不紧贴(本轨真停顿 / 夹着别人说话)→ 保持独立;两侧都不紧贴的 ≤1s 单元 = 真极短发言,保留。
    ``claims``(S02 各说话人归属区,可缺):间隙中**本人也认领**的部分(真重叠:他人插话期间本人仍在说)不计间隙长度、
    也不算"夹他人内容"——他人插话**未截停**本人 → 合并;本人未认领(被截停,本轨静音)→ 照常按间隙判,保留独立。
    ``fixed``:不参与整形、整形后才加入的单元(各人 <ALONE_MAX 秒的短连续段)——它们也是"他轨内容",夹在间隙里同样挡住合并。
    返回 (合并次数, 其中碎片并入次数, 保留的真极短发言数)。"""
    n_merge = n_frag = n_short = 0
    for spk, units in per.items():
        if spk == _SONG or not units:
            continue
        others = merge_spans([(u.start, u.end) for k, us in per.items() if k != spk for u in us]
                             + [s for k, ss in (fixed or {}).items() if k != spk for s in ss])
        units.sort(key=lambda u: u.start)
        kept: list[AudioUnit] = [units[0]]
        own = merge_spans((claims or {}).get(spk) or [])
        for nxt in units[1:]:
            cur = kept[-1]
            # 本人未认领的间隙部分 = 本轨真静音 / 他人时段(本人认领的真重叠部分扣除)
            rest = subtract_spans([(cur.end, nxt.start)], own) if nxt.start - cur.end > _IV_EPS else []
            gap = round(sum(b - a for a, b in rest), 3)   # 毫秒口径(边界本就 3 位小数),免浮点把 0.3 算成 0.2999 误判紧贴
            blocked = any(min(y, b) - max(x, a) > _IV_EPS for x, y in rest for a, b in others)
            if gap < JOIN_GAP and not blocked:
                frag = cur.duration <= FRAGMENT_MAX or nxt.duration <= FRAGMENT_MAX
                if frag or nxt.end - cur.start <= UNIT_MAX_DUR:
                    cur.end = max(cur.end, nxt.end)
                    n_merge += 1
                    n_frag += frag
                    continue
            kept.append(nxt)
        units[:] = kept
        n_short += sum(1 for u in kept if u.duration <= FRAGMENT_MAX)
    return n_merge, n_frag, n_short


# ── 定轨切单元(S02,未 ASR)+ ASR 后收尾(S03)——管线围绕 SpeakerTrack 重建的材料化点 ──────
def cut_tracks(
    speech_segments: dict[str, list[tuple[float, float]]],
    singing_segments: list[tuple[float, float]],
    speakers: dict[str, Speaker],
    total_dur: float,
    *,
    silence: Optional[list[tuple[float, float]]] = None,
    claims: Optional[dict[str, list[tuple[float, float]]]] = None,
    alone: Optional[dict[str, list[tuple[float, float]]]] = None,
    asr_runs: Optional[dict[str, list[tuple[float, float]]]] = None,
    residue_segments: Optional[list[tuple[float, float]]] = None,
) -> dict[str, SpeakerTrack]:
    """**S02 定轨切单元(未 ASR)**:说话轨每 SHAS 语义段 → 一个**空** SPEECH 单元(配音/对齐原子)、音乐轨
    每 ``singing_segments`` 区 → 一个**空** SINGING 单元(连续 passthrough);pairs 由 S03 ASR 逐句填。
    ``residue_segments``(分离遗漏区)→ 音乐轨上的 DIRECT 直通单元(原声直通,不识别、不配音)。
    能量校验①:全程无声(``span_is_silent``)候选拒掉。**不再在此补残渣**:trim 漏帧/孤岛由 ``refine_speaker_spans``
    在 S02 按唯一证据收口后才传入(旧"vocals 能量残渣按时间最近并入 / 补唱段"已删)。
    随后 ``_shape_speech_units`` 只合并不切分地整形(紧贴且 ≤UNIT_MAX_DUR 合并、≤FRAGMENT_MAX 碎片必并、真停顿/真极短发言独立)。
    ``alone``:每人 <ALONE_MAX 秒的连续段(units.asr_feed)——各自原样成一个单元、**不参与整形合并**(单独送 ASR);
    ``asr_runs``:每人 ≥ALONE_MAX 秒的连续段,记到轨上供 S03 整条识别。
    ``tile`` 补 GAP → 每轨连续覆盖 ``[0, total_dur]``。返回 ``{track_id: SpeakerTrack}``(``wav`` 由 S02 事后填)。"""
    def _voiced(a: float, b: float) -> bool:           # 能量校验①:非全程无声才收
        return not (silence and span_is_silent(a, b, silence))

    per: dict[str, list[AudioUnit]] = defaultdict(list)
    n_reject = 0
    for spk, atoms in speech_segments.items():
        if spk == _SONG:
            continue
        spkr = speakers.setdefault(spk, Speaker(id=spk))
        for aa, ab in sorted(atoms):
            if ab - aa <= _IV_EPS:
                continue
            if not _voiced(aa, ab):
                n_reject += 1
                continue
            per[spk].append(AudioUnit.speech(aa, ab, spkr, lang=spkr.lang))
    if singing_segments:
        song_sp = speakers.setdefault(_SONG, Speaker(id=_SONG))
        for ra, rb in merge_spans(singing_segments):
            if rb - ra <= _IV_EPS or not _voiced(ra, rb):
                continue
            per[_SONG].append(AudioUnit.singing(ra, rb, song_sp, lang=song_sp.lang))
    if residue_segments:
        song_sp = speakers.setdefault(_SONG, Speaker(id=_SONG))
        for ra, rb in merge_spans(residue_segments):
            if rb - ra <= _IV_EPS or not _voiced(ra, rb):
                continue
            per[_SONG].append(AudioUnit.direct(ra, rb, song_sp))
    # 单元整形:只合并不切分(紧贴 + ≤上限 / 碎片必并;真停顿与真极短发言保持独立)
    n_merge, n_frag, n_short = _shape_speech_units(per, claims, alone)
    n_alone = 0
    for spk, spans in (alone or {}).items():           # 短连续段:整形之后加入,各自独立成单元
        spkr = speakers.setdefault(spk, Speaker(id=spk))
        for aa, ab in sorted(spans):
            if ab - aa > _IV_EPS and _voiced(aa, ab):
                per[spk].append(AudioUnit.speech(aa, ab, spkr, lang=spkr.lang))
                n_alone += 1

    tracks: dict[str, SpeakerTrack] = {}
    for spk, units in per.items():
        units.sort(key=lambda u: u.start)
        clean: list[AudioUnit] = []
        prev = 0.0
        for u in units:                                # 同轨内钳掉微重叠(空单元无 pair,直接推起点)
            if u.start < prev:
                u.start = prev
            if u.end > u.start + _IV_EPS:
                clean.append(u)
                prev = u.end
        tracks[spk] = SpeakerTrack(speakers[spk], tile(clean, total_dur), asr_runs=list((asr_runs or {}).get(spk, [])))
    logger.info("cut_tracks:拒全程无声候选 %d;整形:紧贴合并 %d 次(其中碎片并入 %d),"
                "保留真极短发言(本轨两侧皆非紧贴,≤%.0fs)%d 个;短连续段单独成单元 %d 个",
                n_reject, n_merge, n_frag, FRAGMENT_MAX, n_short, n_alone, layer="PIPELINE")
    return tracks


def finalize_tracks(tracks: dict[str, SpeakerTrack], total_dur: float) -> None:
    """**S03 ASR 后收尾**(就地改 ``tracks``):
    ① 丢**无文本子段的 SPEECH 单元**(ASR 未转出/全滤掉 → 退 GAP,**不再补直通**:无文字 = 非有效人声,直接丢弃;
       只数 TEXT 子段——占位子段是句间停顿的落轴产物,不算"有内容");
    ② 保留**所有 SINGING / DIRECT 单元**(含无 pair 的纯直通);各轨重 ``tile``;末了丢无内容单元的空轨。
    (旧"能量校验②:有声未覆盖 ≥0.5s → 补 SINGING 直通"已删——用户定 2026-09-15 统一丢弃,笑声/叹气等随之丢弃;
    未覆盖有声的收口统一在 S02 ``refine_speaker_spans`` 一处完成。)"""
    def has_text(u: AudioUnit) -> bool:
        return any(p.is_text for p in u.pairs)

    n_drop = 0
    for t in tracks.values():
        kept = [u for u in t.units
                if u.kind in (UnitType.SINGING, UnitType.DIRECT) or (u.kind is UnitType.SPEECH and has_text(u))]
        n_drop += sum(1 for u in t.units if u.kind is UnitType.SPEECH and not has_text(u))
        t.units = tile(kept, total_dur)
    for tid in [t for t, tr in tracks.items()             # 丢无内容单元的空轨(全 GAP)
                if not any(u.kind is not UnitType.GAP for u in tr.units)]:
        del tracks[tid]
    if n_drop:
        logger.info("finalize_tracks:丢弃 ASR 无文字 SPEECH 单元 %d 个(非有效人声,不补直通)", n_drop, layer="PIPELINE")


def demote_to_music(tracks: dict[str, SpeakerTrack], speaker_id: str, music_wav: str) -> int:
    """**丢弃说话人**(就地改 ``tracks``;S04b 声线参考素材不够时用,docs §10):该说话人轨上的 SPEECH 单元改成 SINGING、
    挂到音乐轨(不配音、原声直通、保留原文 / 译文字幕,字幕带 ♪),原轨移除。没有音乐轨就新建一条(wav = ``music_wav``,
    即人声分离轨,与 S02 建的音乐轨一致)。若与音乐轨重叠，保留独立文本轨；S06 原有的全局直通
    区间融合保证混合人声只播放一次，不合并或删改各人的文本。单轨 tile 约束仍严格。返回单元数。"""
    t = tracks[speaker_id]
    music = tracks.get(_SONG)
    total_dur = max((u.end for tr in [t, *tracks.values()] for u in tr.units), default=0.0)   # 各轨均 tile 铺满全轴
    owner = music.speaker if music else Speaker(id=_SONG)
    moved = [AudioUnit(u.start, u.end, UnitType.SINGING, owner, u.lang,
                       pairs=[replace(pair) for pair in u.pairs])
             for u in t.units if u.kind is UnitType.SPEECH]
    existing = [u for u in (music.units if music else []) if u.kind is not UnitType.GAP]
    # 先分别验证来源轨，不能把原本已损坏的单轨当作跨轨冲突而绕过校验。
    moved_tiled = tile(moved, total_dur)
    if music:
        tile(existing, total_dur)
        try:
            combined = tile(existing + moved, total_dur)
        except OverlappingAudioUnits:
            lane_id = f"{_SONG}_{speaker_id}"
            if lane_id in tracks:
                raise ValueError(f"原声直通轨已存在:{lane_id}")
            tracks[lane_id] = SpeakerTrack(owner, moved_tiled, music_wav)
            logger.info("参考不足的重叠单元保留独立文本轨 %s;原声由 S06 全局融合", lane_id, layer="PIPELINE")
        else:
            music.units = combined
    else:
        tracks[_SONG] = SpeakerTrack(owner, moved_tiled, music_wav)
    del tracks[speaker_id]
    return len(moved)


def flatten_units_to_sentences(raw_tracks: dict) -> list[dict]:
    """**序列化** speaker_tracks(``dict[track_id, SpeakerTrack.to_dict()]``)→ 扁平句视图(按时间排,**逐
    pair**):取 SPEECH/SINGING 单元里每条有原文或译文的 pair,字段兼容旧 transcript_sentences
    (text/translation/speaker/start/end/is_singing)。供只需转录文本的步骤(S11 封面 / S12 元数据)
    直接读,无需重建对象。"""
    out: list[dict] = []
    for t in (raw_tracks or {}).values():
        for u in (t.get("units") or []):
            if u.get("kind") not in ("speech", "singing"):
                continue
            sing = u.get("kind") == "singing"
            spk = u.get("speaker", "")
            for p in (u.get("pairs") or []):
                if p.get("src_text") or p.get("translation"):
                    out.append({"text": p.get("src_text", ""), "translation": p.get("translation", ""),
                                "speaker": spk, "start": float(p.get("start", 0.0)),
                                "end": float(p.get("end", 0.0)), "is_singing": sing})
    out.sort(key=lambda s: (s["start"], s["end"]))
    return out
