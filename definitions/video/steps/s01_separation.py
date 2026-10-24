"""S01 音轨提取 + 音源分离 + 逐轨静音检测。

一步做三件事:
  1. 从视频提取 PCM 音轨(ffmpeg)。
  2. 音源分离(Demucs)→ vocals / drums / bass / other 四轨。
  3. 用专用静音算法(units.silence,能量法、轨道无关)给**每条轨**标出静音区间。

输出(写入 StepDataStore):
  - audio_path    (Path)                   提取的完整音轨
  - vocals_path   (Path)                   人声轨
  - stem_paths    (dict[str, Path])        其余轨(drums / bass / other)
  - track_silence (dict[str, list[(s,e)]]) 每条轨的静音区间(秒),供后续统一 clip 切分选切点
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from atelier_core.core import logger
from domains.pipelines.framework import PipelineStep, StepContext


_STEM_MASK_DB = 35.0   # 伴奏分轨整体能量比原始音轨低 35dB 以上 → 听觉掩蔽不可闻(纯分离残渣),判定为全片静音


def _track_rms_db(path: Path) -> tuple[float, float]:
    """S01 掩蔽判定所需的音轨能量与时长，属于本管线算法。"""
    import soundfile as sf
    import numpy as np

    data, sr = sf.read(str(path), dtype="float32")
    if data.ndim > 1:
        data = data.mean(axis=1)
    dur = float(len(data)) / float(sr)
    mean_sq = float(np.mean(data ** 2)) if len(data) else 0.0
    db = 10.0 * np.log10(mean_sq + 1e-12)
    return db, dur


class SeparationStep(PipelineStep):
    """S01:提取音轨 → Demucs 拆轨 → 逐轨静音检测。"""

    PROGRESS_START = 0.02
    PROGRESS_END   = 0.20

    def run(self, ctx: StepContext) -> dict[str, Any]:
        video_path: Path = ctx.require("video_path", Path)
        audio_dir: Path = ctx.dirs["audio"]
        sep_dir: Path   = ctx.dirs["separation"]
        audio_dir.mkdir(parents=True, exist_ok=True)
        sep_dir.mkdir(parents=True, exist_ok=True)

        # 1) 提取音轨(stereo 44.1k PCM)
        ctx.update(0.0, "S01 提取音轨")
        audio_path = audio_dir / "audio.wav"
        ctx.call_engine('engines.extract_audio',step='S01',kwargs={
            'input_path':str(video_path),'output_path':str(audio_path)})
        logger.info("S01 提取音轨完成 %s", audio_path.name, layer="PIPELINE")
        if ctx.cancelled:
            return {}

        # 2) 音源分离(Demucs 单段;引擎子进程隔离)
        ctx.update(0.15, "S01 音源分离")
        stems = ctx.call_engine('engines.DemucsEngine',step='S01',kwargs={
            'input_data':str(audio_path),'output_dir':str(sep_dir)})
        vocals_path = Path(stems["vocals"])
        stem_paths: dict[str, Path] = {
            name: Path(path) for name, path in stems.items() if name != "vocals"
        }
        logger.info("S01 音源分离完成 vocals=%s stems=%s",
                    vocals_path.name, list(stem_paths.keys()), layer="PIPELINE")
        if ctx.cancelled:
            return {}

        # 3) 逐轨静音检测(pause_detect:人声走音节路、伴奏走乐句路;伴奏比原声弱 35dB 判全片掩蔽静音)
        ctx.update(0.85, "S01 静音检测")
        mix_db,total_dur=_track_rms_db(audio_path)
        track_silence: dict[str, list[tuple[float, float]]] = {}
        for name, path in stems.items():
            if name != "vocals":
                stem_db,_=_track_rms_db(Path(path))
                if stem_db < mix_db - _STEM_MASK_DB:
                    track_silence[name] = [(0.0, total_dur)]
                    logger.info("S01 静音检测 %-7s → 全片静音(比原混音弱 %.1fdB,掩蔽不可闻)",
                                name, mix_db - stem_db, layer="PIPELINE")
                    continue
            p=ctx.call_engine('engines.detect_pauses',step='S01',kwargs={'path':str(path)})
            sil=[(float(a),float(b)) for a,b in p['syllable' if name=='vocals' else 'phrase']]
            track_silence[name] = sil
            logger.info("S01 静音检测 %-7s → %d 段", name, len(sil), layer="PIPELINE")

        ctx.update(1.0, "S01 完成")
        return {
            "audio_path":    audio_path,
            "vocals_path":   vocals_path,
            "stem_paths":    stem_paths,
            "track_silence": track_silence,
        }
