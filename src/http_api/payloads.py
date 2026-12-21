"""接口层的视图/配置载荷组装函数（从 api.py 拆出，保持原逻辑）。"""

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
