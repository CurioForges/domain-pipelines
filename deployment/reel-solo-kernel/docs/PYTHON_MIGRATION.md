> 本页仅保留前阶段历史记录。当前正式结构已移除 task 域，现行契约见 [NATIVE_TASK_SCHEDULER.md](NATIVE_TASK_SCHEDULER.md)，本轮目标与验收见 ../domains/pipelines/docs/task-domain-removal.md。

# Python 域原生 Kernel 接入

当前使用正式 v0.1.6 内核与 Python/Node SDK。三个 Python 域均以 `python -m domains.<域>` 启动，直接使用官方 SDK，旧 kernel_adapter.py、kernel_bridge、run_domain.py 与 scheduler 侧旧管线注册表已直接删除，不保留兼容层归档；迁移源码备份内的旧入口副本也已删除。原服务迁移前源码备份在 `tmp/native-domains-source/20261017-142557/`。

## 保留并直接改造的业务

- engines：原 BaseModel、ENV、build_envs、模型生命周期保留。32 个原模型类和两个替身按 `engines.类名` 动态暴露；所有引擎调用在本域串行，控制查询与取消继续响应。原 FfmpegTool 的视频尺寸查询也通过 `engines.FfmpegTool` 提供，scheduler 不再跨域导入它。
- scheduler：直接改造原 JobSchedulerService 和 PublishService；保留 idle→queued→running→终态、单 worker、URL 去重、排队取消、运行中取消、重启对账、发布目标解析、内容包构建和逐目标发布结果聚合。它通过 task.catalog 获取管线声明，等待 SDK task.run 的终态结果，不再维护旧 finished 期物或 task 进程控制器。
- task：原线程 runner、PipelineStep、StepDataStore、BaseTask、检查点的路径有效性语义保留。管线注册表属于 task；插件由 task 自己动态发现并调用，业务参数校验也由实际插件执行。取消仍通过消息传到引擎域。task 单域重启时对账运行记录，取消遗留引擎调用。任务删除经原生消息清理本域检查点。

## 数据、日志与依赖

存储直接用 SDK storage_*_async，保留原 JSON category 和历史 record_id。历史 jobs 的 JSON 字符串字段、检查点 outputs 字符串保持可读，新数据使用 JSON 对象。不模拟 SQL、旧 StorageHub 或 StoreWindow。大块图像/数组/张量由引擎域文件引用传递。

现有模型和服务的结构化日志 API 仍沿用 atelier_core.logger，并转发至 SDK。依赖该日志 API 不等于启动旧总线、存储或域托管；这几项均只有 Rust Kernel 一套。未修改 Studio 或生产依赖。

当前只装配 standin 插件；并未自动迁入完整 Studio video/digest 管线或 publishers 等未挂载域。PublishService 已转为消息调用，未挂载 publishers 时明确返回调用错误并记录发布失败，不声称真实平台发布已验收。

## 验证

- 原多域管线 7 个场景通过（Node 含父测试共 8 项）。
- 原生扩展验收 7 个场景通过：处理器介绍/插件声明、真实 FfmpegTool 消息调用、业务参数校验、idle/create/start、发布结果聚合、任务删除清理、task SIGKILL 后内核重启与队列恢复。
- 30 条历史任务在数据库副本中逐条读取，新任务执行成功。
- Web 10 项测试通过；日志组件标识由旧 Bridge 改为 SDK，测试继续严格验证来源和四阶段回执，并新增非空介绍的原文断言。
- `--check` 仍有 45 项域内部相对导入误报；没有改成绝对导入规避检查。原 scheduler/task 的真实跨域私有导入已去除。当前不能声称静态检查全绿或所有真实 GPU 模型已验收。

详见 `NATIVE_TASK_SCHEDULER.md` 与引擎域 `docs/KERNEL_DOMAIN.md`。本轮未提交或发布代码。
