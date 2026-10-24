"""S03 ASR:**纯标注**——对 S02 定轨切好的每个音频单元逐句 ASR,把原文写进单元的 TranslationPair。

设计(S02 已完成"定轨切单元":每 SpeakerTrack 内已是连续 AudioUnit——SPEECH=SHAS 语义段、SINGING=唱段
区、GAP=间隔;pairs 尚空,owner/wav 已挂):
- **S03 只做标注**,每个内容单元(SPEECH/SINGING)**整单元**一个 clip 喂 Whisper,clip 的来源分两种(``units.asr_feed``,用户 10-04 定):
  - **单独识别**:不在 ``SpeakerTrack.asr_runs`` 里的单元(连续段 <ALONE_MAX 秒的说话单元、唱段单元)按 ``[start, end]`` 从所属轨 wav
    切(单字插话单独识别才准)。
  - **长段单元**:``asr_runs``(≥ALONE_MAX 秒的连续段)里的单元,是 S02 在该人长段拼接音频(``asr_wav``,静音缩到 MAX_GAP、原轴
    相接处不插)上 SHAS 语义拆分出来的;按对照表 ``asr_map`` 经 ``orig_to_comp_span`` 从拼接音频里切出自己那段识别,
    词经 ``word_to_orig`` 整词映射回原时间轴。
  (**不切块**:openai-whisper 官方 ``transcribe`` 自带 30s 滑窗处理任意长音频;按时长切块会切进语义内部、句不跨块合并,
  且截断尾部诱发幻觉续写),ASR → 词级/句级 → 写入单元的 **pair**(原文;译文由 S04 填)。
- **各轨各测一次语言**:LangIdEngine 对每轨代表 clip 定源语言,**仅代表 clip 够长且置信够高才采信**;否则该轨最长
  几个单元走 Whisper 官方 detect_language 概率投票(AmberNet 对口音型说话人逐 clip 乱判);**音乐轨跳过,交 Whisper 自动检测**。
- **切句=依存句法**:whisper segment 为主,过长 run-on 用 SplitPredictor 语法递归二分。
- **落轴=子段**(``place_sentences``):每句 → 单元内一个 **TEXT 子段**(= 下游调速原子);句首尾**贴本轨
  有声区边缘**(单人轨 p95−30dB/≥0.1s 口径),同一有声区内的句间分界保留 ASR 戳并**吸附能量最深谷**,
  跨区的句内停顿并入该句;句之间剩下的时间成 **PLACEHOLDER 占位子段**,无缝铺满单元。
  (ASR 时间戳本身不准:实测 77–100% 的"句间间隔"其实有声 → 不能直接拿戳当边界。)
- **漏转告警**:句内(按词级戳)或整个有声区出现 ≥2s 连续"有声无词" → 告警(只报不改数据)。
- **收尾**:``finalize_tracks``——丢无文本子段的 SPEECH(ASR 未转出 = 非有效人声,退 GAP 丢弃,不补直通)。

输出:source_langs / **speaker_tracks**(SpeakerTrack:owner + wav + 单元列,单元内 pair 已填原文)。
"""
from __future__ import annotations

import json
from collections import defaultdict
from typing import Any, Callable

import numpy as np
import soundfile as sf

from atelier_core.core import logger
from domains.pipelines.framework import PipelineStep, StepContext
from ..units.asr_feed import orig_to_comp_span, word_to_orig
from ..units.asr_units import finalize_tracks, make_sentence, place_sentences, split_by_pause_grammar
from ..units.audio_unit import AudioUnit, SpeakerTrack, UnitType, subtract_spans
from ..units.silence import frame_db, nearest_trough, smooth_energy

_SR = 16000
_MIN_SENT_WORDS = 3     # 过长 segment 兜底二分:每句最少词数
_MAX_SENT_WORDS = 300   # whisper segment 超此词数视为漏切 run-on,才用语法递归二分
_MIN_LOGPROB = -1.5     # avg_logprob 低于此 → 幻觉丢
_SNAP_WIN = 0.5         # ASR 时间戳矫正:同一有声区内的句间分界吸附到 ±此秒内能量最深谷(无阈值)
_LID_MAX = 30.0         # LangId 代表 clip 截取上限(秒):仅用于判语种(取该轨最长单元的开头),不影响 ASR 分段
_LID_TRUST_DUR = 10.0   # AmberNet 采信条件①:代表 clip ≥此秒(实测 <2s 准确率 28%、≥10s 90%+)
_LID_TRUST_PROB = 0.7   # AmberNet 采信条件②:top1 概率 ≥此。172 单元标定(≥10s):放行判对 75/84、放行错判 0/5;
                        #   口音型说话人(97d 疑非母语英语、fb 判 cy)干净长段也乱判且概率低,由此门挡下
_LID_VOTE_N = 5         # 不采信时:该轨最长 N 个单元 clip 各跑 Whisper detect_language(每 clip 前 30s),概率求和取最大
_ASR_MIN_VOICED = 0.35  # 传入端静音检测:clip 真有声(去能量静音)不足此秒 → 不喂 Whisper(器乐/静音免幻觉)
_ASR_MIN_VOICE_RATIO = 0.10  # 传入端 VAD 门:clip 内 VAD 人声占比不足此值=纯音乐/器乐(能量门放行但零人声)
                             # → 不喂 Whisper(免版权署名幻觉)。取低阈只挡近乎零人声,不误杀真唱段(歌声 VAD 仍有响应)
_SENT_TERM = tuple(".?!。?!…")   # 句终止标点:仅用于判 Whisper segment 边界是否句末(决定合并,不用于切分)


def _speech_ratio(start, end, intervals):
    """本管线音乐单元传入门：区间内 VAD 覆盖占比，不加载任何模型。"""
    if end <= start or not intervals:
        return 0.0
    overlap = sum(max(0.0, min(end, e) - max(start, s)) for s, e in intervals)
    return overlap / (end - start)


class ASRStep(PipelineStep):
    """S03:纯 ASR 标注——对 S02 切好的每个单元逐句识别,回填 pair 原文。"""

    PROGRESS_START = 0.40
    PROGRESS_END = 0.55

    def run(self, ctx: StepContext) -> dict[str, Any]:
        import librosa

        raw_tracks: dict = ctx.require("speaker_tracks", dict)
        asr_dir = ctx.dirs["asr"]
        asr_dir.mkdir(parents=True, exist_ok=True)
        key_phrases = ctx.get("key_phrases") or []          # 元数据专名偏置,无则空
        if not raw_tracks:                                  # 无人声视频:空转录,下游直通
            logger.info("S03 无轨(无人声)→ 空转录,下游直通:不配音/不变速/不出字幕,原视频直出",
                        layer="PIPELINE")
            return {"source_langs": {}, "speaker_tracks": {}, "no_speech": True}
        tracks = {tid: SpeakerTrack.from_dict(d) for tid, d in raw_tracks.items()}

        # 1) 每个内容单元一个 clip(整单元,不切块):长段单元从该人拼接音频按对照表切自己那段;其余从所属轨 wav 切
        ctx.update(0.0, "S03 切单元 clip")
        clips: list[dict] = []                              # {tid, unit, clip, dur, off | table + coff}
        voiced_by_track: dict[str, list] = {}       # 每轨句边界口径有声区(pause_detect 音节路):子段落轴用
        en_by_track: dict[str, tuple] = {}          # 每轨共享能量原语(谷底吸附用,平滑过)
        n_gated = 0
        music_tracks = [tid for tid,t in tracks.items() if t.wav and t.is_music]
        vad_results = ctx.call_engine('engines.SileroVadEngine', step='S03', batch=[
            {'kwargs':{'op':'timestamps','audio_path':tracks[tid].wav,'sampling_rate':_SR}}
            for tid in music_tracks]) if music_tracks else []
        if len(vad_results) != len(music_tracks):
            raise ValueError('VAD 批量结果数量不匹配')
        vad_by_track = dict(zip(music_tracks,vad_results))
        for tid, t in tracks.items():
            if not t.wav:
                continue
            arr = np.asarray(librosa.load(str(t.wav), sr=_SR, mono=True)[0], dtype="float32")
            energy = frame_db(arr, _SR)             # 谷底吸附用
            en_by_track[tid] = smooth_energy(energy)   # 平滑一次,整轨各句共用(nearest_trough 要求)
            p = ctx.call_engine('engines.detect_pauses', step='S03', kwargs={'path': t.wav})
            # 句边界口径:音节路停顿 → 有声区(子段外侧边界贴其边缘、句间分界在区内吸谷底)
            voiced_by_track[tid] = subtract_spans([(0.0, len(arr) / _SR)], p['syllable'])
            # 音乐轨整轨跑一次 VAD 拿人声区间;clip 门按占比判(整轨一段没检出 = 没有人声 → 全部挡下;VAD 失败直接抛错)
            vad_iv: list = []
            if t.is_music:
                vad_iv = vad_by_track[tid]
            if t.asr_runs and not t.asr_wav:
                raise ValueError(f"S03:轨 {tid} 有长段(asr_runs)却没有 S02 的拼接音频 asr_wav")
            comp = sf.read(str(t.asr_wav), dtype="float32")[0] if t.asr_wav else None
            in_run = lambda u, _r=t.asr_runs: any(a - 1e-3 <= u.start and u.end <= b + 1e-3 for a, b in _r)
            for k, u in enumerate(t.units):
                if u.kind in (UnitType.GAP, UnitType.DIRECT):  # 直通单元(分离遗漏)S02 判过没有人声,不识别
                    continue
                ca, cb = u.start, u.end                     # 整单元,不切块
                seg = arr[max(0, int(ca * _SR)):int(cb * _SR)]
                if t.is_music and seg.size < int(0.2 * _SR):   # 极短唱段不送;说话人轨的单字插话(0.2s 上下)照送
                    continue
                # **传入门只管音乐轨**(用户 10-04 定):说话人轨的单元由 S02 判过有人在说、按声纹归到了人,单字插话
                #   (0.2–0.4s)也要识别,不再过门;音乐轨的唱段单元照旧——
                #   ①静音检测:真有声不足 _ASR_MIN_VOICED → 不喂 Whisper(器乐/无人声段喂进去会吐版权署名幻觉);
                #   ②VAD 门:能量门放行但 VAD 人声占比过低=纯音乐/器乐 → 不喂(整轨一段人声都没检出 → 占比 0,全挡)。
                #   不喂的单元留空 pair → 原声直通,不凭空造字幕。
                if t.is_music:
                    voiced = (cb - ca) - sum(min(cb, b) - max(ca, a) for a, b in p['phrase']
                                             if min(cb, b) > max(ca, a))
                    if voiced < _ASR_MIN_VOICED or _speech_ratio(ca, cb, vad_iv) < _ASR_MIN_VOICE_RATIO:
                        n_gated += 1
                        continue
                cp = asr_dir / f"{tid}_{k:03d}.wav"
                if comp is not None and in_run(u):          # 长段单元:从拼接音频切自己那段
                    cs, ce = orig_to_comp_span(u.start, u.end, t.asr_map)
                    sf.write(str(cp), comp[int(round(cs * _SR)):int(round(ce * _SR))], _SR)
                    clips.append({"tid": tid, "unit": u, "table": t.asr_map, "coff": cs, "clip": str(cp), "dur": ce - cs})
                    continue
                sf.write(str(cp), seg, _SR)
                clips.append({"tid": tid, "unit": u, "off": float(ca), "clip": str(cp), "dur": cb - ca})
        # LangId 代表:每轨最长的 clip 开头 ≤_LID_MAX(只判语种)
        rep_clip: dict[str, str] = {}
        rep_dur: dict[str, float] = {}                      # 代表 clip 实际时长(截到 _LID_MAX)
        for c in sorted(clips, key=lambda c: -c["dur"]):
            if c["tid"] in rep_clip:
                continue
            rep_dur[c["tid"]] = min(c["dur"], _LID_MAX)
            if c["dur"] > _LID_MAX:
                lid = asr_dir / f"{c['tid']}_lid.wav"
                sf.write(str(lid), sf.read(c["clip"], dtype="float32")[0][:int(_LID_MAX * _SR)], _SR)
                rep_clip[c["tid"]] = str(lid)
            else:
                rep_clip[c["tid"]] = c["clip"]
        logger.info("S03 送识别:单独 %d 个,长段单元 %d 个(从拼接音频切,最长 %.1fs);音乐轨过不了传入门的单元 %d",
                    sum(1 for c in clips if "table" not in c), sum(1 for c in clips if "table" in c),
                    max([c["dur"] for c in clips if "table" in c] or [0.0]), n_gated, layer="PIPELINE")
        if ctx.cancelled:
            return {}
        if not clips:
            logger.info("S03 无内容单元 clip → 空转录", layer="PIPELINE")
            return {"source_langs": {}, "speaker_tracks": {}, "no_speech": True}

        # 2) 每轨测一次语言;**音乐轨跳过**(唱段/音乐上 LangId 不可靠)→ Whisper 逐块自动检测。
        #    AmberNet **仅在可信时采信**(代表 clip ≥_LID_TRUST_DUR 且 top1 ≥_LID_TRUST_PROB):它对口音型说话人会把
        #    干净长段逐 clip 乱判(同一英语说话人 mr/ha/yo、cy),强制错语种喂 Whisper = 整轨乱码 + 无文字单元被丢。
        #    不可信 → 该轨最长 _LID_VOTE_N 个单元 clip 走 Whisper 官方 detect_language,概率求和投票定语种。
        ctx.update(0.15, "S03 语言识别")
        langs: dict[str, str] = {}
        untrusted: list[str] = []
        language_tracks = [tid for tid in rep_clip if not tracks[tid].is_music]
        language_results = ctx.call_engine('engines.LangIdEngine', step='S03',
            batch=[{'kwargs': {'input_data': rep_clip[tid]}} for tid in language_tracks]) if language_tracks else []
        if len(language_results) != len(language_tracks):
            raise ValueError('语言识别批量结果数量不匹配')
        for tid, r in zip(language_tracks, language_results):
            trusted = rep_dur[tid] >= _LID_TRUST_DUR and r["prob"] >= _LID_TRUST_PROB
            if trusted:
                langs[tid] = r["lang"]
            else:
                untrusted.append(tid)
            logger.info("S03 LangId %s:%s(概率 %.2f,代表 clip %.1fs)→ %s", tid, r["lang"], r["prob"], rep_dur[tid],
                        "采信" if trusted else "不采信,转 Whisper 语种投票", layer="PIPELINE")
        if untrusted:
            vote_clips = {tid: [c["clip"] for c in sorted((c for c in clips if c["tid"] == tid),
                                                          key=lambda c: c["dur"], reverse=True)[:_LID_VOTE_N]]
                          for tid in untrusted}
            det = ctx.call_engine('engines.WhisperEngine', step='S03', parallel=True,
                batch=[{'kwargs': {'input_data': cp, 'detect_only': True}}
                       for tid in untrusted for cp in vote_clips[tid]])
            if ctx.cancelled:
                return {}
            k = 0
            for tid in untrusted:
                score: dict[str, float] = defaultdict(float)
                votes = []
                for _ in vote_clips[tid]:
                    votes.append(det[k]["language"])
                    for lg, p in det[k]["language_probs"].items():
                        score[lg] += p
                    k += 1
                langs[tid] = max(score, key=lambda lg: score[lg])
                logger.info("S03 Whisper 语种投票 %s:%d clip 逐票 %s → %s(概率和 %.2f)", tid, len(votes), votes,
                            langs[tid], score[langs[tid]], layer="PIPELINE")
        for tid, lg in langs.items():
            tracks[tid].speaker.lang = lg
        logger.info("S03 语言:%s", langs, layer="PIPELINE")
        if ctx.cancelled:
            return {}

        # 3) 全 clip 一批并发 ASR(共享队列跨卡均衡)
        ctx.update(0.3, "S03 并发 ASR")
        items = [{"input_data": c["clip"], "language": langs.get(c["tid"], ""),
                  "key_phrases": key_phrases} for c in clips]
        outs = ctx.call_engine('engines.WhisperEngine', step='S03', parallel=True,
                              batch=[{'kwargs': item} for item in items])
        if ctx.cancelled:
            return {}

        # 4) 回填:每 clip 的 whisper segment → 句(过长 run-on 语法二分)→ 写入所属单元的 pair
        #    (原轴=clip 起点 off + 词级戳;clamp 到单元 [start,end] 内;译文留空,S04 填)。
        ctx.update(0.8, "S03 回填子段")
        n_words = n_pairs = 0
        place_stats: dict[str, float] = defaultdict(float)
        miss: list[tuple[str, AudioUnit, float]] = []
        # 只在遇到过长句时查询能力并调用句法模型；不支持语种按原规则仅用停顿切。
        # 缓存的是本域调用函数，实际模型生命周期始终归引擎域。
        split_engines: dict[str, Any] = {}

        def _scorer(lg: str) -> Any:
            if lg not in split_engines:
                supported = ctx.call_engine('engines.split_support', step='S03', kwargs={'lang': lg})['supported']
                split_engines[lg] = (lambda words: ctx.call_engine('engines.SplitPredictorEngine',
                    step='S03', init={'lang': lg}, kwargs={'words': words})) if supported else None
            return split_engines[lg]

        for c, out in zip(clips, outs):
            u = c["unit"]
            lang = langs.get(c["tid"], "")
            # whisper segment → 原轴词列(幻觉段丢):单独识别 = clip 起点 off + 词戳;长段单元 = 拼接音频上的位置(coff + 词戳)
            #   经对照表整词映射回原轴
            segs: list[list[dict]] = []
            for seg in out.get("segments", []):
                if not str(seg.get("text", "")).strip():
                    continue
                if float(seg.get("avg_logprob", 0.0)) < _MIN_LOGPROB:      # 幻觉段丢
                    continue
                ws = []
                for w in seg.get("words", []):
                    a, b = float(w.get("start", 0)), float(w.get("end", 0))
                    a, b = word_to_orig(c["coff"] + a, c["coff"] + b, c["table"]) if "table" in c else (a + c["off"], b + c["off"])
                    ws.append({"word": w.get("word", ""), "start": round(a, 3), "end": round(b, 3)})
                if ws:
                    segs.append(ws)
            sents = self._sentences(segs, lambda _lg=lang: _scorer(_lg))
            n_words += sum(len(s["words"]) for s in sents)
            for s in sents:                              # 词级戳 clamp 进单元(Whisper 偶有越界)
                s["start"] = max(float(s["start"]), u.start)
                s["end"] = min(float(s["end"]), u.end)
            sents = [s for s in sents if s["end"] - s["start"] > 1e-3]
            # **句 → 子段落轴**:贴本轨有声区边缘、同区句间分界吸能量谷底、句间停顿成占位子段铺满单元
            en = en_by_track.get(c["tid"])
            vin = [(max(a, u.start), min(b, u.end))
                   for a, b in voiced_by_track.get(c["tid"], [])
                   if min(b, u.end) - max(a, u.start) > 1e-3]

            def _snap(t_: float, lo: float, hi: float, _en=en) -> float:
                return nearest_trough(t_, _en, _SNAP_WIN, lo, hi) if _en else t_

            st = place_sentences(u, sents, vin, _snap, lang=lang)
            for k, v in st.items():
                place_stats[k] += v
            n_pairs += int(st["文本子段"])
            # 漏转只对**说话单元**告警:唱段是原声直通,歌词转不出来是常态(实测告警清一色打在唱段轨上)
            if st["漏转候选"] and u.kind is UnitType.SPEECH:
                miss.append((c["tid"], u, st["漏转秒数"]))

        # 5) 漏转告警:句内(词级戳)或整个有声区出现 ≥MISS_MIN 秒连续"有声无词" = ASR 漏转
        #    (只报不改:改数据须重跑 ASR,属独立议题;报出来便于定位"单元有内容却无字幕"的片)
        for tid, u, sec in sorted(miss, key=lambda x: -x[2])[:10]:
            logger.warning("S03 漏转候选 %s [%.1f-%.1f] 有声无词 %.1fs", tid, u.start, u.end, sec,
                           layer="PIPELINE")

        # 6) 收尾:丢无文本子段的 SPEECH(退 GAP,不补直通)、重 tile
        total_dur = max((t.units[-1].end for t in tracks.values() if t.units), default=0.0)
        finalize_tracks(tracks, total_dur)

        source_langs = {tid: t.speaker.lang for tid, t in tracks.items() if t.speaker.lang}
        logger.info("S03 子段落轴:文本 %d 占位 %d(句间分界吸谷底 %d、贴有声区边缘 %d);漏转候选 %d 段 %.1fs",
                    int(place_stats["文本子段"]), int(place_stats["占位子段"]),
                    int(place_stats["边界吸附"]), int(place_stats["贴区间边缘"]),
                    int(place_stats["漏转候选"]), place_stats["漏转秒数"], layer="PIPELINE")
        logger.info("S03 完成:词 %d,pair %d,轨 %s,语言 %s", n_words, n_pairs,
                    {tid: sum(1 for u in t.units if u.kind is not UnitType.GAP)
                     for tid, t in tracks.items()}, source_langs, layer="PIPELINE")
        (asr_dir / "transcript.json").write_text(               # 落盘转录(调试可读)
            json.dumps({"source_langs": source_langs,
                        "tracks": {tid: t.to_dict() for tid, t in tracks.items()}},
                       ensure_ascii=False, indent=1), encoding="utf-8")

        ctx.update(1.0, "S03 完成")
        return {
            "source_langs": source_langs,                       # S09 定源语言用
            "speaker_tracks": {tid: t.to_dict() for tid, t in tracks.items()},  # SpeakerTrack(owner+wav+units)
        }

    @classmethod
    def _sentences(cls, segs: list[list[dict]], predictor: Callable[[], Any]) -> list[dict]:
        """whisper segment 的原轴词列 → 句:以 segment 为基础句(其边界多在句末),但**合并句中假断**——上一 segment
        末词若无终止标点 = 一句被停顿劈开 → 与下一 segment 合成一句(只看 segment 边界词,不碰句中 3.11/U.S.);
        过长 run-on(漏切)才语法二分。``predictor()`` 取该语种句法打分器,只在遇到过长句时才调(懒加载)。"""
        groups: list[list[dict]] = []
        cur: list[dict] = []
        for ws in segs:
            cur += ws
            if not cur:
                continue
            last = str(cur[-1]["word"]).strip()
            if last and last[-1] in _SENT_TERM:          # 本 segment 收在句末 → 断句;否则留着并下一段
                groups.append(cur)
                cur = []
        if cur:                                          # 收尾:末段无终止标点也成句
            groups.append(cur)
        sents: list[dict] = []
        for g in groups:
            sents += [make_sentence(g)] if len(g) <= _MAX_SENT_WORDS else cls._split_long(g, predictor())
        return sents

    @staticmethod
    def _split_long(raw: list, predictor: Any) -> list[dict]:
        """过长 whisper segment(漏切 run-on)→ 停顿+依存句法递归二分成多句。
        ``predictor`` = 已进入的 SplitPredictorEngine(该语种无模型则 None → 只按停顿切)。"""
        scores = (predictor(raw)
                  if predictor is not None and len(raw) >= 2 * _MIN_SENT_WORDS else None)
        return split_by_pause_grammar(raw, scores, min_words=_MIN_SENT_WORDS, max_words=_MAX_SENT_WORDS)
