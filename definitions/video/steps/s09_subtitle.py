"""S09 字幕:从 segment_map 生成 4 条 SRT(两版视频各配译文/原文)。

时间**只读 segment_map**(零累加漂移):
- **译制版**(final_video,变速后)→ `out_start/out_end`:``target.srt``(译文)+ ``source.srt``(原文)
- **原版**(orig_video,未变速)→ `src_start/src_end`:``target_orig.srt``(译文)+ ``source_orig.srt``(原文)

segment_map 每句同存两条时间轴 + 两种文本,四组合直接派生。原时间轴短句译文窗口偏快(可接受)。
SRT 单元(CJK 断行 / 中文数字规范 / 时长切分)在本管线 units/subtitle.py(自包含,不依赖旧树)。
"""
from __future__ import annotations

from collections import Counter
from typing import Any

from atelier_core.core import logger
from domains.pipelines.framework import PipelineStep, StepContext
from ..units.subtitle import write_srt


class SubtitleStep(PipelineStep):
    """S09:segment_map → target.srt / source.srt(输出时间轴)。"""

    PROGRESS_START = 0.92
    PROGRESS_END = 0.93

    def run(self, ctx: StepContext) -> dict[str, Any]:
        segment_map: list[dict] = ctx.require("segment_map", list)
        target_lang = str(ctx.get("target_lang") or "zh")
        # 源语言码:取 S03 逐轨检测(source_langs={track: iso_code})的主导语言。为空则原文字幕轨的
        # lan 会被 B 站 -400 拒——这里定死,并回传给发布链。
        codes = [str(c).strip() for c in (ctx.get("source_langs") or {}).values() if str(c or "").strip()]
        source_lang = Counter(codes).most_common(1)[0][0] if codes else ""

        if not segment_map:              # 无人声直通:无对齐段 → 不产字幕(无人声视频本就无字幕可出)
            logger.info("S09 无对齐段(无人声)→ 不产字幕", layer="PIPELINE")
            return {}

        final_dir = ctx.dirs["final"]
        final_dir.mkdir(parents=True, exist_ok=True)

        ctx.update(0.0, "S09 字幕")
        # 译制版(变速后 out 时间轴):译文 + 原文,配 final_video
        target_srt = final_dir / "target.srt"
        source_srt = final_dir / "source.srt"
        write_srt(target_srt, segment_map, text_key="translation",
                  start_key="out_start", end_key="out_end", lang=target_lang, mark_key="is_singing")
        write_srt(source_srt, segment_map, text_key="asr_text",
                  start_key="out_start", end_key="out_end", lang=source_lang, mark_key="is_singing")
        # 原版(未变速 src 时间轴):原文 + 译文,配 orig_video(fansub 式:原声+字幕)
        source_orig_srt = final_dir / "source_orig.srt"
        target_orig_srt = final_dir / "target_orig.srt"
        write_srt(source_orig_srt, segment_map, text_key="asr_text",
                  start_key="src_start", end_key="src_end", lang=source_lang, mark_key="is_singing")
        write_srt(target_orig_srt, segment_map, text_key="translation",
                  start_key="src_start", end_key="src_end", lang=target_lang, mark_key="is_singing")

        logger.info("S09 字幕完成 译制版(译/原@out)+ 原版(原/译@src)共 4 条 段=%d",
                    len(segment_map), layer="PIPELINE")
        ctx.update(1.0, "S09 完成")
        # 键名对齐 scheduler.publish_service.build_content_packet 契约:
        # 译制版=target/source_subtitle;原版(2P)=orig_target/orig_source_subtitle。
        # source_lang 一并回传:发布链据此给原文字幕轨定 lan(不再空 lan 被 B 站 -400 拒)。
        return {"target_subtitle": target_srt, "source_subtitle": source_srt,
                "orig_target_subtitle": target_orig_srt, "orig_source_subtitle": source_orig_srt,
                "source_lang": source_lang}
