"""S07 视频变速 + RIFE 兜底:执行 S06 的 video_adjust_plan → 无声变速视频 adjusted_video。

逐段把源视频切片、retime 到 out_dur:
- ``rife_factor≈1``(绝大多数,含 gap/纯 f_v 变速)→ **setpts** 变速(便宜,不动 GPU RIFE);
- ``rife_factor≠1``(极少数极端段)→ **RIFE** AI 插帧/抽帧(兜底视觉补偿)。
两分支均输出 CFR@源fps → concat 精确。**无音轨、不混流**(混流交 S10)。

对齐纪律:按**全局帧网格**钉每段目标帧数 = round(累计out时长×fps) − round(前一段累计out时长×fps)
(纯数学、每段独立可并行,∑ 恒等 round(out_total×fps)),配 ``-frames:v`` 强制精确帧 → ±1 帧量化永不
累积(全片残差 ≤1 帧),与 S08 音频(采样级)天然对齐。

**亚帧段拦截**:切片 <2 帧时 RIFE 无 (f0,f1) 可插(引擎会在 pair 预计算处 IndexError)→ 跳过引擎,
复用同一条补帧路(tpad 克隆末帧到精确 tf 帧),帧数契约与下游对齐不受影响。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from atelier_core.core import logger
from domains.pipelines.framework import PipelineStep, StepContext

_RIFE_EPS = 0.02   # |rife_factor-1| <此 视为无需 RIFE,走 setpts 便宜路径


class VideoAdjustStep(PipelineStep):
    """S07:video_adjust_plan → adjusted_video(无声,= out_total,CFR@源fps)。"""

    PROGRESS_START = 0.84
    PROGRESS_END = 0.89

    @staticmethod
    def _parse_fps(value: str | None) -> float:
        """ffprobe r_frame_rate(如 30000/1001)→ float;失败回退 30。"""
        if not value:
            return 30.0
        try:
            if "/" in value:
                num, den = value.split("/", 1)
                den_f = float(den)
                return float(num) / den_f if den_f > 0 else 30.0
            v = float(value)
            return v if v > 0 else 30.0
        except Exception:  # noqa: BLE001
            return 30.0

    @staticmethod
    def _seg_frames(ctx: StepContext, path: Path, fps: float, fallback: int) -> int:
        """片段实际帧数(nb_frames 优先,缺失时 duration×fps 估算)。"""
        metadata=ctx.call_engine('engines.probe_media',step='S07',kwargs={'path':str(path)})
        v = metadata['video_stream']
        nb = int(v.get("nb_frames", 0) or 0)
        if nb > 0:
            return nb
        dur = metadata['duration']
        return max(1, round(dur * fps)) if dur > 0 else fallback

    def run(self, ctx: StepContext) -> dict[str, Any]:
        plan: list[dict] = ctx.require("video_adjust_plan", list)
        video_path: Path = ctx.require("video_path", Path)

        if not plan:                     # 无人声直通:无变速计划 → 原视频即成片视频(不 setpts/RIFE)
            logger.info("S07 无变速计划(无人声)→ 原视频直出", layer="PIPELINE")
            return {"adjusted_video": video_path}

        video_dir = ctx.dirs["video"]
        segs_dir = video_dir / "segs"
        segs_dir.mkdir(parents=True, exist_ok=True)

        ctx.update(0.0, "S07 视频变速")
        n = len(plan)
        metadata=ctx.call_engine('engines.probe_media',step='S07',kwargs={'path':str(video_path)})
        fps = self._parse_fps(metadata['video_stream'].get("r_frame_rate"))

        # 纯数学帧网格(每段独立,可并行):目标帧数锚定累计,∑=round(out_total×fps) 恒等(telescoping);
        # 配 -frames:v 强制每段精确帧数 → 零累积漂移,无需旧的"顺序实测推进"。
        specs: list[tuple[int, dict, int, float]] = []   # (idx, seg, target_frames, target_dur)
        cum_out = 0.0
        prev_cf = 0
        for i, seg in enumerate(plan):
            cum_out += float(seg["out_dur"])
            cf = round(cum_out * fps)
            tf = max(1, cf - prev_cf)
            prev_cf = cf
            specs.append((i, seg, tf, tf / fps))

        seg_paths: list[Path | None] = [None] * n
        done = 0

        def _bump() -> None:
            nonlocal done
            done += 1
            ctx.update(0.05 + 0.85 * done / n, f"S07 视频变速 {done}/{n}")
            logger.progress(f"S07 视频变速 {done}/{n}", layer="PIPELINE",  # ● LIVE 总进度条(带 frac)
                            key="s07:retime", frac=done / n)

        # ① setpts 段(rife≈1,绝大多数):并行 nvenc 编码,-frames:v 精确帧
        setpts = [s for s in specs if abs(float(s[1]["rife_factor"]) - 1.0) < _RIFE_EPS]
        rife = [s for s in specs if abs(float(s[1]["rife_factor"]) - 1.0) >= _RIFE_EPS]

        if setpts:
            segments=[]
            for i,seg,tf,td in setpts:
                segments.append({'index':i,'source':str(video_path),'output':str(segs_dir/f'{i:04d}.mp4'),
                    'span':[float(seg['src_start']),float(seg['src_end'])],
                    'speed':max(float(seg['src_end'])-float(seg['src_start']),1e-6)/td,'fps':fps,'frames':tf})
            results=ctx.call_engine('engines.retime_video_batch',step='S07',kwargs={'segments':segments})
            if len(results)!=len(setpts):raise ValueError('视频变速返回数量不匹配')
            for (i,seg,tf,td),result in zip(setpts,results):
                if ctx.cancelled:
                    return {}
                seg_paths[i]=Path(result['path'])
                _bump()

        # ② RIFE 段(rife≠1,极少):引擎内部已多卡并行;插帧后 -frames:v 强制精确帧(免漂移)
        # **亚帧段拦截**:切片 <2 帧时 RIFE 没有 (f0,f1) 可插,引擎必炸(rife.py:441 IndexError,
        # 生产实录 job=4db599eb 段#161 源跨度 0.0333s)→ 跳过引擎,直接交给下面的补帧路——
        # tpad 克隆末帧到精确 tf 帧,下游契约(S08 音频/S09 字幕/S10 混流)分毫不变,画面=定格。
        rife_short = 0
        prepared, inference = [], []
        for i, seg, tf, td in rife:
            if ctx.cancelled:
                return {}
            out = segs_dir / f"{i:04d}.mp4"
            raw = segs_dir / f"{i:04d}_raw.mp4"
            rife_out = segs_dir / f"{i:04d}_rife.mp4"
            ctx.call_engine('engines.extract_video_slice',step='S07',kwargs={
                'source':str(video_path),'output':str(raw),
                'span':[float(seg['src_start']),float(seg['src_end'])],'reencode':True})
            if self._seg_frames(ctx,raw, fps, 0) >= 2:      # 正常段 → RIFE 插帧
                inference.append({'kwargs': {'input_path':str(raw),'output_path':str(rife_out),'target_duration':td}})
                src = rife_out
            else:                                        # 亚帧段 → 拦截,免载免推理
                rife_short += 1
                src = raw
                logger.info("S07 亚帧切片(<2帧)跳过 RIFE → 直接补足到 tf=%d 段#%d",
                            tf, i, layer="PIPELINE")
            prepared.append((i, tf, out, raw, src))
        if inference:
            results = ctx.call_engine('engines.RifeEngine',step='S07',batch=inference)
            if len(results) != len(inference):
                raise ValueError('RIFE 批量结果数量不匹配')
        for i, tf, out, raw, src in prepared:
            if ctx.cancelled:
                return {}
            if self._seg_frames(ctx,src, fps, tf) == tf:     # 已精确 → 直接用
                src.replace(out)
            else:                                        # 否则重编码到精确帧(tpad 克隆末帧)
                metadata=ctx.call_engine('engines.probe_media',step='S07',kwargs={'path':str(src)})
                ctx.call_engine('engines.retime_video_batch',step='S07',kwargs={'segments':[{
                    'source':str(src),'output':str(out),'span':[0.0,metadata['duration']],
                    'speed':1.0,'fps':fps,'frames':tf}]})
                if src != raw:
                    src.unlink(missing_ok=True)
            raw.unlink(missing_ok=True)
            seg_paths[i] = out
            _bump()

        if ctx.cancelled:
            return {}
        rife_used = len(rife) - rife_short   # 真正跑 RIFE 推理的段数(其余=亚帧拦截)
        logger.progress("", layer="PIPELINE", key="s07:retime", done=True)   # 收口 live 卡

        # 拼接(stream copy,段间 CFR@fps 一致;按索引原序)
        ctx.update(0.92, "S07 视频拼接")
        if any(p is None for p in seg_paths):
            raise RuntimeError(f"S07 有段未产出:{[i for i, p in enumerate(seg_paths) if p is None]}")
        concat_list = video_dir / "concat.txt"
        concat_list.write_text("\n".join(f"file '{p.resolve()}'" for p in seg_paths),  # type: ignore[union-attr]
                               encoding="utf-8")
        adjusted = video_dir / "adjusted.mp4"
        ctx.call_engine('engines.concat_videos',step='S07',kwargs={
            'concat_list_path':str(concat_list),'output_path':str(adjusted),
            'progress_key':f's07:concat:{video_path.stem}','progress_total':cum_out})

        v_dur = ctx.call_engine('engines.probe_media',step='S07',kwargs={'path':str(adjusted)})['duration']
        logger.info("S07 视频变速完成 段=%d RIFE兜底=%d(引擎=%d 亚帧拦截=%d) fps=%.3f 时长=%.2fs(目标%.2fs)",
                    n, len(rife), rife_used, rife_short, fps, v_dur, cum_out, layer="PIPELINE")
        ctx.update(1.0, "S07 完成")
        return {"adjusted_video": adjusted}
