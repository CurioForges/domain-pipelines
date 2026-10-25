# 验收运行依赖

运行包不作为业务源码上传。请从官方 Atelier-Kernel 构建/发行取得兼容的 Linux 内核与 Python/Node SDK，放入变体根目录对应路径。以下为本地实际验收包的 SHA-256，不能把同名版本号视为字节一致证明。

| 文件 | SHA-256 |
| --- | --- |
| runtime/atelier-kernel | 31c26a0124a1f44575a4a3235ad6107eb3e15ecfff92c3c7321c41b3e81b4271 |
| sdk/atelier-sdk-0.1.12.tgz | c9a60eff2093050f1fa120be099c15fb2eb6cb3c06ac05f21ea771983ac568b2 |
| sdk/atelier_sdk-0.1.12-py3-none-any.whl | cf5c6923c1e7d644343ba2a3a36c90342760b264e86c14e0fd8d5b912073f4de |

模型权重、基础环境、模型环境、账号、会话、数据库和成片不随代码上传。
