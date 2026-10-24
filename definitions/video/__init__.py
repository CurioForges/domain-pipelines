"""视频翻译管线 —— YouTube/本地视频 → 分离/识别/翻译/配音/字幕/封面 → 多平台发布。

属于 pipelines 独立域，步骤顺序在 orchestrator.VideoTask.STEPS 声明。
本包保持轻量；实际执行器完成迁移前不注册为可用管线处理器。
"""
