"""视频翻译的原生管线声明；所有步骤在本域执行，跨域通过内核消息。"""
from .runner import run as execute, _CREATE_SPEC
from .orchestrator import VideoTask

REQUIRED_ENGINES=(
    'DemucsEngine','ImageGenEngine','IndexTTSEngine','LLMGeneralEngine','LangIdEngine',
    'Nemotron3DiarizationEngine','OverlapDetectEngine','RifeEngine','SileroVadEngine',
    'SingingDetectEngine','SpeakerEmbeddingEngine','SpeechSegmentEngine',
    'SpeechSeparationEngine','SplitPredictorEngine','TranslationEngine','WhisperEngine',
    'compress_videos','concat_audio','concat_videos','detect_pauses','extract_audio',
    'extract_audio_segment','extract_video_slice','fit_audio_duration','image_tool',
    'ingest_video','language_name','measure_loudness','mix_stems','mux_media',
    'normalize_video','probe_media','retime_video_batch','score_audio_span',
    'split_support','term_capabilities','translate_terms','voice_ref_metrics',
)

DEFINITION={'id':'video_translate','label':'视频翻译','dedup_by_video_url':True,
            'required_engines':REQUIRED_ENGINES,
            'create_spec':_CREATE_SPEC,'steps':VideoTask.describe_steps()}


def validate_params(params):
    values=dict(params)
    for key in ('singing_detect','cover_generate'):
        if key in values and not isinstance(values[key],bool):
            raise ValueError(f'{key} 必须为布尔值')
        values.setdefault(key,True)
    return values


def run(data,ctx):
    """完整视频本地化：采集、分轨、识别、翻译、配音、对齐、封面与成片；域内串行并支持检查点。"""
    return execute(data,ctx)


def register_handlers(sdk):
    """本管线的术语维护能力由所属域注册，不依赖 task 插件或共享对象。"""
    from .kb_service import VideoKbService
    service=VideoKbService(sdk)
    for name in ('add','edit','remove','clear'):
        sdk.handler('video_term_'+name)(getattr(service,name))
