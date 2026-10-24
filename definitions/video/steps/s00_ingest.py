"""S00 采集:URL 源经 ingest 一体化下载(视频 + 封面 + 元数据);本地文件源直通。

- **URL 源**:``ingest.ingest(url, source_dir)`` → (meta, video, cover),一次拿齐三件套;
  元数据(标题/简介/标签)存 ``source_meta`` 供 S12 发布元数据翻译,源封面存 ``orig_cover`` 兜底。
- **本地文件源**:直接落 ``video_path``(无元数据)。

下载昂贵 → 本步走检查点:``video_path`` 落盘校验存在性,续跑不重下。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from atelier_core.core import logger
from domains.pipelines.framework import PipelineStep, StepContext


class IngestStep(PipelineStep):
    """S00:采集/下载 → video_path(+ 源封面/元数据)。"""

    PROGRESS_START = 0.0
    PROGRESS_END = 0.02

    def _normalize(self, ctx: StepContext, video: Path, source_dir: Path) -> Path:
        """把 10-bit/HDR 源归一化成 8-bit SDR(下游 h264_nvenc 全链安全,见 FfmpegTools 说明)。
        已是 8-bit SDR 则原样返回、零转码。"""
        result = ctx.call_engine('engines.normalize_video', step='S00', kwargs={
            'input_path': str(video), 'output_path': str(source_dir / f'{video.stem}.sdr.mp4')})
        norm = Path(result['path'])
        if norm != video:
            logger.info("S00 源为 10-bit/HDR → 已归一化 8-bit SDR %s", norm.name, layer="PIPELINE")
        return norm

    def run(self, ctx: StepContext) -> dict[str, Any]:
        source = str(ctx.get("video_source") or "").strip()
        src = Path(source)
        if src.exists():                                  # 本地文件源:直通(仍需归一化,本地也可能 10-bit/HDR)
            logger.info("S00 本地源直通 %s", src.name, layer="PIPELINE")
            video = self._normalize(ctx, src, ctx.dirs["source"])
            return {"video_path": video, "orig_video": video, "source_meta": {}}

        if not source.startswith(('https://', 'http://')):
            raise ValueError(f'S00:来源不是有效本地文件或 URL: {source!r}')
        ctx.update(0.0, "S00 采集下载")
        result = ctx.call_engine('engines.ingest_video', step='S00', kwargs={
            'url': source, 'output_dir': str(ctx.dirs['source'])})
        video, cover, meta_dict = result['video'], result['cover'], result['metadata']
        logger.info("S00 采集完成 %s title=%s cover=%s",
                    Path(video).name, str(meta_dict.get("title", ""))[:30], bool(cover),
                    layer="PIPELINE")
        video = self._normalize(ctx, Path(video), ctx.dirs["source"])
        ctx.update(1.0, "S00 完成")
        out: dict[str, Any] = {"video_path": video, "orig_video": video,
                               "source_meta": meta_dict}
        if cover:
            out["orig_cover"] = Path(cover)
        return out
