"""HTTP 服务入口：ThreadingHTTPServer + 命令行参数。"""

from __future__ import annotations

import argparse
import base64
import email
import json
import os
import socket
import sys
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
from .base import is_client_gone
from .handler import Handler


class LoggedHTTPServer(ThreadingHTTPServer):
    """异常统一写到 error.log 的服务：默认只会 print 到 stderr，重启就没了。"""

    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        if is_client_gone(exc) or isinstance(exc, TimeoutError):
            # 客户端关页 / 刷新 / 建连后不发请求就断开：不是服务端故障，
            # 只记一条 debug，避免 error.log 被 WinError 10053/10054 刷屏。
            _log.debug("客户端提前断开 client=%s (%r)", client_address, exc)
            return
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
