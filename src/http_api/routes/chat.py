"""对话与 AI 域路由：登录、对话历史、记忆、工作流、技能、工具、模型档案、Agent。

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


class ChatRoutes:
    """对话与 AI 域路由：登录、对话历史、记忆、工作流、技能、工具、模型档案、Agent。"""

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

    def _r_get_profile(self, path, parsed) -> None:
        self._send(200, _profile_payload())

    def _r_get_memories(self, path, parsed) -> None:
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

    def _r_get_models_capabilities(self, path, parsed) -> None:
        self._send(200, {
            "capabilities": models.capabilities(),
            "routes": models.routes(),
            "telemetry": models.capability_telemetry(),
        })

    def _r_get_models_routes(self, path, parsed) -> None:
        self._send(200, {"routes": models.routes(), "active": models.active_id()})

    def _r_get_workflows(self, path, parsed) -> None:
        self._send(200, {"workflows": workflowstore.list_workflows()})

    def _r_get_workflows_prefix(self, path, parsed) -> None:
        wf_id = path.rsplit("/", 1)[-1]
        try:
            wf = workflowstore.get_workflow(wf_id)
            self._send(200, {"workflow": wf.to_dict()})
        except workflowstore.WorkflowError as exc:
            self._send(404, {"error": str(exc)})

    def _r_get_chats(self, path, parsed) -> None:
        kb_filter = self._current_kb()
        self._send(200, {
            "conversations": chatstore.list_conversations(self.user.id, kb_filter),
        })

    def _r_get_chats_export(self, path, parsed) -> None:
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

    def _r_get_chats_prefix(self, path, parsed) -> None:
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

    def _r_get_skills(self, path, parsed) -> None:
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

    def _r_get_tools(self, path, parsed) -> None:
        self._send(200, tool_registry.status())

    def _r_get_me(self, path, parsed) -> None:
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

    def _r_get_models(self, path, parsed) -> None:
        self._send(200, _models_payload())

    def _r_post_profile_avatar(self, path, parsed) -> None:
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

    def _r_post_agent(self, path, parsed) -> None:
        self._handle_agent()

    def _r_post_skills_run_skills(self, path, parsed) -> None:
        self._handle_skill()

    def _r_post_models_save(self, path, parsed) -> None:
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

    def _r_post_models_delete(self, path, parsed) -> None:
        if not self._require_admin():
            return
        payload = json.loads(self._body() or b"{}")
        pid = str(payload.get("id") or "").strip()
        models.delete_profile(pid)
        oplog.log("model_delete", target=f"model:{pid}", user=self.user)
        self._send(200, _models_payload())

    def _r_post_models_activate(self, path, parsed) -> None:
        payload = json.loads(self._body() or b"{}")
        models.set_active(str(payload.get("id") or ""))
        oplog.log("user_update", target=f"model:{models.active_id()}",
                  user=self.user, kb_id=self._current_kb())
        self._send(200, {"active": models.active_id(),
                         "model": models.current_model_name()})

    def _r_post_models_route(self, path, parsed) -> None:
        payload = json.loads(self._body() or b"{}")
        task = str(payload.get("task") or "")
        models.set_route(task, str(payload.get("profile_id") or ""))
        oplog.log("model_switch", target=f"route:{task}", user=self.user)
        self._send(200, {"routes": models.routes()})

    def _r_post_models_check(self, path, parsed) -> None:
        payload = json.loads(self._body() or b"{}")
        pid = str(payload.get("id") or "").strip()
        if pid:
            if pid not in {item["id"] for item in models.profiles()}:
                raise ValueError(f"没有这个模型档案：{pid}")
            results = [models.check_profile(pid)]
        else:
            results = models.check_all()
        self._send(200, {"results": results})

    def _r_post_memories(self, path, parsed) -> None:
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

    def _r_post_workflows_run(self, path, parsed) -> None:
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

    def _r_post_memories_extract(self, path, parsed) -> None:
        payload = json.loads(self._body() or b"{}")
        messages = payload.get("messages")
        if not isinstance(messages, list):
            raise ValueError("messages 必须是数组")
        saved = memorystore.extract_from_conversation(
            self.user.id, self._current_kb(), messages,
            conv_id=str(payload.get("conv_id") or ""),
        )
        self._send(200, {"saved": saved})

    def _r_post_auth_login_login(self, path, parsed) -> None:
        self._handle_login()

    def _r_post_auth_logout_logout(self, path, parsed) -> None:
        token = (self.headers.get("Authorization") or "")[7:].strip()
        auth.drop_session(token)
        self._send(200, {"ok": True})

    def _r_delete_memories_prefix(self, path, parsed) -> None:
        memory_id = path.rsplit("/", 1)[-1]
        ok = memorystore.delete(self.user.id, memory_id)
        if not ok:
            self._send(404, {"error": "记忆不存在"})
            return
        oplog.log("memory_delete", target=memory_id, user=self.user)
        self._send(200, {"deleted": memory_id})

    def _r_delete_chats_prefix(self, path, parsed) -> None:
        conv_id = path.rsplit("/", 1)[-1]
        chatstore.delete_conversation(self.user.id, self._current_kb(), conv_id)
        self._send(200, {"deleted": conv_id})

    def _r_delete_profile_avatar(self, path, parsed) -> None:
        profilemod.clear_avatar()
        self._send(200, _profile_payload())
