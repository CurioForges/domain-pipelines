# 管线域重构实施记录

依据：`checkpoint-refactor-plan.md` v0.4；代码位于本地 Atelier Kernel 变体。

## 已实现

- 保留多管线发现、动态注册/撤销、引擎能力过滤及快照版本行为，全部管线共用一个真实执行槽。
- 通用 StepExecutor 负责顺序运行 PipelineStep、类源码与有效输入 SHA-256、连续恢复有效前缀、首次失效时先持久截断旧后缀，再运行并保存新记录。
- 每个 job_id 只有一条运行检查点；结构化输出保留原始字典顺序和类型，文件引用验证内容；持久操作全部经 Kernel SDK。
- 新执行审计、取消及 attempt 事实、中断对账和检查点视图归 pipelines；task 保留原入口、声明消费与旧审计读取。
- scheduler 原子保存 succeeded 与待清理意图后确认清理；失败取消保留，旧确认不能删除新执行检查点，清理失败独立重试。
- 视频独立 GitHub 仓版本 `d028418`，宿主通过 definitions/video 子模块固定；业务步骤、units 与 pipeline.py 共 31 个受保护文件保持本地原始哈希。
- 视频旧变体 CI 原样移至该仓 docs/legacy-ci，保留历史且不自动触发旧变体 bump。

## 验证证据

37 项相关测试通过，包括现有三域声明/注册回归、有效输入读取覆盖、全域串行与取消收口、连续复用/失效传播、产物损坏、空输出、序列化往返与字典顺序、存储失败、未来版本保护、有界视图及终态确认清理。

原生集成测试使用独立 Rust Kernel、实际 Python SDK、隔离文件数据库：第一次在第三步运行时终止测试内核；第二次启动收口旧 running 审计，复用前两步，只执行第三步。scheduler 成功终态持久化前检查点存在，确认后才删除；执行审计继续保留。

注册决策的 9 个关键方法按 AST 与实施前备份一致；discovery.py 和 31 个受保护视频文件按内容哈希一致。新内核项目检查 `runtime/atelier-kernel --check kernel_boot.json` 通过，0 违规。

## 交付范围

宿主与视频为独立 GitHub 仓。task/scheduler 配套源码已分别推送各自 GitHub 仓的 `kernel-checkpoint-refactor` 分支；先单独保存实施前的原生迁移基线，再提交本轮改造，保留旧 master 和本地既有工作区。见 `real-task-8790-validation.md` 的交付链接。

2026-10-25 已接入本地 8790 并完成真实视频任务与取消、重启续跑、成功清理验证，见 `real-task-8790-validation.md`。生产未变更。相关回归现为 42 项通过；真实任务执行成功不等于内容质量人工验收，ASR 仍有一条 2.7 秒漏转候选告警。

部署需将宿主与 task/scheduler 配套变更同批应用；内部执行结果信封已更新，单独更新宿主不足以完成整体验收。

真实联调补齐 scheduler 的执行结果读取：经 Kernel SDK 读取 pipelines 执行审计，历史任务继续读旧 task 审计；列表使用两次批量审计查询，避免逐任务跨域读取造成 Web 的 5 秒超时。修正已加载本地服务，源码已随 scheduler 配套分支交付。
