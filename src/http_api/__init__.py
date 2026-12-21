"""MyRAG AI 的 HTTP 接口包。

    api.py           入口壳（python api.py 启动，from api import Handler 兼容）
    base.py          HandlerBase：鉴权 / 限流 / 统一响应 / 分发骨架
    handler.py       Handler：各领域路由 Mixin 的组合
    routes/*.py      按业务域拆分的路由处理
    payloads.py      响应载荷组装函数
    multipart.py     上传解析
"""

from .handler import Handler
from .server import LoggedHTTPServer, main

__all__ = ["Handler", "LoggedHTTPServer", "main"]
