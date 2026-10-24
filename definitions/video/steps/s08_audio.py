"""S08 多轨音频合成:执行 S06 的 audio_adjust_plan → 单条 final_audio。

读 audio_adjust_plan(voice + bgm)+ stem_paths(合成 BGM)+ vocals_path(响度对齐基准),
在 out_total 画布上摆位混音(见 units/audio_render;契约原文 docs/s06_downstream_contract §2 为旧 Architecture
单体遗留文档,未随本仓迁移)。纯 CPU/ffmpeg。
另把配音 / 伴奏两路能量分布 ``energy.json`` 放进 final/(结果弹窗画能量分布图,纯展示)。
"""
from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from atelier_core.core import logger
from domains.pipelines.framework import PipelineStep, StepContext
from ..units.audio_render import render_audio


class AudioSynthStep(PipelineStep):
    """S08:audio_adjust_plan + stems → final_audio(= out_total,与变速视频等长)。"""

    PROGRESS_START = 0.89
    PROGRESS_END = 0.92

    def run(self, ctx: StepContext) -> dict[str, Any]:
        audio_plan: dict = ctx.require("audio_adjust_plan", dict)
        video_plan: list = ctx.require("video_adjust_plan", list)
        stem_paths: dict = ctx.get("stem_paths") or {}
        vocals_path = ctx.get("vocals_path")

        if not video_plan:               # 无人声直通:无变速计划 → 原完整音轨直出(不配音/不混 BGM)
            audio_path = ctx.require("audio_path", Path)
            logger.info("S08 无变速计划(无人声)→ 原音轨直出 %s", Path(audio_path).name, layer="PIPELINE")
            return {"final_audio": Path(audio_path)}

        out_total = sum(float(r["out_dur"]) for r in video_plan)
        ctx.update(0.0, "S08 音频合成")
        final_audio = render_audio(   # 汇总日志由 render_audio 单元发,此处不重复
            audio_plan, stem_paths, out_total,
            ctx.dirs["audio"] / "synth",
            fit_audio=lambda source,output,target_dur: ctx.call_engine('engines.fit_audio_duration',step='S08',
                kwargs={'source':str(source),'output':str(output),'target_dur':target_dur}),
            mix_stems=lambda stems,output: ctx.call_engine('engines.mix_stems',step='S08',
                kwargs={'stems':[str(p) for p in stems],'output':str(output)}),
            measure_loudness=lambda path: ctx.call_engine('engines.measure_loudness',step='S08',
                kwargs={'path':str(path)}),
            vocals_path=vocals_path,
        )
        energy = final_audio.parent / "energy.json"         # 能量分布图数据(结果弹窗用)放进 final/,与字幕同处
        if energy.is_file():
            ctx.dirs["final"].mkdir(parents=True, exist_ok=True)
            shutil.copyfile(energy, ctx.dirs["final"] / "energy.json")
        ctx.update(1.0, "S08 完成")
        return {"final_audio": final_audio}
