"""S12 发布元数据:LLM 从转录 + 源元数据生成 标题/短标题/简介/标签/章节。

**平台无差别**(铁律 #7):只产内容全集(长标题≤80 覆盖长视频平台 + 短钩子标题≤16 覆盖短视频
平台 + 简介 + 标签 + 章节),各平台裁剪由发布引擎自取。**不做视频压缩/转码**(发布引擎的活)。

输入:speaker_tracks(经 flatten_units_to_sentences 取逐 pair 句,译文优先)、source_meta(S00 源标题/
简介/上传者)、segment_map(章节使用成片 out 时间轴)、final_video(算时长)、target_lang。输出:generated_title / generated_short_title / generated_description /
generated_tags / generated_chapters。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from atelier_core.core import logger
from domains.pipelines.framework import PipelineStep, StepContext
from ..units.asr_units import flatten_units_to_sentences

_SYSTEM = (
    "You ARE the creator of this video, writing its own publishing copy (title, description, "
    "tags) in your own first-person voice, presenting your video to your own audience — "
    "NOT an outside reviewer summarizing someone else's video. "
    "Output ONLY the exact field requested — no preamble, no summary, no explanations, no "
    "markdown. Never start with phrases like 'Here is' or '以下是'. Just output the field value directly."
)
_DESC_BANNED_RE = re.compile(r"抽奖|赢取|礼包")


def _generate(ctx: StepContext, **kwargs) -> str:
    return ctx.call_engine('engines.LLMGeneralEngine', step='S12', kwargs=kwargs)


class PublishMetadataStep(PipelineStep):
    """S12:标题/短标题/简介/标签/章节(平台无差别全集)。"""

    PROGRESS_START = 0.97
    PROGRESS_END = 0.98

    def run(self, ctx: StepContext) -> dict[str, Any]:
        sentences: list[dict] = flatten_units_to_sentences(ctx.require("speaker_tracks", dict))
        # 码→语言名(如 "en"→"English"):元数据 prompt 用名更明确(与翻译引擎同一映射源)
        target_lang = ctx.call_engine("engines.language_name", step="S12", kwargs={"code":ctx.get("target_lang") or "简体中文"})
        meta: dict = ctx.get("source_meta") or {}
        src_title = str(meta.get("title") or "")
        src_uploader = str(meta.get("channel") or meta.get("uploader") or "")
        src_desc = str(meta.get("description") or "")
        final_video = ctx.get("final_video")

        ctx.update(0.0, "S12 发布元数据")
        duration = 0.0
        if final_video and Path(str(final_video)).exists():
            try:
                duration = ctx.call_engine("engines.probe_media", step="S12", kwargs={"path":str(final_video)})["duration"]
            except Exception:  # noqa: BLE001
                duration = 0.0

        lines = self._transcript_lines(sentences, int_time=False)
        m = (self._gen_metadata(ctx, lines, target_lang, src_title, src_uploader, src_desc)
             if lines else self._gen_metadata_notranscript(ctx, target_lang, src_title, src_uploader, src_desc))
        chapter_sentences = self._chapter_sentences(ctx.require('segment_map', list))
        chapters = self._gen_chapters(ctx, chapter_sentences, target_lang, duration) if lines else []

        logger.info("S12 发布元数据完成 title_len=%d tags=%d chapters=%d",
                    len(m["title"]), len(m["tags"]), len(chapters), layer="PIPELINE")
        ctx.update(1.0, "S12 完成")
        return {
            "generated_title":       m["title"],
            "generated_short_title": m.get("short_title") or "",
            "generated_description": m["description"],
            "generated_tags":        m["tags"],
            "generated_chapters":    chapters,
        }

    @staticmethod
    def _chapter_sentences(segment_map: list[dict]) -> list[dict]:
        """章节用于译制成片，与字幕共用最终映射；不得重新累积原片时间。"""
        return [{'start':segment['out_start'], 'end':segment['out_end'],
                 'translation':segment.get('translation') or '',
                 'text':segment.get('asr_text') or ''} for segment in segment_map]

    # ── 转录行 ────────────────────────────────────────────────────────────────
    @staticmethod
    def _transcript_lines(sentences: list[dict], *, int_time: bool) -> list[str]:
        lines: list[str] = []
        for s in sentences:
            text = (s.get("translation") or "").strip() or (s.get("text") or "").strip()
            if not text:
                continue
            start = float(s.get("start") or 0.0)
            lines.append(f"[{int(start) if int_time else f'{start:.2f}'}] {text}")
        return lines

    @staticmethod
    def _lang_rule(target_lang: str) -> str:
        return (f"Write entirely in {target_lang}. If the target language is Chinese, use "
                "Simplified Chinese. Output ONLY the requested content — no labels, no markdown.")

    # ── 标题/简介/标签 ──────────────────────────────────────────────────────────
    def _gen_metadata(self, ctx: StepContext, lines: list[str], target_lang: str,
                      src_title: str, src_uploader: str, src_desc: str) -> dict:
        block = "Transcript:\n" + "\n".join(lines)
        suffix = f" @{src_uploader.strip()}" if src_uploader.strip() else ""
        title_max = 80 - len(suffix)      # 长标题上限=长视频平台全集(80),短标题另出
        rule = self._lang_rule(target_lang)
        title = short_title = description = ""
        tags: list[str] = []
        try:
            title = _generate(ctx, system=_SYSTEM, prompt=(
                f"{rule}\nOriginal title for reference (may be another language): {src_title}\n"
                f"Write a concise video title, max {title_max} characters. "
                "If the original title contains episode/part markers (EP1, E01, Part 2, #12, "
                "第一集, 上集, Season 2), preserve them exactly. Output only the title.\n\n{}"
                .format(block))).strip() + suffix
            # 平台名保持语言中立(不列纯中文平台名——否则会把输出语言带偏);16 字符上限
            # 按物理字符数,各语言统一(小红书 20/视频号 ~16 这类最紧平台的尺),不放宽;
            # 结尾再钉一次目标语言(近因),防被内容带跑。
            short_title = _generate(ctx, system=_SYSTEM, prompt=(
                f"{rule}\nWrite a punchy hook title for short-video / vertical platforms, "
                "max 16 characters. Capture the single most attention-grabbing point. "
                "No @mentions, no episode markers, no trailing punctuation. "
                f"Output only the title, written entirely in {target_lang}.\n\n"
                f"Reference (full title): {title}\n{block}"
            )).strip()
            desc_ref = (f"\n\nOriginal description:\n{src_desc.strip()[:1000]}"
                        if src_desc.strip() else "")
            description = _generate(ctx, system=_SYSTEM, prompt=(
                f"{rule}\nWrite the description in YOUR OWN first-person voice as the creator "
                "introducing this video to your audience (用第一人称,自然可用 我/我们/你). "
                "Do NOT write as an outside observer and do NOT refer to it as 'the video' — "
                "禁止'这个视频/该视频/本视频/本片(展示了/介绍了/讲述了)…'这类旁观口吻;"
                "以拍这条视频的人的身份直接开讲. 2–4 sentences, max 500 characters. "
                "Do NOT include any commercial or promotional language — no giveaways (抽奖), "
                "win-prizes (赢取), gift packs (礼包). "
                f"Output only the description text.{desc_ref}\n\n{block}")).strip()
            if _DESC_BANNED_RE.search(description):
                description = _generate(ctx, system=_SYSTEM, prompt=(
                    f"{rule}\nThe following description contains promotional language. Rewrite it "
                    "keeping your first-person creator voice (不要变成旁观描述), removing "
                    "prizes/draws/gift packs. 2–4 sentences, max 500 chars. Output only the "
                    f"rewritten text.\n\n{description}")).strip()
            raw = _generate(ctx, system=_SYSTEM, prompt=(
                f"{rule}\nWrite up to 10 short keyword tags for this video. No spaces within a "
                "tag. One tag per line, nothing else — no numbers, no dashes, no punctuation.\n\n"
                f"Description:\n{description}\n\n{block}"))
            # 全集上限 10(各平台最大梯队:B站/小红书 10;抖音/视频号 5 由发布引擎各自裁剪)。
            # prompt 软约束 + 硬截断双保险(显式上限不靠模型自觉)。
            tags = [t2 for t in raw.splitlines()
                    if (t2 := re.sub(r"^[\d\-\*\.\、\s]+", "", t).strip())][:10]
        except Exception as exc:  # noqa: BLE001
            logger.warning("S12 元数据 LLM 失败 err=%s", exc, layer="PIPELINE")
        return {"title": title, "short_title": short_title, "description": description, "tags": tags}

    def _gen_metadata_notranscript(self, ctx: StepContext, target_lang: str, src_title: str,
                                   src_uploader: str, src_desc: str) -> dict:
        """无转录(无人声视频):直接翻译源标题/简介。"""
        suffix = f" @{src_uploader.strip()}" if src_uploader.strip() else ""
        title_max = 80 - len(suffix)
        rule = self._lang_rule(target_lang)
        title = short_title = description = ""
        try:
            title = _generate(ctx, system=_SYSTEM, prompt=(
                f"{rule}\nTranslate and adapt this video title to {target_lang}, max {title_max} "
                f"characters. Preserve episode/part markers exactly. Output only the title.\n\n"
                f"Title: {src_title}")).strip() + suffix
            short_title = _generate(ctx, system=_SYSTEM, prompt=(
                f"{rule}\nWrite a punchy hook title for short-video / vertical platforms, "
                "max 16 characters. No @mentions, no episode markers, no trailing punctuation. "
                f"Output only the title, written entirely in {target_lang}.\n\nFull title: {title}"
            )).strip()
            if src_desc.strip():
                description = _generate(ctx, system=_SYSTEM, prompt=(
                    f"{rule}\nTranslate and adapt this description to 2–4 sentences, max 500 "
                    "characters, keeping the creator's first-person voice (保持作者第一人称、"
                    "不要转成'该视频…'旁观描述). Content only, no promotional language.\n\n"
                    f"Description: {src_desc.strip()[:1000]}")).strip()
        except Exception as exc:  # noqa: BLE001
            logger.warning("S12 无转录元数据失败 err=%s", exc, layer="PIPELINE")
        return {"title": title, "short_title": short_title, "description": description, "tags": []}

    # ── 章节 ──────────────────────────────────────────────────────────────────
    def _gen_chapters(self, ctx: StepContext, sentences: list[dict], target_lang: str,
                      duration: float) -> list[dict]:
        """LLM 切分章节(≤10);视频 <180s 不出章节。返回 [{content,start_second,end_second}]。"""
        raw = ""
        lines = self._transcript_lines(sentences, int_time=True)
        if not lines or duration < 180:
            return []
        if len(lines) > 60:
            step = len(lines) / 60
            lines = [lines[round(i * step)] for i in range(60)]
        block = "Transcript:\n" + "\n".join(lines)
        if len(block) > 4000:
            block = block[:4000] + "\n..."
        total = int(duration)
        try:
            raw = _generate(ctx, system=(
                "You are a video chapter marker assistant. Output ONLY the requested content — "
                "no preamble, no explanation, no markdown."), prompt=(
                f"Write chapter titles in {target_lang} (Simplified Chinese if Chinese).\n"
                f"Video duration: {total} seconds.\nIdentify up to 10 distinct topic sections.\n"
                'Output ONLY a JSON array: [{"start": <int_seconds>, "title": "<text>"}, ...]\n'
                "Rules: start is integer seconds; first entry start=0; title max 20 chars; "
                f"no duplicate timestamps; JSON array only.\n\n{block}"), num_predict=2000)
        except Exception as exc:  # noqa: BLE001
            logger.warning("S12 章节 LLM 失败 err=%s", exc, layer="PIPELINE")
            return []

        arr = self._safe_json_array(raw)
        chapters: list[dict] = []
        seen: set[int] = set()
        for item in sorted((x for x in arr if isinstance(x, dict)),
                           key=lambda x: int(x.get("start", 0) or 0)):
            try:
                sec = int(item.get("start", -1))
            except (ValueError, TypeError):
                continue
            title = str(item.get("title") or "").strip()
            if sec < 0 or sec >= total or sec in seen or not title:
                continue
            seen.add(sec)
            chapters.append({"content": title[:20], "start_second": sec})
        chapters.sort(key=lambda c: c["start_second"])
        for i, c in enumerate(chapters):     # 回填 end_second(下一章起点/片尾)
            c["end_second"] = chapters[i + 1]["start_second"] if i + 1 < len(chapters) else total
        return chapters

    @staticmethod
    def _safe_json_array(text: str) -> list:
        text = text.strip()
        for candidate in (text, text[text.find("["): text.rfind("]") + 1] if "[" in text else ""):
            try:
                obj = json.loads(candidate)
                if isinstance(obj, list):
                    return obj
            except Exception:  # noqa: BLE001
                continue
        return []
