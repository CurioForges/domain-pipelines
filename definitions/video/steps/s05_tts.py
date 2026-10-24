"""S05 配音(TTS):逐句用 IndexTTS-2.5 声线克隆合成译文语音(目标语)。

设计(输入=``speaker_tracks``:每 SpeakerTrack 挂 owner 声纹 + 单人轨 wav + 单元列):
- **逐子段配音**:SPEECH 单元内**每条文本子段(句)各自 TTS**,配音回写到该子段(``TranslationPair``
  = 调速原子:S06 逐子段定 atempo/摆位、S08 逐子段摆)。**不再拼接整段 dub**(拼了下游还要再拆);
  单元级只留 ``tts_duration`` 汇总。占位子段(句间停顿)不配音。
- **声线参考**:单元挂载声纹对象的 ``Speaker.voice_ref``(本人 ref_audio,由 S04b 从最终有原文的单元选段→空则 tts_voice
  库备选);无则借他人。
- **语气参考**:从**该说话人单人轨**(``SpeakerTrack.wav``,原时间轴、单人、干净)按本单元跨度截取——
  比混合人声干净。段 <_EMO_MIN_DUR 不稳,退「同说话人最长有效 emo」兜底。
- **合成语言**:译文是目标语,故 ``lang`` 取**目标语码**(非源语)。并发走 ``IndexTTSEngine.map_concurrent``。
- **只配 SPEECH**:唱段(SINGING)/间隔(GAP)不配音、原声直通。

输出:``speaker_tracks``(文本子段回写 tts_path / tts_duration;单元级 tts_duration = 段内汇总)。
"""
from __future__ import annotations

import random
from pathlib import Path
from typing import Any

from atelier_core.core import logger
from domains.pipelines.framework import PipelineStep, StepContext
from ..units.audio_unit import AudioUnit, SpeakerTrack, TranslationPair, UnitType
from ..units.speed_screen import screen_tts_speed

# 情绪参考最短时长:非模型硬下限(那是 0.3s),而是情绪嵌入稳定质量线——太短(<1s)抽出的
# 情绪特征不稳/偏弱。低于此的句子退「同说话人最长有效 emo」兜底。
_EMO_MIN_DUR: float = 1.0
# 情绪参考占比(emo_alpha):进 merge_emovec 混合"说话人自身情绪嵌入"与"情绪参考嵌入"。
# 2.5 实测(2026-08):α=1.0 对**基础声纹本身韵律起伏大**的声线(如男声)会过投射成"朗诵腔",
# 当时实测 0.6 为平衡点(朗诵感明显缓解、又不发平;女声各档皆自然);**现值 0.8,改动依据未留档**。2.0 时代
# "α<1 情绪嵌入发黏/拉长"的顾虑在 2.5 未复现(换了 merge_emovec 机制)。
_EMO_ALPHA: float = 0.8
# 兜底择优:本句无自身有效 emo 时,在同说话人候选里先取**时间最近**的前 N 段,再声学质量择优。
# 就近保情绪弧连贯(相邻段情绪相近)、择优保参考稳定,二者兼顾;N 太大则退化成纯质量丢就近。
_EMO_FALLBACK_NEAR: int = 3
# 源段兜底目标 = _EMO_MIN_DUR(累加有声时长的目标);可用下限 = 引擎 emo 的 0.3s 硬下限(+余量
# 防精度抖动被丢 None)。源段短于目标时**跨过静音间隙、只拼接同说话人相邻有声段**补足(剔除静音,
# 非填充静音);拼完仍 < 可用下限(该说话人有声内容太少)才留空,由 run 兜到声线参考(voiced)。
_EMO_MIN_USABLE: float = 0.35


def _target_lang_code(target_language: str) -> str:
    """目标语言名 → IndexTTS-2.5 语言码(zh/en/ja/es/ar);无法识别默认 zh。"""
    t = str(target_language).lower()
    if any(k in t for k in ("zh", "chinese", "中文", "简体", "繁体", "普通话", "mandarin")):
        return "zh"
    if any(k in t for k in ("en", "english", "英")):
        return "en"
    if any(k in t for k in ("ja", "japan", "日")):
        return "ja"
    if any(k in t for k in ("es", "spanish", "西班牙")):
        return "es"
    if any(k in t for k in ("ar", "arab", "阿拉伯")):
        return "ar"
    return "zh"


def _tts_batch(ctx,items):
    """保留原逐句失败策略；进程池与真实推理归引擎域，不传 Python 闭包。"""
    responses=ctx.call_engine('engines.IndexTTSEngine',step='S05',parallel=True,collect_errors=True,progress=(0,1),
        batch=[{'kwargs':item} for item in items])
    if len(responses)!=len(items):raise ValueError('TTS 批次结果数量不符')
    results=[]
    for response in responses:
        if response['ok']:
            if not isinstance(response['data'],dict):raise TypeError('TTS 结果必须为对象')
            results.append(response['data'])
        else:
            results.append({'_error':response['error']})
    return results


class TTSStep(PipelineStep):
    """S05 逐句 TTS:IndexTTS-2.5 声线克隆 + 单人轨语气参考(经 map_concurrent 多卡并发)。"""

    PROGRESS_START = 0.63
    PROGRESS_END = 0.82

    def run(self, ctx: StepContext) -> dict[str, Any]:
        raw_tracks: dict = ctx.require("speaker_tracks", dict)
        target_language: str = ctx.get("target_lang") or "简体中文"      # 编排器存的键是 target_lang
        lang = _target_lang_code(target_language)

        # SpeakerTrack:owner 声纹(声线参考=Speaker.voice_ref,多对一)+ 单人轨 wav(emo ref 用)+ 单元列
        tracks = {tid: SpeakerTrack.from_dict(d) for tid, d in raw_tracks.items()}
        speakers = {tid: t.speaker for tid, t in tracks.items()}
        track_wavs: dict[str, Any] = {tid: t.wav for tid, t in tracks.items() if t.wav}

        tts_dir = ctx.dirs["tts"]
        emo_dir = tts_dir / "emo"
        emo_dir.mkdir(parents=True, exist_ok=True)

        ctx.update(0.0, "S05 配音")
        # 待配音单元 = SPEECH 且段内有译文 pair(逐 pair 各自 TTS,拼接成整段);唱段/间隔不配音走直通。
        dub_units = sorted([u for t in tracks.values() for u in t.units
                            if u.is_dubbed and any(p.translation.strip() for p in u.pairs)],
                           key=lambda u: (u.start, u.end))
        if not dub_units:
            ctx.update(1.0, "S05 配音")
            return {"speaker_tracks": raw_tracks}

        # 每说话人 SPEECH 有声区(emo concat 兜底用,不含唱段——唱腔情绪≠说话情绪)
        voiced_by_spk = {tid: [(u.start, u.end) for u in t.units if u.kind is UnitType.SPEECH]
                         for tid, t in tracks.items()}
        # emo 参考顺序预扫(合成前单线程完成:合成阶段乱序并行,无法跨段选参考)→ {单元下标: emo 路径}
        emo_ref = self._resolve_emo_refs(ctx,dub_units, track_wavs, voiced_by_spk, emo_dir)

        # 声线参考:**取单元挂载声纹对象的 ``voice_ref``**(内部优先级:本人 ref_audio → 空则 tts_voice
        # 系统声纹库备选);仍无(兜底轨且库未接)则借任一有参考的说话人。
        fallback_ref = next((sp.voice_ref for sp in speakers.values() if sp.voice_ref), None)
        # **逐 pair 合成**:段内每句译文各自配音(声线/情绪参考同属一单元);单元的整段 dub 由各 pair 拼接。
        items: list[dict] = []
        item_meta: list[tuple[AudioUnit, "TranslationPair"]] = []
        for i, u in enumerate(dub_units):
            ref_audio = (u.speaker.voice_ref if u.speaker else None) or fallback_ref
            # 需合成段情绪参考绝不为空:预扫已兜到(自身/就近择优/源段自身);仅无轨极端段兜到声线参考。
            emo_audio = emo_ref.get(i) or ref_audio
            for j, p in enumerate(u.pairs):
                if not p.translation.strip():
                    continue
                items.append({
                    "text": p.translation,
                    "reference_audio": str(ref_audio),
                    "output_dir": str(tts_dir / f"{i:04d}_{j:02d}.wav"),
                    "emotion_audio": str(emo_audio) if emo_audio else None,
                    "emo_alpha": _EMO_ALPHA,
                    "lang": lang,
                })
                item_meta.append((u, p))

        # 多卡并发合成:map_concurrent 自起每卡子进程载模型 → **不套 with**(套了主进程会再多载
        # 一份,不是省而是多载一次);直接类方法调用。进度经 on_progress 回主进程。
        m = len(items)
        results = _tts_batch(ctx,items)
        if ctx.cancelled:
            return {}
        # 语速质检修正:测输出 → 揪离群慢段 → 单边重合成(真慢带 duration_factor 原生压回中位、丢掉情绪参考;
        # 跑飞换 seed 重掷走护栏)。第二批同样是独立 map_concurrent(各自起子进程)。
        # ⚠ `speed_fix` 目前**无生产者**(编排器不 put、system_config/前端均无此键)→ 恒开;开关待接线。
        if ctx.get("speed_fix", True):
            fixes = screen_tts_speed([(it["text"], (r or {}).get("duration") or 0.0)
                                      for it, r in zip(items, results)])
            if fixes:
                corr_items = []
                for f in fixes:
                    it = dict(items[f.index])
                    if f.kind == "slow":
                        it["duration_factor"] = f.duration_factor        # <1 原生压回
                        it["emotion_audio"] = None                       # 语速重试丢掉情绪参考(用户 10-06 定)
                    else:
                        it["seed"] = random.randint(0, 2**31 - 1)        # 跑飞:换种子重掷
                    corr_items.append(it)
                corr = _tts_batch(ctx,corr_items)
                if ctx.cancelled:
                    return {}
                fixed = 0
                for f, r in zip(fixes, corr):
                    if r and r.get("path") and not r.get("_error"):
                        results[f.index] = r                             # 用修正结果替换该段
                        fixed += 1
                logger.info("S05 语速修正:离群段=%d 重合成成功=%d(慢→df / 跑飞→重掷)",
                            len(fixes), fixed, layer="PIPELINE")

        for (u, p), res in zip(item_meta, results):        # 回写每句配音
            if not res or res.get("_error") or not res.get("path"):
                if res and res.get("_error"):
                    logger.warning("S05 TTS 失败,此句无配音 [%.1f-%.1f] err=%s",
                                   p.start, p.end, res["_error"], layer="PIPELINE")
                continue                                   # 失败:该 pair tts 留空
            p.set_dub(res["path"], res["duration"])

        # **不再拼接整段 dub**:调速原子已是子段(每句各自 atempo/摆位,S06 规划、S08 逐句摆),拼起来
        # 反而要再拆。单元级只留汇总时长(sync_dub_from_pairs),tts_path 恒 None。
        ok = 0
        for u in dub_units:
            if u.sync_dub_from_pairs() > 0:
                ok += 1

        logger.info("S05 配音完成 待配音单元=%d 合成句=%d 成段=%d 目标语=%s(%s)",
                    len(dub_units), m, ok, target_language, lang, layer="PIPELINE")
        ctx.update(1.0, "S05 配音")
        return {"speaker_tracks": {tid: t.to_dict() for tid, t in tracks.items()}}

    def _resolve_emo_refs(self, ctx: StepContext, dub_units: list[AudioUnit], speaker_tracks: dict[str, Path],
                          voiced_by_spk: dict[str, list], emo_dir: Path) -> dict[int, Path]:
        """逐配音单元解析语气参考,返回 ``{dub_units 下标: emo 路径}``——**层层兜底、绝不含填充静音**:
        ① 自身单元跨度 ≥_EMO_MIN_DUR → 自身 emo(并入候选池,可借给同说话人他段);
        ② 否则 同说话人候选「就近前 N → 声学择优」(`_pick_fallback_emo`),就近保情绪弧、择优保稳定;
        ③ 仍无 → **从本单元出发跨静音拼同说话人 SPEECH 有声段**(`_build_emo_concat`,剔除中间静音)。
        无轨 / 有声内容过少的段不入表,由 run 建 item 时兜到声线参考(Speaker.voice_ref)。
        """
        pool: dict[str, list[tuple[float, Path, float]]] = {}
        emo_ref: dict[int, Path] = {}
        total = len(dub_units)
        for i, u in enumerate(dub_units):
            logger.progress(f"S05 情感参考预扫 {i + 1}/{total}", layer="PIPELINE",
                            key="s05:emo_prescan", frac=(i + 1) / total)
            track = speaker_tracks.get(u.speaker_id)
            if track is None:
                continue
            if u.duration < _EMO_MIN_DUR:
                continue   # 自身太短,留待第二遍就近择优 / 源段兜底
            emo_path = emo_dir / f"{i:04d}_emo.wav"
            ctx.call_engine('engines.extract_audio_segment',step='S05',kwargs={
                'source':track,'output':emo_path,'span':(u.start,u.end)})
            score = ctx.call_engine('engines.score_audio_span',step='S05',kwargs={
                'audio_path':track,'start_sec':u.start,'dur_sec':u.duration})
            emo_ref[i] = emo_path
            pool.setdefault(u.speaker_id, []).append(((u.start + u.end) / 2, emo_path, score))

        logger.progress("", layer="PIPELINE", key="s05:emo_prescan", done=True)
        # 第二遍:自身无有效 emo 的段 → 就近择优 → 源段自身(层层不空)
        near_fb = own_fb = 0
        for i, u in enumerate(dub_units):
            if i in emo_ref:
                continue
            track = speaker_tracks.get(u.speaker_id)
            if track is None:
                continue   # 无轨:不入表,run 兜到声线参考
            t = (u.start + u.end) / 2
            fb = self._pick_fallback_emo(pool.get(u.speaker_id), t)
            if fb is not None:
                emo_ref[i] = fb
                near_fb += 1
                continue
            emo = self._build_emo_concat(ctx,track, u, voiced_by_spk.get(u.speaker_id, []), emo_dir, i)
            if emo is not None:
                emo_ref[i] = emo
                own_fb += 1
        logger.info("S05 emo 预扫:候选说话人=%d 就近兜底=%d 源段兜底=%d/%d(余者退声线参考)",
                    len(pool), near_fb, own_fb, total, layer="PIPELINE")
        return emo_ref

    @staticmethod
    def _build_emo_concat(ctx: StepContext, track: Path, unit: AudioUnit, segs: list,
                          emo_dir: Path, i: int) -> Path | None:
        """源段兜底:从本单元跨度出发,按**就近**跨过静音间隙、只拼接同说话人**有声段**
        (剔除中间静音),累加有声时长到 ~_EMO_MIN_DUR。拼够 _EMO_MIN_USABLE(过引擎硬下限)才成
        clip;该说话人有声内容太少则返回 None(退声线参考)。段从**该说话人单人轨**截,零串轨。"""
        vs = sorted((float(s), float(e)) for s, e in segs if float(e) > float(s))
        if not vs:
            return None
        es, ee = unit.start, unit.end

        def _dist(seg: tuple[float, float]) -> float:      # 到本句 own-span 的时间距离(重叠=0)
            s, e = seg
            return (es - e) if e <= es else (s - ee) if s >= ee else 0.0

        chosen: list[tuple[float, float]] = []
        total = 0.0
        for s, e in sorted(vs, key=_dist):                 # 就近优先:本句所在段(dist0)先入
            if total >= _EMO_MIN_DUR:
                break
            chosen.append((s, e))
            total += e - s
        if total < _EMO_MIN_USABLE:                        # 有声内容太少 → 退声线参考
            return None

        out = emo_dir / f"{i:04d}_emoself.wav"
        parts: list[Path] = []
        for k, (s, e) in enumerate(sorted(chosen)):        # 时间序逐段截(纯有声)
            tp = emo_dir / f"{i:04d}_ep{k}.wav"
            ctx.call_engine('engines.extract_audio_segment',step='S05',kwargs={
                'source':track,'output':tp,'span':(s,e)})
            parts.append(tp)
        if len(parts) == 1:
            parts[0].replace(out)                          # 单段:直接改名,免 concat 开销
        else:
            ctx.call_engine('engines.concat_audio',step='S05',kwargs={'chunks':parts,'output_path':out})
            for p in parts:
                p.unlink(missing_ok=True)
        return out

    @staticmethod
    def _pick_fallback_emo(cands: list[tuple[float, Path, float]] | None,
                           t: float) -> Path | None:
        """同说话人候选 ``[(中点时间, 路径, 质量分)]`` 里,先按 |时间-t| 取最近前 N,
        再取其中质量分最高者。空候选→None。"""
        if not cands:
            return None
        near = sorted(cands, key=lambda c: abs(c[0] - t))[:_EMO_FALLBACK_NEAR]
        return max(near, key=lambda c: c[2])[1]
