# 本地 8790 真实任务验收

日期：2026-10-25。任务：`a22a276c-7549-449c-a683-dabbe17b02ca`。

## 实际环境与输入

- 仅连接 `http://127.0.0.1:8790`，开始时没有 running/queued 任务。
- 通过内核 Supervisor 加载本地 pipelines/task/scheduler 配套代码；media 原先未运行，本轮启动。engines、web 与内核宿主保持运行。
- 采用既有真实视频的独立副本 `tmp/real-task-8790/input.mp4`，源长 19.021 秒，英译中。
- 实际运行 video_translate 原有选中步骤，`singing_detect=true`、`cover_generate=false`、`publish_to_platform=false`、`publish_targets=[]`。未对外发布，未涉及生产。
- 真实调用 Demucs、说话人/重叠检测、Whisper large-v3、Qwen 翻译、IndexTTS-2.5、RIFE 及元数据模型；没有替身步骤或模拟推理。原步骤内部批量与双卡执行保留。

## 验收结果

| 项目 | 实际证据 |
| --- | --- |
| 步骤检查点 | 首次运行 S00/S01 后有两个完成步骤，共用唯一 record_id。 |
| 取消保留 | 正式 cancel 接口收口为 cancelled，两步检查点保留，第一次执行审计为 cancelled。 |
| 持久化恢复 | 取消收口后重启 pipelines 进程；正式 retry 使同一 job 进入 attempt=2。 |
| 连续前缀复用 | S00/S01 的 completed_at 未变；第二次执行未调用 Demucs，从 S02 继续。 |
| 真实完整执行 | 第二次执行完成全部选中步骤，scheduler 与 pipelines 审计均 succeeded。 |
| 成功清理 | 完成后检查点为 0、checkpoint_cleanup_pending 为 null；两次执行审计继续存在。 |
| 成片 | HEVC 320×240 + AAC 44.1kHz，视频 15.600 秒、音频 15.580 秒；FFmpeg 完整解码无错误。 |
| 下游访问 | 结果接口返回 summary_available=true；视频 Range 返回 HTTP 206/64 字节；中文字幕接口返回 WEBVTT。 |
| 原业务与注册 | 31 个保护文件哈希及原注册方法回归通过，具体步骤算法未改。 |
| 回归 | 42 项测试通过；Rust Kernel 宪法检查 M1–M7 为 0 违规。 |

## 真实联调发现并修正

1. scheduler 的查询仍读旧 task 审计，导致新任务成功后 output=null。现通过 Kernel SDK StorageQuery 读取 pipelines_execution_runs，按当前 attempt 选择最新执行；仅无新审计的历史任务读取旧记录。
2. 逐任务补查审计使 44 个任务的列表约 5.32 秒，超过 Web 固定 5 秒。列表改为批量读取新旧两份审计后聚合，完整含任务详情快照实测 HTTP 200、约 0.68 秒。两份审计各自达到 10000 条窗口时显式失败，不截断冒充完整结果。

上述源码涉及 scheduler/domain.py、README.md 和 tests/test_execution_view.py；均已本地加载，并随下述 scheduler 配套分支提交推送。域执行保持串行；列表批量读不改变任务执行并发。

## GitHub 配套交付

- task：`NomadAnget/atelier-task`，分支 `kernel-checkpoint-refactor`，提交 `cb7d6d1004b1fe42eebd48c009fec6883fa0e554`。
- scheduler：`NomadAnget/atelier-scheduler`，分支 `kernel-checkpoint-refactor`，提交 `7ea0c8d46535ea504208ed38bd2d3acb601c4ed5`。
- 两个分支均先保存实施前已有的原生 Kernel 迁移基线，再以独立提交记录本次检查点/联调修改；其业务文件与本地验收版本一致。本地两域原有未提交状态保持，不将其工作区切到新分支。
- 旧 master 保持不变；新分支中的旧 GitHub/Forgejo 自动化原样归档到 docs/legacy-ci，不触发旧变体更新。仅推送源码与验收文档，不上传视频、模型、数据库或运行密钥。

## 边界与告警

- 本次没有覆盖封面生成和对外发布，也只有一种实际可注册的管线；不同管线类型竞争同一槽位由相关回归覆盖，不将其称为本次多类型真实任务验收。
- ASR 日志提示 `VOICE_00 [0.6-18.4] 有声无词 2.7s` 漏转候选；不是本轮检查点失败，也未据此改动原步骤算法。内容准确性和视听质量尚未人工验收。
- 首次主动取消产生的引擎 KeyboardInterrupt 日志对应取消请求。

## 可复核产物

- 成片：`data/jobs/a22a276c-7549-449c-a683-dabbe17b02ca/final/final.mp4`
- 输出摘要：同任务目录 `pipeline_summary.json`
- 证据目录：`tmp/real-task-8790/`，包括 acceptance.json、before-cancel.json、cancelled.json、resumed.json、completed.json、timeline.jsonl、result.json、ffprobe.json、media-headers.txt、subtitles.vtt、final-logs.json、final-assembly.json、regression.txt、constitution.txt。
