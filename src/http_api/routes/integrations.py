"""企业集成域路由：配置、回调 Webhook、前端日志上报。

作为 Handler 的 Mixin 使用：方法体从原 api.py 的 Handler 原样搬出，
`self` 上的公共能力（_send / _enter / _current_kb 等）见 base.HandlerBase。
"""

from __future__ import annotations

import email
import json
from urllib.parse import parse_qs

from src import integrations as integ
from src.logging_setup import get_logger

_log = get_logger("api")
_web_log = get_logger("web")


class IntegrationRoutes:
    """企业集成域路由：配置、回调 Webhook、前端日志上报。"""

    def _handle_client_log(self) -> None:
        """接收浏览器端报错（Vue 渲染异常 / 未捕获 Promise / 资源脚本错误）。"""
        try:
            payload = json.loads(self._body() or b"{}")
        except ValueError:
            self._send(400, {"error": "请求体不是有效 JSON"})
            return
        if not isinstance(payload, dict):
            self._send(400, {"error": "请求体必须是对象"})
            return
        source = str(payload.get("source") or "window.error")[:40]
        route = str(payload.get("route") or "")[:200]
        message = str(payload.get("message") or "未知前端错误")[:500]
        stack = str(payload.get("stack") or "")[:4000]
        detail = f"[{source}] route={route} {message}"
        if stack:
            detail += "\n" + stack
        _web_log.error("前端报错：%s", detail)
        self._send(200, {"ok": True})

    def _handle_webhook(self, parsed) -> None:
        """IM 平台回调入口。

        这条路径**不经过** `_enter()`：企业微信/钉钉/飞书服务器不会带 Bearer。
        身份校验由平台签名承担（`x-lark-signature` / `msg_signature` / `sign`），
        验不过一律 401，且不写任何业务数据。
        """
        platform = parsed.path.rsplit("/", 1)[-1]
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        headers = {k.lower(): v for k, v in self.headers.items()}
        try:
            body = self._body()
        except ValueError as exc:
            self._send(413, {"error": str(exc)})
            return
        try:
            result = integ.handle_webhook(platform, query, headers, body)
        except Exception as exc:  # 集成内部异常不能把服务打挂
            _log.warning("webhook %s failed: %s", platform, exc, exc_info=True)
            self._send(500, {"error": f"{type(exc).__name__}: {exc}"})
            return
        self._send(result.get("status", 200), result.get("body") or {})

    def _r_get_integrations(self, path, parsed) -> None:
        # catalog 给界面渲染表单用（中文名/占位符/控件类型），不带任何明文密钥
        self._send(200, {"config": integ.load_config(), "catalog": integ.catalog(), **integ.status()})

    def _r_get_integrations_prefix(self, path, parsed) -> None:
        parts = [p for p in path.split("/") if p]
        query = parse_qs(parsed.query or "")

        # /integrations/email/message?uid=... 单封邮件正文预览（只读，不入库）
        if len(parts) == 3 and parts[1] == "email" and parts[2] == "message":
            uid = (query.get("uid") or [""])[0]
            refresh = (query.get("refresh") or ["0"])[0] in ("1", "true", "yes")
            try:
                result = integ.email_message(uid, refresh=refresh)
            except Exception as exc:
                _log.warning("email message %s failed: %s", uid, exc, exc_info=True)
                self._send(500, {"error": f"{type(exc).__name__}: {exc}"})
                return
            self._send(200 if result.get("ok") else 400, result)
            return

        name = parts[-1] if parts else ""
        rows = integ.status()["items"]
        if name not in rows:
            self._send(404, {"error": f"未知集成项 {name}"})
        else:
            self._send(200, {"id": name, "status": rows[name]})

    def _r_get_integrations_browse(self, path, parsed) -> None:
        """数据浏览页左栏：哪些源能看、配没配好、已经同步过几条。"""
        try:
            rows = integ.browse_sources()
        except Exception as exc:  # 某个源取实例失败不该让整页 500
            _log.warning("browse sources failed: %s", exc, exc_info=True)
            self._send(500, {"error": f"{type(exc).__name__}: {exc}"})
            return
        self._send(200, {"sources": rows})

    def _r_get_integrations_browse_prefix(self, path, parsed) -> None:
        """某个源的条目清单。只读：不写库、不动数据库。"""
        name = path.rstrip("/").rsplit("/", 1)[-1]
        query = parse_qs(parsed.query or "")
        try:
            limit = int((query.get("limit") or ["50"])[0])
        except (TypeError, ValueError):
            limit = 50
        refresh = (query.get("refresh") or ["0"])[0] in ("1", "true", "yes")
        try:
            result = integ.browse_items(name, limit=limit, refresh=refresh)
        except Exception as exc:
            _log.warning("browse %s failed: %s", name, exc, exc_info=True)
            self._send(500, {"error": f"{type(exc).__name__}: {exc}"})
            return
        self._send(200 if result.get("ok") else 400, result)

    def _r_post_integrations_prefix(self, path, parsed) -> None:
        if not self._require_admin():
            return
        parts = [p for p in parsed.path.split("/") if p]
        name = parts[1] if len(parts) > 1 else ""
        action = parts[2] if len(parts) > 2 else ""
        payload = json.loads(self._body() or b"{}") if action else {}
        if action == "config":
            saved = integ.save_section(name, payload)
            self._send(200, saved)
        elif action == "test":
            self._send(200, integ.test(name))
        elif action == "sync":
            result = integ.sync(
                name,
                dry_run=bool(payload.get("dry_run", True)),
                limit=int(payload["limit"]) if payload.get("limit") else None,
            )
            if result.get("ok") and not payload.get("dry_run", True):
                # 真同步之后浏览清单里的「未入库 / 已入库」要跟着变
                integ.clear_browse_cache(name)
            self._send(200 if result.get("ok") else 400, result)
        elif action == "sync_item":
            # 数据浏览页里点某一条的「同步」：这一条真的入库，其它不动
            result = integ.sync_item(name, str(payload.get("id") or ""))
            self._send(200 if result.get("ok") else 400, result)
        else:
            self._send(404, {"error": f"未知操作 {action or '(空)'}"})
