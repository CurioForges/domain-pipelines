# task 域移除：目标、改造清单与验收

日期：2026-10-25。范围：本地 Rust Kernel 开发变体 `atelier-reel-solo-kernel`，HTTP 8790。

## 目标

正式移除 task 进程域。scheduler 管任务生命周期与发布，pipelines 管执行、全局单槽、步骤检查点和审计；所有跨域通信及持久读写使用 Kernel SDK。不保留旧 task 兼容、迁移归档、临时切换入口或业务来源白名单。

原有管线发现、引擎能力筛选、动态注册/撤销、声明版本语义、PipelineStep 继承、步骤算法与顺序、引擎调用和步骤内部并发保持不变。

## 改造清单

| 范围 | 已完成改造 |
| --- | --- |
| task / 启动 | 删除 domains/task 正式目录与 kernel_boot.json 的装配项；源码和 Git 元数据有实施前备份。 |
| scheduler 执行 | create/submit→pipelines.validate；执行直接 send pipelines.<task_type>，wait_result 后按实际 message_id 校验结果信封；finally 释放等待结果。 |
| scheduler 收尾 | 取消直接 pipelines.cancel；超时和关闭时取消并等待原执行终态；删除直接 cleanup(reason=deleted)；成功持久化后确认 cleanup(reason=succeeded,execution_id)。 |
| 进度 | pipelines→scheduler.progress，保留 active/attempt/消息身份检查。 |
| 查询 | 仅读取 pipelines 审计，删除旧 task 审计/日报设置读取；列表一次批量读取，按 job_id/attempt 聚合。日报排产参数由 pipeline_params 显式传递。 |
| 管线宿主 | 删除处理器来源白名单及取消与原来源绑定；声明推送对象取自实际注册的 pipeline_registry_update 处理器，重放请求不限制来源。 |
| 检查点 | 删除旧多行记录迁移/归档及旧视图解码，只接受当前单任务单记录格式；保留 SHA-256、有效前缀恢复、首失效后缀截断、产物验证和成功确认清理。 |
| daemons | 删除处理器来源名单，保留载荷/版本/状态检查。 |
| engines / publishers | 由归属会话清理处理器来源及取消来源限制；保留模型算法、参数、文件引用、状态、身份、幂等及互斥规则。 |
| Web | 由前端会话改为 pipelines.inspect(view=job,job_id,step_name?)，保留 runs/checkpoints 形状；清除旧接口引用与来源限制，修正初始加载状态测试和 SSR localStorage 假设。 |
| 项目说明 | AGENTS、README、域 README 与现行消息契约同步；历史迁移文档标明历史身份。 |
| 开发运行库 | 用户明确无需保留运行数据，已停止准确的本地 Kernel 后删除本项目旧开发库与日志缓冲，重新创建；未保留迁移代码，未删除 owner 锁文件、模型或视频资产。 |

## 验收标准与结果

| 标准 | 结果 |
| --- | --- |
| 正式目录、配置及路由无 task | 通过；七域均 Active/ready，task.* 路由为空。 |
| 正式业务调用无旧 task 依赖/数据兼容 | 通过源码扫描及专用回归；没有 task_kernel_runs、task_job_checkpoints、task_digest_settings、checkpoint_migrations 的运行读取/迁移分支。 |
| 业务处理器不设置来源名单 | 各归属域完成，保留参数、状态、attempt、执行身份、版本及幂等校验。 |
| 多管线全局单槽，实际工作结束后才释放 | 回归通过，包括不同管线类型、排队取消、重复取消、超时/关闭排空。 |
| 动态注册与原业务保持 | 8 个注册/声明决策方法及引擎调用 AST 不变，31 个视频保护文件哈希不变；consumer_ready 去除来源准入另有回归。 |
| 测试与内核检查 | Python 46/46；Web 44/44；引擎定向7项、发布域定向4项由归属会话通过。Web 构建通过；Kernel M1–M7 为0违规。 |
| 真实任务取消保留与重启恢复 | 通过；首次保存 S00/S01，cancel 收口后保留；重启 pipelines 后 attempt=2 从 S02 续跑，两步保存时间不变，未再次调用 Demucs。 |
| 成功终态与清理 | 通过；scheduler succeeded，待清理意图为 null，检查点为0，两次审计分别 cancelled/succeeded，source_domain 均 scheduler。 |
| 成片及下游读取 | 通过；实际成片15.800秒，FFmpeg完整解码成功；结果摘要可用、视频Range为206、中文字幕为WEBVTT。 |
| 排队与删除 | 真实管线运行期间第二任务保持queued，可取消删除；坏源任务显式失败后可删除，管线审计保留。 |

## 本地实例与证据

- 新 Kernel PID：1522973；启动命令为 runtime/atelier-kernel --headless --config ./kernel_boot.json。
- 真实任务：26c13f85-a9b7-4814-80b8-e65953b25eaf，英译中，发布关闭，封面关闭。
- 成片：data/jobs/26c13f85-a9b7-4814-80b8-e65953b25eaf/final/final.mp4。
- 证据：tmp/no-task-8790/，包含 acceptance.json、submission.json、before-cancel.json、cancelled.json、resumed.json、completed.json、timeline.jsonl、assembly-final.json、result.json、ffprobe.json、python-tests.txt、web-tests.txt、constitution.txt、queued-cancel-delete.json、failure-delete.json、final-logs.json、final-snapshot.json。
- 源码备份：tmp/task-removal-backup-path.txt 指向 tmp/backups/remove-task-20261025T030317Z；只备份源码与Git元数据，没有保存旧开发数据库。

## 验收边界

本轮实际执行 video_translate，未做封面生成或对外发布；跨类型互斥由回归覆盖。保留原算法，内容和视听质量未做人工验收。ASR仍提示2.7秒漏转候选；声线参考出现原有语速筛选回退告警，均未据此改动保护步骤。坏源失败日志属于主动验证，不是成功任务故障。

本次源码按仓库提交到GitHub；配套版本与七域装配源文件见 deployment/reel-solo-kernel/ASSEMBLY.md。未同步生产，既有无关改动保留在原工作区。
