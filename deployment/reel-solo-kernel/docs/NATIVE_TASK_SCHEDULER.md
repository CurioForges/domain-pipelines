# Scheduler / Pipelines 原生契约

正式运行只有 scheduler 与 pipelines 两个相关业务域。task 域及其旧入口、审计读取、迁移和临时切换代码已移除。

scheduler 管任务生命周期和发布出闸；pipelines 管实际执行、全局单槽、取消、步骤检查点与执行审计。跨域调用一律经 Atelier Kernel SDK。SDK/Kernel 保持零业务绑定。

pipelines 自动发现 definitions/*/pipeline.py，通过原有引擎能力条件动态注册/撤销 pipelines.<id>。向实际注册了 <domain>.pipeline_registry_update 的消费者发送 Durable 完整声明 {owner_epoch,revision,pipelines}；消费者启动或恢复后用 consumer_ready 请求重放，普通健康检查使用 Ephemeral ping。消息来源用于目标推导和追踪，不设来源白名单；状态、版本、载荷及消息身份检查保留。

scheduler.create/submit 直接用 pipelines.validate。worker 通过 SDK send/wait_result/forget_result 调用 pipelines.<task_type>，发送 {job_id,attempt,row,params}；结果 {job_id,attempt,execution_id,outcome,error,result} 必须匹配 task_type 对应的本次内核消息。消息 Completed 与业务 succeeded 分开判断。

进度 pipelines→scheduler.progress；取消 scheduler→pipelines.cancel；删除 scheduler→pipelines.cleanup(reason=deleted)。成功终态与待清理意图同次落库，再确认 reason=succeeded 的清理，匹配成功审计及 execution_id。失败取消保留检查点。超时/关闭须取消并排空实际执行，不以停止等待冒充执行结束。

每个 job_id 一份检查点，步骤类源码加规范化有效输入计算 SHA-256，连续复用有效前缀；首个缺失/不匹配/坏产物导致旧后缀截断，重新执行并正常保存。步骤、步骤顺序、引擎调用及内部并发保持原样。不读取或迁移旧版本数据。

Web 使用 pipelines.inspect(view=job) 获得 {runs,checkpoints}，可选 step_name 返回有界预览。调度列表读取 pipelines 审计，不存在 task 历史兼容。运行存储全经原生 SDK，Python storage_query_async 的结果记录在 items 中。
