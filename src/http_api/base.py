"""HTTP 处理器底座：连接/鉴权/限流/统一响应，以及 GET/POST/DELETE 的分发骨架。

具体路由的处理体在各 routes/*.py 的 Mixin 里；这里只保留分发与公共能力。
"""

from __future__ import annotations

import base64
import json
import os
import socket
import time
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

from src.config import AUTH_ENABLED, MAX_UPLOAD_MB, RATE_LIMIT_BURST, RATE_LIMIT_RPM
from src import access, api_keys, auth, jobs, models, oplog, ratelimit, tracing
from src import kb
from src.rag import RAGError
from src.vector_store import EmbeddingError
from src import skills as skillstore
from src import api_usage, usage as usagestore
from src.logging_setup import get_logger

_log = get_logger("api")

MAX_BODY = int(MAX_UPLOAD_MB * 1024 * 1024) + 1024 * 1024
# 超限请求最多读掉这么多字节再回 413：再大就不等了，直接断开，
# 否则一个恶意 Content-Length 能把工作线程占住。普通「误选了个大文件」的
# 场景（几十 MB）都在这个范围内，用户能正常看到「文件过大」的提示。
MAX_DRAIN_BYTES = 64 * 1024 * 1024


class PayloadTooLarge(ValueError):
    """请求体超过上限。单独一类异常是为了回 413 而不是笼统的 400。"""


# 对端已断开时 Winsock 可能抛出的错误码：WSAECONNABORTED(10053) / WSAECONNRESET(10054)
# / WSAENOTCONN(10058) / WSAETIMEDOUT(10060)。浏览器关标签页、刷新、探测脚本超时都会触发，
# 属于正常网络现象，不是服务端故障。
_DISCONNECT_WINERRORS = frozenset({10053, 10054, 10058, 10060})

# 轻量只读接口不计入限流桶：前端首屏会并发拉这几项（健康检查 / 个人资料 / 索引指纹 /
# OpenAPI 文档），算进配额会让正常打开页面就冒出 429 噪音，而且它们不消耗模型和计算资源。
_RATE_LIMIT_EXEMPT = frozenset({"/health", "/profile", "/index/fingerprint", "/openapi.json"})

# 轮询类 + 首屏只读接口：前端会按固定间隔反复拉、或一屏并发拉好几个，
# 不能占用户主桶（否则任务条一开、或多开两个标签页，文档列表、统计这些
# 真正的业务请求就先被 429 了 —— 页面数据整块空白，看着像「不显示」）。
# 给它们一条独立额度，既是隔离也是上限，避免「完全放行」被无限刷。
# 只对 GET/HEAD 生效：同一路径的写操作（上传文档、保存设置）仍走用户主桶。
_POLL_BUDGET = {
    "/jobs": 120,
    "/documents": 180,
    "/stats": 120,
    "/knowledge_bases": 120,
    "/settings": 120,
    "/ops": 120,
}


def is_client_gone(exc: BaseException | None) -> bool:
    """判断异常是不是「客户端已经断开」：连接重置 / 管道破裂 / 写超时。"""
    if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
        return True
    return isinstance(exc, OSError) and getattr(exc, "winerror", None) in _DISCONNECT_WINERRORS


def _is_abort(exc: BaseException) -> bool:
    """写响应 / flush 时对端走了：连接类异常，或写超时（socket.timeout 即 TimeoutError）。"""
    return is_client_gone(exc) or isinstance(exc, TimeoutError)


from .routing import match_route


class HandlerBase(BaseHTTPRequestHandler):
    """所有路由 Mixin 的公共基类（原 api.py Handler 的底座部分）。"""

    server_version = "MyRAG/1.0"

    def log_message(self, fmt: str, *args) -> None:  # 安静一点，只在出错时说话
        pass

    def finish(self) -> None:  # noqa: N802  BaseHTTPRequestHandler 钩子
        """每请求收尾：释放请求级 kb 绑定。

        放在 finish 而不是各 handler 里，是因为退出路径太多（return / 各种 except），
        只有框架的 finish 能保证每条路径都走到，避免 contextvar 泄漏到下一请求。
        """
        token = getattr(self, "_request_kb_token", None)
        if token is not None:
            try:
                kb.reset_request_kb(token)
            finally:
                self._request_kb_token = None
        try:
            super().finish()
        except OSError as exc:
            # 连接已被对端重置时，框架收尾 flush 响应缓冲区会抛 10053/10054：
            # 请求本身已经处理完，这里只安静关连接，不再往上抛给 socketserver 打栈。
            if not _is_abort(exc):
                raise
            self._client_gone = True

    def handle(self) -> None:
        """客户端请求还没发完就断开（readline 抛 10053）时安静收尾。

        否则 socketserver 会走 handle_error，把一次普通断连记成服务端异常。
        """
        try:
            super().handle()
        except OSError as exc:
            if not _is_abort(exc):
                raise
            self._client_gone = True
            _log.debug("客户端建连阶段断开：%s", self._ip())

    def _send_html(self, status: int, page: str, headers: dict | None = None) -> None:
        """给星云图谱用：整页 HTML 直出，前端塞进 iframe 里跑。"""
        body = page.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        trace = tracing.current()
        if trace:
            self.send_header("X-Request-Id", trace)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        try:
            self.end_headers()
            self.wfile.write(body)
        except OSError as exc:
            if not _is_abort(exc):
                raise
            self._client_gone = True
            _log.debug(
                "客户端提前断开：%s %s", getattr(self, "command", "?"), urlparse(self.path).path
            )

    def _send_bytes(
        self,
        status: int,
        payload: bytes,
        content_type: str,
        headers: dict | None = None,
    ) -> None:
        """二进制直出：原文下载用。

        为什么不复用 _send：JSON 得 base64 包一层，几十兆的 PDF 会白涨 33%
        还要多占一倍内存；下载本来就是流，直接写字节最省。
        收尾逻辑与 _send_html 一致（CORS、链路 id、客户端断连静默）。
        """
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header(
            "Access-Control-Expose-Headers", "Content-Disposition, Content-Length"
        )
        self.send_header("Cache-Control", "private, max-age=0, must-revalidate")
        trace = tracing.current()
        if trace:
            self.send_header("X-Request-Id", trace)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        try:
            self.end_headers()
            self.wfile.write(payload)
        except OSError as exc:
            if not _is_abort(exc):
                raise
            self._client_gone = True
            _log.debug(
                "客户端提前断开：%s %s",
                getattr(self, "command", "?"),
                urlparse(self.path).path,
            )

    def _log_usage(self, status: int, trace: str) -> None:
        """统一出口记一条请求流水：覆盖所有分支（含 401/403/429/404/500）。

        一次请求只记一条（_send 在异常兜底里可能二次调用，用标志位去重）。
        必须在 `end_headers()` 之前调用：响应头一 flush，客户端就可能立刻
        拿着 X-Request-Id 去查回放，先记账才能保证「刚报障就能查到」。
        """
        if getattr(self, "_usage_logged", False):
            return
        self._usage_logged = True
        started = getattr(self, "_req_start", None)
        latency = int((time.perf_counter() - started) * 1000) if started else 0
        api_usage.record(
            getattr(self, "command", ""),
            self.path,
            status,
            latency,
            user=getattr(self, "user", None),
            key=getattr(self, "key", None),
            kb_id="",
            ip=self._ip(),
            trace=trace or "",
        )

    def _send(self, status: int, payload: dict, headers: dict | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        trace = tracing.current()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header(
                "Access-Control-Allow-Headers",
                "Content-Type, Authorization, X-Filename, X-KB-Id, X-Request-Id",
            )
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            # 每个响应都带回链路 id，用户报障时只要这一串就能查到全程日志
            if trace:
                self.send_header("X-Request-Id", trace)
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            if status >= 400:
                # 失败请求统一落盘，方便在「系统设置 → 运行日志」里定位问题
                detail = ""
                if isinstance(payload, dict):
                    detail = str(payload.get("error") or payload.get("message") or "")
                log_fn = _log.error if status >= 500 else _log.warning
                log_fn(
                    "%s %s -> %s %s",
                    getattr(self, "command", "?"),
                    urlparse(self.path).path,
                    status,
                    detail[:300],
                )
            # 先记账再 flush 响应头：客户端拿到响应的同一刻，trace 已经可回放
            self._log_usage(status, trace)
            self.end_headers()
            self.wfile.write(body)
        except OSError as exc:
            # 客户端提前断开（刷新 / 关页 / 探测脚本超时）：连接已经不可写，
            # 不是服务端故障 —— 不记 ERROR、不再尝试补发 500，只留一条调试线索。
            if not _is_abort(exc):
                raise
            self._client_gone = True
            _log.debug(
                "客户端提前断开：%s %s", getattr(self, "command", "?"), urlparse(self.path).path
            )

    def _ip(self) -> str:
        return self.client_address[0] if self.client_address else ""

    @staticmethod
    def _auth_required() -> bool:
        """本次部署到底要不要凭据：AUTH_ENABLED 或显式设了共享 API_TOKEN 都算要。"""
        return bool(AUTH_ENABLED or os.getenv("API_TOKEN", "").strip())

    def _has_credentials(self) -> bool:
        return bool((self.headers.get("Authorization") or "").strip())

    def _enter(self) -> bool:
        """鉴权 + 限流 + 绑定当前用户。

        支持三种身份：
            Bearer mrag_xxx   API Key（可限 scope 与 rpm）
            Bearer <API_TOKEN> 兼容旧的共享密钥，等同管理员
            无凭据            仅当 AUTH_ENABLED=false（单机模式）时放行
        """
        ip = self._ip()
        header = (self.headers.get("Authorization") or "").strip()
        shared = os.getenv("API_TOKEN", "").strip()

        self.user = None
        self.key = None
        try:
            if header.startswith("Bearer mrag_"):
                self.user, self.key = api_keys.verify(header, ip)
            elif shared and header == f"Bearer {shared}":
                self.user = auth.find_user(
                    os.getenv("ADMIN_USERNAME", "admin")
                ) or auth.SYSTEM
            elif header.startswith("Bearer ") and auth.resolve_session(
                header[7:].strip()
            ):
                # /auth/login 换来的会话 token，适合脚本与外部系统临时调用
                self.user = auth.resolve_session(header[7:].strip())
            elif shared or AUTH_ENABLED:
                raise auth.AuthError(
                    "未授权：请在 Authorization 里带 Bearer <API Key>；"
                    "Key 可在界面的「API Key」面板创建。"
                )
            else:
                self.user = auth.SYSTEM
        except auth.AuthError as exc:
            oplog.log(
                "login_failed",
                target=header[:28],
                ok=False,
                detail=str(exc),
                ip=ip,
            )
            self._send(401, {"error": str(exc)})
            return False

        auth.set_current_user(self.user)

        # 用量配额：QUOTA_ENFORCE=true 时超额直接 429；关闭时只统计不拦截。
        # 只对「消耗资源」的接口生效（query / agent / 技能 / 工作流 / 上传），
        # 读状态类接口（health / stats / documents / metrics ...）一律放行，
        # 否则用户超额后连「查自己用了多少」都做不到。
        try:
            _quota_path = urlparse(self.path).path
            _billable = _quota_path in (
                "/query", "/agent", "/search", "/skills/run", "/workflows/run", "/upload"
            ) or _quota_path.startswith("/summaries/")
            if _billable:
                quota_error = usagestore.check_quota(self.user.id)
                if quota_error:
                    self._send(429, {"error": quota_error})
                    return False
        except Exception:
            pass  # 配额检查失败不能拖垮鉴权

        # 限流：Key 自己的 rpm 优先，其次按用户、按 IP 各一层。
        # 轻量只读接口（_RATE_LIMIT_EXEMPT）跳过：前端首屏并发拉健康/资料/指纹/文档时不占桶。
        route_path = urlparse(self.path).path
        if route_path not in _RATE_LIMIT_EXEMPT:
            try:
                scope = f"key:{self.key['id']}" if self.key else f"user:{self.user.id}"
                rpm = (self.key or {}).get("rpm") or RATE_LIMIT_RPM
                # 只有读请求能进独立额度：写操作（上传、保存设置）还是要吃用户主桶
                poll_rpm = (
                    _POLL_BUDGET.get(route_path)
                    if self.command in ("GET", "HEAD")
                    else None
                )
                if poll_rpm:
                    # 轮询接口走独立桶：不挤占业务请求的额度，也不吃 IP 层的令牌。
                    # 前端开几个标签就有几条轮询流，让它们连累页面主请求（429 一片）
                    # 是得不偿失的；这里已按「标签数 × 轮询频率」留了足够额度。
                    ratelimit.check(
                        f"poll{scope}:{route_path}",
                        poll_rpm,
                        "任务轮询",
                        burst=max(10, poll_rpm // 4),
                    )
                else:
                    # 桶容量按 rpm 的一半给（最多 30）：既允许页面一屏并发几个请求，
                    # 又不会让「限 2 次/分钟」的 Key 瞬间打出几十次
                    ratelimit.check(
                        scope, rpm, scope, burst=max(RATE_LIMIT_BURST, min(int(rpm) // 2, 30))
                    )
                    # IP 这一层是防滥用的安全网，不该卡住正常的连续调用：
                    # 桶给大一些，只拦「同一台机器疯狂刷接口」的情况
                    ratelimit.check(
                        f"ip:{ip}",
                        RATE_LIMIT_RPM * 2,
                        "同 IP 请求过多",
                        burst=max(30, RATE_LIMIT_BURST),
                    )
            except ratelimit.RateLimited as exc:
                self._send(
                    429,
                    {"error": str(exc), "retry_after": exc.retry_after},
                    {"Retry-After": str(int(exc.retry_after) + 1)},
                )
                return False
        return True

    def _select_kb(self) -> None:
        """允许用 X-KB-Id 头或 ?kb= 指定本次请求操作哪个库（仍受 ACL 约束）。"""
        wanted = (
            self.headers.get("X-KB-Id")
            or parse_qs(urlparse(self.path).query).get("kb", [None])[0]
        )
        if not wanted:
            return
        if self.key and "*" not in (self.key.get("scopes") or ["*"]):
            if wanted not in api_keys.allowed_kbs(self.user, self.key):
                raise PermissionError(f"该 API Key 没有知识库「{wanted}」的权限。")
        # 同时过 ACL：X-KB-Id 来自客户端，不能只靠 Key scope 放行。
        access.assert_read(wanted, user=self.user)
        # 绑到「本次请求」而非持久 kb_state：同一用户并发两个请求各用各的库，
        # 不会互相覆盖。token 存在实例上，请求结束由 _send 统一释放。
        token = kb.bind_request_kb(wanted)
        self._request_kb_token = token

    def _current_kb(self) -> str:
        return kb.active_kb_id()

    def _require_admin(self) -> bool:
        if self.user and self.user.is_admin:
            return True
        self._send(403, {"error": "该操作需要管理员权限。"})
        return False

    def _deny_scope(self, kb_id: str) -> bool:
        """Key 的 scope 收窄：即便是同一个账号，Key 也只能碰授权的库。"""
        if not self.key:
            return False
        scopes = self.key.get("scopes") or ["*"]
        if "*" in scopes:
            return False
        if kb_id in scopes:
            return False
        self._send(403, {"error": f"该 API Key 未授权访问知识库「{kb_id}」。"})
        return True

    def _body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return b""
        if length > MAX_BODY:
            # 先把请求体吃掉再回错：直接关连接会让客户端拿不到这条提示，
            # 浏览器/urllib 只报「连接中断、上传失败」，用户不知道是文件太大。
            self._discard_body(length)
            raise PayloadTooLarge(
                f"文件过大：单个文件上限 {MAX_UPLOAD_MB:.0f} MB，"
                f"本次约 {length / 1048576:.1f} MB"
            )
        return self.rfile.read(length)

    def _discard_body(self, length: int) -> None:
        """读掉超限的请求体（有上限地丢弃），保证 413 能被客户端完整读到。"""
        remaining = int(length)
        budget = MAX_DRAIN_BYTES
        while remaining > 0 and budget > 0:
            try:
                chunk = self.rfile.read(min(65536, remaining, budget))
            except OSError:
                break
            if not chunk:
                break
            remaining -= len(chunk)
            budget -= len(chunk)
        if remaining > 0:
            # 实在太大：不再等这个客户端，直接断开，别让线程被占住
            self.close_connection = True

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._send(204, {})

    def _start_request(self) -> None:
        """每个请求开头调一次：重置统计标志位并开计时。"""
        self._req_start = time.perf_counter()
        self._usage_logged = False
        self._request_kb_token = None

    def do_GET(self) -> None:  # noqa: N802
        try:
            self._do_GET()
        except Exception as exc:  # 读接口未捕获异常也写进日志，否则只剩控制台一行
            if is_client_gone(exc):
                _log.debug("客户端提前断开：GET %s", urlparse(self.path).path)
                return
            _log.exception("处理 GET %s 失败", urlparse(self.path).path)
            try:
                self._send(500, {"error": f"{type(exc).__name__}: {exc}"})
            except Exception:
                pass

    def _do_GET(self) -> None:
        self._start_request()
        tracing.new_trace()
        path = urlparse(self.path).path
        parsed = urlparse(self.path)
        # 健康检查（容器探针 / 监控 / 启停脚本）不能要求凭据，否则
        # AUTH_ENABLED=true 时 docker healthcheck 永远是 401 → 容器永远 unhealthy。
        # 无凭据只回最小存活信息；带上凭据仍走完整 /health（前端要读库/索引状态）。
        if path in ("/health", "/") and self._auth_required() and not self._has_credentials():
            self._send(
                200,
                {
                    "status": "ok",
                    "service": "myrag",
                    "auth_required": True,
                    "detail": "带 Authorization: Bearer <API Key> 可获取完整状态",
                },
            )
            return
        if not self._enter():
            return
        try:
            self._select_kb()
        except PermissionError as exc:
            self._send(403, {"error": str(exc)})
            return
        except KeyError as exc:
            self._send(404, {"error": str(exc).strip("'")})
            return

        handler = match_route("GET", path)
        if handler is None:
            self._send(404, {"error": f"未知路径 {path}"})
            return
        return getattr(self, handler)(path, parsed)

    def do_POST(self) -> None:  # noqa: N802
        self._start_request()
        tracing.new_trace()
        parsed = urlparse(self.path)
        path = parsed.path
        if parsed.path in ("/auth/login", "/login"):
            try:
                self._handle_login()
            except auth.AuthError as exc:
                self._send(401, {"error": str(exc)})
            except ValueError as exc:
                self._send(400, {"error": str(exc)})
            return

        # IM 回调走平台自己的验签，不能要求 Bearer（企业微信/钉钉/飞书不会带）
        if parsed.path.startswith("/webhook/"):
            self._handle_webhook(parsed)
            return

        # 前端异常上报：不需要登录态，登录页出问题也能留下线索
        if parsed.path == "/client-log":
            self._handle_client_log()
            return

        if not self._enter():
            return
        try:
            self._select_kb()
            handler = match_route("POST", path)
            if handler is None:
                self._send(404, {"error": f"未知路径 {parsed.path}"})
                return
            return getattr(self, handler)(path, parsed)
        except PermissionError as exc:
            self._send(403, {"error": str(exc)})
        except auth.AuthError as exc:
            self._send(401, {"error": str(exc)})
        except ratelimit.RateLimited as exc:
            self._send(429, {"error": str(exc)})
        except PayloadTooLarge as exc:
            # 413 而不是 400：前端/脚本能一眼区分「这个文件太大」和「参数写错了」
            self._send(413, {"error": str(exc)})
        except ValueError as exc:
            self._send(400, {"error": str(exc)})
        except KeyError as exc:
            self._send(404, {"error": str(exc).strip("'")})
        except skillstore.SkillError as exc:
            self._send(400, {"error": str(exc)})
        except models.ModelError as exc:
            self._send(400, {"error": str(exc)})
        except (EmbeddingError, RAGError) as exc:
            _log.exception("处理 %s %s 失败", getattr(self, "command", "?"), parsed.path)
            self._send(500, {"error": str(exc)})
        except Exception as exc:  # 兜底，避免服务端直接抛栈
            if is_client_gone(exc):
                # 读请求体 / 写响应时对端断开（10053/10054）：不算服务端故障
                _log.debug("客户端提前断开：%s %s", getattr(self, "command", "?"), parsed.path)
                return
            _log.exception("处理 %s %s 失败", getattr(self, "command", "?"), parsed.path)
            self._send(500, {"error": f"{type(exc).__name__}: {exc}"})

    def do_DELETE(self) -> None:  # noqa: N802
        self._start_request()
        tracing.new_trace()
        path = urlparse(self.path).path
        parsed = urlparse(self.path)
        if not self._enter():
            return
        try:
            self._select_kb()
            handler = match_route("DELETE", path)
            if handler is None:
                self._send(404, {"error": f"未知路径 {path}"})
                return
            return getattr(self, handler)(path, parsed)
        except PermissionError as exc:
            self._send(403, {"error": str(exc)})
        except auth.AuthError as exc:
            self._send(400, {"error": str(exc)})
        except ValueError as exc:
            self._send(400, {"error": str(exc)})
        except KeyError as exc:
            self._send(404, {"error": str(exc).strip("'")})
        except Exception as exc:  # 兜底记录，避免删除失败时前端只看到 500 而日志里没线索
            if is_client_gone(exc):
                _log.debug("客户端提前断开：%s %s", getattr(self, "command", "?"), path)
                return
            _log.exception("处理 %s %s 失败", getattr(self, "command", "?"), path)
            self._send(500, {"error": f"{type(exc).__name__}: {exc}"})
