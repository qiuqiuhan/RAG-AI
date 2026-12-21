"""HTTP 处理器底座：连接/鉴权/限流/统一响应，以及 GET/POST/DELETE 的分发骨架。

具体路由的处理体在各 routes/*.py 的 Mixin 里；这里只保留分发与公共能力。
"""

from __future__ import annotations

import argparse
import base64
import email
import json
import os
import socket
import time
import uuid
from email import policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from src.config import (
    AGENT_MAX_STEPS,
    AUTH_ENABLED,
    EMBEDDING_MODEL,
    MAX_UPLOAD_MB,
    MIN_RERANK_SCORE,
    MIN_SIMILARITY,
    RATE_LIMIT_BURST,
    RATE_LIMIT_RPM,
    TOP_K,
    USE_RERANKER,
)
from src import access, api_keys, auth, jobs, models, oplog, ratelimit, tracing
from src import profile as profilemod
from src import cache as qa_cache
from src import kb
from src.ingest import (
    delete_document,
    ingest_uploaded_file,
    list_documents,
    rebuild_index,
)
from src.rag import answer_question, RAGError
from src.retriever import retrieve
from src.advanced_rag import MODE_LABELS, normalize_mode, retrieve_advanced
from src import chunker
from src.vector_store import count_chunks, drop_kb_cache, EmbeddingError, backend_info
from src import skills as skillstore
from src.agent import registry as tool_registry
from src.agent.loop import collect_agent
from src.agent.types import ToolContext
from src.skills import answer_skill
from src import db, evalkit, telemetry
from src import stats as statsmod
from src import versions as versionstore
from src import summaries as summarystore
from src import kg as kgstore
from src import nebula
from src import chats as chatstore
from src import workflows as workflowstore
from src import memory as memorystore
from src import api_usage, usage as usagestore, rbac, log_viewer
from src import faithfulness, resilience, backup, migrations, vector_store as vsstore
from src import knowledge_ops as opsstore
from src import integrations as integ
from src import decisions as decisionstore
from src.decisions import analytics as decanalytics
from src import ecosystem as ecosys
from src.ecosystem import billing as ecbilling
from src.ecosystem import developer as ecdeveloper
from src.ecosystem import market as ecmarket
from src.ecosystem import store as ecstore
from src.ecosystem import tenant as ectenant
from src import frontier as frontstore
from src.retrieval_result import parse_hits, parse_result, score_of
from src.frontier import store as frstore
from src.frontier import agentic as fragentic
from src.frontier import evaluation as freval
from src.frontier import graphrag as frgraph
from src.frontier import multimodal as frmedia
from src.frontier import swarm as frswarm
from src.logging_setup import get_logger

_log = get_logger("api")
_web_log = get_logger("web")

MAX_BODY = int(MAX_UPLOAD_MB * 1024 * 1024) + 1024 * 1024

_SETTINGS_RETRIEVAL_KEY = "retrieval_settings"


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
        super().finish()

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
        self.end_headers()
        self.wfile.write(body)

    def _send(self, status: int, payload: dict, headers: dict | None = None) -> None:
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
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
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
        trace = tracing.current()
        if trace:
            self.send_header("X-Request-Id", trace)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)
        # 统一出口记一条请求流水：覆盖所有分支（含 401/403/429/404/500）。
        # 一次请求只记一条（_send 在异常兜底里可能二次调用，用标志位去重）。
        if not getattr(self, "_usage_logged", False):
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

    def _ip(self) -> str:
        return self.client_address[0] if self.client_address else ""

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

        # 限流：Key 自己的 rpm 优先，其次按用户、按 IP 各一层
        try:
            scope = f"key:{self.key['id']}" if self.key else f"user:{self.user.id}"
            rpm = (self.key or {}).get("rpm") or RATE_LIMIT_RPM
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
            raise ValueError(f"请求体过大，上限 {MAX_UPLOAD_MB:.0f} MB")
        return self.rfile.read(length)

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

        if path in ("/health", "/"):
            return self._r_get_health(path, parsed)
        elif path == "/documents":
            return self._r_get_documents(path, parsed)
        elif path == "/stats":
            # 当前库也要过 ACL：和 /stats/<id> 同一道闸门，不能因为没带 id 就跳过
            return self._r_get_stats(path, parsed)
        elif path.startswith("/stats/"):
            return self._r_get_stats_prefix(path, parsed)
        elif path == "/ops":
            return self._r_get_ops(path, parsed)
        elif path == "/settings":
            return self._r_get_settings(path, parsed)
        elif path == "/profile":
            return self._r_get_profile(path, parsed)
        elif path.startswith("/ops/"):
            return self._r_get_ops_prefix(path, parsed)
        elif path.startswith("/documents/") and path.endswith("/versions"):
            return self._r_get_documents_versions(path, parsed)
        elif path == "/versions":
            return self._r_get_versions(path, parsed)
        elif path == "/summaries":
            return self._r_get_summaries(path, parsed)
        elif path.startswith("/summaries/document/"):
            return self._r_get_summaries_document_prefix(path, parsed)
        elif path == "/summaries/kb":
            return self._r_get_summaries_kb(path, parsed)
        elif path == "/graph":
            return self._r_get_graph(path, parsed)
        elif path == "/graph/nebula":
            # 与旧版 Streamlit 完全同一套渲染：src/nebula.py 的交互画布
            return self._r_get_graph_nebula(path, parsed)
        elif path == "/graph/search":
            return self._r_get_graph_search(path, parsed)
        elif path == "/memories":
            return self._r_get_memories(path, parsed)
        elif path == "/models/capabilities":
            # 统一模型适配层：五类能力一处可读，telemetry_kind 用于监控聚合
            return self._r_get_models_capabilities(path, parsed)
        elif path == "/models/routes":
            return self._r_get_models_routes(path, parsed)
        elif path == "/workflows":
            return self._r_get_workflows(path, parsed)
        elif path.startswith("/workflows/"):
            return self._r_get_workflows_prefix(path, parsed)
        elif path == "/chats":
            return self._r_get_chats(path, parsed)
        elif path.startswith("/chats/") and path.endswith("/export"):
            return self._r_get_chats_export(path, parsed)
        elif path.startswith("/chats/"):
            return self._r_get_chats_prefix(path, parsed)
        elif path == "/permissions":
            return self._r_get_permissions(path, parsed)
        elif path == "/knowledge_bases":
            return self._r_get_knowledge_bases(path, parsed)
        elif path == "/skills":
            return self._r_get_skills(path, parsed)
        elif path == "/tools":
            return self._r_get_tools(path, parsed)
        elif path == "/me":
            return self._r_get_me(path, parsed)
        elif path == "/models":
            return self._r_get_models(path, parsed)
        elif path == "/jobs":
            return self._r_get_jobs(path, parsed)
        elif path == "/logs":
            return self._r_get_logs(path, parsed)
        elif path == "/users":
            return self._r_get_users(path, parsed)
        elif path == "/api_keys":
            return self._r_get_api_keys(path, parsed)
        elif path.startswith("/api_keys/") and path.endswith("/usage"):
            return self._r_get_api_keys_usage(path, parsed)
        elif path == "/cache":
            return self._r_get_cache(path, parsed)
        elif path == "/metrics":
            return self._r_get_metrics(path, parsed)
        elif path == "/api_usage":
            return self._r_get_api_usage(path, parsed)
        elif path == "/usage":
            return self._r_get_usage(path, parsed)
        elif path == "/usage/quota":
            return self._r_get_usage_quota(path, parsed)
        elif path == "/system_logs":
            return self._r_get_system_logs(path, parsed)
        elif path == "/rbac":
            return self._r_get_rbac(path, parsed)
        elif path == "/circuit/status":
            return self._r_get_circuit_status(path, parsed)
        elif path == "/backups":
            return self._r_get_backups(path, parsed)
        elif path.startswith("/backups/") and path.endswith("/verify"):
            return self._r_get_backups_verify(path, parsed)
        elif path == "/migrations/status":
            return self._r_get_migrations_status(path, parsed)
        elif path == "/index/fingerprint":
            return self._r_get_index_fingerprint(path, parsed)
        elif path == "/eval/datasets":
            return self._r_get_eval_datasets(path, parsed)
        elif path == "/eval/runs":
            return self._r_get_eval_runs(path, parsed)
        elif path.startswith("/eval/runs/"):
            return self._r_get_eval_runs_prefix(path, parsed)
        elif path == "/integrations":
            return self._r_get_integrations(path, parsed)
        elif path.startswith("/integrations/"):
            return self._r_get_integrations_prefix(path, parsed)
        elif path == "/decisions":
            return self._r_get_decisions(path, parsed)
        elif path == "/decisions/runs":
            return self._r_get_decisions_runs(path, parsed)
        elif path.startswith("/decisions/runs/"):
            return self._r_get_decisions_runs_prefix(path, parsed)
        elif path == "/decisions/tickets":
            return self._r_get_decisions_tickets(path, parsed)
        elif path.startswith("/decisions/tickets/"):
            return self._r_get_decisions_tickets_prefix(path, parsed)
        elif path == "/decisions/plan":
            return self._r_get_decisions_plan(path, parsed)
        elif path == "/decisions/crosskb":
            return self._r_get_decisions_crosskb(path, parsed)
        elif path == "/decisions/advice":
            return self._r_get_decisions_advice(path, parsed)
        elif path == "/ecosystem":
            return self._r_get_ecosystem(path, parsed)
        elif path == "/ecosystem/market":
            return self._r_get_ecosystem_market(path, parsed)
        elif path == "/ecosystem/plugins":
            return self._r_get_ecosystem_plugins(path, parsed)
        elif path == "/ecosystem/developers":
            return self._r_get_ecosystem_developers(path, parsed)
        elif path == "/ecosystem/apps":
            return self._r_get_ecosystem_apps(path, parsed)
        elif path == "/ecosystem/tenants":
            return self._r_get_ecosystem_tenants(path, parsed)
        elif path.startswith("/ecosystem/tenants/"):
            return self._r_get_ecosystem_tenants_prefix(path, parsed)
        elif path == "/ecosystem/plans":
            return self._r_get_ecosystem_plans(path, parsed)
        elif path == "/ecosystem/invoices":
            return self._r_get_ecosystem_invoices(path, parsed)
        elif path.startswith("/ecosystem/invoices/"):
            return self._r_get_ecosystem_invoices_prefix(path, parsed)
        elif path == "/ecosystem/docs":
            return self._r_get_ecosystem_docs(path, parsed)
        elif path == "/ecosystem/events":
            return self._r_get_ecosystem_events(path, parsed)
        elif path == "/frontier":
            return self._r_get_frontier(path, parsed)
        elif path == "/frontier/capabilities":
            return self._r_get_frontier_capabilities(path, parsed)
        elif path == "/frontier/runs":
            return self._r_get_frontier_runs(path, parsed)
        elif path.startswith("/frontier/runs/"):
            return self._r_get_frontier_runs_prefix(path, parsed)
        elif path == "/frontier/trend":
            return self._r_get_frontier_trend(path, parsed)
        elif path == "/frontier/patches":
            return self._r_get_frontier_patches(path, parsed)
        elif path == "/frontier/media/capabilities":
            return self._r_get_frontier_media_capabilities(path, parsed)
        elif path == "/frontier/roles":
            return self._r_get_frontier_roles(path, parsed)
        else:
            self._send(404, {"error": f"未知路径 {path}"})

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
            if parsed.path == "/profile/avatar":
                return self._r_post_profile_avatar(path, parsed)
            elif parsed.path == "/upload":
                return self._r_post_upload(path, parsed)
            elif parsed.path in ("/query", "/search"):
                return self._r_post_query_search(path, parsed)
            elif parsed.path == "/knowledge_bases":
                return self._r_post_knowledge_bases(path, parsed)
            elif (
                parsed.path.startswith("/knowledge_bases/")
                and parsed.path.endswith("/rename")
            ):
                return self._r_post_knowledge_bases_rename(path, parsed)
            elif (
                parsed.path.startswith("/knowledge_bases/")
                and parsed.path.endswith("/activate")
            ):
                return self._r_post_knowledge_bases_activate(path, parsed)
            elif parsed.path == "/graph/build":
                return self._r_post_graph_build(path, parsed)
            elif parsed.path == "/graph/clear":
                return self._r_post_graph_clear(path, parsed)
            elif parsed.path == "/graph/import":
                return self._r_post_graph_import(path, parsed)
            elif parsed.path == "/rebuild":
                return self._r_post_rebuild(path, parsed)
            elif parsed.path == "/settings":
                return self._r_post_settings(path, parsed)
            elif parsed.path.startswith("/summaries/document/") and parsed.path.endswith("/generate"):
                return self._r_post_summaries_document_generate(path, parsed)
            elif parsed.path == "/summaries/kb/generate":
                return self._r_post_summaries_kb_generate(path, parsed)
            elif parsed.path == "/graph/build":
                return self._r_post_graph_build_2(path, parsed)
            elif parsed.path == "/graph/import":
                return self._r_post_graph_import_2(path, parsed)
            elif parsed.path == "/ops/sync":
                return self._r_post_ops_sync(path, parsed)
            elif parsed.path == "/ops/duplicates/remove":
                return self._r_post_ops_duplicates_remove(path, parsed)
            elif parsed.path == "/ops/draft":
                return self._r_post_ops_draft(path, parsed)
            elif parsed.path.startswith("/integrations/"):
                # 集成配置是平台级能力（密钥、回调地址），只给管理员
                return self._r_post_integrations_prefix(path, parsed)
            elif parsed.path.startswith("/versions/") and parsed.path.endswith("/restore"):
                return self._r_post_versions_restore(path, parsed)
            elif parsed.path.startswith("/versions/") and parsed.path.endswith("/delete"):
                return self._r_post_versions_delete(path, parsed)
            elif parsed.path == "/permissions/visibility":
                return self._r_post_permissions_visibility(path, parsed)
            elif parsed.path == "/permissions/members":
                return self._r_post_permissions_members(path, parsed)
            elif parsed.path == "/eval/run":
                return self._r_post_eval_run(path, parsed)
            elif parsed.path == "/agent":
                return self._r_post_agent(path, parsed)
            elif parsed.path in ("/skills/run", "/skills"):
                return self._r_post_skills_run_skills(path, parsed)
            elif parsed.path == "/models/save":
                return self._r_post_models_save(path, parsed)
            elif parsed.path == "/models/delete":
                return self._r_post_models_delete(path, parsed)
            elif parsed.path == "/models/activate":
                return self._r_post_models_activate(path, parsed)
            elif parsed.path == "/models/route":
                return self._r_post_models_route(path, parsed)
            elif parsed.path == "/models/check":
                return self._r_post_models_check(path, parsed)
            elif parsed.path == "/usage/quota":
                return self._r_post_usage_quota(path, parsed)
            elif parsed.path == "/rbac/role":
                return self._r_post_rbac_role(path, parsed)
            elif parsed.path == "/rbac/reset":
                return self._r_post_rbac_reset(path, parsed)
            elif parsed.path == "/hallucination/check":
                return self._r_post_hallucination_check(path, parsed)
            elif parsed.path == "/circuit/reset":
                return self._r_post_circuit_reset(path, parsed)
            elif parsed.path == "/backups":
                return self._r_post_backups(path, parsed)
            elif parsed.path == "/backups/prune":
                return self._r_post_backups_prune(path, parsed)
            elif parsed.path.startswith("/backups/") and parsed.path.endswith("/restore"):
                return self._r_post_backups_restore(path, parsed)
            elif parsed.path == "/migrations/up":
                return self._r_post_migrations_up(path, parsed)
            elif parsed.path == "/migrations/down":
                return self._r_post_migrations_down(path, parsed)
            elif parsed.path == "/index/export":
                return self._r_post_index_export(path, parsed)
            elif parsed.path == "/index/import":
                return self._r_post_index_import(path, parsed)
            elif parsed.path.startswith("/api_keys/") and parsed.path.endswith("/rotate"):
                return self._r_post_api_keys_rotate(path, parsed)
            elif parsed.path == "/api_usage/prune":
                return self._r_post_api_usage_prune(path, parsed)
            elif parsed.path == "/memories":
                return self._r_post_memories(path, parsed)
            elif parsed.path == "/workflows/run":
                return self._r_post_workflows_run(path, parsed)
            elif parsed.path == "/memories/extract":
                return self._r_post_memories_extract(path, parsed)
            elif parsed.path in ("/auth/login", "/login"):
                return self._r_post_auth_login_login(path, parsed)
            elif parsed.path in ("/auth/logout", "/logout"):
                return self._r_post_auth_logout_logout(path, parsed)
            elif parsed.path == "/api_keys":
                return self._r_post_api_keys(path, parsed)
            elif parsed.path == "/users":
                return self._r_post_users(path, parsed)
            elif parsed.path.startswith("/jobs/") and parsed.path.endswith("/cancel"):
                return self._r_post_jobs_cancel(path, parsed)
            elif parsed.path == "/decisions/team":
                return self._r_post_decisions_team(path, parsed)
            elif parsed.path == "/decisions/plan":
                return self._r_post_decisions_plan(path, parsed)
            elif parsed.path in ("/decisions/analyze", "/decisions/crosskb"):
                return self._r_post_decisions_analyze_decisions_crosskb(path, parsed)
            elif parsed.path == "/decisions/tickets":
                return self._r_post_decisions_tickets(path, parsed)
            elif (
                parsed.path.startswith("/decisions/tickets/")
                and parsed.path.endswith("/decide")
            ):
                return self._r_post_decisions_tickets_decide(path, parsed)
            elif parsed.path.startswith("/ecosystem/"):
                return self._r_post_ecosystem_prefix(path, parsed)
            elif parsed.path.startswith("/frontier/"):
                return self._r_post_frontier_prefix(path, parsed)
            else:
                self._send(404, {"error": f"未知路径 {parsed.path}"})
        except PermissionError as exc:
            self._send(403, {"error": str(exc)})
        except auth.AuthError as exc:
            self._send(401, {"error": str(exc)})
        except ratelimit.RateLimited as exc:
            self._send(429, {"error": str(exc)})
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
            if path.startswith("/documents/"):
                return self._r_delete_documents_prefix(path, parsed)
            elif path.startswith("/knowledge_bases/"):
                return self._r_delete_knowledge_bases_prefix(path, parsed)
            elif path.startswith("/api_keys/"):
                return self._r_delete_api_keys_prefix(path, parsed)
            elif path.startswith("/users/"):
                return self._r_delete_users_prefix(path, parsed)
            elif path.startswith("/versions/"):
                return self._r_delete_versions_prefix(path, parsed)
            elif path.startswith("/summaries/"):
                return self._r_delete_summaries_prefix(path, parsed)
            elif path == "/graph":
                return self._r_delete_graph(path, parsed)
            elif path.startswith("/memories/"):
                return self._r_delete_memories_prefix(path, parsed)
            elif path.startswith("/chats/"):
                return self._r_delete_chats_prefix(path, parsed)
            elif path.startswith("/permissions/members/"):
                return self._r_delete_permissions_members_prefix(path, parsed)
            elif path.startswith("/decisions/runs/"):
                return self._r_delete_decisions_runs_prefix(path, parsed)
            elif path.startswith("/frontier/runs/"):
                return self._r_delete_frontier_runs_prefix(path, parsed)
            elif path == "/profile/avatar":
                return self._r_delete_profile_avatar(path, parsed)
            else:
                self._send(404, {"error": f"未知路径 {path}"})
        except PermissionError as exc:
            self._send(403, {"error": str(exc)})
        except auth.AuthError as exc:
            self._send(400, {"error": str(exc)})
        except ValueError as exc:
            self._send(400, {"error": str(exc)})
        except KeyError as exc:
            self._send(404, {"error": str(exc).strip("'")})
        except Exception as exc:  # 兜底记录，避免删除失败时前端只看到 500 而日志里没线索
            _log.exception("处理 %s %s 失败", getattr(self, "command", "?"), path)
            self._send(500, {"error": f"{type(exc).__name__}: {exc}"})
