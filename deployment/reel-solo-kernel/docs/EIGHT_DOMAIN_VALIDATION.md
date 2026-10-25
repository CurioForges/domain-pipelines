# 八域原生迁移与实际功能验证（2026-10-17）

运行包及两语言 SDK 为正式 v0.1.6。八个域直接使用官方 SDK：Python 入口 `python -m domains.<域>`，Web 为 Node `server.mjs`。没有兼容总线、SQL 翻译器、旧网关宿主或自写消息回执追踪。仓内业务记录查询函数仅操作官方 SDK JSON 记录，不接受旧 SQL/hub/window。

## 本轮实际验证

| 域 | 已实际执行 | 尚未验证或当前边界 |
| --- | --- | --- |
| media | 6 类型声明；真实 PNG/WAV/MP4 入库及 ffprobe 元数据；文字、float16 向量检索与过期判定；关联参考树；归档、引用保护、彻底删除、文件对账、上传越界拒绝 | 未导入生产素材；旧 StorageHub 测试文件尚未移植为新 SDK 测试，不能当本轮通过证据 |
| daemons | 真实 yt-dlp 子进程访问本地 HTTP 媒体源，登记、详情、重复轮询去重、编辑、移除；经 engines.NewsCollectEngine 实际 HTTP RSS 抓取、解析、落池、刷新、置顶、删除；原负载预测算法、分配互斥、瞭望与消费；保活到期计算 | 真实外部频道受平台和网络影响，单独记录；未装配 Studio news_digest 管线，因此自动日报排产等待该插件，未发假任务；新库不自动播种旧生产源 |
| publishers | 原 5 平台实现注册；本域 profile 登记及幂等、账号/合集存取与删除；原 BrowserEngine 启动真实 fingerprint Chromium，页面、截图、关闭及 profile 清理；原定位函数经消息实际调用 CPU RapidOCR | 无有效平台账号登录；未向外部平台提交发布，登录/上传/发布/保活执行与 post_submit 恢复未获真实平台验收 |
| sentinel | 读取真实 kernel.observer；实际 stop/start 媒体域触发持久告警、去重、hits 累计与 cleared；恢复已有 open 事件 | observer 只有有限窗口；全局死信、订阅队列深度无原生观测接口；旧 heartbeat 机制未重建；离开窗口不视为消息完成 |
| engines | 原 FfmpegTool 真实媒体探测；原 NewsCollectEngine 真实 RSS；Studio 已有 CPU RapidOCREngine 实际识别截图文字 ATELIER OCR 123；独立 ENV 与串行生命周期回归 | GPU 大模型推理未测；替身用于并发、取消和崩溃控制，不作为真实模型正确性证据 |
| scheduler | idle/create/start、排队、重复请求与冲突、取消、失败重试、平台结果聚合、任务删除；task SIGKILL 后队列继续；历史数据读取 | 真正外部发布的全链路未测 |
| task | 原 runner 的四步执行、检查点、成功步骤复用、取消、故障恢复、删除清理；保留原管线插件机制 | 目前只有 standin 插件；Studio video/digest 尚未迁移 |
| web | 真实 Node SDK HTTP、日志 SSE、处理器查询/介绍、70KB 消息、调用控件的 message_id 和最终回执；8 域组装查询 | 当前是组件与迁移测试前端，非完整 Studio Web |

## 测试证据

- 八域真实集成，10 组检查：`tmp/eight-domains/ce6fa2ff-7881-42c6-8a13-c334012fdacd/report.json`。
- 媒体真实文件与向量：`tmp/media-native/61234496-6d46-4490-9d92-099e03e8c2c8/report.json`。
- 动态处理器源 docstring 原文、独立环境、引擎串行与排队取消：`tmp/native-engine-integration/9cececf2-a80e-4f0e-96ed-ded42e568af6/report.json`。
- 原生 Task/Scheduler 7 组实际合约：`tmp/native-domains-integration/67342cf6-4c61-4369-8051-07f28998c866/report.json`。
- 原有管线 8 项通过：`tmp/migration-eight-pipeline-final.log`；Web 10 项通过：`tmp/migration-eight-web-final.log`；引擎释放/取消 3 项单元回归通过。
- 完整约 1.6GB 历史库副本，33 条历史任务逐条读取、新四步任务成功：`tmp/full-regression/82ce5486-c273-49e7-b2aa-5a942c894635/report.json`。原 15 秒启动预算不足，保留完整数据，将等待改为 150 秒；未裁剪账本或跳过旧记录。
- 8790 实际切换八域：`tmp/eight-domain-activation/20261017-192017/assembly.after.json`；8 域 ready，133 个处理器。切换前停止明确 PID 并备份数据库。
- 8790 历史任务及新四步任务实跑：`tmp/eight-domains-live-data.log`；新任务 `9aac528d-c82f-4631-8e7a-50e6ec5a807f` succeeded。
- 公开网络只读试验：官方 YouTube 频道元信息探测成功且 needs_cookie=false；BBC RSS 出现 TLS EOF/超时，未通过。`tmp/external-readonly-report.json`，失败照实保留，不能替代为本地样本通过。

## 实测发现并修复

1. yt-dlp 单视频结果没有 entries，旧列表解析会返回空。现保留单视频，并统一页面 URL，避免列表与详情 ID 不同造成重复入库。Generic 提取器不保证 MP4 时长，按既有可空元数据契约处理；时长探测由媒体域真实 ffprobe 测试覆盖。
2. RSS 引擎计算使用 datetime；消息出口转换为资讯池已有的 epoch 时间戳，算法计算不变。
3. 发布域旧 OCR 自载模型和 GPU 回收代码已删除。复用 Studio 现有 RapidOCREngine，CPU_ONLY 独立子进程；原 locate/click_text 和 DPR 坐标契约保留。
4. 哨兵使用内核实际 snake_case 回执与 faulted/stopped 状态；不模拟旧总线机制。
5. Web 高频只读状态查询改为 Volatile，业务命令 Durable；避免业务快照持续积入投递账本。没有修改 SDK 或内核机制。
6. 负载预测纯函数随服务迁入 daemons，本变体 engines 下无调用方的副本直接删除；只有一份算法。

## 检查器与范围

正式 `runtime/atelier-kernel --check .` 当前报告 171 条 M4（`tmp/migration-eight-check.log`）：检查器把 `from ..` 一律视为跨域，无法按包层级区分本域内部导入。未将导入改成绝对形式来规避。额外 AST 层级解析扫描通过：`tmp/prepare_eight_domains.py` 检查真实跨域相对导入和旧核心基础设施依赖。正式静态检查仍不是全绿。

没有修改 Studio、生产 gcp、内核、SDK、pyproject.toml 或 uv.lock。轻量 HTTP/浏览器/CPU OCR 依赖安装在实验 `.venv`，清单在 `requirements-domains.txt`。没有提交、推送或发版。
