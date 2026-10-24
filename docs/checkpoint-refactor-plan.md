> 本文保留实施前审查方案；用户随后已授权按 v0.4 执行。当前交付与验证记录见 [implementation-status.md](implementation-status.md)。

# 管线域串行调度与检查点重构方案 v0.4

状态：仅备份、代码审查与设计文档更新；等待用户确认后实施。以用户最新的完整约束为准。v0.1 中“命中后关闭后续检查”和“管线返回前清理”两项已被本方案替代。v0.3 明确冻结现有管线注册行为、保留通用 StepExecutor，并补充 task 职责向 pipelines 收拢的范围。v0.4 明确多管线独立 GitHub 仓库与宿主仓的边界，所有实际步骤以本地源码为基线。

## 1. 备份和审查范围

- pipelines.tar.gz：完整管线域目录，包括未提交、未跟踪文件，141 个常规文件逐一校验；SHA-256 为 4fbae97c42c492b78205e165e3079528ae2cc705e6dab821de68e5ffeab9350a。
- video-history.bundle：视频子仓已提交历史，bundle verify 通过；另有 HEAD、原始 status 和 diff 证据。
- 本轮再次比对：管线域相对备份零文件变化。本轮没有修改业务源码、操作运行数据库、重启服务、运行业务测试、提交或部署。
- 代码备份不包含运行数据库和媒体文件。实施旧检查点迁移前，需经 Kernel SDK 另做持久数据备份。
- 主审 pipelines 域；只为核实成功终态和现有消费契约，追踪 task 与 scheduler 的消息交接和落库位置，不引入跨域代码调用。

## 2. 执行约束和步骤复用语义

所有管线处理器继续进入 PipelineDomain 唯一的 SerialExecutor。其全域同一把锁保护真正的 worker 生命周期；排队请求不执行步骤，旧 worker 退出后才释放槽位。保留 job_id 去重、来源权限、取消保护。单步骤内部的现有批处理、线程或引擎并发保持原样。

PipelineStep 继承、VideoTask.STEPS 顺序、steps() 参数开关、无人声分支、step.run(ctx) 实现、引擎调用与结果组装逻辑均保留。重构只覆盖步骤执行外围的指纹、恢复、有效性验证和持久化策略。

现有管线注册行为是本次改造的硬约束：自动发现规则、实际管线处理器地址和集合、注册/撤销条件、能力过滤、声明内容、快照版本及其消费行为均保持原样。任务执行职责迁移不改变当前 scheduler → task → pipelines 的运行入口与来源授权。具体冻结项见第 9 节。

pipelines 是多管线共用的独立进程域；宿主框架和每条具体管线分别维护 GitHub 仓库。管线仓检出到既有 definitions/<管线目录>，按现有契约发现并注册。独立 Git 仓库不产生新的进程域，所有管线仍共享本域 SerialExecutor、StepExecutor 和 Kernel SDK 连接。实际步骤算法和执行行为以当前本地源码为准，远端旧实现只作仓库信息与历史参照。详见第 13 节。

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
- pipelines 公共执行层保存本次执行的业务审计、结果及 pipeline message_id/检查点代际关联，再经现有 task 入口回传 scheduler；task 转发这一事实，不再另外维护第二份新执行审计。优先利用 SDK 既有消息身份，不自制传输账本。旧 task_kernel_runs 的历史读取按第 11 节保留。
- scheduler 在同一次业务行更新中提交 succeeded 和 checkpoint_cleanup_pending 关联信息；等待 StorageUpdate 成功后，直接通过 Durable 消息调用既有 pipelines.cleanup，带 reason=succeeded、job_id、attempt、execution_id；不增加仅作转发的 task 处理器。
- pipelines 对 reason=succeeded 仅接受 scheduler 来源；保留原 task 发起删除任务清理的独立语义。在本域准入/清理保护下验证记录执行代际、当前不在运行，幂等删除本任务检查点。迟到的旧执行确认不得删除新一轮记录；不存在视为已清理。
- 清理确认后 scheduler 清除 pending；清理失败保留 pending 与检查点，记录错误，并在恢复/后续维护周期重试清理。已落库的 succeeded 及业务结果不因此改为 failed，不重跑步骤。
- scheduler 当前 on_job_finished 遇终态直接返回，_run_one 又会把其异常转成 failed，因此清理重试必须在独立幂等路径中处理，不能直接把清理异常沿旧调用栈上抛。

此 pending 是任务自身待清理业务状态，不实现内核消息账本，也不依赖 Kernel 盲目重放旧代际消息。崩溃情形包括：成功落库前崩溃保留检查点；落库后确认发送前崩溃从 pending 恢复；删除后应答丢失重复删除；旧清理与新执行竞态按执行代际拒绝。

失败、取消保留已确认完成的步骤。等待调度终态确认时允许其他任务进入单一执行槽，旧任务只处于待确认/待清理状态，不再执行步骤。

## 7. 影响文件清单

| 文件 | 计划改动 |
| --- | --- |
| atelier-pipelines/.gitmodules、definitions/video 的 Git 跟踪方式（仓库边界修正） | 宿主以子模块固定视频独立仓的提交；先保全并提交本地权威代码，再调整 gitlink；不替换实际步骤文件。 |
| domains/pipelines/framework/fingerprint.py（新增） | 类源码指纹、规范化输入、不可编码值显式错误。 |
| domains/pipelines/framework/step_executor.py（新增） | 通用 StepExecutor，提供顺序步骤链与单步执行；连续复用、首次失效截断、执行/取消/保存边界。 |
| domains/pipelines/framework/checkpoint.py | 每任务单记录、步骤完成集合、版本校验、输出编码恢复、SDK 持久化和幂等删除。 |
| domains/pipelines/framework/steps/base.py | 仅必要的输入投影/快照基础接口；保留 PipelineStep 继承、run() 契约及原有执行行为。 |
| domains/pipelines/framework/__init__.py | 导出公共步骤执行封装。 |
| domains/pipelines/context.py | 任务级检查点上下文、独立复用状态、执行身份；保留引擎调用逻辑。 |
| domains/pipelines/execution.py | 保留唯一锁及 worker 回收；收拢重复的执行/attempt/取消状态和结果；交接执行身份，不在返回前清理。 |
| domains/pipelines/execution_records.py（新增） | 本域执行审计及历史查询，通过 Kernel 存储；不实现内核投递账本。 |
| domains/pipelines/checkpoint_views.py（新增） | 检查点逐步骤摘要和有界预览；通过既有 inspect 的新增查询视图提供。 |
| domains/pipelines/domain.py | 仅调整执行、inspect、cancel、progress、cleanup 等处理器内部编排；注册/撤销、快照和能力过滤逻辑冻结。 |
| domains/pipelines/definitions/video/checkpoint_inputs.py（新增） | 各现有步骤的有效输入投影、外部依赖与必要产物声明。 |
| domains/pipelines/definitions/video/orchestrator.py | 将原单步外围逻辑和顺序循环接入 StepExecutor；保留 STEPS、steps()、实例化时机、上下文初始化和结果组装。 |
| domains/pipelines/definitions/video/runner.py | 注入任务级检查点/输入契约，保留真实步骤运行与 summary 输出。 |
| domains/pipelines/README.md、definitions/video/README.md | 更新恢复、失效、单记录和终态确认契约。 |
| domains/task/impl/runner_service.py | 收缩为现有管线调用入口与外部结果兼容；执行状态、业务结果生成和新审计写入迁至 pipelines。 |
| domains/task/domain.py | 保留原处理器集合、注册快照消费者和对外响应；inspect 委托管线视图并兼容旧审计；中断恢复与进度执行身份判断迁移。 |
| domains/task/impl/ops_service.py | 保留现有删除消息桥接，幂等性及运行中禁止删除等业务决策统一在 pipelines。 |
| domains/task/header.py、README.md | 更新内部执行信封、职责边界和历史查询说明；保留现有 task.* 外部入口。 |
| domains/scheduler/impl/service.py | 成功落库和待清理标记同步提交，发确认并独立重试清理；不改变发布算法。 |
| domains/scheduler/records.py、header.py、README.md（按实际契约需要） | 清理关联字段/默认值及消息契约文档，所有存储仍走 SDK。 |
| 各域 tests/（实施时新增有针对性验证） | 并发准入、哈希/输入有效性、连续复用与失效截断、恢复/取消、终态与清理异常窗口。 |

保持 steps/s00-s13.py 算法及 units/ 工具实现不变。无需修改 Rust Kernel、SDK、引擎调用方式或 web 代码；task.inspect 维持已有前端响应形状。task、scheduler 属业务域，本会话可在用户确认实施范围后处理；若后续确需 Kernel/web 契约变更，按归属会话协调。

## 8. 迁移及验收边界

旧记录没有输入指纹，不能事后伪造有效指纹后直接复用。先经 Kernel SDK 备份运行检查点，再在任务未运行且该 job 准入受保护时幂等迁移至单记录结构；旧条目标为未验证。旧行去除须在确认的迁移方案中执行。SDK 多次 CRUD 不构成跨多行原子事务，不能宣称迁移一次性原子完成；中断需可识别并恢复，完成迁移后才开放该任务准入。

新结构运行中始终一个固定 record_id；一个 upsert 提交完整新快照。保留旧有效前缀并先持久截断失效后缀，以保障再次中断的恢复正确性。

实施后需要验证：跨不同管线两任务不重叠；步骤内原有并发不变；跨运行相同源码/有效输入指纹稳定；源码或输入变化、缺失及坏产物触发首次失效；命中前缀连续复用；失效后的旧后缀不再复用；重跑成功后再次中断仍可恢复；空输出完成、序列化往返与嵌套媒体引用；SDK 读写故障显式失败；worker 完全退出才交接；失败取消保留；成功确认前保留、确认后幂等删除；终态/清理各崩溃窗口和旧确认竞态；task.inspect 对外形状保持。

验证还应使用新 Rust Kernel 的项目契约检查；真实模型或完整管线验收需真实任务证据，不能由单元验证替代。本轮只读审查及备份核对，未执行上述业务验证。

## 9. 管线注册行为冻结

本节约束高于职责迁移的便利性，不借重构调整启动装配或退役 task 域。

1. discovery.py 的 definitions/*/pipeline.py 自动发现、重复/非法标识检查及加载方式保持原样。公共框架和新增审计模块不作为新管线参与发现。
2. definitions/video/pipeline.py 中的 DEFINITION、video_translate 标识、required_engines、create_spec、describe_steps() 元数据及 register_handlers() 术语处理器集合保持原样；不得因引入 StepExecutor 改名、增删实际管线。
3. pipelines.<id> 地址及当前仅由 task 发起执行的来源授权保持原样；scheduler 仍经 task.run 调用。不在本次改造中改为 scheduler 直接调用管线运行入口。
4. PipelineDomain 的 _effective_registry、_refresh_registry、_replace_pipeline_routes、_apply_engine_state 等现有注册决策与更新机制冻结。注册结果继续由实际引擎处理器及能力交集决定，保留语言过滤、引擎不可用时撤销管线路由、能力恢复后重新注册等现有行为。
5. 域 ready 与可用管线集合的现有关系保持原样，不能增加步骤执行器/检查点状态作为注册或域就绪的新条件。
6. owner_epoch/revision 的含义、同版本快照校验、Durable 完整声明推送到 task/scheduler/web/daemons、consumer_ready 重放及上游探活规则保持原样。
7. 保留当前 pipelines 和 task 的处理器集合；新查询能力通过 pipelines.inspect 的可选 view 参数提供，缺省仍返回既有 executions 形状。调用链减少的是执行业务状态和数据处理的重复职责，不删除现有 task.* 入口或快照消费方。
8. domain.py 虽有运行、查询及清理处理器内部改动，提交审查须单独确认注册/撤销/能力过滤/快照代码无行为变更。discovery.py 与各 pipeline.py 原则上不需要修改。

验收需比较改造前后相同引擎状态下的处理器集合、声明、语言选项、注册/撤销触发条件及版本推进；不能只比较启动一次后的 handler 数量。

## 10. 通用步骤执行器保留并作为核心组件

通用 StepExecutor 明确保留在方案中。目前源码尚无 framework/step_executor.py，现有 PipelineStep.execute() 是基础调用入口，VideoTask._run_step() 则承载视频管线的检查点策略；这一事实不等于通用组件已经实现。

职责按两层划分：

| 组件 | 职责 |
| --- | --- |
| SerialExecutor（现有） | 全域任务准入、唯一运行槽、执行身份、取消及真实 worker 收口；不同管线类型共用。 |
| StepExecutor（拟新增） | 按现有步骤序列串行推进、计算指纹、逐步恢复、首次失效后切断旧后缀、调用原 step.run(ctx)、提交新检查点。 |

拟提供 run_steps(steps, store, ctx) 和 run_step(step, store, ctx) 两层接口。VideoTask 继续决定 self.steps()、上下文初值、工作目录及结果汇总；公共执行器按原时机实例化每个步骤并调用原 run(ctx)，保留取消返回语义和进度映射。执行器不改写步骤算法，也不为步骤内部批处理或引擎并发增加串行锁。

其依赖限于本域 PipelineStep、StepContext、StepDataStore、输入投影和 CheckpointStore。它不发现或注册管线、不订阅能力快照、不操作 scheduler 的任务状态、不实现 SDK 消息账本。后续其他步骤化管线可通过同一接口接入，无需复制视频的恢复逻辑。

## 11. task 域可由 pipelines 接管的职责

本节迁移“谁维护真实执行事实”，保留当前对外消息入口及注册行为。所有跨域交接经 Kernel 消息，不能把 task 文件 import 到 pipelines 充当迁移。

| 当前职责与位置 | pipelines 接管方式 | task 迁移后保留内容 |
| --- | --- | --- |
| TaskRunnerService.current 的运行中去重、attempt 和 cancel 标志 | 合并到现有 SerialExecutor/Execution，统一维护本域真实执行；不再并存第二套业务执行状态。 | 现有 task.run/task.cancel 的来源校验和消息桥接；仅必要的 RPC 等待信息，不作为执行事实来源。 |
| runner_service.execute 的陈旧请求检查及执行结果判定 | 在公共域执行层做任务派发前置校验、结果类型检查、取消与业务 outcome 判定。scheduler 状态证据通过 SDK 读取/明确消息取得，业务任务状态仍归 scheduler。 | 将公共执行层的业务结果转换为现有 task.run 响应契约；不从自身进程是否存活推断管线结果。 |
| task_kernel_runs 的开始、结束、耗时、错误与 output 审计 | 新执行审计写入 pipelines 自有分类 pipelines_execution_runs，经 Kernel StorageInsert/Update；引用 Kernel 分配的执行 message_id。 | 旧 task_kernel_runs 的历史查询和必要的过渡读逻辑，不再双写同一次新执行。 |
| task.boot 对中断执行的业务对账 | pipelines 对其自有旧执行代际做中断收口，真实 worker 状态与检查点在同一所有者内判断；失败/中断保留检查点。 | 正常 SDK 生命周期及现有管线快照消费；历史 running 记录按确认的迁移策略收口。 |
| task.inspect 的检查点查询、JSON 摘要与有界预览 | 迁入 checkpoint_views.py，由 pipelines.inspect(view=job/checkpoints/runs) 组织任务级单记录和执行审计视图。 | task.inspect 对外仍返回 runs/checkpoints 等既有形状；汇合旧审计与管线视图，不再解析管线私有检查点结构。 |
| task.progress 的当前 attempt 过滤 | pipelines 在发送前以真实 active execution、attempt 和引擎调用身份拒绝迟到进度。 | 保留来源认证和现有 pipelines → task → scheduler 转发路径，避免顺带修改 scheduler 的进度来源契约。 |
| task.job_deleted/TaskOpsService 的检查点清理请求 | 删除执行、幂等性、运行中保护、成功确认后的清理均在 pipelines.cleanup 统一判断和执行。 | 原 task.job_deleted 入口及删除消息转发；不增设另一套清理器。 |
| task.validate 参数校验转发 | 实际验证已经由 pipelines.validate/管线 validate_params 完成，继续由管线拥有。 | 现有 task.validate 门面；不将已有归属误记为新增迁移。 |

明确边界：

- scheduler 继续拥有任务业务状态、排队/重试策略、任务删除意图、成功终态落库与发布出闸；pipelines 只拥有本次管线执行的事实与步骤恢复。执行审计 completed 不能代替 scheduler_jobs.succeeded。
- Kernel/SDK 继续拥有进程托管、真实 IPC 消息投递身份、回执与持久账本；pipelines_execution_runs 只记录业务执行历史，不另建传输账本或假装可以跨进程接回 Python 线程。
- task 的 pipeline_registry_update、owner_epoch/revision 缓存、健康探测、consumer_ready 以及对应对外 handler 名称均保留，满足“不改变管线注册行为”。本次不删除 task 域，也不改 kernel_boot.json 取消挂载。
- 新执行审计可有多条历史；每 job_id 一份的限制专指检查点。成功清理仅删除检查点，执行审计保留。
- 新版内部执行结果应明确携带 job_id、attempt、execution_id、outcome、error、result；原业务 runner 返回值原样放入 result。这属于 task 与 pipelines 的内部响应信封调整，必须同步消息契约，不能声称返回数据完全没有变化。task.run 对 scheduler 的既有字段和语义保持兼容。
- 不通过共享对象迁移 current/取消状态。迁移前确认取消、task.shutdown 和等待 RPC 被取消的时序；任务域退出不等于管线 worker 已退出，全域锁仍由 pipelines 保护到实际执行结束。

## 12. 迁移顺序与新增审查要求

1. 对照当前代码冻结并记录注册行为基线；保持 GitHub 建仓基线可回退，仅更新方案不表示开始实施。
2. 实现公共 StepExecutor、指纹、单任务检查点和首次失效截断，并在现有 VideoTask 接入。当前所有业务步骤算法、实例化时机和调用方式作为比较基线。
3. 将执行审计、真实执行状态及检查点视图收拢到 pipelines，通过现有 task.* 门面衔接；不同时切换 scheduler 的运行目标。
4. 历史 task_kernel_runs 不跨域直接改写。过渡期由 task 只读保留自身历史，与新 pipelines 审计按执行身份汇合并标明来源；不删除旧历史、不双记一次新执行。若以后要物理迁移，需由原所有者导出/确认、目标所有者经 SDK 导入，另列可恢复迁移步骤。
5. 在 scheduler 成功终态持久化后确认清理检查点，保留 v0.2 的 pending、幂等性和旧确认代际保护；pipeline 审计的成功不触发提前删除。
6. 检查注册冻结、task.* 响应兼容、单一执行状态、旧/新审计可查、取消/进度归属以及失败续跑，再做真实任务验收。实施前备份将要修改的 task/scheduler 当前工作区，保护已有未提交内容。

本轮只更新此设计文档，不修改注册器、任务执行实现或管线步骤；未提交、推送或开始实施重构。

## 13. 多管线独立仓库与本地代码基线

用户明确：本域支持多管线动态注册，每条管线分别维护一个 GitHub 仓库。宿主不是只服务于视频管线的单体仓库。

| 仓库/位置 | 所有权与内容 |
| --- | --- |
| NomadAnget/atelier-pipelines | 管线域入口、现有自动发现与动态注册、全域 SerialExecutor、通用 StepExecutor、检查点框架、执行审计及域消息处理。 |
| NomadAnget/atelier-pipeline-video → definitions/video | 视频管线 pipeline.py 声明、runner、orchestrator、具体 PipelineStep 子类、units、视频输入投影、术语业务和本管线文档。 |
| 其他具体管线 GitHub 仓 → definitions/<name> | 各自业务声明和步骤，按同一现有契约接入宿主框架。具体仓库名由其实际仓库决定，不由宿主硬编码枚举。 |

宿主通过 Git 子模块记录具体管线提交，definitions/<name> 必须为真实检出，不能用目录软链代替。宿主不重复跟踪子模块中的具体步骤源码；通用执行器不依赖 VideoTask 或任何特定视频步骤，具体管线只使用本域框架接口。Git 仓边界是版本管理边界，进程和消息域边界仍是 pipelines 域。

### 已核实的远端/本地差异

- GitHub 私有视频仓： https://github.com/NomadAnget/atelier-pipeline-video ，默认分支 master。
- 远端 README.md 和 plugin.py 仍描述旧 Python task 插件聚合方式；本次查询该分支 pipeline.py 返回不存在。
- 当前本地 definitions/video/pipeline.py 已声明新内核 video_translate、引擎需求、步骤描述和 register_handlers；这是本次注册行为的真实基线。
- 本轮只查询远端仓库元数据、README、plugin.py 与 pipeline.py 是否存在，没有检出或替换远端步骤。远端旧契约不能推翻本地新内核契约。

### 建仓基线的结构纠正

此前新建 atelier-pipelines 时，definitions/video 被作为普通文件目录完整收录，原视频仓 .git 元数据移到了 tmp/backups/pipelines-20261024T222950784071Z/video-original.git，完整历史另有 video-history.bundle。这保全了本地源码，但与现已明确的独立管线仓结构不一致，需要在确认后的仓库整理阶段修正。

实施顺序：

1. 对当前本地视频源码再做完整备份和哈希清单，保留宿主尚未提交的方案修改以及原视频仓的未提交/未跟踪状态。
2. 用保存的 Git 元数据恢复视频独立仓的管理关系，或在隔离目录建立与真实 GitHub 仓关联的检出后导入本地权威文件；先审查历史关系和远端差异，不能直接 git submodule update/checkout 旧远端版本覆盖工作目录。
3. 以当前本地完整文件集建立视频仓的新内核基线，包含本地新增 pipeline.py 以及已有迁移后的步骤；旧远端 plugin.py 的恢复与否必须服从本地文件集，不能因拉取历史而自动复活旧入口。推送前审查原视频仓 CI：已有同步/旧变体 bump 自动化不等于本次授权切换旧变体或生产。
4. 视频独立仓的该基线在 GitHub 可获取后，宿主再把 definitions/video 从普通文件跟踪调整为 gitlink，并建立 .gitmodules 指向其 GitHub 地址。调整索引时保留工作目录实际文件，不能删除步骤源码；宿主的旧普通文件基线仍由原提交和备份保留。
5. 比较调整前后所有本地实际步骤文件的内容哈希、pipeline.py 声明及发现路径，要求无非预期变化；每条未来管线按相同真实检出和独立仓规则装配。

本节只定义计划，当前未恢复/移动 Git 元数据、未改变 gitlink、未提交或推送新的仓库结构。

### 对注册、执行和指纹的约束

- discovery.py 继续扫描 definitions/*/pipeline.py，所有管线沿用现有注册条件与生命周期；Git 子模块只负责提供该目录的文件，不成为新的注册机制。本次不增加在线 clone、自动更新步骤或新的重载时机。
- 每个管线仓自行决定其步骤列表、参数开关、业务输入和结果组装；宿主通用执行器串行消费其现有步骤序列，跨管线仍只有一个实际运行任务，步骤内部原有并发保留。
- SHA-256 从实际运行所用的本地步骤类源码和规范化有效输入计算，不使用远端默认分支内容代替本地源码，也不只依据仓库提交号判断步骤有效性。未提交的本地源码变更同样必须反映在指纹中。
- 检查点记录包含 pipeline_id 和步骤定位信息，避免不同独立仓的同名步骤混淆；每个 job_id 一份检查点及终态确认后清理规则保持不变。
- 影响文件清单中的 definitions/video/** 改动属于视频独立仓，framework/**、execution.py 等属于宿主仓；实施提交应按仓库职责分别组织，宿主只更新必要的子模块指针。task/scheduler 的职责迁移仍在各自仓内完成。
