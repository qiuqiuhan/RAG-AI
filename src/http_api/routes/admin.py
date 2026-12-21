"""管理域路由：用户、API Key、用量、配额、RBAC、日志、备份、迁移、评估、熔断。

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


class AdminRoutes:
    """管理域路由：用户、API Key、用量、配额、RBAC、日志、备份、迁移、评估、熔断。"""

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

    def _r_get_logs(self, path, parsed) -> None:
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

    def _r_get_users(self, path, parsed) -> None:
        if not self._require_admin():
            return
        self._send(200, {"users": [user.public() for user in auth.list_users()]})

    def _r_get_api_keys(self, path, parsed) -> None:
        self._send(
            200,
            {
                "keys": api_keys.list_keys(self.user),
                "stats": api_keys.stats(),
            },
        )

    def _r_get_api_keys_usage(self, path, parsed) -> None:
        key_id = path.split("/")[2]
        row = db.one("SELECT user_id FROM api_keys WHERE id = ?", (key_id,))
        if row is None:
            self._send(404, {"error": "找不到该 Key"})
        elif not (self.user and self.user.is_admin) and row["user_id"] != (self.user.id if self.user else ""):
            self._send(403, {"error": "只能查看自己的 Key 用量"})
        else:
            hours = int(parse_qs(urlparse(self.path).query).get("hours", ["168"])[0] or 168)
            self._send(200, api_keys.usage_for_key(key_id, hours=hours))

    def _r_get_cache(self, path, parsed) -> None:
        self._send(200, qa_cache.stats())

    def _r_get_metrics(self, path, parsed) -> None:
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

    def _r_get_api_usage(self, path, parsed) -> None:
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

    def _r_get_usage(self, path, parsed) -> None:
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

    def _r_get_usage_quota(self, path, parsed) -> None:
        uid = parse_qs(urlparse(self.path).query).get("user_id", [""])[0] or (
            self.user.id if self.user else ""
        )
        if not (self.user and self.user.is_admin) and uid != (self.user.id if self.user else ""):
            self._send(403, {"error": "只能查看自己的配额。"})
            return
        self._send(200, usagestore.quota_status(uid))

    def _r_get_system_logs(self, path, parsed) -> None:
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

    def _r_get_rbac(self, path, parsed) -> None:
        self._send(200, rbac.summary())

    def _r_get_circuit_status(self, path, parsed) -> None:
        if not self._require_admin():
            return
        self._send(200, resilience.status())

    def _r_get_backups(self, path, parsed) -> None:
        if not self._require_admin():
            return
        query = parse_qs(urlparse(self.path).query)
        if query.get("stats", [""])[0] == "1":
            self._send(200, backup.stats())
        else:
            self._send(200, {"backups": backup.list_backups()})

    def _r_get_backups_verify(self, path, parsed) -> None:
        if not self._require_admin():
            return
        backup_id = path.split("/")[2]
        try:
            self._send(200, backup.verify(backup_id))
        except FileNotFoundError as exc:
            self._send(404, {"error": str(exc)})

    def _r_get_migrations_status(self, path, parsed) -> None:
        if not self._require_admin():
            return
        self._send(200, migrations.status(db.database()))

    def _r_get_eval_datasets(self, path, parsed) -> None:
        if not self._require_admin():
            return
        evalkit.ensure_demo_dataset()
        self._send(200, {"datasets": evalkit.datasets()})

    def _r_get_eval_runs(self, path, parsed) -> None:
        if not self._require_admin():
            return
        limit = int(parse_qs(urlparse(self.path).query).get("limit", ["20"])[0] or 20)
        self._send(200, {"runs": evalkit.list_runs(limit)})

    def _r_get_eval_runs_prefix(self, path, parsed) -> None:
        if not self._require_admin():
            return
        run_id = path.rsplit("/", 1)[-1]
        report = evalkit.get_run(run_id)
        if not report:
            self._send(404, {"error": f"找不到评估批次 {run_id}"})
        else:
            self._send(200, report)

    def _r_post_eval_run(self, path, parsed) -> None:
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

    def _r_post_usage_quota(self, path, parsed) -> None:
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

    def _r_post_rbac_role(self, path, parsed) -> None:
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

    def _r_post_rbac_reset(self, path, parsed) -> None:
        if not self._require_admin():
            return
        self._send(200, {"roles": rbac.reset()})

    def _r_post_hallucination_check(self, path, parsed) -> None:
        payload = json.loads(self._body() or b"{}")
        answer = str(payload.get("answer") or "")
        sources = payload.get("sources") or []
        if not isinstance(sources, list):
            raise ValueError("sources 必须是数组")
        self._send(200, faithfulness.detect_hallucination(answer, sources))

    def _r_post_circuit_reset(self, path, parsed) -> None:
        if not self._require_admin():
            return
        payload = json.loads(self._body() or b"{}")
        count = resilience.reset(str(payload.get("id") or "") or None)
        oplog.log("circuit_reset", target=f"{count}", user=self.user)
        self._send(200, {"reset": count, "status": resilience.status()})

    def _r_post_backups(self, path, parsed) -> None:
        if not self._require_admin():
            return
        payload = json.loads(self._body() or b"{}")
        item = backup.create(
            kind=str(payload.get("kind") or "manual"),
            note=str(payload.get("note") or ""),
        )
        oplog.log("backup_create", target=item["id"], user=self.user)
        self._send(200, item)

    def _r_post_backups_prune(self, path, parsed) -> None:
        if not self._require_admin():
            return
        payload = json.loads(self._body() or b"{}")
        removed = backup.prune(int(payload.get("keep") or 0) or None)
        self._send(200, {"removed": removed})

    def _r_post_backups_restore(self, path, parsed) -> None:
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

    def _r_post_migrations_up(self, path, parsed) -> None:
        if not self._require_admin():
            return
        result = migrations.migrate(db.database())
        oplog.log("migration_up", target=f"v{result['to']}", user=self.user)
        self._send(200, result)

    def _r_post_migrations_down(self, path, parsed) -> None:
        if not self._require_admin():
            return
        payload = json.loads(self._body() or b"{}")
        target = int(payload.get("target", 0))
        result = migrations.downgrade(db.database(), target)
        oplog.log("migration_down", target=f"v{result['to']}", user=self.user)
        self._send(200, result)

    def _r_post_api_keys_rotate(self, path, parsed) -> None:
        key_id = parsed.path.split("/")[2]
        payload = json.loads(self._body() or b"{}")
        item, plaintext = api_keys.rotate(
            key_id, self.user, expires_at=payload.get("expires_at")
        )
        oplog.log("api_key_rotate", target=key_id, user=self.user)
        self._send(200, {"key": item, "key_plaintext": plaintext})

    def _r_post_api_usage_prune(self, path, parsed) -> None:
        if not self._require_admin():
            return
        payload = json.loads(self._body() or b"{}")
        days = int(payload.get("days") or 0)
        self._send(200, {"deleted": api_usage.prune(days or None)})

    def _r_post_api_keys(self, path, parsed) -> None:
        self._handle_key_create()

    def _r_post_users(self, path, parsed) -> None:
        self._handle_user_create()

    def _r_delete_api_keys_prefix(self, path, parsed) -> None:
        api_keys.revoke(path.rsplit("/", 1)[-1], self.user)
        self._send(200, {"revoked": path.rsplit("/", 1)[-1]})

    def _r_delete_users_prefix(self, path, parsed) -> None:
        if not self._require_admin():
            return
        auth.delete_user(path.rsplit("/", 1)[-1])
        self._send(200, {"deleted": path.rsplit("/", 1)[-1]})
