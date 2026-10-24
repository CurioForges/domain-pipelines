"""S13 收尾:压缩主片 + 产原版视频(平台无差别数据包的两版视频)。

- **主片**:`final_video` 就地 GPU 压缩(hevc_nvenc),更小则替换、否则保留(失败不影响成片)。
  —— 治 S07 近无损 CQ 输出的巨大体积(数 GB → 数百 MB),得到可上传的主片。
- **原版**:源片压到 `final/{id}_orig.mp4` → `orig_video`,供 B站 2P「原版」等(铁律 #7 全集)。
  配 S09 的 `orig_target/orig_source_subtitle`(原时间轴字幕)。

两版都压且 ≥2 卡时各占一卡并发(final→GPU0 / orig→GPU1);否则逐次(单文件走 compress 自身双卡切分)。
平台专属分辨率/码率再编码仍归发布引擎;本步只出合理体积的主片 + 原版。
"""
from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

from atelier_core.core import logger
from domains.pipelines.framework import PipelineStep, StepContext


class FinalizeStep(PipelineStep):
    """S13:压主片(更小则替换)+ 压原版(源片→{id}_orig.mp4);双卡并行。"""

    PROGRESS_START = 0.98
    PROGRESS_END = 1.00

    def run(self, ctx: StepContext) -> dict[str, Any]:
        final_video: Path = ctx.require("final_video", Path)
        src_video = ctx.get("video_path")
        meta = ctx.get("source_meta") or {}
        final_dir = ctx.dirs["final"]
        video_id = (str(meta.get("video_id") or "").strip()
                    or final_dir.parent.name or "output")
        orig_src = Path(src_video) if src_video and Path(src_video).exists() else None

        ctx.update(0.0, "S13 压缩收尾")
        orig_out = self._compress_both(ctx, final_video, orig_src, final_dir, video_id)
        ctx.update(1.0, "S13 完成")

        out: dict[str, Any] = {}
        if orig_out:
            out["orig_video"] = orig_out    # 原版(压缩后)覆盖 S10 落的源片路径
        return out

    @staticmethod
    def _compress_both(ctx: StepContext, final_video: Path, orig_src: Path | None,
                       final_dir: Path, video_id: str) -> Path | None:
        """文件替换与失败策略留在管线；通用编码经消息调用。"""
        tmp=final_video.with_name(final_video.stem + '_cmp.mp4')
        items=[{'source':str(final_video),'output':str(tmp),'progress_key':'s13:final'}]
        dest=final_dir / f"{video_id or 'output'}_orig.mp4"
        if orig_src is not None:
            final_dir.mkdir(parents=True,exist_ok=True)
            items.append({'source':str(orig_src),'output':str(dest),'progress_key':'s13:orig'})
        results=ctx.call_engine('engines.compress_videos',step='S13',kwargs={'items':items})
        if len(results)!=len(items):raise ValueError('压缩批次返回数量不匹配')
        if results[0]['ok']:
            if tmp.exists() and tmp.stat().st_size < final_video.stat().st_size:
                saving=(1-tmp.stat().st_size/final_video.stat().st_size)*100
                tmp.replace(final_video)
                logger.info('S13 主片压缩完成 节省 %.1f%%',saving,layer='PIPELINE')
            else:
                tmp.unlink(missing_ok=True)
                logger.info('S13 主片压后未减小,保留原文件',layer='PIPELINE')
        else:
            with contextlib.suppress(Exception):tmp.unlink(missing_ok=True)
            logger.warning('S13 主片压缩失败,保留原文件 err=%s',results[0]['error'],layer='PIPELINE')
        if orig_src is None:return None
        if results[1]['ok']:
            logger.info('S13 原版压缩完成 %s',dest.name,layer='PIPELINE')
            return dest
        with contextlib.suppress(Exception):dest.unlink(missing_ok=True)
        logger.warning('S13 原版压缩失败 err=%s',results[1]['error'],layer='PIPELINE')
        return None
