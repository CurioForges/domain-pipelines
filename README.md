# pipelines 原生管线宿主

`pipelines` 是独立进程域，发现并注册本目录的管线处理器；跨域调用只经 Atelier Kernel 消息。

启动时向固定上游 `engines.ping` 发送 Ephemeral 探测，再通过 Durable `engines.consumer_ready` 请求引擎能力快照。它将引擎能力与本域管线的端到端声明求交后，向已注册 `<domain>.pipeline_registry_update` 的消费者推送完整 Durable 快照：

```json
{"owner_epoch":"<Kernel Runtime instance_id>","revision":1,"pipelines":[{"id":"..."}]}
```

接收方通过 Durable `pipelines.consumer_ready` 请求重放；信封的 `source_domain` 决定回放目标。`pipelines.ping` 返回 `ready`、`owner_epoch` 与 `revision`。同一实例内只有声明变化才递增 revision，重放保持版本不变。

引擎输入契约：`pipelines.engine_capability_snapshot` 接收 Durable `{owner_epoch, revision, capabilities}`，校验引擎代际与快照内容。Pipeline 的最终声明仍由本域端到端步骤能力决定，不能只依据翻译引擎能力暴露选项。

## 执行与检查点

所有实际管线共用 `SerialExecutor`，直到真实 worker 退出才交接；步骤内部并发能力保留。
通用 `framework.StepExecutor` 按具体管线原有序列运行 `PipelineStep`，使用本地步骤类源码和有效输入的 SHA-256 指纹。
每 job_id 一条 `pipelines_job_checkpoints` 记录包含多个步骤；连续复用有效前缀，首次失效先持久截断后缀，再实际运行并保存。

执行审计由本域 `pipelines_execution_runs` 保存；scheduler 直接调用实际管线入口。管线结果信封为
`{job_id, attempt, execution_id, outcome, error, result}`，具体 runner 的业务输出放在 `result`。
`inspect` 默认形状保持不变，可选 `view=job|runs|checkpoints` 返回本域组织的审计与有界检查点视图。

`cleanup` 显式接收 `reason=deleted|succeeded`；成功清理核对 execution_id 与本域成功审计，不按调用来源限制。
scheduler 将 succeeded 与清理意图同次持久化后才确认清理；清理失败不改成功终态，只重试清理。失败和取消保留检查点。
只接受当前版本的任务单记录，不保留旧数据迁移或兼容读取代码。业务处理器不设置来源白名单；保留参数、状态、版本、执行身份和幂等校验。

## 独立管线仓

具体管线通过 `.gitmodules` 装配到 `definitions/<name>`，每条管线维护独立 GitHub 仓。
注册规则、引擎能力过滤、动态注册/撤销及 owner_epoch/revision 快照契约保持原样。
视频业务步骤以本地基线为准；通用框架不依赖某个具体视频步骤。
