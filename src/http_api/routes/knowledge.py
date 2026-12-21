"""知识库域路由：文档、上传、问答/检索、设置、图谱、摘要、版本、权限、运营。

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


class KnowledgeRoutes:
    """知识库域路由：文档、上传、问答/检索、设置、图谱、摘要、版本、权限、运营。"""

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

    def _r_get_health(self, path, parsed) -> None:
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

    def _r_get_documents(self, path, parsed) -> None:
        self._send(200, {"documents": list_documents()})

    def _r_get_stats(self, path, parsed) -> None:
        current = self._current_kb()
        access.assert_read(current, user=self.user)
        days = int(parse_qs(urlparse(self.path).query).get("days", ["7"])[0] or 7)
        self._send(200, statsmod.kb_stats(current, days=days))

    def _r_get_stats_prefix(self, path, parsed) -> None:
        target = path.rsplit("/", 1)[-1]
        access.assert_read(target, user=self.user)
        days = int(parse_qs(urlparse(self.path).query).get("days", ["7"])[0] or 7)
        self._send(200, statsmod.kb_stats(target, days=days))

    def _r_get_ops(self, path, parsed) -> None:
        kb_id = self._current_kb()
        access.assert_read(kb_id, user=self.user)
        self._send(200, opsstore.report(kb_id, use_cache=True))

    def _r_get_settings(self, path, parsed) -> None:
        self._send(200, _settings_payload())

    def _r_get_ops_prefix(self, path, parsed) -> None:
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

    def _r_get_documents_versions(self, path, parsed) -> None:
        doc_id = path.split("/")[2]
        self._send(200, {
            "document_id": doc_id,
            "versions": versionstore.list_versions(
                self._current_kb(), document_id=doc_id
            ),
        })

    def _r_get_versions(self, path, parsed) -> None:
        doc_key = parse_qs(urlparse(self.path).query).get("doc_key", [""])[0]
        name = parse_qs(urlparse(self.path).query).get("name", [""])[0]
        self._send(200, {
            "versions": versionstore.list_versions(
                self._current_kb(), doc_key=doc_key or "", name=name or ""
            )
        })

    def _r_get_summaries(self, path, parsed) -> None:
        target_type = parse_qs(urlparse(self.path).query).get("type", [""])[0]
        self._send(200, {
            "summaries": summarystore.list_all(
                self._current_kb(), target_type or ""
            )
        })

    def _r_get_summaries_document_prefix(self, path, parsed) -> None:
        doc_id = path.rsplit("/", 1)[-1]
        item = summarystore.get(self._current_kb(), "document", doc_id)
        self._send(200, {"summary": item})

    def _r_get_summaries_kb(self, path, parsed) -> None:
        kb_id = self._current_kb()
        self._send(200, {"summary": summarystore.get(kb_id, "kb", kb_id)})

    def _r_get_graph(self, path, parsed) -> None:
        self._send(200, kgstore.get_graph(self._current_kb()))

    def _r_get_graph_nebula(self, path, parsed) -> None:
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

    def _r_get_graph_search(self, path, parsed) -> None:
        kb_id = self._current_kb()
        access.assert_read(kb_id, user=self.user)
        term = (parse_qs(urlparse(self.path).query).get("q", [""])[0] or "").strip()
        self._send(
            200,
            {"entities": kgstore.search(kb_id, term) if term else []},
        )

    def _r_get_permissions(self, path, parsed) -> None:
        self._send(200, {
            "kb_id": self._current_kb(),
            "permission": access.summary(self._current_kb()),
            "your_level": access.level_of(self.user, self._current_kb()),
        })

    def _r_get_knowledge_bases(self, path, parsed) -> None:
        items = [
            {**item, "documents": kb.document_count(item["id"])}
            for item in kb.list_knowledge_bases()
        ]
        self._send(
            200,
            {"knowledge_bases": items, "active": kb.active_kb_id()},
        )

    def _r_get_jobs(self, path, parsed) -> None:
        self._send(
            200,
            {
                "jobs": jobs.list_jobs(30, self.user),
                "stats": jobs.stats(),
            },
        )

    def _r_get_index_fingerprint(self, path, parsed) -> None:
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

    def _r_post_upload(self, path, parsed) -> None:
        self._handle_upload(parsed)

    def _r_post_query_search(self, path, parsed) -> None:
        self._handle_query(parsed.path == "/search")

    def _r_post_knowledge_bases(self, path, parsed) -> None:
        self._handle_kb_create()

    def _r_post_knowledge_bases_rename(self, path, parsed) -> None:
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

    def _r_post_knowledge_bases_activate(self, path, parsed) -> None:
        kb_id = parsed.path.split("/")[2]
        kb.set_active_kb(kb_id)
        drop_kb_cache(kb_id)
        self._send(200, {"active": kb_id})

    def _r_post_graph_build(self, path, parsed) -> None:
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

    def _r_post_graph_clear(self, path, parsed) -> None:
        kb_id = self._current_kb()
        access.assert_write(kb_id, user=self.user)
        kgstore.clear(kb_id)
        self._send(200, {"cleared": True})

    def _r_post_graph_import(self, path, parsed) -> None:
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

    def _r_post_rebuild(self, path, parsed) -> None:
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

    def _r_post_settings(self, path, parsed) -> None:
        self._handle_settings_update()

    def _r_post_summaries_document_generate(self, path, parsed) -> None:
        doc_id = parsed.path.split("/")[3]
        payload = json.loads(self._body() or b"{}")
        item = summarystore.generate_document(
            doc_id, force=bool(payload.get("force"))
        )
        oplog.log("auto_summary", target=doc_id, user=self.user,
                  kb_id=self._current_kb())
        self._send(200, {"summary": item})

    def _r_post_summaries_kb_generate(self, path, parsed) -> None:
        payload = json.loads(self._body() or b"{}")
        item = summarystore.generate_kb(
            force=bool(payload.get("force")),
            question=str(payload.get("question") or ""),
        )
        oplog.log("auto_summary", target=self._current_kb(), user=self.user,
                  kb_id=self._current_kb())
        self._send(200, {"summary": item})

    def _r_post_graph_build_2(self, path, parsed) -> None:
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

    def _r_post_graph_import_2(self, path, parsed) -> None:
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

    def _r_post_ops_sync(self, path, parsed) -> None:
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

    def _r_post_ops_duplicates_remove(self, path, parsed) -> None:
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

    def _r_post_ops_draft(self, path, parsed) -> None:
        kb_id = self._current_kb()
        access.assert_write(kb_id, user=self.user)
        payload = json.loads(self._body() or b"{}")
        made = opsstore.draft_from_feedback(
            kb_id,
            str(payload.get("name") or ""),
            dry_run=bool(payload.get("dry_run")),
        )
        self._send(200, made)

    def _r_post_versions_restore(self, path, parsed) -> None:
        version_id = parsed.path.split("/")[2]
        result = versionstore.restore(self._current_kb(), version_id)
        qa_cache.invalidate(self._current_kb())
        self._send(200, {"restored": version_id, "result": result})

    def _r_post_versions_delete(self, path, parsed) -> None:
        version_id = parsed.path.split("/")[2]
        versionstore.delete_version(self._current_kb(), version_id)
        self._send(200, {"deleted": version_id})

    def _r_post_permissions_visibility(self, path, parsed) -> None:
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

    def _r_post_permissions_members(self, path, parsed) -> None:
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

    def _r_post_index_export(self, path, parsed) -> None:
        if not self._require_admin():
            return
        payload = json.loads(self._body() or b"{}")
        kb_id = str(payload.get("kb_id") or "").strip()
        if not kb_id:
            raise ValueError("缺少 kb_id")
        access.assert_read(kb_id, user=self.user)
        self._send(200, vsstore.export_index_bundle(kb_id))

    def _r_post_index_import(self, path, parsed) -> None:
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

    def _r_post_jobs_cancel(self, path, parsed) -> None:
        jobs.cancel(parsed.path.split("/")[2])
        self._send(200, {"cancelled": parsed.path.split("/")[2]})

    def _r_delete_documents_prefix(self, path, parsed) -> None:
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

    def _r_delete_knowledge_bases_prefix(self, path, parsed) -> None:
        kb_id = path.rsplit("/", 1)[-1]
        confirm = parse_qs(urlparse(self.path).query).get("confirm", ["0"])[0]
        kb.delete_knowledge_base(
            kb_id, confirm=confirm.lower() in {"1", "true", "yes"}
        )
        drop_kb_cache(kb_id)
        self._send(200, {"deleted": kb_id, "active": kb.active_kb_id()})

    def _r_delete_versions_prefix(self, path, parsed) -> None:
        version_id = path.rsplit("/", 1)[-1]
        versionstore.delete_version(self._current_kb(), version_id)
        self._send(200, {"deleted": version_id})

    def _r_delete_summaries_prefix(self, path, parsed) -> None:
        parts = path.strip("/").split("/")
        if len(parts) < 3:
            raise ValueError("路径格式应为 /summaries/<document|kb>/<id>")
        summarystore.delete(self._current_kb(), parts[1], "/".join(parts[2:]))
        self._send(200, {"deleted": "/".join(parts[1:])})

    def _r_delete_graph(self, path, parsed) -> None:
        kgstore.clear(self._current_kb())
        self._send(200, {"cleared": True})

    def _r_delete_permissions_members_prefix(self, path, parsed) -> None:
        user_id = path.rsplit("/", 1)[-1]
        access.revoke(self._current_kb(), user_id, by=self.user)
        oplog.log("kb_revoke", target=self._current_kb(),
                  user=self.user, kb_id=self._current_kb(), detail=user_id)
        self._send(200, {"revoked": user_id})
