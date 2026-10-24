"""S10 混流:变速视频 + 合成音频 → 成片 final_video。

把 S07 的 ``adjusted_video``(无声,=out_total)与 S08 的 ``final_audio``(=out_total)混流成
一条 mp4(H.264 + AAC)。二者等长 → 天然对齐。字幕(S09)**不烧进画面**——按平台无差别数据包纪律
(铁律 #7)作为独立轨/文件随发布数据包走,由发布引擎各平台自取(软字幕/硬烧)。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from atelier_core.core import logger
from domains.pipelines.framework import PipelineStep, StepContext


class MuxStep(PipelineStep):
    """S10:adjusted_video + final_audio → final_video(发布链取件)。"""

    PROGRESS_START = 0.93
    PROGRESS_END = 0.95

    def run(self, ctx: StepContext) -> dict[str, Any]:
        video: Path = ctx.require("adjusted_video", Path)
        audio: Path = ctx.require("final_audio", Path)
        final_dir = ctx.dirs["final"]
        final_dir.mkdir(parents=True, exist_ok=True)

        ctx.update(0.0, "S10 混流")
        final_video = final_dir / "final.mp4"
        v = ctx.call_engine('engines.probe_media', step='S10', kwargs={'path': str(video)})['duration']
        ctx.call_engine('engines.mux_media', step='S10', kwargs={
            'video_path': str(video), 'audio_path': str(audio), 'output_path': str(final_video),
            'progress_key': 's10:mux', 'progress_total': v})
        a = ctx.call_engine('engines.probe_media', step='S10', kwargs={'path': str(audio)})['duration']
        logger.info("S10 混流完成 视频=%.2fs 音频=%.2fs 漂移=%+.3fs → %s",
                    v, a, v - a, final_video.name, layer="PIPELINE")
        ctx.update(1.0, "S10 完成")
        return {"final_video": final_video, "orig_video": ctx.get("video_path")}
