# atelier-pipeline-video

**Atelier 管线:视频本地化/配音** —— YouTube/本地视频 → 分离/识别/翻译/配音/字幕/封面 → 多平台发布(S00–S13)。

作 git 子模块挂进变体的 **`src/pipelines/video`**([atelier-task](http://debian.lan:3257/Carnation/atelier-task) 框架按"目录即路由"发现聚合)。

## 插件契约(plugin.py)
- **SUBSCRIBES**:`web/kb/*`(知识库术语增删改)→ task 框架聚合进 header
- **TABLES**(schema.py):`task_glossary_terms`
- **register(ctx)**:注册 `video_translate` task_type + init YouTube 采集门面 + 构造知识库服务 → 返回 on_kb_* handlers
- plugin.py / schema.py **import-轻**;重物(steps→engines)在 register()/runner 懒 import

## 导入约定
- 内核:绝对 `from atelier_core.core import …`
- 框架 SDK:`from ..task.sdk import PipelineStep, StepContext, StepDataStore, CheckpointStore, BaseTask, RunCtx`
- 兄弟域/引擎:相对 `from ..engines import …` / `from ..scheduler import registry` / `from ..platform_adapters import …`

## 必带组件(共存闭包)
- **task**(框架)、**scheduler**(registry 插座)、**engines**(推理)、**platform_adapters**(YouTube 采集)

## 说话人算法模块(units)
- `units/overlap_stitch.py` 重叠区续接、`units/speaker_attribution.py` 声纹归属:用途、调用方式、依赖引擎、验证基线与已知限制见
  [docs/speaker_modules.md](docs/speaker_modules.md);方案与用户逐条定的原则见 [docs/speaker_attribution_plan.md](docs/speaker_attribution_plan.md)。
- `units/asr_feed.py` S02 → S03 的送识别方式:说话人连续段 <5s 单独成单元、单独识别;≥5s 拼成一条(静音缩到 0.5s、
  原轴相接处不插),在拼接音频上 SHAS 语义拆分成单元(映射回原轴),S03 从拼接音频里逐单元切片识别,词映射回原时间轴。
