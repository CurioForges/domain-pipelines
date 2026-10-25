# 管线域当前实施状态

截至2026-10-25，task 域已正式移除。当前目标、完整改造清单、验收标准和证据见 [task-domain-removal.md](task-domain-removal.md)。

- scheduler 与 pipelines 直接通信，Web 直接读 pipelines.inspect。
- pipelines 负责全局串行、通用 PipelineStep 执行、SHA-256 有效前缀恢复、检查点持久化与执行审计。
- scheduler 持久化成功终态后确认检查点清理，失败取消保留；超时和关闭等待执行收尾。
- 不保留旧 task 审计读取、旧检查点迁移或临时切换代码；内部处理器没有业务来源白名单。
- 动态注册/撤销、引擎能力筛选与版本语义保留，31个视频业务保护文件不变。
- Python 46项、Web 44项通过；引擎/发布域定向测试通过，Web构建与内核宪法检查通过。
- 本地8790无task真实任务成功，取消→重启→续跑复用及成功清理通过，成片15.800秒可完整解码。

此前v0.4实施和首次8790验证属于历史阶段，保留其文档与Git记录；本页及task-domain-removal.md描述当前正式结构。本轮源码按仓库提交推送，配套版本见 deployment/reel-solo-kernel/ASSEMBLY.md；未同步生产。
