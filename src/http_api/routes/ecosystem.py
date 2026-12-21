"""平台生态域路由：市场、开发者、租户、计费。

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


class EcosystemRoutes:
    """平台生态域路由：市场、开发者、租户、计费。"""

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

    def _r_get_ecosystem(self, path, parsed) -> None:
        self._send(200, {"capabilities": ecosys.catalog(), **ecosys.status()})

    def _r_get_ecosystem_market(self, path, parsed) -> None:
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

    def _r_get_ecosystem_plugins(self, path, parsed) -> None:
        self._send(200, {"installed": ecmarket.installed("plugin", self.user)})

    def _r_get_ecosystem_developers(self, path, parsed) -> None:
        self._send(200, {"developers": ecdeveloper.developers(self.user)})

    def _r_get_ecosystem_apps(self, path, parsed) -> None:
        self._send(
            200,
            {
                "apps": ecdeveloper.apps(self.user),
                "webhooks": ecdeveloper.webhooks(user=self.user),
            },
        )

    def _r_get_ecosystem_tenants(self, path, parsed) -> None:
        self._send(200, {"tenants": ectenant.visible(self.user)})

    def _r_get_ecosystem_tenants_prefix(self, path, parsed) -> None:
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

    def _r_get_ecosystem_plans(self, path, parsed) -> None:
        self._send(200, {"plans": ecbilling.plans()})

    def _r_get_ecosystem_invoices(self, path, parsed) -> None:
        tenant_id = parse_qs(urlparse(self.path).query).get("tenant_id", [""])[0]
        self._send(200, {"invoices": ecbilling.invoices(tenant_id)})

    def _r_get_ecosystem_invoices_prefix(self, path, parsed) -> None:
        invoice = ecstore.get("invoice", path.rsplit("/", 1)[-1])
        if not invoice:
            self._send(404, {"error": "找不到账单"})
        else:
            ectenant.assert_member(invoice.get("tenant_id", ""), self.user)
            self._send(200, invoice)

    def _r_get_ecosystem_docs(self, path, parsed) -> None:
        self._send(200, ecdeveloper.openapi())

    def _r_get_ecosystem_events(self, path, parsed) -> None:
        self._send(200, {"events": ecstore.events(limit=100)})

    def _r_post_ecosystem_prefix(self, path, parsed) -> None:
        self._handle_ecosystem()
