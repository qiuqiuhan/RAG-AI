"""元信息域路由：接口文档 /openapi.json。"""

from __future__ import annotations

from ..openapi import build_spec


class MetaRoutes:
    """元信息相关路由（作为 Handler 的 Mixin 使用）。"""

    def _r_get_openapi_json(self, path, parsed) -> None:
        """返回由路由表实时生成的 OpenAPI 3 文档；servers 取当前请求的 Host。"""
        host = (self.headers.get("Host") or "").strip() or "127.0.0.1:8600"
        proto = (self.headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip() or "http"
        self._send(200, build_spec(base_url=f"{proto}://{host}"))