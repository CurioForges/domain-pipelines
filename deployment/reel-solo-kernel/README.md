# Reel Solo · Kernel 变体

独立的业务变体工作目录。使用预编译 Atelier Kernel 与配套 SDK，不包含 Rust 源码和编译环境。

## 当前状态

- 已执行 `./runtime/atelier-kernel --init .` 生成官方脚手架。
- `kernel_boot.json` 已装配 Node `web/publishers` 和 Python `engines/pipelines/scheduler/media/daemons` 七个域，初始化样例已清理。
- 运行内核以本地部署清单为准（已叠加 main 0012774 的回收修复）；Python/Node SDK 包为0.1.12，域与内核通过专用匿名管道通信。
- Node web 域、34 类基础组件和 8 类漫剧资产组件展示页已完成，见 `domains/web/README.md`。
- Studio 的 publishers、daemons、media 已直接改造为原生 SDK 域并挂载；实际功能与限制见 `docs/EIGHT_DOMAIN_VALIDATION.md`。platform_adapters 已删除，未拉取 Studio web/frontend。

## 组件展示页

变体根目录执行 `./start-web.sh`，打开 http://127.0.0.1:8790 。
页面支持深浅主题、组件搜索、样式变量导出、表单/弹窗交互、资产选择预览，以及真实内核消息探针。
组件展示使用示例素材；未连接生产任务或生产素材库。

运行日志页：http://127.0.0.1:8790/logs 。展示同一内核的历史/实时日志、七域就绪与注册路由，支持筛选、暂停、详情和导出。协议与历史窗口限制见 `docs/WEB_LOGS.md`。

## Python 域与基础环境

Python 域通过原生 SDK 接入 Rust 内核；管线归 `pipelines` 域管理，scheduler 通过消息直接调用。引擎宿主只负责调度与消息，各模型在引擎域声明的执行环境中运行。项目基础依赖与安装方式见下文，迁移契约见 `docs/NATIVE_TASK_SCHEDULER.md`、`docs/PIPELINES_DOMAIN.md`。

首次准备：`./setup-python.sh`，然后 `cd domains/web && npm ci && npm run build`。
`setup-python.sh` 按唯一 `requirements-base.txt` 就地更新项目 `.venv`，同步41个基础包并移除旧包；十项直接依赖见 [基础依赖说明](docs/BASE_DEPENDENCIES.md)。发布域后续重写，不为它保留旧基础依赖；模型执行依赖由引擎域独立管理。
原 `atelier-core` 包仅用于保留的类声明、工具和日志依赖；没有启动旧 Python 总线或旧 SQLite 枢纽。

基础环境与滚动验收证据见 `docs/BASE_DEPENDENCIES.md`；历史验收报告不能替代当前整条业务管线验收。
本轮直接删除旧兼容入口，不保留兼容层归档。

## 历史运行包来源（v0.1.8，当时记录）

`runtime/atelier-kernel` 来自正式 [Release v0.1.8](https://github.com/NomadAnget/Atelier-Kernel/releases/tag/v0.1.8) 的 `atelier-kernel-runtime-linux-x86_64.tar.gz`。
发布提交：`c59ebde846c98991ac3623c248a0061eaa173c7a`。
安装时已核对 GitHub 提供的归档 SHA-256，并通过 `--init` / `--smoke-test`（域注册、四阶段消息回执、日志落库）。
本变体没有编译 Rust。旧 0.1.1 二进制与升级前数据库备份在 `tmp/release-v0.1.2/`，该目录同时保存校验记录。

归档 SHA-256: `21285b6a05fbd0e8abb14818d798df4d24baa722a5482dfefc2f65d01d1c2394`

本轮升级前运行包、配置和数据库备份在 `tmp/upgrade-v0.1.8/20261017-133245/`；回归记录见 `tmp/upgrade-v0.1.8/`。

本目录隔离于现有 studio 与生产副本。业务代码不能通过相对路径引用内核源码仓；Node 域应安装 `sdk/` 中的包。

`tmp/` 用于本变体临时脚本、数据库和验证产物。

当前不装配 sentinel；该域源码已按要求删除。处理器来源还包含 Rust 内置的 web_ui，因此来源数量比进程域数量多一。历史测试报告仅保留为当时的验证记录，当前结构与验收见 `domains/pipelines/docs/task-domain-removal.md`。

Web 观察已原生接入 SDK：日志 queryLogsAsync/queryProgressAsync/onLog；装配 runtime.listDomains；全局事件 observer.query/onObservation；遥测 onTelemetry；告警 onNotify。内置 web_ui 关闭，无 8791 HTTP 依赖。

引擎权重目录由 `kernel_boot.json` 的 `engines.env.GCP_MODELS_DIR=/home/Architecture/checkpoints/` 显式配置；不读取 gcp 配置。
