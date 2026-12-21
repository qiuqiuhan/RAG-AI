"""企业集成域路由：配置、回调 Webhook、前端日志上报。

作为 Handler 的 Mixin 使用：方法体从原 api.py 的 Handler 原样搬出，
`self` 上的公共能力（_send / _enter / _current_kb 等）见 base.HandlerBase。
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
from ..payloads import (
    _default_min_score,
    _retrieval_settings,
    _settings_payload,
    _model_public,
    _profile_payload,
    _models_payload,
)
from ..multipart import UploadedBlob, _parse_multipart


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
        self._send(200, {"config": integ.load_config(), **integ.status()})

    def _r_get_integrations_prefix(self, path, parsed) -> None:
        name = path.rsplit("/", 1)[-1]
        rows = integ.status()["items"]
        if name not in rows:
            self._send(404, {"error": f"未知集成项 {name}"})
        else:
            self._send(200, {"id": name, "status": rows[name]})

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
            self._send(200 if result.get("ok") else 400, result)
        else:
            self._send(404, {"error": f"未知操作 {action or '(空)'}"})
