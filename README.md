# pipelines 原生管线宿主

`pipelines` 是独立进程域，发现并注册本目录的管线处理器；跨域调用只经 Atelier Kernel 消息。

启动时向固定上游 `engines.ping` 发送 Ephemeral 探测，再通过 Durable `engines.consumer_ready` 请求引擎能力快照。它将引擎能力与本域管线的端到端声明求交后，向 `task`、`scheduler`、`web`、`daemons` 推送完整 Durable 快照：

```json
{"owner_epoch":"<Kernel Runtime instance_id>","revision":1,"pipelines":[{"id":"..."}]}
```

接收方通过 Durable `pipelines.consumer_ready` 请求重放；信封的 `source_domain` 决定回放目标。`pipelines.ping` 返回 `ready`、`owner_epoch` 与 `revision`。同一实例内只有声明变化才递增 revision，重放保持版本不变。

引擎输入契约：`pipelines.engine_capability_snapshot` 接收 Durable `{owner_epoch, revision, capabilities}`，只允许 `engines` 来源。Pipeline 的最终声明仍由本域端到端步骤能力决定，不能只依据翻译引擎能力暴露选项。
