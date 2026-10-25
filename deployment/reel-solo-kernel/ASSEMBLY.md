# 无 task 的 Reel Solo Kernel 装配源文件

本目录保存实际验收变体根目录的源码配置与说明。它不属于 pipelines 域的运行路径，也不提供迁移、兼容或临时切换逻辑。使用时将本目录内容映射到新的变体根目录；实际启动只读取根目录 kernel_boot.json。

## 仓库版本

| 目录 | 私有 GitHub 仓库 | 版本 |
| --- | --- | --- |
| domains/pipelines | NomadAnget/atelier-pipelines | 使用包含本装配清单的同一提交 |
| domains/scheduler | NomadAnget/atelier-scheduler | d6de8f73e45569f4c7bfd58cf7ee50e42b6db5e2 |
| domains/daemons | NomadAnget/atelier-daemons | 5ba9d9d976601990f6f48c3471f806d2018e1e0c |
| domains/media | NomadAnget/atelier-media | d398faae28b8b0b01ad3444cb1916c7137bfae04 |
| domains/engines | NomadAnget/atelier-engines | 376ec028a9e52f441271f4846f096ae9666d8b64 |
| domains/publishers | NomadAnget/atelier-publishers | 4500c2b52a3f517b186896f0fffa769b52a74bd9 |
| domains/web | NomadAnget/atelier-web | 6da62c4cde15b3a0ebe58d228ec5ea4aed389b42 |

各配套仓使用 kernel-no-task 独立分支，不覆盖旧系统 master。视频仓由 pipelines/.gitmodules 的 definitions/video Git 子模块固定，保持原有动态发现与注册方式。没有 domains/task，也不检出旧 task 仓。

## 装配

1. 在独立目录准备七个仓库到上表目录；保持真实 Git 检出，域目录不使用软链。
2. 将本目录配置、依赖清单、启动脚本和 docs/ 复制到变体根目录。
3. 在 domains/pipelines 执行 git submodule update --init --recursive，取得固定的视频管线代码。
4. 准备 runtime/atelier-kernel 以及 sdk/ 下的官方 Python/Node 0.1.12 SDK。实际验收包哈希见 RUNTIME-DEPENDENCIES.md；业务源码不携带这些运行包或模型权重。
5. 按实际机器设置 kernel_boot.json 中引擎权重目录。准备基础 .venv、引擎执行环境和权重；setup-python.sh 和 requirements-base.txt 保存当前既有依赖清单，不自动更改运行中的环境。
6. 在 domains/web 执行 npm ci 和 npm run build；在 domains/publishers 执行 npm ci。
7. 在变体根目录执行 runtime/atelier-kernel --check ./kernel_boot.json；就绪后通过 start-web.sh 启动。

新装配使用空开发库；没有历史任务导入或旧检查点升级步骤。账号、会话、数据、成片、node_modules、venv、模型权重与运行密钥均不随源码交付。推送源码不代表自动部署或生产同步。

## 已完成验收

本地8790的实际七域均Active/ready，无task路由。Python 46项、Web 44项测试通过，Kernel宪法检查0违规。真实任务26c13f85-a9b7-4814-80b8-e65953b25eaf完成取消保留、管线重启、前缀续跑和成功清理，产出15.800秒可完整解码的视频；视频Range与字幕接口通过。完整结果见 pipelines/docs/task-domain-removal.md。这里保存的是已验收源文件与依赖边界，没有声称在新机器完成安装验收。
