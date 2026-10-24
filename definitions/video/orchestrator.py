"""视频翻译管线编排器(重写版)。

``BaseTask`` 步骤链:``STEPS`` **声明式**列出步序,``run`` 按序执行、每步经注入的检查点
(``self._ckpt``,存储枢纽支撑)落盘、支持断点续跑、取消即停。步骤间数据走 ``StepDataStore``。

与旧 video_translate/orchestrator 的区别:步序由类属性 ``STEPS`` 声明(而非 run 里逐个手写 +
分支),更易增删改。**无人声直通**:S03 检出零语音单元 → 产空转录 + ``no_speech`` 标志,S06/S07/
S08/S09 据此各自走直通(空对齐计划 / 原视频直出 / 原音轨直出 / 不产字幕),成片=原视频+原音轨+
本地化封面元数据,不配音/不变速/无字幕(见各步 run 开头的空输入分支;纯音乐等其余分流同法)。
下载副作用注入 ``ingest``、检查点注入 ``checkpoints``(本编排器不碰文件系统序列化、不碰他域 impl)。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from atelier_core.core import logger
from domains.pipelines.framework import PipelineStep, StepContext, StepDataStore
from domains.pipelines.framework import BaseTask, RunCtx
from .steps.s00_ingest import IngestStep
from .steps.s01_separation import SeparationStep
from .steps.s02_speaker_tracks import SpeakerTracksStep
from .steps.s03_asr import ASRStep
from .steps.s04_translation import TranslationStep
from .steps.s04b_voice_ref import VoiceRefStep
from .steps.s05_tts import TTSStep
from .steps.s06_alignment import AlignmentStep
from .steps.s07_video import VideoAdjustStep
from .steps.s08_audio import AudioSynthStep
from .steps.s09_subtitle import SubtitleStep
from .steps.s10_mux import MuxStep
from .steps.s11_cover import CoverStep
from .steps.s12_publish_meta import PublishMetadataStep
from .steps.s13_finalize import FinalizeStep

# 管线工作子目录(媒体产物落盘;检查点走注入枢纽、不落文件)
_WORK_DIRS = ("audio", "separation", "speaker", "asr", "tts", "video", "source", "final")


class VideoTask(BaseTask):
    """视频本地化步骤链编排(重写)。在 ``STEPS`` 声明步序;支持检查点断点续跑。

    video_source:    本地视频 Path 或 YouTube URL 字符串。
    target_language: 目标语言短码(如 'zh')。
    output_dir:      工作目录根(媒体产物写 <output_dir>/<子目录>/)。
    ingest:          已配好的采集器(YouTubeIngest);URL 来源必需、本地路径来源可 None。
    checkpoints:     CheckpointStore(枢纽支撑);None=不续跑(纯本地测试)。
    resume:          发现检查点则跳过已完成步骤。
    """

    #: 步骤按序声明(PipelineStep 子类)
    STEPS: list[type[PipelineStep]] = [
        IngestStep,          # S00 采集:URL 源下载(视频+封面+元数据)/ 本地源直通 → video_path
        SeparationStep,      # S01 提取音轨 + Demucs 拆轨 + 逐轨静音检测
        SpeakerTracksStep,   # S02 diar + 重叠分离 + 声纹匹配 → 每说话人一条干净单人轨
        ASRStep,             # S03 话语单元并发 ASR → 每说话人 AudioUnit 连续列(SPEECH/SINGING/GAP)
        TranslationStep,     # S04 逐单元翻译 → SPEECH/SINGING 单元回写 translation(目标语,上下文滑窗)
        VoiceRefStep,        # S04b 声线参考:每说话人从最终有原文的 SPEECH 单元选段拼参考(全频带)→ Speaker.ref_audio
        TTSStep,             # S05 逐句 IndexTTS-2.5 声线克隆合成译文语音(单人轨语气参考)
        AlignmentStep,       # S06 时间轴对齐规划(单一累积 warp)→ 视频/音频/段映射 三份计划
        VideoAdjustStep,     # S07 视频变速(setpts)+ RIFE 兜底 → adjusted_video(无声,=out_total)
        AudioSynthStep,      # S08 多轨音频合成:audio_adjust_plan + stems → final_audio(=out_total)
        SubtitleStep,        # S09 字幕:segment_map → target/source SRT(输出时间轴,零累加)
        MuxStep,             # S10 混流:adjusted_video + final_audio → final_video(成片)
        CoverStep,           # S11 封面:源封面→本地化 4 比例(缺则截帧兜底)
        PublishMetadataStep, # S12 发布元数据:LLM 标题/短标题/简介/标签/章节(平台无差别全集)
        FinalizeStep,        # S13 收尾:压缩主片 + 产原版视频(hevc,双卡并行)
    ]

    STEP_FLAGS = {CoverStep: 'cover_generate'}

    @classmethod
    def describe_steps(cls):
        """按实际执行声明提供步骤元数据，不维护第二份前端步骤表。"""
        return [{'id':step.__name__, 'label':(step.__doc__ or step.__name__).strip().splitlines()[0],
                 'progress_start':step.PROGRESS_START, 'progress_end':step.PROGRESS_END,
                 **({'enabled_by':cls.STEP_FLAGS[step]} if step in cls.STEP_FLAGS else {})}
                for step in cls.STEPS]

    def __init__(
        self,
        video_source: str | Path,
        target_language: str,
        output_dir: Path,
        *,
        resume: bool = True,
        ingest: Any = None,
        checkpoints: Any = None,
        knowledge: Any = None,
        cloud_translator: Any = None,
        domain: str = "",
        singing_detect: bool = True,
        cover_generate: bool = True,
        job_ref: dict | None = None,
    ) -> None:
        self.video_source    = video_source
        self.target_language = target_language
        self.output_dir      = Path(output_dir)
        self.resume          = resume
        self._ingest         = ingest        # 采集器(runner 从 platform_adapters 组装注入)
        self._ckpt           = checkpoints   # CheckpointStore;None=不续跑
        self._knowledge      = knowledge     # KnowledgeStore(S04 术语层 KB);None=仅 C 归一
        self._cloud          = cloud_translator  # CloudTermTranslator(S04 B 路线);None/未配=跳过 B
        self._domain         = str(domain or "").strip()  # 频道领域 slug(S04 术语层按域;空=通用池)
        # 任务身份(job_id/video_url/channel_id/title):供步骤给产出物留"这是哪个任务带来的"痕迹。
        # 术语发现就靠它回溯可疑词条的出处;过去没有,库里一条错译无从查是哪个视频带进来的。
        self._job_ref        = dict(job_ref or {})
        self._singing_detect = bool(singing_detect)        # False=S02 不做唱检,全当 SPEECH 配音
        self._cover_generate = bool(cover_generate)        # False=步骤表里去掉 S11(见 steps())
        # auto_start=False:runner 显式同步调 task.run(ctx),线程管理归 scheduler worker——
        # 漏掉=同进程两线程各跑一遍全管线(与 video_translate/news_digest 同规)。
        super().__init__(auto_start=False)

    # ── 本次任务实际步骤表(按任务开关裁剪)──────────────────────────────────────
    def steps(self) -> list[type[PipelineStep]]:
        """本次执行的步骤表 = ``STEPS`` 声明表按**任务开关**裁剪。开关有三种形状,别混:

        ① **任务级、开跑前就定的"做不做这件事"** → 在这里增删步骤(封面产出关 → 去掉 S11)。
           好处:该步自己不必认识开关(职责单一)、日志/进度里不出现空转的步、检查点不留空壳。
        ② **运行期数据才知道的分流** → 只能步内早退,不能在此判(如 S03 检出零语音 → S06-S09
           各自走直通:开跑前无从得知)。
        ③ **改某步内部规则、而非"做不做"** → 是参数不是步骤(如唱歌检测关 = S02 仍要整轨分段,
           只是不分唱段 → 走 ``singing_detect`` 参数,见 S02)。
        """
        return [step for step in self.STEPS
                if step not in self.STEP_FLAGS or getattr(self, '_'+self.STEP_FLAGS[step])]

    # ── 单步执行(检查点跳过 / 保存)──────────────────────────────────────────────
    def _run_step(self, step: PipelineStep, store: StepDataStore, ctx: RunCtx) -> bool:
        """执行一个步骤,命中检查点则跳过。返回 True=实际执行、False=从检查点恢复。取消时不落检查点。"""
        name = type(step).__name__

        if self.resume and self._ckpt is not None:
            try:
                outputs = self._ckpt.load(name)    # 内部已校验媒体路径存在性,失效返回 None
                if outputs is not None:
                    store.put_many(outputs)
                    logger.info("检查点恢复 %-28s → 跳过", name, layer="TASK")
                    return False
            except Exception as exc:  # noqa: BLE001
                logger.warning("检查点加载失败,重跑 %s err=%s", name, exc, layer="TASK")

        step_ctx = StepContext(store, ctx, step.PROGRESS_START, step.PROGRESS_END)
        outputs = step.run(step_ctx)

        if ctx.cancelled:
            return False
        if outputs:
            store.put_many(outputs)
            if self._ckpt is not None:
                try:
                    self._ckpt.save(name, outputs)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("检查点保存失败 %s err=%s", name, exc, layer="TASK")
        return True

    # ── 主流程 ────────────────────────────────────────────────────────────────
    def run(self, ctx: RunCtx) -> Any:
        dirs: dict[str, Path] = {n: self.output_dir / n for n in _WORK_DIRS}
        for d in dirs.values():
            d.mkdir(parents=True, exist_ok=True)

        store = StepDataStore(dirs=dirs)
        store.put("job_ref",        dict(self._job_ref))   # 任务身份,见 __init__
        store.put("video_source",   str(self.video_source))
        store.put("target_lang",    self.target_language)
        store.put("ingest",         self._ingest)   # S00 采集器(URL 源下载;本地源直通)
        # S04 术语层服务(内存句柄,不落检查点):KB 访问 + 云端术语引擎 + 当前领域
        store.put("knowledge", self._knowledge)
        store.put("cloud_translator", self._cloud)
        store.put("domain", self._domain)
        store.put("singing_detect", self._singing_detect)   # ③ 参数型开关:S02 分段判定读

        ctx.update(progress=0.01, message="视频管线启动")

        for step_cls in self.steps():
            if ctx.cancelled:
                return None
            self._run_step(step_cls(), store, ctx)
        if ctx.cancelled:
            return None

        return self._assemble_result(store,ctx)

    # ── 结果契约 ──────────────────────────────────────────────────────────────
    def _assemble_result(self, store: StepDataStore, ctx: RunCtx) -> dict[str, Any]:
        """汇总 pipeline_summary.outputs。键名对齐旧管线契约:发布链读
        ``scheduler.publish_service.build_content_packet``、前端读 ``web/impl/service``。"""
        keys = ("final_video", "orig_video",
                "target_subtitle", "source_subtitle",              # 配译制版(out 时间轴)
                "orig_target_subtitle", "orig_source_subtitle",    # 配原版 2P(src 时间轴)
                "cover_image", "cover_image_4_3", "cover_image_1_1", "cover_image_3_4",
                "orig_cover", "source_lang", "target_lang",
                "generated_title", "generated_short_title", "generated_description",
                "generated_tags", "generated_chapters")
        def _s(v: Any) -> Any:              # Path→str 归一:result 是要 JSON 落库/出契约的,不能带 Path
            if isinstance(v, Path):
                return str(v)
            if isinstance(v, (list, tuple)):
                return [_s(x) for x in v]
            if isinstance(v, dict):
                return {k: _s(x) for k, x in v.items()}
            return v

        result = {k: _s(store.get(k)) for k in keys if store.get(k) is not None}

        # 前端/展示消费的扁平键(对齐旧契约:web/impl/service 读 video_duration_sec/youtube_title/channel)
        meta = store.get("source_meta") or {}
        fv = store.get("final_video")
        duration = 0.0
        if fv and Path(str(fv)).exists():
            try:
                duration = round(float(ctx.call_engine('engines.probe_media',step='summary',
                    kwargs={'path':str(fv)})['duration']),3)
            except Exception:  # noqa: BLE001
                duration = 0.0
        result.update({
            "video_duration_sec":  duration,
            "youtube_title":       str(meta.get("title") or ""),
            "youtube_channel":     str(meta.get("channel") or meta.get("uploader") or ""),
            "youtube_video_id":    str(meta.get("video_id") or ""),
            "youtube_description": str(meta.get("description") or ""),
            "series":              str(meta.get("series") or ""),   # 源系列 → 发布合集子级 subcollection
        })
        return result
