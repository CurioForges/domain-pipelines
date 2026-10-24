> 重构前审查方案，随建仓基线保存；本次建仓提交不代表开始实施重构。

# 管线域串行调度与检查点重构方案 v0.2

状态：仅备份与代码审查；等待用户确认后实施。以用户最新的完整约束为准。v0.1 中“命中后关闭后续检查”和“管线返回前清理”两项已被本方案替代。

## 1. 备份和审查范围

- pipelines.tar.gz：完整管线域目录，包括未提交、未跟踪文件，141 个常规文件逐一校验；SHA-256 为 4fbae97c42c492b78205e165e3079528ae2cc705e6dab821de68e5ffeab9350a。
- video-history.bundle：视频子仓已提交历史，bundle verify 通过；另有 HEAD、原始 status 和 diff 证据。
- 本轮再次比对：管线域相对备份零文件变化。本轮没有修改业务源码、操作运行数据库、重启服务、运行业务测试、提交或部署。
- 代码备份不包含运行数据库和媒体文件。实施旧检查点迁移前，需经 Kernel SDK 另做持久数据备份。
- 主审 pipelines 域；只为核实成功终态和现有消费契约，追踪 task 与 scheduler 的消息交接和落库位置，不引入跨域代码调用。

## 2. 执行约束和步骤复用语义

所有管线处理器继续进入 PipelineDomain 唯一的 SerialExecutor。其全域同一把锁保护真正的 worker 生命周期；排队请求不执行步骤，旧 worker 退出后才释放槽位。保留 job_id 去重、来源权限、取消保护。单步骤内部的现有批处理、线程或引擎并发保持原样。

PipelineStep 继承、VideoTask.STEPS 顺序、steps() 参数开关、无人声分支、step.run(ctx) 实现、引擎调用与结果组装逻辑均保留。重构只覆盖步骤执行外围的指纹、恢复、有效性验证和持久化策略。

一次运行维护独立 reuse_enabled 标志：初始为真；命中有效记录则恢复输出，下一步继续检查。第一次缺失、指纹不同、完成标志不成立或必要产物失效时，关闭标志，当前及后续步骤全部实际执行，并正常保存新记录。

示例：S00/S01 有效 → 连续复用；S02 缺失 → 执行 S02；即使旧 S03 指纹恰好相同也不复用，S03 及以后全部顺序重跑。

首次失效时，必须先通过 SDK 持久化截断该步及后续旧完成记录，再执行该步；否则在重跑期间再次中断，下一次可能接回旧分支的下游产物。有效前缀保留，后续每成功一步再追加新记录。截断保存失败则显式终止，不能继续假装已完成失效处理。

## 3. 当前实现审查结果

| 关注点 | 当前实现及证据 | 改造决策 |
| --- | --- | --- |
| 全局准入 | domain.py:22 唯一 executor；:57 所有管线共享它；execution.py:52 全域 Lock | 沿用；将成功待确认阶段与实际运行槽位区分，不能为等 scheduler 确认一直占锁。 |
| 步骤编排 | orchestrator.py:176 顺序循环；:129 统一视频单步包装 | 抽出公共执行包装，保留原步骤、顺序、开关、进度和 run()。 |
| 指纹 | checkpoint.py:85 仅哈希 job_id + step_name | 新指纹包含步骤类源码与规范化有效输入。任务记录 ID 单独按 job_id 固定。 |
| 记录数量 | 每个 (job_id, step_name) 一条记录 | 每任务一条记录，内部多个步骤条目。 |
| 失效传播 | 缺失/失效后下一步仍可读取旧记录 | 首次失效即切断后续旧完成记录，本次后续仅执行。 |
| 持久通路 | load/save/clear 已经走 SDK StorageQuery/Insert/Delete | 保持 Kernel 存储枢纽；一份任务快照通过一次 upsert 更新。 |
| 存储错误 | orchestrator.py:140、153 将读取/写入错误降为警告 | 区分正常缺失与存储/解码异常；后者显式失败、保留此前成功持久快照。 |
| 空输出 | :148 仅 outputs 为真时保存；FinalizeStep 可成功返回空字典 | 完成状态与输出是否为空分开；明确成功的 {} 也记完成，取消或异常不记完成。 |
| 序列化 | _dump 支持 Path/dict/list；_valid 主要验证 Path；snapshot() 是浅拷贝 | 独立规范编码与输出往返恢复，冻结快照，显式处理嵌套文件引用、tuple 和不支持类型。 |
| 取消 | execution.py:63-74 取消等待会等 worker 退出；context.py 按原引擎消息取消 | 保留上述时序；新增哈希/恢复/提交边界检查，未完成步骤不提交；失败取消保留有效记录。 |
| 成功清理 | runner 成功没有自动 clear；domain.py:317 cleanup 主要供删除任务调用 | 增加“业务成功终态已持久化”确认后的幂等清理，绝不在 worker 返回前清空。 |

## 4. 指纹和有效输入

fingerprint = SHA256(UTF8(canonical_json({step_source: 步骤类源码, effective_inputs: 规范化有效输入})))

- 源码使用实际 PipelineStep 子类的完整类源码，包含类内方法；源码不可获取时显式报错，不回退为类名、repr 或 Python hash()。类完整名称作为步骤定位元数据保存。
- 规范化字典键顺序，保留列表顺序和有效值；不使用对象内存地址、随机标识、日志时间或运行进度。Path 等使用确定且可往返的类型编码；拒绝 NaN/Infinity 和没有明确规则的对象。
- 在步骤 run() 前完成输入快照与哈希；成功输出也要形成独立持久快照，避免后续步骤修改共享嵌套对象时污染前一步记录。
- 在 definitions/video/checkpoint_inputs.py 声明本域步骤的输入投影和产物规则，避免修改任何 steps/sXX 的业务算法。输入投影包含步骤实际读取的业务键、相关目录映射和外部依赖证据，不能只哈希任务原始请求或整个含服务句柄的仓库。
- knowledge、SDK、锁、ingest/cloud_translator 服务对象不直接序列化；服务提供的有效业务数据或稳定修订摘要必须参与。TranslationStep 会读取并更新术语库，不能仅排除 knowledge 对象就认为输入没有变化。外部输入证据不充分或执行中变化导致无法证明一致时，完成记录须明确标为不可复用，不能将缓存视为可靠。此策略不改变原步骤的实时读库行为。
- 按用户指定，类外 helper/引擎实现源码不会自动包含在“步骤类源码”中。实际影响结果的依赖版本需作为有效输入声明；不能声称仅类源码能探测所有依赖变化。
- 文件输入需明确内容身份，不能只使用路径字符串。必要产物继续校验存在性、文件类型及规则所需完整性；原流程会原地替换文件（s13_finalize.py:60），不能擅自改其文件操作或将合法后继改写误称为持久化损坏。严格内容校验导致保守重跑时应明确记录失效原因。
- 当前步骤没有完整的显式输入声明；实施前应对照各 run() 及本域 helper 读取点完成输入投影审查，不能通过先跑一次步骤来发现输入。

## 5. 单份任务记录

以下为业务 JSON 示意，不涉及 Kernel 表结构变更：

```json
{
  "schema_version": 2,
  "job_id": "...",
  "pipeline_id": "video_translate",
  "execution_id": "<本次管线调用的 Kernel message_id>",
  "attempt": 1,
  "plan": ["IngestStep", "SeparationStep"],
  "steps": [
    {
      "step_key": "IngestStep",
      "fingerprint": "<sha256>",
      "completed": true,
      "outputs": {},
      "artifacts": [],
      "completed_at": 0
    }
  ]
}
```

外层 record_id 固定由 job_id 确定，不使用步骤指纹做数据库主键；每步指纹存于该任务记录内。步骤定位包括管线命名空间与顺序位置，避免未来重复使用相同步骤类时混淆。schema_version、pipeline_id 和实际步骤顺序同时校验，计划变化按首个不兼容位置使后缀失效。

一次任务开始经 SDK 读取单条记录，此后步骤按本次内存工作副本比较；每次变化必须等待 SDK upsert 成功后才推进。工作副本不是持久存储替代品，失败时不得对外宣称已保存。每次执行重新初始化复用开关，并接管任务记录外层 execution_id；即使所有步骤都复用，也必须绑定当前成功执行身份，步骤原有指纹不因此变化。

不把媒体二进制复制到检查点 JSON；媒体及 summary 的原有输出方式保留。检查点保存必要结构化输出、明确的文件引用和有效性证据，所有检查点数据读写经 Kernel 原生存储方法。

## 6. 终态确认与清理

已核实的现有时序：

1. pipelines worker 完成步骤、汇总及 pipeline_summary.json，返回结果。
2. task/impl/runner_service.py:56 将 task_kernel_runs 的 outcome/output 持久化。
3. scheduler/impl/service.py:523 消费 task.run 结果；:274 调用 _set_status(SUCCEEDED)，通过 SchedulerRecords.patch_job/StorageUpdate 保存 scheduler_jobs。
4. 现状没有“成功终态落库后清理检查点”消息。

因此，RunContext.finish() 的 progress completed、worker 正常返回、task 取得 RPC 结果均不能代替 scheduler 成功状态已落库。也不能让 pipelines 等待 scheduler 确认后才返回，避免形成互相等待。

建议新增最小业务确认链：

- pipelines 正常返回，保留检查点；全域执行槽在 worker 确实退出后按原流程释放。
- task 将成功执行的 pipeline message_id/检查点代际关联与结果一并持久化并回传 scheduler；优先利用 SDK 既有消息身份，不自制传输账本。
- scheduler 在同一次业务行更新中提交 succeeded 和 checkpoint_cleanup_pending 关联信息；等待 StorageUpdate 成功后，直接通过 Durable 消息调用既有 pipelines.cleanup，带 reason=succeeded、job_id、attempt、execution_id；不增加仅作转发的 task 处理器。
- pipelines 对 reason=succeeded 仅接受 scheduler 来源；保留原 task 发起删除任务清理的独立语义。在本域准入/清理保护下验证记录执行代际、当前不在运行，幂等删除本任务检查点。迟到的旧执行确认不得删除新一轮记录；不存在视为已清理。
- 清理确认后 scheduler 清除 pending；清理失败保留 pending 与检查点，记录错误，并在恢复/后续维护周期重试清理。已落库的 succeeded 及业务结果不因此改为 failed，不重跑步骤。
- scheduler 当前 on_job_finished 遇终态直接返回，_run_one 又会把其异常转成 failed，因此清理重试必须在独立幂等路径中处理，不能直接把清理异常沿旧调用栈上抛。

此 pending 是任务自身待清理业务状态，不实现内核消息账本，也不依赖 Kernel 盲目重放旧代际消息。崩溃情形包括：成功落库前崩溃保留检查点；落库后确认发送前崩溃从 pending 恢复；删除后应答丢失重复删除；旧清理与新执行竞态按执行代际拒绝。

失败、取消保留已确认完成的步骤。等待调度终态确认时允许其他任务进入单一执行槽，旧任务只处于待确认/待清理状态，不再执行步骤。

## 7. 影响文件清单

| 文件 | 计划改动 |
| --- | --- |
| domains/pipelines/framework/fingerprint.py（新增） | 类源码指纹、规范化输入、不可编码值显式错误。 |
| domains/pipelines/framework/step_executor.py（新增） | 顺序单步包装、连续复用、首次失效截断、执行/取消/保存边界。 |
| domains/pipelines/framework/checkpoint.py | 每任务单记录、步骤完成集合、版本校验、输出编码恢复、SDK 持久化和幂等删除。 |
| domains/pipelines/framework/steps/base.py | 仅必要的输入投影/快照基础接口；保留 PipelineStep 继承、run() 契约及原有执行行为。 |
| domains/pipelines/framework/__init__.py | 导出公共步骤执行封装。 |
| domains/pipelines/context.py | 任务级检查点上下文、独立复用状态、执行身份；保留引擎调用逻辑。 |
| domains/pipelines/execution.py | 保留唯一锁及 worker 回收；交接本次执行身份，不在返回前清理；取消边界纳入验收。 |
| domains/pipelines/domain.py | cleanup 区分删除任务与成功确认，验证来源、执行代际及准入竞态。 |
| domains/pipelines/definitions/video/checkpoint_inputs.py（新增） | 各现有步骤的有效输入投影、外部依赖与必要产物声明。 |
| domains/pipelines/definitions/video/orchestrator.py | 将原 _run_step 外围逻辑委托公共封装，保留 STEPS、steps()、业务上下文初始化和结果组装。 |
| domains/pipelines/definitions/video/runner.py | 注入任务级检查点/输入契约，保留真实步骤运行与 summary 输出。 |
| domains/pipelines/README.md、definitions/video/README.md | 更新恢复、失效、单记录和终态确认契约。 |
| domains/task/impl/runner_service.py | 保存和回传成功执行关联，保留现有调度结果字段。 |
| domains/task/domain.py | inspect 将单记录展开为原有逐步骤摘要/有界预览；不新增成功确认转发入口。 |
| domains/task/header.py、README.md | 声明运行结果新增的执行关联字段及新版检查点读取契约；现有 ops_service 删除转发无需新增成功职责。 |
| domains/scheduler/impl/service.py | 成功落库和待清理标记同步提交，发确认并独立重试清理；不改变发布算法。 |
| domains/scheduler/records.py、header.py、README.md（按实际契约需要） | 清理关联字段/默认值及消息契约文档，所有存储仍走 SDK。 |
| 各域 tests/（实施时新增有针对性验证） | 并发准入、哈希/输入有效性、连续复用与失效截断、恢复/取消、终态与清理异常窗口。 |

保持 steps/s00-s13.py 算法及 units/ 工具实现不变。无需修改 Rust Kernel、SDK、引擎调用方式或 web 代码；task.inspect 维持已有前端响应形状。task、scheduler 属业务域，本会话可在用户确认实施范围后处理；若后续确需 Kernel/web 契约变更，按归属会话协调。

## 8. 迁移及验收边界

旧记录没有输入指纹，不能事后伪造有效指纹后直接复用。先经 Kernel SDK 备份运行检查点，再在任务未运行且该 job 准入受保护时幂等迁移至单记录结构；旧条目标为未验证。旧行去除须在确认的迁移方案中执行。SDK 多次 CRUD 不构成跨多行原子事务，不能宣称迁移一次性原子完成；中断需可识别并恢复，完成迁移后才开放该任务准入。

新结构运行中始终一个固定 record_id；一个 upsert 提交完整新快照。保留旧有效前缀并先持久截断失效后缀，以保障再次中断的恢复正确性。

实施后需要验证：跨不同管线两任务不重叠；步骤内原有并发不变；跨运行相同源码/有效输入指纹稳定；源码或输入变化、缺失及坏产物触发首次失效；命中前缀连续复用；失效后的旧后缀不再复用；重跑成功后再次中断仍可恢复；空输出完成、序列化往返与嵌套媒体引用；SDK 读写故障显式失败；worker 完全退出才交接；失败取消保留；成功确认前保留、确认后幂等删除；终态/清理各崩溃窗口和旧确认竞态；task.inspect 对外形状保持。

验证还应使用新 Rust Kernel 的项目契约检查；真实模型或完整管线验收需真实任务证据，不能由单元验证替代。本轮只读审查及备份核对，未执行上述业务验证。
