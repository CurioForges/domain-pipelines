"""S11 封面:源封面(S00 已下)→ 本地化 4 比例封面;无源封面则截帧兜底。

本步骤**自带完整编排**,不依赖 ``engines/media/cover.py``(那套 FireRed 旧链已不用):

  ① **拟标题**:VLM 读源封面文字 + 27b 结合简介 → 主/副/辅中文标题
  ② **抹字**:源封面 → 干净底(单图,整批共用)
  ③ **写排版**:VLM **看着干净底** → 一段具体排版描述(位置/占比/样式)
  ④ **排版出图**:干净底 + 排版描述 → 4 比例成品(一次编码、逐画幅去噪)

全部 GPU 出图走 [[ImageGenEngine]](Qwen-Image-2.1 + 6 步 turbo),共两次调用(② 与 ④)。

**为何 ② 必须独立一步**(实测):字形错误的触发条件是「条件图里有已渲染文字」且「提示词
是短版」二者合取。抹字去掉前者后,同一条提示词在 6 个种子上错字 0/6;不抹字则 11 次错 8。
干净底整批共用,成本仅 +1 次去噪/批。

**为何 ③ 要让模型看图写**(实测):此前给的是「超大最醒目、干净克制、留白充足、有设计感」
这类抽象形容词,版面决定权全留给模型 —— 结果构图完全被种子支配(同一种子下不同提示词
版面几乎一模一样,提示词推不动),且「留白充足」会被按字面画成白色块。而官方给的优秀案例
(建筑图板)通篇是**方位 + 占比 + 元素形态 + 确切文字**,几乎没有品质形容词。只有看见画面
才知道哪块空、主体在哪、什么颜色压得住,这是纯文本提示词做不到的。

优先用 S00 下好的 ``orig_cover``(真源封面,可本地化);缺则从 ``final_video`` 截帧(仅兜底、不本地化)。
"""
from __future__ import annotations

import base64
import io
import json
import random
import re
from pathlib import Path
from typing import Any

from atelier_core.core import logger

from domains.pipelines.framework import PipelineStep, StepContext
from ..units.asr_units import flatten_units_to_sentences

# (画幅键, (W, H) 发布用标准尺寸, 文件名后缀);并集覆盖各平台最佳封面,发布侧自取
_RATIOS: list[tuple[str, tuple[int, int], str]] = [
    ("16:9", (1280, 720), ""),
    ("4:3", (960, 720), "_4_3"),
    ("1:1", (720, 720), "_1_1"),
    ("3:4", (540, 720), "_3_4"),
]
_RATIO_LABELS = {"16:9": "横版 16:9", "4:3": "横版 4:3", "1:1": "正方形 1:1", "3:4": "竖版 3:4"}
# 看图调用(读原封面文字、看干净底写排版)不指定模型:LLMGeneralEngine 自读 engines_settings 的
# vision_model(前端「通用/视觉模型」)。曾在此写死 gemma4:12b 并显式传入,设置页改了也不生效。
# **不固定种子**。实测:出图尺寸固定时,同一种子的初始噪声张量完全相同,故种子级的构图倾向
# 会跨提示词、跨任务稳定保持 —— 曾把 seed 写死成 101,结果**每个任务的 16:9 封面都是小字**;
# 同一张底图、同一段排版描述(都写着「占画面宽度约四成」)换成别的种子即是大字带底板,
# 5 个种子里只有 101 是小字。固定种子等于把某一次抽签的结果钉死给所有任务。
# 可复现性不值得用这个代价换:我们要的是输出正确,排查靠日志与产物而非复跑同一张。

# 抹字指令:只讲去字与保真,不提任何排版——排版是后面的事。
_ERASE = ("移除画面中所有文字与字母,只保留画面本身;"
          "画面其余内容、构图与颜色完全保持不变。")

# 实测**不得出现**在排版描述里的两类句子,既用于约束 VLM,也用于产出后过滤:
#   · 约束句「与画布边缘保留明显安全边距 / 完整落在画幅内」—— 6 个种子全部渲出错字;
#   · 画幅重构句「将画面重新排布构图为 X 画幅」—— 画幅由引擎直接按目标尺寸生成,该句是净损失;
#   · 「留白」—— 会被按字面画成白色块(与配色描述同现时尤甚)。
_BANNED = ("安全边距", "完整落在画幅内", "重新排布构图", "留白")


def _title_prompt(cover_text: str, visual: str, context: str) -> str:
    """27b 拟标题的指令。

    原文案由 VLM 读出(不用 OCR:OCR 对含 UI/代码的封面只读出碎片,实测
    「MEMORY 0.00AF READ ER M #5: (, ) PUSH」vs VLM 的完整句)。
    **画面风格必须一并给**:只给文案+简介时,模型会把外语专名硬音译
    (Шоурилы → 「秀里拉」),给了画面语境后才会意译。
    """
    return (
        "你是视频封面文案策划。据以下信息为**中文封面**拟定标题文案:\n"
        f"- 原封面文字:{cover_text or '(无)'}\n"
        f"- 原封面画面:{visual or '(无)'}\n"
        f"- 视频信息:{context.strip()[:1000] or '(无)'}\n\n"
        "注意:原封面文字里的外语专名要**意译成中文读者看得懂的说法**,不要音译。\n"
        "产出(贴合视频主题、吸睛、口语化、避免生硬直译):\n"
        "main=主标题(最核心最吸睛,≤8字);sub=副标题(补充说明,≤10字,可空);"
        "aux=辅助文本(点缀/标签/系列号等,≤6字,可空)。\n"
        '只输出 JSON,不要解释:{"main":"..","sub":"..","aux":".."}'
    )


def _layout_prompt(title: dict[str, str], visual: str, context: str, ratio_label: str) -> str:
    """让 VLM **结合视频内容 + 源封面设计这张封面**,并把设计写成具体描述。

    **框定为「设计」而非「放置」**:先前写成「观察底图→找空位放字」,产出是被动避让式版面
    (老实绕开所有既有元素、纯白细体无任何强化),像 PPT 内页而不是封面。底图是**可利用的
    视觉素材与风格参照**,不是不可触碰的约束 —— 可以压在其上、可以加色块斜切条强化版面。

    输出形式照搬官方优秀案例(建筑图板):方位 + 占比 + 元素形态 + 确切文字,零品质形容词。
    """
    texts = [f"主标题「{title['main']}」"]
    if title.get("sub"):
        texts.append(f"副标题「{title['sub']}」")
    if title.get("aux"):
        texts.append(f"辅助文本「{title['aux']}」")
    lines = "\n".join(f"  · {t}" for t in texts)
    return (
        "你是视频封面设计师。现在要为一条视频设计**中文封面**。\n\n"
        f"【视频讲什么】{context.strip()[:500] or '(无)'}\n"
        f"【原封面画面】{visual or '(见下图)'}\n"
        f"【目标画幅】{ratio_label}\n"
        f"【必须出现的文字,逐字照抄不得改写或增删】\n{lines}\n\n"
        "下图是这条视频的原封面**抹掉文字后的底图**。它是你的**素材与风格参照**:"
        "画面元素、主色、质感都可以利用,也可以在其上叠加色块与图形来组织版面 —— "
        "它不是不能碰的背景。\n\n"
        "请**设计**这张封面:让人一眼看懂视频讲什么、并且想点开。然后把你的设计写成一段"
        "**具体描述**,供绘图模型照着画。\n\n"
        "写法(关键,照此形式):只写「某个位置 有 某段文字/某个元素,多大,什么样子」,"
        "像在描述一张**已经做好的成品**:\n"
        "  · 位置具体到画面分区:左上角 / 上方居中 / 下方偏右 / 底部横贯 等;\n"
        "  · 大小写成占画幅的比例:占画幅宽度约七成 / 字号约为主标题的三分之一;\n"
        "  · **主标题必须指定至少一种强化手段**并给出颜色:粗描边 / 投影 / 色块底条 / 撞色高亮;\n"
        "  · 可加简单图形组织版面(斜切色条、细线分隔、角标),说明其位置与颜色;\n"
        "  · 说明画面主体在哪、如何与文字共存(压住、避开或半遮)。\n\n"
        "**禁止**写入(会让绘图模型渲出错字或做无用重构):\n"
        "  · 任何「保留安全边距」「完整落在画幅内」之类的约束句;\n"
        "  · 任何「重新排布构图为某画幅」之类的画幅重构句;\n"
        "  · 「醒目」「有设计感」「干净克制」「留白充足」这类抽象形容词"
        "(其中「留白」会被直接画成白色块)。\n\n"
        "只输出那段设计描述本身,180–300 字,不要解释、不要分点、不要前后缀。"
    )


def _b64(img: Any) -> str:
    """PIL/路径 → JPEG base64(喂多模态模型)。"""
    from PIL import Image
    im = img if hasattr(img, "mode") else Image.open(img)
    buf = io.BytesIO()
    im.convert("RGB").save(buf, "JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _generate(ctx: StepContext, **kwargs):
    return ctx.call_engine('engines.LLMGeneralEngine',step='S11',kwargs=kwargs)


def _image_tool(ctx: StepContext,operation,source,output,**options):
    return ctx.call_engine('engines.image_tool',step='S11',kwargs={
        'operation':operation,'source':str(source),'output':str(output),**options})


def _image_generate(ctx: StepContext, **kwargs):
    images=[]
    for i,image in enumerate(kwargs.get('images',[])):
        if hasattr(image,'save'):
            path=ctx.dirs['final']/f'_image_input_{i}.png'
            image.save(path)
            images.append(str(path))
        else:images.append(str(image))
    try:
        return ctx.call_engine('engines.ImageGenEngine',step='S11',kwargs={**kwargs,'images':images})
    finally:
        for i,image in enumerate(kwargs.get('images',[])):
            if hasattr(image,'save'):(ctx.dirs['final']/f'_image_input_{i}.png').unlink(missing_ok=True)


def _read_cover(ctx: StepContext, cover: Any) -> tuple[str, str]:
    """一次 VLM 调用同时拿「图上文字」与「画面风格」(两者都要,合并省一次往返)。

    不用 PaddleOCR 读文字:实测对含 UI/代码的封面,OCR 只读出碎片
    (`MEMORY 0.00AF READ ER M #5: (, ) PUSH`),而 VLM 给的是完整句
    (`Разборы #5: Шоурилы (Монтаж, микродетали) ... PUSH THE LIMITS`)。
    """
    text = style = ""
    try:
        b = _b64(cover)
        text = str(_generate(ctx, 
            prompt="只输出这张封面上出现的文字,原样照抄,不要翻译不要解释;没有文字就输出空。",
            images=[b]) or "").strip()[:200]
        style = str(_generate(ctx, 
            prompt="用一两句话描述这张封面的视觉风格:主色调、整体氛围、主体是什么、"
                   "装饰繁简程度。**只描述视觉,不要读其中的文字**。",
            images=[b]) or "").strip()[:300]
    except Exception as exc:  # noqa: BLE001
        logger.warning("S11 读原封面失败,标题与排版将仅据视频信息生成 err=%s", exc, layer="PIPELINE")
    return text, style


def _plan_title(ctx: StepContext, cover_text: str, visual: str, context: str) -> dict[str, str]:
    """27b 拟主/副/辅标题。失败退化为可用值,不中断封面产出。"""
    title = {"main": "", "sub": "", "aux": ""}
    out = ""
    try:
        out = str(_generate(ctx, prompt=_title_prompt(cover_text, visual, context)) or "")
        m = re.search(r"\{.*\}", out, re.S)
        d = json.loads(m.group(0)) if m else {}
        title = {k: str(d.get(k, "") or "").strip() for k in ("main", "sub", "aux")}
    except Exception as exc:  # noqa: BLE001
        logger.warning("S11 标题生成失败 err=%s", exc, layer="PIPELINE")
    if not title["main"]:                       # 主标题是硬需求,退化到原封面文字
        title["main"] = cover_text[:12] or "精彩内容"
    logger.info("S11 标题 原文案=%s → 主=%s 副=%s 辅=%s", cover_text[:40],
                title["main"], title["sub"], title["aux"], layer="PIPELINE")
    return title


def _plan_layout(ctx: StepContext, plate: Any, title: dict[str, str], visual: str, context: str,
                 ratio_label: str) -> str:
    """VLM 看干净底 → 具体排版描述。失败或产出含禁用句时返回空,调用方回退固定模板。"""
    out = ""
    try:
        out = str(_generate(ctx, prompt=_layout_prompt(title, visual, context, ratio_label),
                            images=[_b64(plate)]) or "").strip()
    except Exception as exc:  # noqa: BLE001
        logger.warning("S11 排版描述生成失败,回退固定模板 err=%s", exc, layer="PIPELINE")
        return ""
    out = re.sub(r"^```[a-zA-Z]*\n?|```$", "", out).strip()
    hit = [w for w in _BANNED if w in out]
    if hit:
        # 不做删改:那会破坏句子结构、产出半截话。整段丢弃回退固定模板,并记下命中词以便调提示词。
        logger.warning("S11 排版描述命中禁用词 %s → 丢弃,回退固定模板", hit, layer="PIPELINE")
        return ""
    if not (60 <= len(out) <= 500):
        logger.warning("S11 排版描述长度异常(%d 字)→ 丢弃,回退固定模板", len(out), layer="PIPELINE")
        return ""
    logger.info("S11 排版描述(%d 字)%s", len(out), out[:100], layer="PIPELINE")
    return out


def _fallback_prompt(title: dict[str, str]) -> str:
    """回退模板 = 实测定稿的 A1,**逐字不改**(6 个种子错字 0/6,所有变体中唯一做到)。

    仅在 VLM 写排版失败/被过滤时使用。被实测否决、不得加回的句子见 ``_BANNED``。
    """
    parts = [f"主标题「{title['main']}」"]
    if title.get("sub"):
        parts.append(f"副标题「{title['sub']}」")
    if title.get("aux"):
        parts.append(f"辅助文本「{title['aux']}」")
    return ("为这张封面设计中文标题排版——" + ",".join(parts) + ";"
            "主标题超大最醒目、主次层次分明,版面干净克制、留白充足;"
            "少量色块或描边突出主标题;画面主体保持其原本颜色;"
            "每处文字与所在背景形成强烈对比、清晰可读"
            "(浅背景配深色字、深背景配浅色字,或给文字加对比色底块/描边);"
            "文字清晰锐利、笔画完整、易读。")


class CoverStep(PipelineStep):
    """S11:源封面 → 本地化 4 比例封面(缺源封面则截帧兜底)。"""

    PROGRESS_START = 0.95
    PROGRESS_END = 0.98

    def run(self, ctx: StepContext) -> dict[str, Any]:
        final_dir = ctx.dirs["final"]
        final_dir.mkdir(parents=True, exist_ok=True)
        orig_cover = ctx.get("orig_cover")                 # S00 下好的源封面(真封面)
        final_video = ctx.get("final_video") or ctx.get("adjusted_video")

        ctx.update(0.0, "S11 封面")
        cover_path = final_dir / "cover.jpg"
        cover_image: Path | None = None
        localizable = False

        if orig_cover and Path(orig_cover).exists():        # 有真源封面 → 统一 JPEG,可本地化
            _image_tool(ctx,'convert',orig_cover,cover_path)
            cover_image, localizable = cover_path, True
        elif final_video and Path(final_video).exists():    # 兜底:截帧(不本地化)
            try:
                dur = ctx.call_engine('engines.probe_media',step='S11',kwargs={'path':str(final_video)})['duration']
                _image_tool(ctx,'screenshot',final_video,cover_path,
                                       seek=max(0.0, min(dur * 0.15, dur - 0.3)))
                cover_image = cover_path
            except Exception as exc:  # noqa: BLE001
                logger.warning("S11 封面截帧失败 err=%s", exc, layer="PIPELINE")

        ratio_outputs: dict[str, Path] = {}
        if cover_image is not None and localizable:

            meta = ctx.get("source_meta") or {}
            asr = " ".join(str(s.get("text") or "")
                           for s in flatten_units_to_sentences(ctx.get("speaker_tracks") or {})).strip()
            cover_ctx = (f"标题:{str(meta.get('title') or '')}\n"
                         f"简介:{str(meta.get('description') or '')}\n口播:{asr}").strip()

            ctx.update(0.1, "S11 读封面")
            cover_text, visual = _read_cover(ctx, cover_image)
            ctx.update(0.2, "S11 拟标题")
            title = _plan_title(ctx, cover_text, visual, cover_ctx)
            layout = ""                                     # VLM 排版描述;失败则留空走回退模板

            ctx.update(0.3, "S11 抹字")                 # ② 抹字:整批共用一张干净底
            plate = _image_generate(ctx, prompt=_ERASE, images=[cover_image], ratios=["16:9"],
                              seed=random.randrange(2**31))["images"]["16:9"]
            ctx.update(0.5, "S11 写排版")               # ③ 看干净底写具体排版(失败回退模板)
            layout = _plan_layout(ctx, plate, title, visual, cover_ctx, _RATIO_LABELS["16:9"])
            prompt = layout or _fallback_prompt(title)
            ctx.update(0.6, "S11 排版")                 # ④ 一次编码、逐画幅去噪
            res = _image_generate(ctx, prompt=prompt, images=[plate],
                            ratios=[k for k, _wh, _sfx in _RATIOS],
                            seed=random.randrange(2**31))

            for key, (w, h), suffix in _RATIOS:
                img=res['images'].get(key)
                if img is None:continue
                raw=final_dir/f'_cover_{key.replace(":","_")}.png'
                img.save(raw)
                outp=(final_dir/f'cover{suffix}.jpg') if suffix else cover_path
                try:_image_tool(ctx,'export',raw,outp,width=w,height=h)
                finally:raw.unlink(missing_ok=True)
                ratio_outputs[key]=outp
            cover_image = ratio_outputs.get("16:9", cover_image)
            logger.info("S11 封面本地化完成 标题=%s 排版=%s outputs=%s", title["main"],
                        "VLM" if layout else "回退模板",
                        {k: p.name for k, p in ratio_outputs.items()}, layer="PIPELINE")

        elif cover_image is not None:                       # 兜底直通:截帧无可本地化源 → 居中裁切
            import shutil
            src_cover = final_dir / "_cover_src.jpg"        # 定住不可变源:16:9 输出=cover.jpg(同名),
            shutil.copy(str(cover_image), str(src_cover))   #   若直接原地裁会污染后续比例的源
            for key, (w, h), suffix in _RATIOS:
                outp = (final_dir / f"cover{suffix}.jpg") if suffix else cover_path
                _image_tool(ctx,'crop',src_cover,outp,width=w,height=h)
                ratio_outputs[key] = outp
            src_cover.unlink(missing_ok=True)
            cover_image = ratio_outputs.get("16:9", cover_image)
            logger.info("S11 封面直通裁切(截帧兜底,无可本地化源)→ 比例=%s",
                        list(ratio_outputs), layer="PIPELINE")

        ctx.update(1.0, "S11 完成")
        out: dict[str, Any] = {}
        if cover_image:
            out["cover_image"] = Path(cover_image)          # 主封面(16:9)
        for ratio_key, field in (("4:3", "cover_image_4_3"), ("1:1", "cover_image_1_1"),
                                 ("3:4", "cover_image_3_4")):
            p = ratio_outputs.get(ratio_key)
            if p and p.exists():
                out[field] = p
        return out
