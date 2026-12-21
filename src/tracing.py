"""链路追踪：一个请求从头到尾共用一个 trace_id。

设计约束：

1. **零侵入**。用 contextvar 存当前 trace，telemetry / oplog / 检索日志
   各自读取，不往函数签名里塞参数——Agent 工具在线程池里执行时，
   `copy_context()` 已经把 contextvar 一起带过去，链路天然不断。
2. **拿不到就空**。本地脚本、测试没有 trace，全部返回空串，不报错。
3. **短一点**。8 位足够定位一次请求，别把日志撑成 UUID 大赛。
"""

from __future__ import annotations

import contextvars
import secrets
from datetime import datetime

_current: contextvars.ContextVar[str] = contextvars.ContextVar("trace_id", default="")


def new_trace() -> str:
    """开一条新链路，返回 trace_id。通常在请求入口调用。"""
    trace = datetime.now().strftime("%m%d%H%M%S") + "-" + secrets.token_hex(3)
    _current.set(trace)
    return trace


def current() -> str:
    """当前链路 id；没有开过链路返回空串。"""
    return _current.get()


def clear() -> None:
    _current.set("")
