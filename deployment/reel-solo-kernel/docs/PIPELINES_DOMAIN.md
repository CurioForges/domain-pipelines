# pipelines 域契约

## 目标

统一托管所有真实管线，按域内声明自动注册独立业务处理器。Pipeline 是管线声明唯一所有者，并以 Durable 完整快照推送到已注册声明接收处理器的消费者；跨域不导入实现。所有管线共享一个执行槽，不得并行。

## 处理器

- `pipelines.<管线名>`：执行真实管线。data 包含 job_id、attempt、row、params。返回 {job_id,attempt,execution_id,outcome,error,result}；业务失败在 outcome 中表达，基础设施失败经 SDK 异常回执传递。
- `pipelines.engine_capability_snapshot`：接收 Durable 引擎能力快照，校验运行代际与载荷；按本域端到端步骤能力计算可用表单选项。
- `<domain>.pipeline_registry_update`：实际注册的消费者接收 Pipeline 的 Durable 完整快照 `{owner_epoch, revision, pipelines}`。消费者整体替换缓存；revision 仅在声明变化时递增。
- `pipelines.consumer_ready`：接收内部消费者的 Durable 重放请求，按消息来源向该消费者回放完整快照，不设来源名单。
- `pipelines.describe`：仅供诊断返回本域已加载的完整管线声明；消费者不再依靠它发现目录。
- `pipelines.validate`：由本域实际管线自己的参数函数校验与规范化输入。
- `pipelines.inspect`：根据 job_id 查询排队/运行状态。
- `pipelines.cancel`：根据 job_id 请求取消。排队任务不得进入执行；运行任务协作取消并等待退出后才释放执行槽。
- `pipelines.ping`：返回 `ready`、Kernel Runtime `instance_id` 字符串 `owner_epoch`、声明 `revision` 与管线数量；域自身就绪不代表每个模型环境已验证。

管线声明与运行函数属于本域内部扩展方式，是 pipelines 域内部插件契约。源码步骤、检查点、业务状态和结果由本域拥有。通用 SDK 不承担业务执行锁、参数 Schema 或管线数据管理。

执行请求在域内异步等待共享锁；inspect/cancel 不获取执行锁。工作线程必须真正退出才能释放锁，防止取消外层协程后旧线程继续与新管线并行。

## 迁移状态

task 域已删除；不保留旧目录、旧数据读取、迁移或临时切换代码。具体管线为 definitions/<name> 下的独立 Git 仓，本地步骤源码为运行依据。
# S08 媒体工具边界

检查点的 outputs 保持原结构；保存时单独记录其中实际存在的文件引用（包括嵌套对象中的字符串路径）。
恢复时任一已记录文件缺失则重跑该步，避免仅检查 Path 类型而漏掉 SpeakerTrack 序列化路径。
文件清单属于 pipelines 检查点业务元数据，不进入内核或 SDK。

任务详情经 SDK 只读查询 pipelines_job_checkpoints；删除任务由 scheduler 发送 pipelines.cleanup(reason=deleted)。
cleanup 不按来源限制；运行/排队中的 job 拒绝清理，按 job_id 幂等删除本域检查点；reason=succeeded 必须匹配 execution_id 和成功审计。
不删除媒体文件，不跨域写库，不清除执行审计。

video_translate 的原生发现入口为 definitions/video/pipeline.py；声明原 create_spec、label 和
dedup_by_video_url，run 委托本域 runner。注册只证明真实入口存在，实际环境缺失或推理失败仍按消息失败
返回，不表示端到端验收通过。验证仅执行本管线自身参数规则，SDK 不增加业务验证。

S11 通用图像工具走 engines.image_tool，kwargs: operation（convert/screenshot/crop/export）及
对应 source/output、seek 或 width/height。export 按原 Qwen 白底 alpha 合成规则输出 JPEG。
标题、抹字、VLM 排版、四比例生成按顺序发送 LLMGeneralEngine/ImageGenEngine 消息。
每次生成释放后才调用下一引擎，不跨消息持有 GPU 引擎；中间图存管线工作目录，字段不变。

S13 使用 engines.compress_videos（kwargs: items 数组，每项 source/output/progress_key，返回逐项
{ok,path,error?}）。通用压缩引擎内部按原 NVENC 卡数选择双任务分卡或顺序执行，并传递取消上下文。
原主片“仅更小时替换”、保留源文件和压缩失败告警策略归 pipelines；引擎不认识原版/主片或管线阶段。

S12 发布文案保留提示词、字段约束、章节整理与有日志的可选生成失败策略；语言码转名称使用
engines.language_name（kwargs: code，返回字符串），文本生成逐次调用已有 engines.LLMGeneralEngine。
发布元数据字段不变，不在 pipelines 实例化 LLM 或直接调用 FFmpeg。

S07 帧网格、RIFE 分支与亚帧判断保留在管线。engines.retime_video_batch 接收 segments 数组
（source/output/span/speed/fps/frames/index），执行通用 FFmpeg 批量变速；引擎域内部发现 GPU，
按 index 轮转分卡，每卡最多三路编码。整个批次占用一个引擎执行槽，继承取消探针并等待编码线程退出。
engines.extract_video_slice 接收 source/output/span/reencode；engines.concat_videos 接收
concat_list_path/output_path/progress_key/progress_total。均返回产物路径，复用原 FFmpeg 实现。

S08 的采样画布、淡化、摆位、响度增益决策与 energy.json 计算保留在 pipelines。
通用 FFmpeg 能力分别使用 engines.fit_audio_duration（kwargs: source, output, target_dur，返回 path）、
engines.mix_stems（kwargs: stems, output，返回 path）、engines.measure_loudness（kwargs: path，返回 LUFS 数值）。
通过 StepContext.call_engine 注入音频渲染器的三个工具回调；不导入 engines 实现，也不迁移管线混音算法。

S04 术语库完整枚举保持原契约，不设 10,000 条业务上限。当前 SDK 查询提供 limit、未提供游标；
本域按需扩大查询窗口直到返回条数小于窗口，使用最后一次完整查询结果，不拼接重复窗口。
过滤仍交由同一个 SDK storage_query_async；不直读数据库，不在 SDK/内核加入术语业务规则。

参数验证和频道领域查询使用 SDK Ephemeral 请求，仍等待四阶段完成并取得完整结果。
管线声明由拥有方通过 Durable 快照传播；不在内核常驻缓存这些业务声明。管线执行、取消、检查点写入及现有业务进度策略不因此改写。

