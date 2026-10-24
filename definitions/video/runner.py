"""真实视频 runner：本域步骤、检查点与知识库，跨域只发消息。"""
import json
from pathlib import Path

from domains.pipelines.framework import CheckpointStore
from domains.pipelines.execution import PipelineCancelled
from .knowledge_store import KnowledgeStore
from .orchestrator import VideoTask


def run(data,ctx):
    """执行完整 video_translate，返回原 scheduler 结果字段与 summary 路径。"""
    job=dict(data['row'])
    job_id=str(data['job_id'])
    if job_id in {'.','..'} or Path(job_id).name!=job_id:
        raise ValueError('非法 job_id')
    output_dir=Path('data/jobs')/job_id
    params=dict(job.get('pipeline_params') or {})
    knowledge=KnowledgeStore(ctx.sdk,ctx.wait)
    task=VideoTask(video_source=str(job['video_url']),target_language=job.get('target_lang') or 'zh',
        output_dir=output_dir,checkpoints=CheckpointStore(ctx.sdk,job_id,ctx.wait),knowledge=knowledge,
        domain=knowledge.channel_domain(str(job.get('channel_id') or '')),
        singing_detect=bool(params.get('singing_detect',True)),cover_generate=bool(params.get('cover_generate',True)),
        job_ref={'job_id':job_id,'video_url':str(job.get('video_url') or ''),
                 'channel_id':str(job.get('channel_id') or '')})
    result=task.run(ctx)
    if ctx.cancelled or result is None:raise PipelineCancelled('视频管线已取消')
    summary=output_dir/'pipeline_summary.json'
    summary.write_text(json.dumps({'outputs':result},ensure_ascii=False,indent=1),encoding='utf-8')
    return {'video_duration_sec':result.get('video_duration_sec',0)}


_CREATE_SPEC = [
    {"name": "video_url", "label": "视频源", "type": "text", "required": True,
     "help": "YouTube URL(S00 自动下载)或本地视频路径(如 data/jobs/<id>/source/x.mp4)"},
    # 目标语言 = 端到端**完全可用**交集(翻译∩S05路由∩IndexTTS文本规范化):zh/en/ja/es。
    # 去掉 ko(IndexTTS 无 ko 文本规范化,配音质量不保、且 _target_lang_code 未映射→会回落 zh);
    # es 加入(IndexTTS 走 nemo 规范化,可用)。ar 半可用(无规范化)暂不暴露。
    {"name": "target_lang", "label": "目标语言", "type": "select", "default": "zh",
     "options": [{"value": "zh", "label": "简体中文"}, {"value": "en", "label": "English"},
                 {"value": "ja", "label": "日本語"}, {"value": "es", "label": "Español"}]},
    {"name": "publish_targets", "label": "发布目标", "type": "publish_targets",
     "help": "勾选发布账号;留空=只做本地化不发布"},
    # 发布合集(非顶层 → 落 pipeline_params["collection"];create_job 显式带则不回落频道名)。
    # 手动任务无频道来源,故留空即无合集(不像自动任务会回落频道名);子级由源视频 series 自动带。
    {"name": "collection", "label": "发布合集", "type": "text",
     "help": "选填:发到该合集(留空=不设);子级自动取视频所属系列"},
    # 每任务开关(非 JobRequested 顶层字段 → 落 pipeline_params;runner 读)
    {"name": "singing_detect", "label": "唱歌检测", "type": "bool", "default": True,
     "help": "开=检测唱段并原声直通;关=全部当说话配音"},
    {"name": "cover_generate", "label": "封面产出", "type": "bool", "default": True,
     "help": "开=产出封面;关=不产封面(跳过 S11)"},
]
