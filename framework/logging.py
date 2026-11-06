"""管线域自己的日志出口。

0.3.x 的 SDK 只提供 ``sdk.logger.{debug,info,warn,error}``，且只接受**一条已格式化好的消息**；
而管线内 80 多处调用仍是 ``logger.info("... %s", x, layer=...)`` 的 printf 风格，另有
``logger.progress(...)`` 的瞬态进度。这里在**本域内**做一层薄适配：

- ``logger.info/debug/warn/warning/error``：把 printf 参数格式化后再交给 SDK；
- ``logger.progress(message, key=..., frac=..., done=...)``：转成内核的 ephemeral 日志记录
  （``ephemeral=True`` 的 LogRecord），Web 的"实时进度"卡片消费的就是它；
- 域启动时 ``bind(sdk)`` 一次；未绑定时全部静默（单测直接 import 步骤模块不会炸）。
"""
from __future__ import annotations

from typing import Any


class PipelineLogger:
    """把管线内的调用习惯适配到 0.3.x 的 ``sdk.logger``。"""

    def __init__(self, sdk: Any, *, layer: str = "PIPELINE") -> None:
        self._sdk = sdk
        self._layer = layer

    @staticmethod
    def _format(message: str, args: tuple) -> str:
        if not args:
            return message
        try:
            return message % args
        except Exception:
            return f"{message} {args}"

    def _log(self, level: str, message: str, args: tuple, fields: dict) -> None:
        fields.setdefault("layer", self._layer)
        getattr(self._sdk.logger, level)(self._format(message, args), **fields)

    def debug(self, message: str, *args: Any, **fields: Any) -> None:
        self._log("debug", message, args, fields)

    def info(self, message: str, *args: Any, **fields: Any) -> None:
        self._log("info", message, args, fields)

    def warn(self, message: str, *args: Any, **fields: Any) -> None:
        self._log("warn", message, args, fields)

    # 兼容旧写法
    warning = warn

    def error(self, message: str, *args: Any, **fields: Any) -> None:
        self._log("error", message, args, fields)

    def progress(self, message: str = "", *args: Any, key: str, frac: float | None = None,
                 done: bool = False, **fields: Any) -> None:
        """瞬态进度：不落库，只进内存与 SSE（内核的 ephemeral 日志记录）。"""
        fields.setdefault("layer", self._layer)
        self._sdk.logger.info(
            self._format(message, args),
            ephemeral=True,
            key=key,
            frac=frac,
            done=done,
            **fields,
        )


_adapter: PipelineLogger | None = None


def bind(sdk: Any, *, layer: str = "PIPELINE") -> PipelineLogger:
    """域启动时绑定一次；之后本进程内所有模块级 ``logger`` 调用都走它。"""
    global _adapter
    _adapter = PipelineLogger(sdk, layer=layer)
    return _adapter


def is_bound() -> bool:
    return _adapter is not None


class _LoggerProxy:
    """模块级占位符：调用时转发给已绑定的适配器；未绑定则静默。"""

    def __getattr__(self, name: str):
        def forward(*args: Any, **fields: Any):
            adapter = _adapter
            if adapter is None:
                return None
            return getattr(adapter, name)(*args, **fields)
        return forward


logger = _LoggerProxy()
