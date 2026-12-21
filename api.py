"""MyRAG AI 的 HTTP 接口：只依赖标准库，不需要额外安装。

    python api.py                # 默认 127.0.0.1:8600
    python api.py --port 8600

接口：
    GET  /health                服务与知识库状态
    GET  /documents             当前知识库的文档列表
    POST /upload                上传文件（multipart 或裸字节 + X-Filename）
    POST /search                只做检索，不调用大模型
    POST /query                 检索 + 生成答案（返回答案与引用来源）
    DELETE /documents/<id>      删除文档
    GET  /knowledge_bases       知识库列表
    POST /knowledge_bases       新建 {"name": "..."}
    POST /knowledge_bases/<id>/activate   切换当前库
    DELETE /knowledge_bases/<id>          删除库（?confirm=1）
    POST /rebuild               重建索引 {"full": false}
    GET  /stats[?days=7]        当前库统计（版本 / 摘要 / 图谱 / 标签维度）
    GET  /documents/<id>/versions    文档版本列表
    POST /versions/<id>/restore      回滚到某个版本
    GET  /summaries             已保存的摘要（?type=document|kb）
    POST /summaries/document/<id>/generate  生成单文档摘要
    POST /summaries/kb/generate              生成知识库总览摘要
    GET  /graph                 知识图谱（实体 + 关系 + 统计）
    POST /graph/build           本地构建 / 重建图谱（allow_remote=true 需显式授权）
    POST /graph/import          导入用户自己的实体关系 JSON
    GET  /permissions           当前库权限概览
    POST /permissions/members   授权成员（需库管理权限）
    GET  /memories              当前用户的长期记忆列表
    POST /memories              新增记忆 {"content", "kind", "kb_id"}
    DELETE /memories/<id>       删除一条记忆
    POST /memories/extract      从对话抽取记忆 {"messages": [...]}
    GET  /models/routes         任务级模型路由
    GET  /models/capabilities   统一模型能力配置（LLM/Embedding/Reranker/Vision/ASR）
    POST /models/route          设置路由 {"task", "profile_id"}
    POST /models/check          并发体检所有模型档案
    GET  /workflows             工作流列表
    POST /workflows/run         运行工作流 {"id", "input"}
    GET  /chats                 当前库对话历史
    GET  /chats/<id>/export?format=markdown|json   导出对话
    DELETE /chats/<id>          删除对话
    GET  /api_usage              HTTP 调用统计（endpoint/status/延迟，管理员）
    GET  /usage[?period=month]   按用户使用量 + 配额告警（普通用户仅自己）
    GET  /usage/quota            某用户配额状态
    POST /usage/quota            设置用户配额（管理员）
    GET  /system_logs            系统运行日志查看（管理员）
    GET  /rbac                   角色-能力映射总览
    POST /rbac/role              设置某角色能力（管理员）
    POST /rbac/reset             恢复默认角色能力（管理员）
    GET  /api_keys/<id>/usage    某 Key 的调用明细
    POST /api_keys/<id>/rotate   轮转 Key（旧值立即失效）
    POST /api_usage/prune        清理 N 天前的调用流水（管理员）

    生产化（管理员）：
    GET  /circuit/status         模型熔断状态（档案/失败数/冷却）
    POST /circuit/reset          复位熔断（body: {"id": "可选"}）
    POST /hallucination/check    单条幻觉检测（body: answer + sources）
    GET  /backups[?stats=1]      备份列表 / 概览
    GET  /backups/<id>/verify    校验备份完整性（sha256 + tar）
    POST /backups                立即备份（body: kind/note）
    POST /backups/<id>/restore   恢复（body: dry_run / confirm=true / config_env / run_migrations）
    POST /backups/prune          按份数清理旧备份
    GET  /migrations/status      数据库 schema 版本 / 迁移计划 / 失败记录
    POST /migrations/up          升级到最新版本
    POST /migrations/down        回滚到指定版本 {"target": 0}
    POST /index/export           导出索引 bundle {"kb_id"}（含原始向量）
    POST /index/import           导入索引 bundle {"kb_id", "bundle", "replace", "strict_fingerprint"}

示例：
    curl -s http://127.0.0.1:8600/health
    curl -s -X POST http://127.0.0.1:8600/query ^
         -H "Content-Type: application/json" ^
         -d "{\"question\":\"播放器支持什么格式\"}"
    curl -s -F "file=@D:\\doc\\手册.pdf" http://127.0.0.1:8600/upload

所有接口都在本机运行；如果要从别的机器访问，用 --host 0.0.0.0，
并建议在 .env 里设置 API_TOKEN（请求需带 Authorization: Bearer <token>）。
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


def _default_min_score() -> float:
    """与服务端默认一致：开了重排走重排分阈值，否则走向量相似度阈值。"""
    return float(MIN_RERANK_SCORE if USE_RERANKER else MIN_SIMILARITY)


def _retrieval_settings() -> dict:
    """读取运行时检索参数（top_k / min_score / mode），缺省回落到 .env 默认值。"""
    raw = {}
    try:
        raw = db.get_setting(_SETTINGS_RETRIEVAL_KEY, {}) or {}
    except Exception:
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    try:
        top_k = int(raw.get("top_k", TOP_K))
    except (TypeError, ValueError):
        top_k = TOP_K
    top_k = max(1, min(10, top_k))
    try:
        min_score = float(raw.get("min_score", _default_min_score()))
    except (TypeError, ValueError):
        min_score = _default_min_score()
    min_score = max(0.0, min(0.95, min_score))
    mode = normalize_mode(str(raw.get("mode") or "").strip() or None)
    return {"top_k": top_k, "min_score": round(min_score, 2), "mode": mode}


def _settings_payload() -> dict:
    return {
        "chunk_strategy": chunker.current_strategy(),
        "strategies": dict(chunker.STRATEGIES),
        "retrieval": _retrieval_settings(),
        "modes": dict(MODE_LABELS),
        "defaults": {
            "top_k": TOP_K,
            "min_score": round(_default_min_score(), 2),
            "mode": normalize_mode(None),
        },
    }


def _model_public(item: dict) -> dict:
    """模型档案对外视图：永不返回 api_key，只给是否已填 + 末尾四位提示。"""
    clean = {k: v for k, v in item.items() if k != "api_key"}
    key = str(item.get("api_key") or "")
    has_key = bool(key) and key != "not-needed"
    clean["has_key"] = has_key
    clean["key_hint"] = (f"••••{key[-4:]}" if len(key) >= 12 else "已保存") if has_key else ""
    clean["builtin"] = item.get("id") == models.ENV_PROFILE_ID
    return clean


def _profile_payload() -> dict:
    """个人资料：头像直接编码成 data URI，128px PNG 很小，省掉单独图片接口。"""
    info = profilemod.load_profile()
    avatar = info.get("avatar")
    return {
        "name": info.get("name") or profilemod.DEFAULT_NAME,
        "avatar": profilemod.avatar_data_uri(avatar) if avatar and avatar.exists() else "",
    }


def _models_payload() -> dict:
    return {
        "models": [_model_public(item) for item in models.profiles()],
        "active": models.active_id(),
        "tasks": dict(models.TASK_LABEL),
        "routes": models.routes(),
    }


class UploadedBlob:
    """把收到的字节包装成 streamlit 上传对象的样子，复用 ingest 逻辑。"""

    def __init__(self, name: str, data: bytes) -> None:
        self.name = name
        self._data = data

    def getvalue(self) -> bytes:
        return self._data


def _parse_multipart(content_type: str, body: bytes) -> tuple[str, bytes] | None:
    try:
        raw = b"Content-Type: " + content_type.encode() + b"\r\nMIME-Version: 1.0\r\n\r\n" + body
        message = email.message_from_bytes(raw, policy=policy.default)
    except Exception:
        return None
    if not message.is_multipart():
        return None
    for part in message.iter_parts():
        filename = part.get_filename()
        if filename:
            payload = part.get_payload(decode=True)
            if payload:
                return filename, payload
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = "MyRAG/1.0"

    # ---------------- 基础工具 ----------------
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

    # ---------------- 路由 ----------------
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
            docs = list_documents()
            active = kb.active_kb()
            self._send(
                200,
                {
                    "status": "ok",
                    "knowledge_base": {"id": active["id"], "name": active["name"]},
                    "documents": len(docs),
                    "chunks": count_chunks(),
                    "embedding_model": EMBEDDING_MODEL,
                    "llm_model": models.current_model_name(),
                    "host": socket.gethostname(),
                    "user": self.user.public(),
                    "auth": AUTH_ENABLED,
                    "storage": db.info(),
                    "vector": backend_info(),
                    "cache_backend": qa_cache.backend() if hasattr(qa_cache, "backend") else "sqlite",
                    "jobs_queue": jobs.stats().get("backend"),
                    "integrations": integ.summary(),
                },
            )
        elif path == "/documents":
            self._send(200, {"documents": list_documents()})
        elif path == "/stats":
            # 当前库也要过 ACL：和 /stats/<id> 同一道闸门，不能因为没带 id 就跳过
            current = self._current_kb()
            access.assert_read(current, user=self.user)
            days = int(parse_qs(urlparse(self.path).query).get("days", ["7"])[0] or 7)
            self._send(200, statsmod.kb_stats(current, days=days))
        elif path.startswith("/stats/"):
            target = path.rsplit("/", 1)[-1]
            access.assert_read(target, user=self.user)
            days = int(parse_qs(urlparse(self.path).query).get("days", ["7"])[0] or 7)
            self._send(200, statsmod.kb_stats(target, days=days))
        elif path == "/ops":
            kb_id = self._current_kb()
            access.assert_read(kb_id, user=self.user)
            self._send(200, opsstore.report(kb_id, use_cache=True))
        elif path == "/settings":
            self._send(200, _settings_payload())
        elif path == "/profile":
            self._send(200, _profile_payload())
        elif path.startswith("/ops/"):
            kb_id = self._current_kb()
            access.assert_read(kb_id, user=self.user)
            part = path.split("/", 2)[2].strip("/")
            if part == "gaps":
                self._send(200, opsstore.gap_analysis(kb_id))
            elif part == "conflicts":
                self._send(200, opsstore.conflicts(kb_id))
            elif part == "stale":
                raw_days = parse_qs(urlparse(self.path).query).get("days", [""])[0]
                self._send(
                    200,
                    opsstore.stale_documents(
                        kb_id, days=int(raw_days) if raw_days.isdigit() else None
                    ),
                )
            elif part == "duplicates":
                self._send(200, opsstore.duplicates(kb_id))
            elif part == "quality":
                self._send(200, opsstore.quality_scores(kb_id))
            elif part == "feedback":
                self._send(200, opsstore.feedback_insights(kb_id))
            elif part == "inbox":
                self._send(200, opsstore.scan_inbox(kb_id))
            else:
                self._send(404, {"error": f"未知的运营接口：{part}"})
        elif path.startswith("/documents/") and path.endswith("/versions"):
            doc_id = path.split("/")[2]
            self._send(200, {
                "document_id": doc_id,
                "versions": versionstore.list_versions(
                    self._current_kb(), document_id=doc_id
                ),
            })
        elif path == "/versions":
            doc_key = parse_qs(urlparse(self.path).query).get("doc_key", [""])[0]
            name = parse_qs(urlparse(self.path).query).get("name", [""])[0]
            self._send(200, {
                "versions": versionstore.list_versions(
                    self._current_kb(), doc_key=doc_key or "", name=name or ""
                )
            })
        elif path == "/summaries":
            target_type = parse_qs(urlparse(self.path).query).get("type", [""])[0]
            self._send(200, {
                "summaries": summarystore.list_all(
                    self._current_kb(), target_type or ""
                )
            })
        elif path.startswith("/summaries/document/"):
            doc_id = path.rsplit("/", 1)[-1]
            item = summarystore.get(self._current_kb(), "document", doc_id)
            self._send(200, {"summary": item})
        elif path == "/summaries/kb":
            kb_id = self._current_kb()
            self._send(200, {"summary": summarystore.get(kb_id, "kb", kb_id)})
        elif path == "/graph":
            self._send(200, kgstore.get_graph(self._current_kb()))
        elif path == "/graph/nebula":
            # 与旧版 Streamlit 完全同一套渲染：src/nebula.py 的交互画布
            kb_id = self._current_kb()
            access.assert_read(kb_id, user=self.user)
            data = kgstore.get_graph(kb_id)
            self._send_html(
                200,
                nebula.build_html(
                    data["entities"],
                    data["relations"],
                    kb_name=str(kb.active_kb().get("name") or ""),
                    height=0,
                ),
            )
        elif path == "/graph/search":
            kb_id = self._current_kb()
            access.assert_read(kb_id, user=self.user)
            term = (parse_qs(urlparse(self.path).query).get("q", [""])[0] or "").strip()
            self._send(
                200,
                {"entities": kgstore.search(kb_id, term) if term else []},
            )
        elif path == "/memories":
            qs = parse_qs(urlparse(self.path).query)
            kb_filter = qs.get("kb_id", [self._current_kb()])[0]
            if kb_filter:
                access.assert_read(kb_filter, user=self.user)
            self._send(200, {
                "memories": memorystore.list_memories(
                    self.user.id, kb_id=kb_filter or None,
                    kind=qs.get("kind", [""])[0] or None,
                ),
                "stats": memorystore.stats(self.user.id),
            })
        elif path == "/models/capabilities":
            # 统一模型适配层：五类能力一处可读，telemetry_kind 用于监控聚合
            self._send(200, {
                "capabilities": models.capabilities(),
                "routes": models.routes(),
                "telemetry": models.capability_telemetry(),
            })
        elif path == "/models/routes":
            self._send(200, {"routes": models.routes(), "active": models.active_id()})
        elif path == "/workflows":
            self._send(200, {"workflows": workflowstore.list_workflows()})
        elif path.startswith("/workflows/"):
            wf_id = path.rsplit("/", 1)[-1]
            try:
                wf = workflowstore.get_workflow(wf_id)
                self._send(200, {"workflow": wf.to_dict()})
            except workflowstore.WorkflowError as exc:
                self._send(404, {"error": str(exc)})
        elif path == "/chats":
            kb_filter = self._current_kb()
            self._send(200, {
                "conversations": chatstore.list_conversations(self.user.id, kb_filter),
            })
        elif path.startswith("/chats/") and path.endswith("/export"):
            parts = path.split("/")
            conv_id = parts[2] if len(parts) > 2 else ""
            kb_filter = self._current_kb()
            fmt = parse_qs(urlparse(self.path).query).get("format", ["markdown"])[0]
            conv = chatstore.get_conversation(self.user.id, kb_filter, conv_id)
            if conv is None:
                self._send(404, {"error": "对话不存在"})
            elif fmt == "json":
                self._send(200, {"content": chatstore.export_json(self.user.id, kb_filter, conv_id)})
            else:
                self._send(200, {"content": chatstore.export_markdown(self.user.id, kb_filter, conv_id)})
        elif path.startswith("/chats/"):
            conv_id = path.split("/")[2]
            conv = chatstore.get_conversation(self.user.id, self._current_kb(), conv_id)
            if conv is None:
                self._send(404, {"error": "对话不存在"})
            else:
                self._send(200, {
                    "conversation": {
                        "id": conv.get("id"),
                        "title": conv.get("title") or "",
                        "updated": conv.get("updated") or conv.get("created"),
                        "starred": bool(conv.get("starred")),
                        "messages": conv.get("messages") or [],
                    }
                })
        elif path == "/permissions":
            self._send(200, {
                "kb_id": self._current_kb(),
                "permission": access.summary(self._current_kb()),
                "your_level": access.level_of(self.user, self._current_kb()),
            })
        elif path == "/knowledge_bases":
            items = [
                {**item, "documents": kb.document_count(item["id"])}
                for item in kb.list_knowledge_bases()
            ]
            self._send(
                200,
                {"knowledge_bases": items, "active": kb.active_kb_id()},
            )
        elif path == "/skills":
            self._send(
                200,
                {
                    "skills": [
                        {
                            "id": item.id,
                            "name": item.name,
                            "category": item.category,
                            "description": item.description,
                            "inputs": [one.to_dict() for one in item.inputs],
                            "retrieval": item.retrieval,
                            "builtin": item.builtin,
                        }
                        for item in skillstore.list_skills(include_disabled=True)
                    ]
                },
            )
        elif path == "/tools":
            self._send(200, tool_registry.status())
        elif path == "/me":
            self._send(
                200,
                {
                    "user": self.user.public(),
                    "key": (
                        {
                            "id": self.key["id"],
                            "name": self.key["name"],
                            "scopes": self.key.get("scopes") or ["*"],
                        }
                        if self.key
                        else None
                    ),
                    "visible_kbs": access.visible_kb_ids(self.user),
                },
            )
        elif path == "/models":
            self._send(200, _models_payload())
        elif path == "/jobs":
            self._send(
                200,
                {
                    "jobs": jobs.list_jobs(30, self.user),
                    "stats": jobs.stats(),
                },
            )
        elif path == "/logs":
            if not self._require_admin():
                return
            self._send(
                200,
                {
                    "logs": oplog.recent(
                        100, action=parse_qs(urlparse(self.path).query).get("action", [None])[0]
                    ),
                    "stats": oplog.stats(),
                },
            )
        elif path == "/users":
            if not self._require_admin():
                return
            self._send(200, {"users": [user.public() for user in auth.list_users()]})
        elif path == "/api_keys":
            self._send(
                200,
                {
                    "keys": api_keys.list_keys(self.user),
                    "stats": api_keys.stats(),
                },
            )
        elif path.startswith("/api_keys/") and path.endswith("/usage"):
            key_id = path.split("/")[2]
            row = db.one("SELECT user_id FROM api_keys WHERE id = ?", (key_id,))
            if row is None:
                self._send(404, {"error": "找不到该 Key"})
            elif not (self.user and self.user.is_admin) and row["user_id"] != (self.user.id if self.user else ""):
                self._send(403, {"error": "只能查看自己的 Key 用量"})
            else:
                hours = int(parse_qs(urlparse(self.path).query).get("hours", ["168"])[0] or 168)
                self._send(200, api_keys.usage_for_key(key_id, hours=hours))
        elif path == "/cache":
            self._send(200, qa_cache.stats())
        elif path == "/metrics":
            if not self._require_admin():
                return
            hours = int(parse_qs(urlparse(self.path).query).get("hours", ["24"])[0] or 24)
            self._send(
                200,
                {
                    "llm": telemetry.stats(hours=max(1, min(hours, 24 * 30))),
                    "cache": qa_cache.stats(),
                    "jobs": jobs.stats(),
                    "users": auth.stats(),
                    "keys": api_keys.stats(),
                    "operations": oplog.stats(),
                    "storage": db.info(),
                    "vector": backend_info(),
                    "http": api_usage.stats(hours=max(1, min(hours, 24 * 30))),
                },
            )
        elif path == "/api_usage":
            if not self._require_admin():
                return
            hours = int(parse_qs(urlparse(self.path).query).get("hours", ["24"])[0] or 24)
            self._send(
                200,
                {
                    "stats": api_usage.stats(hours=max(1, min(hours, 24 * 90))),
                    "recent": api_usage.recent(100),
                },
            )
        elif path == "/usage":
            period = parse_qs(urlparse(self.path).query).get("period", ["month"])[0] or "month"
            # 普通用户只能看自己的用量；admin 看全部
            only = "" if self.user and self.user.is_admin else (self.user.id if self.user else "")
            self._send(
                200,
                {
                    "period": period,
                    "users": usagestore.by_user(period, user_id=only),
                    "overview": usagestore.overview(period),
                    "quotas": usagestore.list_quotas() if (self.user and self.user.is_admin) else [],
                },
            )
        elif path == "/usage/quota":
            uid = parse_qs(urlparse(self.path).query).get("user_id", [""])[0] or (
                self.user.id if self.user else ""
            )
            if not (self.user and self.user.is_admin) and uid != (self.user.id if self.user else ""):
                self._send(403, {"error": "只能查看自己的配额。"})
                return
            self._send(200, usagestore.quota_status(uid))
        elif path == "/system_logs":
            if not self._require_admin():
                return
            query = parse_qs(urlparse(self.path).query)
            self._send(
                200,
                {
                    "files": log_viewer.files(),
                    "levels": log_viewer.level_summary("app"),
                    "lines": log_viewer.read(
                        query.get("log", ["app"])[0] or "app",
                        level=query.get("level", [""])[0] or "",
                        keyword=query.get("q", [""])[0] or "",
                        limit=int(query.get("limit", ["200"])[0] or 200),
                    ),
                },
            )
        elif path == "/rbac":
            self._send(200, rbac.summary())
        elif path == "/circuit/status":
            if not self._require_admin():
                return
            self._send(200, resilience.status())
        elif path == "/backups":
            if not self._require_admin():
                return
            query = parse_qs(urlparse(self.path).query)
            if query.get("stats", [""])[0] == "1":
                self._send(200, backup.stats())
            else:
                self._send(200, {"backups": backup.list_backups()})
        elif path.startswith("/backups/") and path.endswith("/verify"):
            if not self._require_admin():
                return
            backup_id = path.split("/")[2]
            try:
                self._send(200, backup.verify(backup_id))
            except FileNotFoundError as exc:
                self._send(404, {"error": str(exc)})
        elif path == "/migrations/status":
            if not self._require_admin():
                return
            self._send(200, migrations.status(db.database()))
        elif path == "/index/fingerprint":
            if not self._require_admin():
                return
            self._send(200, {
                "fingerprint": vsstore.index_fingerprint(),
                "fields": vsstore.index_fingerprint_fields(),
                "collections": [
                    vsstore.collection_name(item["id"])
                    for item in kb.list_all_knowledge_bases()
                ],
            })
        elif path == "/eval/datasets":
            if not self._require_admin():
                return
            evalkit.ensure_demo_dataset()
            self._send(200, {"datasets": evalkit.datasets()})
        elif path == "/eval/runs":
            if not self._require_admin():
                return
            limit = int(parse_qs(urlparse(self.path).query).get("limit", ["20"])[0] or 20)
            self._send(200, {"runs": evalkit.list_runs(limit)})
        elif path.startswith("/eval/runs/"):
            if not self._require_admin():
                return
            run_id = path.rsplit("/", 1)[-1]
            report = evalkit.get_run(run_id)
            if not report:
                self._send(404, {"error": f"找不到评估批次 {run_id}"})
            else:
                self._send(200, report)
        elif path == "/integrations":
            self._send(200, {"config": integ.load_config(), **integ.status()})
        elif path.startswith("/integrations/"):
            name = path.rsplit("/", 1)[-1]
            rows = integ.status()["items"]
            if name not in rows:
                self._send(404, {"error": f"未知集成项 {name}"})
            else:
                self._send(200, {"id": name, "status": rows[name]})
        elif path == "/decisions":
            self._send(
                200,
                {
                    "capabilities": decisionstore.catalog(),
                    **decisionstore.status(),
                },
            )
        elif path == "/decisions/runs":
            limit = int(parse_qs(urlparse(self.path).query).get("limit", ["20"])[0] or 20)
            kind = parse_qs(urlparse(self.path).query).get("kind", [""])[0] or ""
            self._send(200, {"runs": decisionstore.store.list_runs(limit, kind=kind)})
        elif path.startswith("/decisions/runs/"):
            run_id = path.rsplit("/", 1)[-1]
            run = decisionstore.store.get_run(run_id)
            if run is None:
                self._send(404, {"error": f"找不到决策运行 {run_id}"})
            else:
                self._send(200, run)
        elif path == "/decisions/tickets":
            query = parse_qs(urlparse(self.path).query)
            rows = decisionstore.approval.list_all(
                status=query.get("status", [""])[0] or "",
                limit=int(query.get("limit", ["50"])[0] or 50),
            )
            self._send(200, {"tickets": rows, "summary": decisionstore.approval.summary()})
        elif path.startswith("/decisions/tickets/"):
            ticket_id = path.split("/")[3]
            try:
                self._send(200, decisionstore.approval.get(ticket_id))
            except decisionstore.approval.ApprovalError as exc:
                self._send(404, {"error": str(exc)})
        elif path == "/decisions/plan":
            query = parse_qs(urlparse(self.path).query)
            goal = query.get("goal", [""])[0]
            plan = decisionstore.planner.plan(
                goal,
                kb_names=[self._current_kb()],
                mode=query.get("mode", [""])[0] or "",
                use_llm=query.get("llm", ["0"])[0] in {"1", "true", "yes"},
            )
            self._send(200, plan)
        elif path == "/decisions/crosskb":
            query = parse_qs(urlparse(self.path).query)
            question = query.get("q", [""])[0]
            kb_ids = [item for item in query.get("kb_ids", [""])[0].split(",") if item]
            try:
                data = decisionstore.crosskb.reason(
                    question,
                    kb_ids=kb_ids or [self._current_kb()],
                    use_llm=query.get("llm", ["0"])[0] in {"1", "true", "yes"},
                )
            except ValueError as exc:
                self._send(400, {"error": str(exc)})
                return
            self._send(200, {k: v for k, v in data.items() if k != "per_kb"} | {
                "per_kb": [
                    {key: value for key, value in item.items() if key != "evidence"}
                    for item in data.get("per_kb") or []
                ]
            })
        elif path == "/decisions/advice":
            query = parse_qs(urlparse(self.path).query)
            kb_id = query.get("kb_id", [""])[0] or self._current_kb()
            access.assert_read(kb_id, user=self.user)
            advice = decisionstore.advisor.advise(
                query.get("goal", [""])[0],
                kb_id=kb_id,
                limit=int(query.get("limit", ["6"])[0] or 6),
                use_llm=query.get("llm", ["0"])[0] in {"1", "true", "yes"},
            )
            self._send(200, advice)
        elif path == "/ecosystem":
            self._send(200, {"capabilities": ecosys.catalog(), **ecosys.status()})
        elif path == "/ecosystem/market":
            self._send(
                200,
                {
                    "items": ecmarket.catalog(),
                    "installed": {
                        "plugins": ecmarket.installed("plugin", self.user),
                        "skills": ecmarket.installed("skill", self.user),
                        "agents": ecmarket.installed("agent", self.user),
                        "kbtemplates": ecmarket.installed("kbtemplate", self.user),
                    },
                },
            )
        elif path == "/ecosystem/plugins":
            self._send(200, {"installed": ecmarket.installed("plugin", self.user)})
        elif path == "/ecosystem/developers":
            self._send(200, {"developers": ecdeveloper.developers(self.user)})
        elif path == "/ecosystem/apps":
            self._send(
                200,
                {
                    "apps": ecdeveloper.apps(self.user),
                    "webhooks": ecdeveloper.webhooks(user=self.user),
                },
            )
        elif path == "/ecosystem/tenants":
            self._send(200, {"tenants": ectenant.visible(self.user)})
        elif path.startswith("/ecosystem/tenants/"):
            tenant_id = path.rsplit("/", 1)[-1]
            ectenant.assert_member(tenant_id, self.user)
            self._send(
                200,
                {
                    "tenant": ectenant.get(tenant_id),
                    "kbs": ectenant.kbs(tenant_id, self.user),
                    "usage": ectenant.usage(tenant_id, user=self.user),
                    "subscription": ecbilling.current(tenant_id),
                },
            )
        elif path == "/ecosystem/plans":
            self._send(200, {"plans": ecbilling.plans()})
        elif path == "/ecosystem/invoices":
            tenant_id = parse_qs(urlparse(self.path).query).get("tenant_id", [""])[0]
            self._send(200, {"invoices": ecbilling.invoices(tenant_id)})
        elif path.startswith("/ecosystem/invoices/"):
            invoice = ecstore.get("invoice", path.rsplit("/", 1)[-1])
            if not invoice:
                self._send(404, {"error": "找不到账单"})
            else:
                ectenant.assert_member(invoice.get("tenant_id", ""), self.user)
                self._send(200, invoice)
        elif path == "/ecosystem/docs":
            self._send(200, ecdeveloper.openapi())
        elif path == "/ecosystem/events":
            self._send(200, {"events": ecstore.events(limit=100)})
        elif path == "/frontier":
            self._send(200, frontstore.status())
        elif path == "/frontier/capabilities":
            self._send(200, {"capabilities": frontstore.catalog()})
        elif path == "/frontier/runs":
            query = parse_qs(urlparse(self.path).query)
            runs = frstore.list_runs(
                limit=int(query.get("limit", ["20"])[0]),
                kind=str(query.get("kind", [""])[0]),
            )
            self._send(200, {"runs": [row for row in runs if self._front_allowed(row)]})
        elif path.startswith("/frontier/runs/"):
            row = frstore.get_run(path.rsplit("/", 1)[-1])
            if not row or not self._front_allowed(row):
                self._send(404, {"error": "找不到运行记录"})
            else:
                self._send(200, row)
        elif path == "/frontier/trend":
            self._send(200, freval.trend(limit=20))
        elif path == "/frontier/patches":
            self._send(200, {"patches": freval.patches()})
        elif path == "/frontier/media/capabilities":
            self._send(200, frmedia.capabilities())
        elif path == "/frontier/roles":
            self._send(200, {"roles": frswarm.roles()})
        else:
            self._send(404, {"error": f"未知路径 {path}"})

    def do_POST(self) -> None:  # noqa: N802
        self._start_request()
        tracing.new_trace()
        parsed = urlparse(self.path)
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
                payload = json.loads(self._body() or b"{}")
                image = str(payload.get("image") or "")
                prefix = "data:image/"
                if not image.startswith(prefix) or ";base64," not in image[:64]:
                    raise ValueError("头像需要是 base64 图片数据。")
                encoded = image.split(";base64,", 1)[1]
                try:
                    raw = base64.b64decode(encoded, validate=True)
                except Exception as exc:  # noqa: BLE001
                    raise ValueError("头像图片解码失败。") from exc
                if len(raw) > 8 * 1024 * 1024:
                    raise ValueError("头像图片不能超过 8 MB。")
                profilemod.save_avatar(raw)
                self._send(200, _profile_payload())
            elif parsed.path == "/upload":
                self._handle_upload(parsed)
            elif parsed.path in ("/query", "/search"):
                self._handle_query(parsed.path == "/search")
            elif parsed.path == "/knowledge_bases":
                self._handle_kb_create()
            elif (
                parsed.path.startswith("/knowledge_bases/")
                and parsed.path.endswith("/rename")
            ):
                kb_id = parsed.path.split("/")[2]
                payload = json.loads(self._body() or b"{}")
                updated = kb.rename_knowledge_base(kb_id, str(payload.get("name") or ""))
                oplog.log(
                    "kb_rename",
                    target=updated.get("name", ""),
                    user=self.user,
                    kb_id=kb_id,
                )
                self._send(200, {"knowledge_base": updated})
            elif (
                parsed.path.startswith("/knowledge_bases/")
                and parsed.path.endswith("/activate")
            ):
                kb_id = parsed.path.split("/")[2]
                kb.set_active_kb(kb_id)
                drop_kb_cache(kb_id)
                self._send(200, {"active": kb_id})
            elif parsed.path == "/graph/build":
                kb_id = self._current_kb()
                access.assert_write(kb_id, user=self.user)
                payload = json.loads(self._body() or b"{}")
                report = kgstore.build(kb_id, allow_remote=bool(payload.get("allow_remote")))
                self._send(
                    200,
                    {
                        "entities": report.get("entities", 0),
                        "relations": report.get("relations", 0),
                        "from_files": report.get("from_files", 0),
                        "graph": kgstore.get_graph(kb_id),
                    },
                )
            elif parsed.path == "/graph/clear":
                kb_id = self._current_kb()
                access.assert_write(kb_id, user=self.user)
                kgstore.clear(kb_id)
                self._send(200, {"cleared": True})
            elif parsed.path == "/graph/import":
                kb_id = self._current_kb()
                access.assert_write(kb_id, user=self.user)
                payload = json.loads(self._body() or b"{}")
                report = kgstore.import_graph(
                    kb_id,
                    payload.get("entities") or [],
                    payload.get("relations") or [],
                    replace=bool(payload.get("replace", True)),
                )
                self._send(
                    200,
                    {
                        "entities": report.get("entities", 0),
                        "relations": report.get("relations", 0),
                        "graph": kgstore.get_graph(kb_id),
                    },
                )
            elif parsed.path == "/rebuild":
                payload = json.loads(self._body() or b"{}")
                report = rebuild_index(full=bool(payload.get("full")))
                self._send(
                    200,
                    {
                        "rebuilt": report["rebuilt"],
                        "skipped": report["skipped"],
                        "chunks": report["chunks"],
                        "failed": [
                            {"name": name, "reason": reason}
                            for name, reason in report["failed"]
                        ],
                    },
                )
            elif parsed.path == "/settings":
                self._handle_settings_update()
            elif parsed.path.startswith("/summaries/document/") and parsed.path.endswith("/generate"):
                doc_id = parsed.path.split("/")[3]
                payload = json.loads(self._body() or b"{}")
                item = summarystore.generate_document(
                    doc_id, force=bool(payload.get("force"))
                )
                oplog.log("auto_summary", target=doc_id, user=self.user,
                          kb_id=self._current_kb())
                self._send(200, {"summary": item})
            elif parsed.path == "/summaries/kb/generate":
                payload = json.loads(self._body() or b"{}")
                item = summarystore.generate_kb(
                    force=bool(payload.get("force")),
                    question=str(payload.get("question") or ""),
                )
                oplog.log("auto_summary", target=self._current_kb(), user=self.user,
                          kb_id=self._current_kb())
                self._send(200, {"summary": item})
            elif parsed.path == "/graph/build":
                payload = json.loads(self._body() or b"{}")
                ids = payload.get("document_ids")
                if not isinstance(ids, list):
                    ids = None
                # 默认纯本地；只有显式 allow_remote=true 才会考虑外部模型服务。
                allow_remote = bool(payload.get("allow_remote"))
                report = kgstore.build(document_ids=ids, allow_remote=allow_remote)
                oplog.log("kg_build", target=self._current_kb(), user=self.user,
                          kb_id=self._current_kb(),
                          detail=f"allow_remote={allow_remote}")
                self._send(200, {"report": report, "graph": kgstore.get_graph(self._current_kb())})
            elif parsed.path == "/graph/import":
                access.assert_write(self._current_kb(), user=self.user)
                payload = json.loads(self._body() or b"{}")
                entities = payload.get("entities")
                relations = payload.get("relations") or []
                report = kgstore.import_graph(
                    self._current_kb(),
                    entities if isinstance(entities, list) else [],
                    relations if isinstance(relations, list) else [],
                    replace=bool(payload.get("replace", True)),
                )
                oplog.log("kg_import", target=self._current_kb(), user=self.user,
                          kb_id=self._current_kb(),
                          detail=f"replace={report['replaced']} 实体 {report['entities']}")
                self._send(200, {"report": report, "graph": kgstore.get_graph(self._current_kb())})
            elif parsed.path == "/ops/sync":
                kb_id = self._current_kb()
                access.assert_write(kb_id, user=self.user)
                payload = json.loads(self._body() or b"{}")
                dry = bool(payload.get("dry_run"))
                report = opsstore.sync_inbox(kb_id, dry_run=dry)
                opsstore.invalidate(kb_id)
                oplog.log(
                    "ops_sync",
                    target=f"{kb_id} 投放目录",
                    user=self.user,
                    kb_id=kb_id,
                    detail=f"dry_run={dry} 成功 {len(report.get('applied') or [])}",
                )
                self._send(200, report)
            elif parsed.path == "/ops/duplicates/remove":
                kb_id = self._current_kb()
                access.assert_write(kb_id, user=self.user)
                payload = json.loads(self._body() or b"{}")
                document_id = str(payload.get("document_id") or "")
                if not document_id:
                    raise ValueError("缺少 document_id")
                done = opsstore.remove_duplicate(
                    kb_id, document_id, dry_run=bool(payload.get("dry_run"))
                )
                opsstore.invalidate(kb_id)
                oplog.log(
                    "ops_dedup_delete",
                    target=str(done.get("name") or document_id),
                    user=self.user,
                    kb_id=kb_id,
                    detail="接口删除重复文档",
                )
                self._send(200, done)
            elif parsed.path == "/ops/draft":
                kb_id = self._current_kb()
                access.assert_write(kb_id, user=self.user)
                payload = json.loads(self._body() or b"{}")
                made = opsstore.draft_from_feedback(
                    kb_id,
                    str(payload.get("name") or ""),
                    dry_run=bool(payload.get("dry_run")),
                )
                self._send(200, made)
            elif parsed.path.startswith("/integrations/"):
                # 集成配置是平台级能力（密钥、回调地址），只给管理员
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
                    self._send(200 if result.get("ok") else 400, result)
                else:
                    self._send(404, {"error": f"未知操作 {action or '(空)'}"})
            elif parsed.path.startswith("/versions/") and parsed.path.endswith("/restore"):
                version_id = parsed.path.split("/")[2]
                result = versionstore.restore(self._current_kb(), version_id)
                qa_cache.invalidate(self._current_kb())
                self._send(200, {"restored": version_id, "result": result})
            elif parsed.path.startswith("/versions/") and parsed.path.endswith("/delete"):
                version_id = parsed.path.split("/")[2]
                versionstore.delete_version(self._current_kb(), version_id)
                self._send(200, {"deleted": version_id})
            elif parsed.path == "/permissions/visibility":
                kb_id = self._current_kb()
                access.assert_manage(kb_id, user=self.user)
                payload = json.loads(self._body() or b"{}")
                value = str(payload.get("visibility") or "")
                if value not in (access.VIS_PRIVATE, access.VIS_PUBLIC):
                    raise ValueError("可见性只能是 private 或 public")
                access.set_visibility(kb_id, value)
                oplog.log("kb_visibility", target=kb_id, user=self.user,
                          kb_id=kb_id, detail=value)
                self._send(200, {"visibility": value})
            elif parsed.path == "/permissions/members":
                kb_id = self._current_kb()
                access.assert_manage(kb_id, user=self.user)
                payload = json.loads(self._body() or b"{}")
                user_id = str(payload.get("user_id") or "")
                level = str(payload.get("level") or access.LEVEL_READ)
                if not user_id:
                    raise ValueError("缺少 user_id")
                if level not in (access.LEVEL_READ, access.LEVEL_WRITE):
                    raise ValueError("权限只能是 read 或 write")
                access.grant(kb_id, user_id, level, by=self.user)
                oplog.log("kb_grant", target=kb_id, user=self.user,
                          kb_id=kb_id, detail=f"{user_id}:{level}")
                self._send(200, {"granted": user_id, "level": level})
            elif parsed.path == "/eval/run":
                if not self._require_admin():
                    return
                payload = json.loads(self._body() or b"{}")
                dataset = str(payload.get("dataset") or "").strip()
                if not dataset:
                    dataset = str(evalkit.ensure_demo_dataset())
                report = evalkit.run(
                    dataset,
                    kb_id=str(payload.get("kb_id") or self._current_kb()),
                    mode=str(payload.get("mode") or "both"),
                    top_k=int(payload.get("top_k") or TOP_K),
                    judge=str(payload.get("judge") or "rule"),
                    limit=int(payload.get("limit") or 20),
                )
                oplog.log(
                    "eval",
                    target=report["id"],
                    user=self.user,
                    kb_id=report["kb_id"],
                    detail=f"模式 {report['mode']}，{report['samples']} 条，"
                    f"综合分 {report['summary'].get('overall_score')}",
                )
                self._send(
                    200,
                    {
                        "id": report["id"],
                        "summary": report["summary"],
                        "samples": report["samples"],
                        "duration_s": report["duration_s"],
                        "items": report["items"][:50],
                    },
                )
            elif parsed.path == "/agent":
                self._handle_agent()
            elif parsed.path in ("/skills/run", "/skills"):
                self._handle_skill()
            elif parsed.path == "/models/save":
                if not self._require_admin():
                    return
                payload = json.loads(self._body() or b"{}")
                pid = str(payload.get("id") or "").strip()
                if not pid:
                    pid = "custom-" + uuid.uuid4().hex[:8]
                    payload["id"] = pid
                existing_ids = {item["id"] for item in models.profiles()}
                saved = models.save_profile(payload)
                oplog.log(
                    "model_update" if pid in existing_ids else "model_create",
                    target=f"model:{saved['id']}",
                    user=self.user,
                    detail=f"{saved.get('label') or saved['id']} · {saved.get('model')}",
                )
                result = _models_payload()
                result["saved"] = saved["id"]
                self._send(200, result)
            elif parsed.path == "/models/delete":
                if not self._require_admin():
                    return
                payload = json.loads(self._body() or b"{}")
                pid = str(payload.get("id") or "").strip()
                models.delete_profile(pid)
                oplog.log("model_delete", target=f"model:{pid}", user=self.user)
                self._send(200, _models_payload())
            elif parsed.path == "/models/activate":
                payload = json.loads(self._body() or b"{}")
                models.set_active(str(payload.get("id") or ""))
                oplog.log("user_update", target=f"model:{models.active_id()}",
                          user=self.user, kb_id=self._current_kb())
                self._send(200, {"active": models.active_id(),
                                 "model": models.current_model_name()})
            elif parsed.path == "/models/route":
                payload = json.loads(self._body() or b"{}")
                task = str(payload.get("task") or "")
                models.set_route(task, str(payload.get("profile_id") or ""))
                oplog.log("model_switch", target=f"route:{task}", user=self.user)
                self._send(200, {"routes": models.routes()})
            elif parsed.path == "/models/check":
                payload = json.loads(self._body() or b"{}")
                pid = str(payload.get("id") or "").strip()
                if pid:
                    if pid not in {item["id"] for item in models.profiles()}:
                        raise ValueError(f"没有这个模型档案：{pid}")
                    results = [models.check_profile(pid)]
                else:
                    results = models.check_all()
                self._send(200, {"results": results})
            elif parsed.path == "/usage/quota":
                if not self._require_admin():
                    return
                payload = json.loads(self._body() or b"{}")
                uid = str(payload.get("user_id") or "")
                if not uid:
                    raise ValueError("user_id 不能为空")
                item = usagestore.set_quota(
                    uid,
                    requests_limit=int(payload.get("requests_limit") or 0),
                    tokens_limit=int(payload.get("tokens_limit") or 0),
                    cost_limit=float(payload.get("cost_limit") or 0),
                    enabled=bool(payload.get("enabled", True)),
                )
                oplog.log("quota_set", target=uid, user=self.user)
                self._send(200, {"quota": item})
            elif parsed.path == "/rbac/role":
                if not self._require_admin():
                    return
                payload = json.loads(self._body() or b"{}")
                role = str(payload.get("role") or "")
                caps = payload.get("caps")
                if not isinstance(caps, list):
                    raise ValueError("caps 必须是数组")
                result = rbac.set_role_caps(role, caps)
                oplog.log("role_update", target=role, user=self.user)
                self._send(200, {"roles": result})
            elif parsed.path == "/rbac/reset":
                if not self._require_admin():
                    return
                self._send(200, {"roles": rbac.reset()})
            elif parsed.path == "/hallucination/check":
                payload = json.loads(self._body() or b"{}")
                answer = str(payload.get("answer") or "")
                sources = payload.get("sources") or []
                if not isinstance(sources, list):
                    raise ValueError("sources 必须是数组")
                self._send(200, faithfulness.detect_hallucination(answer, sources))
            elif parsed.path == "/circuit/reset":
                if not self._require_admin():
                    return
                payload = json.loads(self._body() or b"{}")
                count = resilience.reset(str(payload.get("id") or "") or None)
                oplog.log("circuit_reset", target=f"{count}", user=self.user)
                self._send(200, {"reset": count, "status": resilience.status()})
            elif parsed.path == "/backups":
                if not self._require_admin():
                    return
                payload = json.loads(self._body() or b"{}")
                item = backup.create(
                    kind=str(payload.get("kind") or "manual"),
                    note=str(payload.get("note") or ""),
                )
                oplog.log("backup_create", target=item["id"], user=self.user)
                self._send(200, item)
            elif parsed.path == "/backups/prune":
                if not self._require_admin():
                    return
                payload = json.loads(self._body() or b"{}")
                removed = backup.prune(int(payload.get("keep") or 0) or None)
                self._send(200, {"removed": removed})
            elif parsed.path.startswith("/backups/") and parsed.path.endswith("/restore"):
                if not self._require_admin():
                    return
                backup_id = parsed.path.split("/")[2]
                payload = json.loads(self._body() or b"{}")
                dry_run = bool(payload.get("dry_run", False))
                confirmed = bool(payload.get("confirm", False))
                if not dry_run and not confirmed:
                    raise ValueError("恢复会覆盖当前数据，请传 confirm=true 确认")
                result = backup.restore(
                    backup_id,
                    dry_run=dry_run,
                    config_env=bool(payload.get("config_env", False)),
                    run_migrations=bool(payload.get("run_migrations", True)),
                    allow_newer=bool(payload.get("allow_newer", False)),
                    rollback=bool(payload.get("rollback", False)),
                )
                oplog.log("backup_restore", target=backup_id, user=self.user,
                          detail="dry_run" if dry_run else f"ok={result['ok']}")
                self._send(200, result)
            elif parsed.path == "/migrations/up":
                if not self._require_admin():
                    return
                result = migrations.migrate(db.database())
                oplog.log("migration_up", target=f"v{result['to']}", user=self.user)
                self._send(200, result)
            elif parsed.path == "/migrations/down":
                if not self._require_admin():
                    return
                payload = json.loads(self._body() or b"{}")
                target = int(payload.get("target", 0))
                result = migrations.downgrade(db.database(), target)
                oplog.log("migration_down", target=f"v{result['to']}", user=self.user)
                self._send(200, result)
            elif parsed.path == "/index/export":
                if not self._require_admin():
                    return
                payload = json.loads(self._body() or b"{}")
                kb_id = str(payload.get("kb_id") or "").strip()
                if not kb_id:
                    raise ValueError("缺少 kb_id")
                access.assert_read(kb_id, user=self.user)
                self._send(200, vsstore.export_index_bundle(kb_id))
            elif parsed.path == "/index/import":
                if not self._require_admin():
                    return
                payload = json.loads(self._body() or b"{}")
                kb_id = str(payload.get("kb_id") or "").strip()
                bundle = payload.get("bundle")
                if not kb_id or not isinstance(bundle, dict):
                    raise ValueError("需要 kb_id 与 bundle")
                access.assert_write(kb_id, user=self.user)
                result = vsstore.import_index_bundle(
                    bundle, kb_id=kb_id,
                    replace=bool(payload.get("replace", False)),
                    strict_fingerprint=bool(payload.get("strict_fingerprint", True)),
                )
                oplog.log("index_import", target=kb_id, user=self.user,
                          detail=f"written={result['written']}")
                self._send(200, result)
            elif parsed.path.startswith("/api_keys/") and parsed.path.endswith("/rotate"):
                key_id = parsed.path.split("/")[2]
                payload = json.loads(self._body() or b"{}")
                item, plaintext = api_keys.rotate(
                    key_id, self.user, expires_at=payload.get("expires_at")
                )
                oplog.log("api_key_rotate", target=key_id, user=self.user)
                self._send(200, {"key": item, "key_plaintext": plaintext})
            elif parsed.path == "/api_usage/prune":
                if not self._require_admin():
                    return
                payload = json.loads(self._body() or b"{}")
                days = int(payload.get("days") or 0)
                self._send(200, {"deleted": api_usage.prune(days or None)})
            elif parsed.path == "/memories":
                payload = json.loads(self._body() or b"{}")
                content = str(payload.get("content") or "").strip()
                if not content:
                    raise ValueError("记忆内容不能为空")
                item = memorystore.add(
                    self.user.id,
                    content,
                    kind=str(payload.get("kind") or "fact"),
                    kb_id=str(payload.get("kb_id") or ""),
                )
                oplog.log("memory_add", target=content[:60], user=self.user)
                self._send(200, {"memory": item})
            elif parsed.path == "/workflows/run":
                payload = json.loads(self._body() or b"{}")
                wf = workflowstore.get_workflow(str(payload.get("id") or ""))
                result = {"output": "", "sources": [], "steps": []}
                for event in workflowstore.run_workflow(
                    wf, str(payload.get("input") or ""),
                    {"kb_id": self._current_kb()},
                ):
                    if event["type"] == "done":
                        result = {
                            "output": event["output"],
                            "sources": event.get("sources") or [],
                            "steps": event.get("steps") or [],
                        }
                oplog.log("workflow", target=wf.name, user=self.user, kb_id=self._current_kb())
                self._send(200, result)
            elif parsed.path == "/memories/extract":
                payload = json.loads(self._body() or b"{}")
                messages = payload.get("messages")
                if not isinstance(messages, list):
                    raise ValueError("messages 必须是数组")
                saved = memorystore.extract_from_conversation(
                    self.user.id, self._current_kb(), messages,
                    conv_id=str(payload.get("conv_id") or ""),
                )
                self._send(200, {"saved": saved})
            elif parsed.path in ("/auth/login", "/login"):
                self._handle_login()
            elif parsed.path in ("/auth/logout", "/logout"):
                token = (self.headers.get("Authorization") or "")[7:].strip()
                auth.drop_session(token)
                self._send(200, {"ok": True})
            elif parsed.path == "/api_keys":
                self._handle_key_create()
            elif parsed.path == "/users":
                self._handle_user_create()
            elif parsed.path.startswith("/jobs/") and parsed.path.endswith("/cancel"):
                jobs.cancel(parsed.path.split("/")[2])
                self._send(200, {"cancelled": parsed.path.split("/")[2]})
            elif parsed.path == "/decisions/team":
                self._handle_decision_team()
            elif parsed.path == "/decisions/plan":
                self._handle_decision_plan()
            elif parsed.path in ("/decisions/analyze", "/decisions/crosskb"):
                self._handle_decision_analyze(parsed.path == "/decisions/analyze")
            elif parsed.path == "/decisions/tickets":
                self._handle_ticket_create()
            elif (
                parsed.path.startswith("/decisions/tickets/")
                and parsed.path.endswith("/decide")
            ):
                ticket_id = parsed.path.split("/")[3]
                payload = json.loads(self._body() or b"{}")
                ticket = decisionstore.approval.decide(
                    ticket_id,
                    str(payload.get("decision") or "approve"),
                    comment=str(payload.get("comment") or ""),
                    user=self.user,
                )
                self._send(200, ticket)
            elif parsed.path.startswith("/ecosystem/"):
                self._handle_ecosystem()
            elif parsed.path.startswith("/frontier/"):
                self._handle_frontier()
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

    # ---------------------------- 前沿 RAG 接口 ----------------------------

    def _front_allowed(self, row: dict) -> bool:
        """运行记录里带证据原文，所以逐库过 ACL，不能按全局历史随便读。"""
        ids: list[str] = []
        if row.get("kb_id"):
            ids.append(str(row["kb_id"]))
        for item in row.get("kb_ids") or []:
            if isinstance(item, str) and item:
                ids.append(item)
        for kb_id in dict.fromkeys(ids):
            try:
                access.assert_read(kb_id, user=self.user)
            except Exception:
                return False
        return True

    def _front_kbs(self, payload: dict, *, single: bool = False) -> list[str]:
        if single:
            ids = [str(payload.get("kb_id") or "") or self._current_kb()]
        else:
            raw = payload.get("kb_ids") or []
            ids = [str(item) for item in raw] if isinstance(raw, list) else (
                [str(payload.get("kb_id") or "")] if payload.get("kb_id") else []
            )
            if not ids:
                ids = [self._current_kb()]
        ids = [item for item in dict.fromkeys(ids) if item]
        for kb_id in ids:
            access.assert_read(kb_id, user=self.user)
        return ids

    def _handle_frontier(self) -> None:
        """五项能力的写操作统一走这里，权限异常由 do_POST 统一映射。"""
        import base64

        path = urlparse(self.path).path
        payload = json.loads(self._body() or b"{}")
        frontstore.require_enabled()

        if path == "/frontier/graphrag":
            question = str(payload.get("question") or "")
            if not question.strip():
                raise ValueError("需要提供 question。")
            result = frgraph.graph_query(
                question.strip(),
                self._front_kbs(payload, single=True)[0],
                hops=int(payload.get("hops") or 0) or None,
                limit=int(payload.get("limit") or 5),
            )
        elif path == "/frontier/agentic":
            question = str(payload.get("question") or "")
            if not question.strip():
                raise ValueError("需要提供 question。")
            result = fragentic.execute(
                question.strip(),
                self._front_kbs(payload),
                top_k=int(payload.get("top_k") or 5),
                run_tools=bool(payload.get("run_tools")),
            )
        elif path == "/frontier/evaluation":
            result = freval.evaluate(
                self._front_kbs(payload, single=True)[0],
                dataset=str(payload.get("dataset") or ""),
                limit=payload.get("limit"),
            )
        elif path == "/frontier/bootstrap":
            result = freval.bootstrap(
                self._front_kbs(payload, single=True)[0],
                limit=int(payload.get("limit") or 10),
            )
        elif path == "/frontier/optimize":
            result = freval.optimize(
                self._front_kbs(payload, single=True)[0],
                dataset=str(payload.get("dataset") or ""),
                limit=payload.get("limit"),
            )
        elif path == "/frontier/diagnose":
            report = payload.get("report")
            if not isinstance(report, dict):
                raise ValueError("需要提供 report 对象。")
            result = freval.diagnose(report)
        elif path == "/frontier/media":
            filename = str(payload.get("filename") or "")
            if not filename:
                raise ValueError("需要提供 filename。")
            content_base64 = str(payload.get("content_base64") or "")
            if not content_base64:
                raise ValueError("需要提供 content_base64。")
            result = frmedia.parse(filename, base64.b64decode(content_base64))
        elif path == "/frontier/swarm":
            question = str(payload.get("question") or "")
            if not question.strip():
                raise ValueError("需要提供 question。")
            candidates = payload.get("candidates") or []
            result = frswarm.run(
                question.strip(),
                self._front_kbs(payload),
                mode=str(payload.get("mode") or "debate"),
                candidates=candidates if isinstance(candidates, list) else [],
                top_k=int(payload.get("top_k") or 5),
            )
        elif path == "/frontier/patch":
            result = freval.apply_suggestion(
                str(payload.get("suggestion_id") or ""),
                note=str(payload.get("note") or ""),
            )
            if not result.get("ok"):
                raise KeyError(result.get("error") or "建议不存在")
        else:
            self._send(404, {"error": f"未知路径 {path}"})
            return
        self._send(200, result)

    # ---------------------------- 平台生态接口 ----------------------------

    def _handle_ecosystem(self) -> None:
        """生态写操作统一走这里：路由短、权限错误能统一映射成 403/404。"""
        parts = [item for item in urlparse(self.path).path.strip("/").split("/") if item]
        payload = json.loads(self._body() or b"{}")
        tail = parts[2:]
        who = self.user

        if len(parts) == 4 and parts[1] == "plugins" and parts[3] == "install":
            result = ecmarket.install_plugin(parts[2], who)
        elif len(parts) == 4 and parts[1] == "plugins" and parts[3] == "uninstall":
            result = ecmarket.uninstall_plugin(parts[2], who)
        elif len(parts) == 4 and parts[1] == "skills" and parts[3] == "install":
            result = ecmarket.install_skill(parts[2], who)
        elif len(parts) == 4 and parts[1] == "skills" and parts[3] == "uninstall":
            result = {"uninstalled": ecmarket.uninstall_skill(parts[2], who)}
        elif len(parts) == 4 and parts[1] == "agents" and parts[3] == "install":
            result = ecmarket.install_agent_template(parts[2], who)
        elif len(parts) == 4 and parts[1] == "kbtemplates" and parts[3] == "install":
            result = ecmarket.install_kbtemplate(parts[2], who)
        elif len(parts) == 4 and parts[1] == "kbtemplates" and parts[3] == "create":
            result = ecmarket.create_kb_from_template(
                parts[2], str(payload.get("name") or ""), who
            )
        elif parts[1:] == ["developers"]:
            result = ecdeveloper.register(
                str(payload.get("name") or ""),
                str(payload.get("email") or ""),
                str(payload.get("org") or ""),
                who,
            )
            self._send(201, result)
            return
        elif len(parts) == 4 and parts[1] == "developers" and parts[3] == "review":
            result = ecdeveloper.approve(
                parts[2], bool(payload.get("approve", True)), who
            )
        elif parts[1:] == ["apps"]:
            app, secret = ecdeveloper.create_app(
                str(payload.get("developer_id") or ""),
                str(payload.get("name") or ""),
                kb_ids=payload.get("kb_ids"),
                scopes=payload.get("scopes"),
                rpm=int(payload.get("rpm") or 0),
                tenant_id=str(payload.get("tenant_id") or ""),
                user=who,
            )
            # 明文只在这里出现一次，不写盘、不进日志
            self._send(201, {"app": app, "client_secret": secret})
            return
        elif len(parts) == 4 and parts[1] == "apps" and parts[3] == "key":
            app, plaintext = ecdeveloper.issue_key(parts[2], who)
            self._send(200, {"app": app, "api_key": plaintext})
            return
        elif len(parts) == 4 and parts[1] == "apps" and parts[3] in (
            "revoke", "suspend", "resume"
        ):
            action = parts[3]
            if action == "revoke":
                result = ecdeveloper.revoke_key(parts[2], who)
            elif action == "suspend":
                result = ecdeveloper.suspend(
                    parts[2], str(payload.get("reason") or ""), who
                )
            else:
                result = ecdeveloper.resume(parts[2], who)
        elif len(parts) == 4 and parts[1] == "apps" and parts[3] == "webhook":
            result = ecdeveloper.register_webhook(
                parts[2],
                str(payload.get("url") or ""),
                payload.get("events") or [],
                who,
            )
        elif parts[1:] == ["tenants"]:
            result = ectenant.create(
                str(payload.get("name") or ""),
                str(payload.get("slug") or ""),
                who,
            )
            self._send(201, result)
            return
        elif len(parts) == 4 and parts[1] == "tenants" and parts[3] == "members":
            result = ectenant.add_member(
                parts[2],
                str(payload.get("username") or ""),
                str(payload.get("role") or "member"),
                who,
            )
        elif len(parts) == 5 and parts[1] == "tenants" and parts[3] == "members":
            result = ectenant.remove_member(parts[2], parts[4], who)
        elif len(parts) == 4 and parts[1] == "tenants" and parts[3] == "kb":
            result = ectenant.create_kb(
                parts[2], str(payload.get("name") or ""), who
            )
        elif parts[1:] == ["subscriptions"]:
            result = ecbilling.subscribe(
                str(payload.get("tenant_id") or ""),
                str(payload.get("plan") or "free"),
                int(payload.get("months") or 1),
                who,
            )
        elif len(parts) == 4 and parts[1] == "subscriptions" and parts[3] == "quota":
            result = ecbilling.apply_quotas(parts[2], who)
        elif parts[1:] == ["invoices"]:
            result = ecbilling.invoice(
                str(payload.get("tenant_id") or ""),
                str(payload.get("period") or "month"),
                save=bool(payload.get("save", True)),
                user=who,
            )
            if payload.get("save", True):
                self._send(201, result)
                return
        elif len(parts) == 4 and parts[1] == "invoices" and parts[3] == "paid":
            result = ecbilling.mark_paid(parts[2], who)
        else:
            self._send(404, {"error": f"未知生态路径 {'/'.join(parts)}"})
            return
        self._send(200, result)

    # ---------------------------- 决策类接口 ----------------------------

    def _decision_scope(self, kb_ids) -> list[str]:
        """请求里指定的库必须逐个过 ACL，不能只信任传入的 id。"""
        targets = [str(item) for item in (kb_ids or []) if str(item)]
        if not targets:
            targets = [self._current_kb()]
        for kb_id in targets:
            access.assert_read(kb_id, user=self.user)
        return targets

    def _handle_decision_team(self) -> None:
        payload = json.loads(self._body() or b"{}")
        goal = str(payload.get("goal") or "").strip()
        if not goal:
            raise ValueError("goal 不能为空。")
        kb_ids = self._decision_scope(payload.get("kb_ids"))
        result = decisionstore.collab.collect_team(
            goal,
            kb_ids,
            mode=str(payload.get("mode") or ""),
            use_llm=bool(payload.get("use_llm", True)),
            auto_replan=bool(payload.get("auto_replan", True)),
            top_k=int(payload.get("top_k") or 5),
            user=self.user,
        )
        run = result.get("run") or {}
        self._send(
            200,
            {
                "answer": result.get("answer") or "",
                "plan": result.get("plan") or {},
                "run_id": run.get("run_id"),
                "sources": run.get("sources") or [],
                "failed": run.get("failed") or [],
                "ms": run.get("ms", 0),
                "kb_ids": run.get("kb_ids") or [],
            },
        )

    def _handle_decision_plan(self) -> None:
        payload = json.loads(self._body() or b"{}")
        goal = str(payload.get("goal") or "").strip()
        if not goal:
            raise ValueError("goal 不能为空。")
        self._send(
            200,
            decisionstore.planner.plan(
                goal,
                workflows=workflowstore.list_workflows(),
                mode=str(payload.get("mode") or ""),
                use_llm=bool(payload.get("use_llm", True)),
            ),
        )

    def _handle_decision_analyze(self, is_analysis: bool) -> None:
        payload = json.loads(self._body() or b"{}")
        kb_ids = self._decision_scope(payload.get("kb_ids"))
        if not is_analysis:
            data = decisionstore.crosskb.reason(
                str(payload.get("question") or payload.get("goal") or ""),
                kb_ids=kb_ids,
                use_llm=bool(payload.get("use_llm", False)),
            )
            self._send(
                200,
                {
                    **{k: v for k, v in data.items() if k != "per_kb"},
                    "per_kb": [
                        {key: value for key, value in item.items() if key != "evidence"}
                        for item in data.get("per_kb") or []
                    ],
                },
            )
            return

        rows = payload.get("rows")
        path = str(payload.get("path") or "").strip()
        evidence = payload.get("evidence")
        if rows:
            if not isinstance(rows, list) or not isinstance(rows[0], dict):
                raise ValueError("rows 必须是对象数组。")
            dataset = {
                "name": str(payload.get("name") or "请求数据"),
                "path": "",
                "row_count": len(rows),
                "columns": [
                    {
                        "name": key,
                        "type": (
                            "number"
                            if decanalytics.parse_number(rows[0].get(key)) is not None
                            else "text"
                        ),
                        "filled": sum(1 for row in rows if str(row.get(key, "")).strip()),
                    }
                    for key in rows[0]
                ],
                "rows": rows,
            }
            analysis = decanalytics.analyze_table(
                dataset,
                value_column=str(payload.get("value_column") or ""),
                group_by=str(payload.get("group_by") or ""),
            )
        elif path:
            analysis = decanalytics.analyze_table(
                decanalytics.load_dataset(path),
                value_column=str(payload.get("value_column") or ""),
                group_by=str(payload.get("group_by") or ""),
            )
        elif evidence:
            analysis = decanalytics.analyze_evidence(evidence)
        else:
            raise ValueError("需要提供 rows / path / evidence 之一。")
        self._send(200, analysis)

    def _handle_ticket_create(self) -> None:
        payload = json.loads(self._body() or b"{}")
        kb_id = str(payload.get("kb_id") or "") or self._current_kb()
        if kb_id:
            access.assert_read(kb_id, user=self.user)
        ticket = decisionstore.approval.submit(
            title=str(payload.get("title") or ""),
            detail=str(payload.get("detail") or ""),
            risk=str(payload.get("risk") or "write"),
            kind=str(payload.get("kind") or "api"),
            payload=payload.get("payload") or {},
            kb_id=kb_id,
            requester=self.user,
        )
        self._send(201, ticket)

    def do_DELETE(self) -> None:  # noqa: N802
        self._start_request()
        tracing.new_trace()
        path = urlparse(self.path).path
        if not self._enter():
            return
        try:
            self._select_kb()
            if path.startswith("/documents/"):
                doc_id = path.rsplit("/", 1)[-1]
                delete_document(doc_id)
                qa_cache.invalidate(self._current_kb())
                oplog.log(
                    "delete_document",
                    target=doc_id,
                    user=self.user,
                    kb_id=self._current_kb(),
                    ip=self._ip(),
                )
                self._send(200, {"deleted": doc_id})
            elif path.startswith("/knowledge_bases/"):
                kb_id = path.rsplit("/", 1)[-1]
                confirm = parse_qs(urlparse(self.path).query).get("confirm", ["0"])[0]
                kb.delete_knowledge_base(
                    kb_id, confirm=confirm.lower() in {"1", "true", "yes"}
                )
                drop_kb_cache(kb_id)
                self._send(200, {"deleted": kb_id, "active": kb.active_kb_id()})
            elif path.startswith("/api_keys/"):
                api_keys.revoke(path.rsplit("/", 1)[-1], self.user)
                self._send(200, {"revoked": path.rsplit("/", 1)[-1]})
            elif path.startswith("/users/"):
                if not self._require_admin():
                    return
                auth.delete_user(path.rsplit("/", 1)[-1])
                self._send(200, {"deleted": path.rsplit("/", 1)[-1]})
            elif path.startswith("/versions/"):
                version_id = path.rsplit("/", 1)[-1]
                versionstore.delete_version(self._current_kb(), version_id)
                self._send(200, {"deleted": version_id})
            elif path.startswith("/summaries/"):
                parts = path.strip("/").split("/")
                if len(parts) < 3:
                    raise ValueError("路径格式应为 /summaries/<document|kb>/<id>")
                summarystore.delete(self._current_kb(), parts[1], "/".join(parts[2:]))
                self._send(200, {"deleted": "/".join(parts[1:])})
            elif path == "/graph":
                kgstore.clear(self._current_kb())
                self._send(200, {"cleared": True})
            elif path.startswith("/memories/"):
                memory_id = path.rsplit("/", 1)[-1]
                ok = memorystore.delete(self.user.id, memory_id)
                if not ok:
                    self._send(404, {"error": "记忆不存在"})
                    return
                oplog.log("memory_delete", target=memory_id, user=self.user)
                self._send(200, {"deleted": memory_id})
            elif path.startswith("/chats/"):
                conv_id = path.rsplit("/", 1)[-1]
                chatstore.delete_conversation(self.user.id, self._current_kb(), conv_id)
                self._send(200, {"deleted": conv_id})
            elif path.startswith("/permissions/members/"):
                user_id = path.rsplit("/", 1)[-1]
                access.revoke(self._current_kb(), user_id, by=self.user)
                oplog.log("kb_revoke", target=self._current_kb(),
                          user=self.user, kb_id=self._current_kb(), detail=user_id)
                self._send(200, {"revoked": user_id})
            elif path.startswith("/decisions/runs/"):
                run_id = path.rsplit("/", 1)[-1]
                if not decisionstore.store.delete_run(run_id):
                    self._send(404, {"error": f"找不到决策运行 {run_id}"})
                    return
                self._send(200, {"deleted": run_id})
            elif path.startswith("/frontier/runs/"):
                run_id = path.rsplit("/", 1)[-1]
                row = frstore.get_run(run_id)
                if not row or not self._front_allowed(row):
                    self._send(404, {"error": "找不到运行记录"})
                    return
                frstore.delete_run(run_id)
                self._send(200, {"deleted": run_id})
            elif path == "/profile/avatar":
                profilemod.clear_avatar()
                self._send(200, _profile_payload())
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

    # ---------------- 具体处理 ----------------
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

    def _handle_login(self) -> None:
        payload = json.loads(self._body() or b"{}")
        username = str(payload.get("username") or "")
        password = str(payload.get("password") or "")
        user, token = auth.login(username, password, ip=self._ip())
        oplog.log("login", target=user.username, user=user, ip=self._ip())
        self._send(
            200,
            {
                "token": token,
                "token_type": "Bearer",
                "expires_in_days": 7,
                "user": user.public(),
            },
        )

    def _handle_key_create(self) -> None:
        payload = json.loads(self._body() or b"{}")
        user_id = str(payload.get("user_id") or self.user.id)
        if user_id != self.user.id and not self._require_admin():
            return
        entry, plain = api_keys.create_key(
            str(payload.get("name") or "API Key"),
            user_id,
            scopes=payload.get("scopes") or ["*"],
            rpm=payload.get("rpm"),
            expires_at=str(payload.get("expires_at") or ""),
        )
        oplog.log(
            "key_create",
            target=entry["name"],
            user=self.user,
            detail=f"给 {user_id} 创建 Key，scope={entry['scopes']}",
        )
        self._send(201, {"key": entry, "plaintext": plain})

    def _handle_user_create(self) -> None:
        if not self._require_admin():
            return
        payload = json.loads(self._body() or b"{}")
        user = auth.create_user(
            str(payload.get("username") or ""),
            str(payload.get("password") or ""),
            role=str(payload.get("role") or auth.ROLE_USER),
            name=str(payload.get("name") or ""),
            email=str(payload.get("email") or ""),
        )
        oplog.log("user_create", target=user.username, detail=user.role)
        self._send(201, {"user": user.public()})

    def _handle_kb_create(self) -> None:
        payload = json.loads(self._body() or b"{}")
        name = (payload.get("name") or "").strip()
        created = kb.create_knowledge_base(name, payload.get("description") or "")
        oplog.log("kb_create", target=created["name"], user=self.user, kb_id=created["id"])
        self._send(201, {"knowledge_base": created})

    def _handle_upload(self, parsed) -> None:
        content_type = self.headers.get("Content-Type", "")
        body = self._body()
        if not body:
            raise ValueError("请求体是空的")

        if "multipart/form-data" in content_type:
            parsed_file = _parse_multipart(content_type, body)
            if not parsed_file:
                raise ValueError("没有在表单里找到文件字段 file")
            name, data = parsed_file
        else:
            query = parse_qs(parsed.query)
            name = (
                query.get("name", [None])[0]
                or self.headers.get("X-Filename")
                or "upload.bin"
            )
            data = body

        started = __import__("time").perf_counter()
        result = ingest_uploaded_file(UploadedBlob(name, data))
        oplog.log(
            "upload",
            target=f"{result['name']}（{result['chunks']} 片段）",
            user=self.user,
            ok=True,
            ms=(__import__("time").perf_counter() - started) * 1000,
            kb_id=self._current_kb(),
            ip=self._ip(),
            detail=result.get("message", ""),
        )
        qa_cache.invalidate(self._current_kb())
        self._send(
            200,
            {
                "id": result["id"],
                "name": result["name"],
                "chunks": result["chunks"],
                "status": result["status"],
                "message": result["message"],
            },
        )

    def _handle_query(self, search_only: bool) -> None:
        payload = json.loads(self._body() or b"{}")
        question = (payload.get("question") or "").strip()
        if not question:
            raise ValueError("缺少 question 字段")

        top_k = int(payload.get("top_k") or TOP_K)
        min_score = payload.get("min_score")
        scope = payload.get("document_ids") or None
        history = payload.get("history") or None

        filters: dict = {}
        doc_types = payload.get("doc_types") or []
        if isinstance(doc_types, str):
            doc_types = [doc_types]
        if doc_types:
            filters["doc_types"] = list(doc_types)
        for key in ("date_from", "date_to"):
            if payload.get(key):
                filters[key] = str(payload[key])
        filters = filters or None

        kb_id = self._current_kb()
        if self._deny_scope(kb_id):
            return

        # 联合检索：kb_ids 传多个库时同时召回，每个库都要单独过 Key 的 scope 校验
        union_kbs: list[str] = []
        for item in payload.get("kb_ids") or []:
            text = str(item or "").strip()
            if text and text not in union_kbs:
                union_kbs.append(text)
        if len(union_kbs) > 1:
            for target in union_kbs:
                if self._deny_scope(target):
                    return
        else:
            union_kbs = []
        # 文档范围只属于单一库，联合检索时置空，否则会把其他库的片段全部过滤掉
        effective_scope = None if union_kbs else scope

        # 检索架构：不传就用配置默认值；传错值按默认处理，不报错打断调用方
        rag_mode = normalize_mode(str(payload.get("mode") or "").strip() or None)

        if search_only:
            started = time.perf_counter()
            advanced = retrieve_advanced(
                question,
                mode=rag_mode,
                top_k=top_k,
                document_ids=effective_scope,
                min_score=min_score,
                filters=filters,
                kb_id=kb_id,
                kb_ids=union_kbs or None,
            )
            hits = advanced["hits"]
            oplog.log(
                "search",
                target=question[:120],
                user=self.user,
                ms=(time.perf_counter() - started) * 1000,
                kb_id=kb_id,
                ip=self._ip(),
                detail=f"{len(hits)} 条命中"
                f"（{rag_mode}" + (f"，联合 {len(union_kbs)} 库）" if union_kbs else "）"),
            )
            self._send(
                200,
                {
                    "question": question,
                    "knowledge_base": kb.active_kb_id(),
                    "knowledge_bases": union_kbs or [kb_id],
                    "mode": rag_mode,
                    "plan": advanced.get("plan"),
                    "trace": advanced.get("trace"),
                    "status": advanced.get("status") or parse_result(advanced).status,
                    "hits": [
                        {
                            "id": h.get("chunk_id") or h.get("id"),
                            "source": (h.get("metadata") or {}).get("source"),
                            "page": (h.get("metadata") or {}).get("page"),
                            "section": (h.get("metadata") or {}).get("section"),
                            "doc_type": (h.get("metadata") or {}).get("doc_type"),
                            "modality": (h.get("metadata") or {}).get("modality"),
                            "kb_id": h.get("kb_id"),
                            "score": round(score_of(h), 4),
                            "distance": h.get("distance"),
                            "evidence_type": h.get("evidence_type"),
                            "text": h.get("text", ""),
                        }
                        for h in parse_hits(hits)
                    ],
                },
            )
            return

        # 缓存：同库同问同参数，直接复用（历史对话不参与缓存键，避免多轮串答案）
        # 联合检索的组合面太散，也不走缓存
        params = {
            "top_k": top_k,
            "min_score": min_score,
            "filters": filters,
            "mode": rag_mode,
        }
        # 缓存命中也要过 ACL：撤权 / 改授权后，旧答案不能因为还在 TTL 里就被读走。
        # 键里已带 user_id 防跨用户串答案，这一道防的是「本人权限变了」。
        cached = None if (history or union_kbs) else qa_cache.get(
            kb_id, question, params, models.current_model_name(), user_id=self.user.id
        )
        if cached:
            access.assert_read(kb_id, user=self.user)
            oplog.log(
                "query",
                target=question[:120],
                user=self.user,
                kb_id=kb_id,
                ip=self._ip(),
                detail="命中缓存",
            )
            self._send(
                200,
                {
                    "question": question,
                    "knowledge_base": kb_id,
                    "answer": cached["answer"],
                    "sources": cached["sources"],
                    "cached": True,
                },
            )
            return

        started = time.perf_counter()
        result = answer_question(
            question,
            history=history,
            top_k=top_k,
            document_ids=effective_scope,
            min_score=min_score,
            filters=filters,
            kb_id=kb_id,
            kb_ids=union_kbs or None,
            mode=rag_mode,
        )
        if not history and not union_kbs and result.get("sources"):
            qa_cache.put(
                kb_id,
                question,
                result.get("answer", ""),
                result.get("sources"),
                params=params,
                model=models.current_model_name(),
                user_id=self.user.id,
            )
        oplog.log(
            "query",
            target=question[:120],
            user=self.user,
            ok=bool(result.get("answer")),
            ms=(time.perf_counter() - started) * 1000,
            kb_id=kb_id,
            ip=self._ip(),
            detail=f"{len(result.get('sources') or [])} 条引用",
        )
        self._send(
            200,
            {
                "question": question,
                "knowledge_base": kb_id,
                "knowledge_bases": union_kbs or [kb_id],
                **result,
            },
        )

    # ---------------- 运行时设置 ----------------
    def _handle_settings_update(self) -> None:
        """保存检索参数与切片策略：写数据库即可生效，不需要重启 api.py。"""
        kb_id = self._current_kb()
        access.assert_write(kb_id, user=self.user)
        payload = json.loads(self._body() or b"{}")

        current = _retrieval_settings()
        next_retrieval = dict(current)
        if payload.get("top_k") not in (None, ""):
            try:
                top_k = int(payload.get("top_k"))
            except (TypeError, ValueError):
                raise ValueError("召回片段数必须是 1–10 的整数")
            if not 1 <= top_k <= 10:
                raise ValueError("召回片段数需在 1 到 10 之间")
            next_retrieval["top_k"] = top_k
        if payload.get("min_score") not in (None, ""):
            try:
                min_score = float(payload.get("min_score"))
            except (TypeError, ValueError):
                raise ValueError("相关度阈值必须是数字")
            if not 0 <= min_score <= 0.95:
                raise ValueError("相关度阈值需在 0 到 0.95 之间")
            next_retrieval["min_score"] = round(min_score, 2)
        if payload.get("mode"):
            mode = str(payload.get("mode")).strip().lower()
            if mode not in MODE_LABELS:
                raise ValueError(f"未知的检索架构：{mode}")
            next_retrieval["mode"] = mode

        changed: list[str] = []
        if next_retrieval != current:
            db.set_setting(_SETTINGS_RETRIEVAL_KEY, next_retrieval)
            changed.append("retrieval")
            oplog.log(
                "settings_update",
                target="retrieval",
                user=self.user,
                kb_id=kb_id,
                detail=(
                    f"top_k={next_retrieval['top_k']} · "
                    f"min_score={next_retrieval['min_score']} · mode={next_retrieval['mode']}"
                ),
            )

        needs_rebuild = False
        if payload.get("chunk_strategy"):
            strategy = str(payload.get("chunk_strategy")).strip().lower()
            if strategy not in chunker.STRATEGIES:
                raise ValueError(f"未知的切片策略：{strategy}")
            if strategy != chunker.current_strategy():
                chunker.set_strategy(strategy)
                changed.append("chunk_strategy")
                needs_rebuild = True
                oplog.log(
                    "settings_update",
                    target="chunk_strategy",
                    user=self.user,
                    kb_id=kb_id,
                    detail=f"切片策略 -> {strategy}",
                )

        result = _settings_payload()
        result["changed"] = changed
        result["needs_rebuild"] = needs_rebuild
        if changed:
            # 健康分/待重建与切片策略、指纹相关，改了设置就清掉看板缓存
            opsstore.invalidate(kb_id)
        self._send(200, result)

    # ---------------- Agent 与技能 ----------------
    def _handle_agent(self) -> None:
        """让模型自己选工具跑一轮。工具权限沿用 data/agent/permissions.json。"""
        payload = json.loads(self._body() or b"{}")
        question = (payload.get("question") or "").strip()
        if not question:
            raise ValueError("缺少 question 字段")

        active = kb.active_kb()
        if self._deny_scope(active["id"]):
            return
        ctx = ToolContext(
            kb_id=active["id"],
            kb_name=active["name"],
            filters=payload.get("filters") or {},
            document_ids=payload.get("document_ids") or None,
            top_k=int(payload.get("top_k") or TOP_K),
            min_score=payload.get("min_score"),
        )
        started = time.perf_counter()
        result = collect_agent(
            question,
            ctx,
            history=payload.get("history") or None,
            max_steps=int(payload.get("max_steps") or AGENT_MAX_STEPS),
            allow_tools=payload.get("tools") or None,
        )
        self._send(
            200,
            {
                "question": question,
                "knowledge_base": active["id"],
                "answer": result["answer"],
                "sources": result.get("sources", []),
                "artifacts": result.get("artifacts", []),
                "steps": result.get("steps", 0),
                "trace": [
                    {
                        "tool": item["tool"],
                        "ok": item["ok"],
                        "duration_ms": item["duration_ms"],
                        "args": item["args"],
                        "error": item["error"],
                    }
                    for item in result.get("trace", [])
                ],
            },
        )

    def _handle_skill(self) -> None:
        payload = json.loads(self._body() or b"{}")
        skill_id = (payload.get("skill") or "").strip()
        if not skill_id:
            raise ValueError("缺少 skill 字段")
        result = answer_skill(
            skill_id,
            payload.get("values") or {"question": payload.get("question", "")},
            history=payload.get("history") or None,
            filters=payload.get("filters") or None,
            top_k=int(payload.get("top_k") or TOP_K),
            min_score=payload.get("min_score"),
        )
        self._send(
            200,
            {
                "skill": skill_id,
                "knowledge_base": kb.active_kb_id(),
                **result,
            },
        )


class LoggedHTTPServer(ThreadingHTTPServer):
    """异常统一写到 error.log 的服务：默认只会 print 到 stderr，重启就没了。"""

    def handle_error(self, request, client_address) -> None:
        _log.error("请求处理异常 client=%s", client_address, exc_info=True)


def main() -> None:
    from src.logging_setup import get_logger, setup

    setup()
    log = get_logger("api")
    parser = argparse.ArgumentParser(description="MyRAG AI HTTP 接口")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址，默认仅本机")
    parser.add_argument("--port", type=int, default=8600)
    args = parser.parse_args()

    server = LoggedHTTPServer((args.host, args.port), Handler)
    log.info("API 启动 %s:%s", args.host, args.port)
    print(f"MyRAG API 已启动： http://{args.host}:{args.port}")
    print("  GET  /health     GET /documents     GET /metrics")
    print("  POST /query      POST /search      POST /upload      DELETE /documents/<id>")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
