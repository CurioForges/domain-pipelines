# 项目 Python 基础依赖

项目唯一基础环境为根目录 `.venv`，通过 `requirements-base.txt` 就地同步更新，不再建立另一套共享基础环境。发布域后续重写，不为它保留旧基础依赖。

## 依赖清单

`requirements-base.txt` 包含 Linux / CPython 3.11 的完整41包精确闭包。十项直接依赖为 atelier-core、atelier-sdk、pydantic、numpy、yt-dlp、pillow、librosa、ruptures、scipy、soundfile。SDK 使用本项目 sdk 目录中的 0.1.12 wheel。

模型推理依赖由 `domains/engines/environments/` 下六份 profile 清单管理，与基础依赖合计七份有效依赖文件；基础更新不删除模型子环境或权重。

## 更新方式

先停止使用项目 `.venv` 的本地域，再运行：

```bash
./setup-python.sh
```

脚本固定同步 `.venv`，通过 `uv pip sync` 移除清单外的旧包，再执行 `uv pip check`。检测到该环境仍被进程使用时拒绝修改。启动配置中所有 Python 域使用 `./.venv/bin/python`；Web 使用 Node。

## 当前结果

2026-10-24 已在原 `.venv` 就地同步：移除84个清单外包，保留41个基础包，依赖一致性检查通过。多余 `.venvs/shared-base-20261023` 已删除。重启后八域就绪；这不代表已完成所有业务功能或重型模型推理验收。发布域重写工作另行进行。
