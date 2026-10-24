"""S08 多轨音频合成(执行 S06 的 audio_adjust_plan,不做规划)。

在 ``out_total`` 长画布上:各说话人配音按 ``out_start`` 摆位、rubberband 拉到 ``out_dur``(保音高);
BGM(各 stem 合成一条)按乐段 shift 原速 / scale 微调速摆位,重叠处线性交叉淡化(不硬切);
配音总线按原始人声 stem 做响度对齐;最后与 BGM 相加、软限幅 → 单条 ``final_audio``(= out_total)。
同目录另写 ``energy.json``:配音 / 伴奏(BGM + 原声直通)两路的能量分布(按最终混音同一增益与限幅缩放),
供结果弹窗画能量分布图——纯展示,不参与任何判定。

纯执行:所有落点/时长/变速都来自计划,本模块不改时间轴。变速用注入的跨域工具回调
(原 rubberband,保音高);画布拼装/重叠用 numpy(精确到采样点、天然叠加)。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

import numpy as np
import soundfile as sf

from atelier_core.core import logger

_SR = 44100
_FADE = 0.01            # 片段首尾淡入淡出(秒),消爆音;重叠区即交叉淡化
_FIT_EPS = 0.02         # 时长差 <此 不做 rubberband(免无谓开销/损伤)
ENERGY_HOP = 0.05       # 能量分布图采样间隔(秒,展示分辨率;前端按 dB 画两层)


def _energy_db(sig: np.ndarray, sr: int, hop: float = ENERGY_HOP) -> list[float]:
    """每 ``hop`` 秒一个 RMS(dBFS,0.1 dB 精度)。1e-6 只是 log(0) 的数值下界(-120 dB),不是判定阈值。"""
    n = max(1, int(round(hop * sr)))
    m = len(sig) // n
    if m == 0:
        return []
    rms = np.sqrt(np.mean(np.square(sig[:m * n].reshape(m, n), dtype=np.float64), axis=1))
    return [round(float(x), 1) for x in 20.0 * np.log10(np.maximum(rms, 1e-6))]


def _load_mono(path: Path, sr: int = _SR) -> np.ndarray:
    """读为单声道 float32 @ sr;必要时线性重采样(片段短,足够)。"""
    data, fsr = sf.read(str(path), dtype="float32", always_2d=True)
    mono = data.mean(axis=1)
    if fsr != sr:
        n = int(round(len(mono) * sr / fsr))
        if n > 0:
            mono = np.interp(np.linspace(0, len(mono), n, endpoint=False),
                             np.arange(len(mono)), mono).astype(np.float32)
    return mono


def _fade(seg: np.ndarray, sr: int = _SR) -> np.ndarray:
    """首尾线性淡入淡出(就地),消片段边界爆音、软化重叠。"""
    f = min(int(_FADE * sr), len(seg) // 2)
    if f > 0:
        ramp = np.linspace(0.0, 1.0, f, dtype=np.float32)
        seg[:f] *= ramp
        seg[-f:] *= ramp[::-1]
    return seg


def _place(canvas: np.ndarray, seg: np.ndarray, out_start: float, sr: int = _SR) -> None:
    """把片段叠加到画布 out_start 处(采样点级;越界裁到画布尾)。"""
    a = int(round(out_start * sr))
    if a < 0 or a >= len(canvas) or len(seg) == 0:
        return
    b = min(a + len(seg), len(canvas))
    canvas[a:b] += seg[:b - a]


def _stretch_to(path: Path, target_dur: float, work: Path, sr: int = _SR, *, fit_audio: Callable) -> np.ndarray:
    """rubberband 拉到 target_dur(保音高)后读为 mono;时长已近则直接读。"""
    raw = sf.info(str(path)).duration
    if abs(raw - target_dur) <= _FIT_EPS:
        return _load_mono(path, sr)
    tmp = work / f"_fit_{abs(hash((str(path), round(target_dur, 3)))) & 0xffffffff:08x}.wav"
    try:
        fit_audio(path, tmp, target_dur)
        seg = _load_mono(tmp, sr)
    finally:
        tmp.unlink(missing_ok=True)
    return seg


def render_audio(audio_plan: dict[str, Any], stem_paths: dict[str, Any], out_total: float,
                 work_dir: Path, *, fit_audio: Callable, mix_stems: Callable, measure_loudness: Callable,
                 vocals_path: Path | None = None, sr: int = _SR) -> Path:
    """执行 audio_adjust_plan → 单条 final_audio(= out_total)。返回其路径。"""
    work_dir.mkdir(parents=True, exist_ok=True)
    n = int(round(out_total * sr))
    voice_bus = np.zeros(n, np.float32)
    bgm_bus = np.zeros(n, np.float32)
    pass_bus = np.zeros(n, np.float32)        # §5b 非说话原声直通(vocals 切片,原响度,不吃配音增益)

    # live 进度:三段(配音/BGM/直通)总量统一 key 原地刷新(SSE 实时,不落 hub_logs)
    voice_items = [e for entries in (audio_plan.get("voice") or {}).values() for e in entries]
    bgm_items = audio_plan.get("bgm") or []
    pass_items = audio_plan.get("passthrough") or []
    total = len(voice_items) + len(bgm_items) + len(pass_items)
    step = 0

    def _tick() -> None:
        nonlocal step
        step += 1
        if total:
            logger.progress(f"S08 音频合成 {step}/{total}", layer="PIPELINE",
                            key="s08:synth", frac=step / total)

    # ① 配音总线:各说话人各句 rubberband 到 out_dur、摆到 out_start(重叠不同轨天然叠)
    nv = 0
    for e in voice_items:
        p = Path(e["tts_path"])
        if p.exists():
            seg = _fade(_stretch_to(p, float(e["out_dur"]), work_dir, sr, fit_audio=fit_audio))
            _place(voice_bus, seg, float(e["out_start"]), sr)
            nv += 1
        _tick()

    # ② BGM:各 stem 合成一条 → 逐乐段摆位(shift 原速 / scale 微调速),重叠靠淡化叠加
    stems = [Path(p) for p in (stem_paths or {}).values() if Path(p).exists()]
    nb = 0
    if stems:
        bgm_path = work_dir / "bgm.wav"
        mix_stems(stems, bgm_path)
        bgm_full = _load_mono(bgm_path, sr)
        for c in bgm_items:
            a = int(round(float(c["src_start"]) * sr))
            b = int(round(float(c["src_end"]) * sr))
            if a >= len(bgm_full) or b <= a:
                _tick()
                continue
            src = bgm_full[a:min(b, len(bgm_full))].copy()
            if c.get("mode") == "scale" and abs(float(c["stretch"]) - 1.0) > _FIT_EPS:
                sp = work_dir / "_bgmseg.wav"
                sf.write(str(sp), src, sr)
                src = _stretch_to(sp, float(c["out_dur"]), work_dir, sr, fit_audio=fit_audio)
                sp.unlink(missing_ok=True)
            _place(bgm_bus, _fade(src), float(c["out_start"]), sr)
            nb += 1
            _tick()

    # ②b passthrough:从 vocals stem 切 [src_start,src_end] **逐字**摆到 out_start(刚性 out_dur=src_dur,
    #     不变速)。原声保原响度 → 走独立 bus,不吃配音总线增益;与 BGM(其它 stem)相加 = 还原原声。
    np_pass = 0
    if pass_items and vocals_path and Path(vocals_path).exists():
        vocals_full = _load_mono(Path(vocals_path), sr)
        for e in pass_items:
            a = int(round(float(e["src_start"]) * sr))
            b = int(round(float(e["src_end"]) * sr))
            if a >= len(vocals_full) or b <= a:
                _tick()
                continue
            _place(pass_bus, _fade(vocals_full[a:min(b, len(vocals_full))].copy()),
                   float(e["out_start"]), sr)
            np_pass += 1
            _tick()

    if total:
        logger.progress("", layer="PIPELINE", key="s08:synth", done=True)

    # ③ 配音响度对齐原始人声 stem(保人声/BGM 平衡);无 stem 则不动
    gain = 1.0
    if vocals_path and Path(vocals_path).exists() and nv:
        vb = work_dir / "_voice_bus.wav"
        sf.write(str(vb), voice_bus, sr)
        try:
            target = measure_loudness(vocals_path)
            cur = measure_loudness(vb)
            gain = float(10 ** (max(-12.0, min(12.0, target - cur)) / 20.0))
        except Exception as exc:  # noqa: BLE001 — 对齐失败不拖垮合成
            logger.warning("S08 响度对齐失败,配音不调增益 err=%s", exc, layer="PIPELINE")
        finally:
            vb.unlink(missing_ok=True)

    # ④ 混音 + 软限幅(峰值钳到 0.98,防削波)。passthrough 原声不吃配音增益(已是原响度)
    mix = voice_bus * gain + bgm_bus + pass_bus
    peak = float(np.abs(mix).max())
    scale = 0.98 / peak if peak > 0.98 else 1.0
    mix *= scale
    out = work_dir / "final_audio.wav"
    sf.write(str(out), mix, sr)
    # 能量分布(展示用):配音 / 伴奏(BGM + 原声直通)两路,与成片同一增益与限幅
    (work_dir / "energy.json").write_text(json.dumps({
        "frame_sec": ENERGY_HOP, "duration": round(float(out_total), 3),
        "tracks": {"dub": _energy_db(voice_bus * (gain * scale), sr),
                   "accomp": _energy_db((bgm_bus + pass_bus) * scale, sr)}}), encoding="utf-8")
    logger.info("S08 音频合成 配音段=%d 配乐段=%d 直通段=%d 响度增益=%+.1fdB 时长=%.1fs 峰值=%.2f",
                nv, nb, np_pass, 20 * np.log10(gain) if gain > 0 else 0.0, out_total, peak, layer="PIPELINE")
    return out
