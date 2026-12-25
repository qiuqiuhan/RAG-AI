"""知识库域路由：文档、上传、问答/检索、设置、图谱、摘要、版本、权限、运营。

作为 Handler 的 Mixin 使用：方法体从原 api.py 的 Handler 原样搬出，
`self` 上的公共能力（_send / _enter / _current_kb 等）见 base.HandlerBase。
"""

from __future__ import annotations

import base64
import json
import os
import socket
import time
from urllib.parse import parse_qs, urlparse

from src.config import (
    AUTH_ENABLED,
    EMBEDDING_MODEL,
    INGEST_SYNC_MAX_BYTES,
    INGEST_SYNC_MAX_FILES,
    TOP_K,
)
from src import access, auth, jobs, models, oplog, tracing, traces
from src import cache as qa_cache
from src import kb
from src.ingest import (
    delete_document,
    ingest_uploaded_file,
    list_documents,
    rebuild_index,
)
from src.rag import answer_question
from src.query_plan import build_plan, describe_filters
from src.advanced_rag import MODE_LABELS, normalize_mode, retrieve_advanced
from src import chunker
from src.vector_store import count_chunks, drop_kb_cache, backend_info
from src import db
from src import stats as statsmod
from src import versions as versionstore
from src import summaries as summarystore
from src import kg as kgstore
from src import nebula
from src import vector_store as vsstore
from src import knowledge_ops as opsstore
from src import integrations as integ
from src.retrieval_result import parse_hits, parse_result, score_of


_SETTINGS_RETRIEVAL_KEY = "retrieval_settings"
from ..payloads import _retrieval_settings, _settings_payload
from ..multipart import UploadedBlob, _parse_multipart, _parse_multipart_files, _empty_uploads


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
                # 空文件与「压根没传文件」要分开报：前者换文件就行，后者是表单错了
                empty = _empty_uploads(content_type, body)
                if empty:
                    raise ValueError(
                        f"文件「{empty[0]}」是空的（0 字节），请重新选择一个有内容的文件"
                    )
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

        kb_id = self._current_kb()

        # 小文件同步：一个请求把一个文件解析完，用户立刻看到片段数。
        # 大文件转后台：单个文件解析 + OCR + 向量化可能要几分钟，同步等待
        # 只会把网关 / 浏览器拖到超时，而且中途看不到任何进度。
        if self._ingest_sync_ok([len(data)]):
            started = time.perf_counter()
            result = ingest_uploaded_file(UploadedBlob(name, data))
            oplog.log(
                "upload",
                target=f"{result['name']}（{result['chunks']} 片段）",
                user=self.user,
                ok=True,
                ms=(time.perf_counter() - started) * 1000,
                kb_id=kb_id,
                ip=self._ip(),
                detail=result.get("message", ""),
            )
            qa_cache.invalidate(kb_id)
            self._send(
                200,
                {
                    "id": result["id"],
                    "name": result["name"],
                    "chunks": result["chunks"],
                    "status": result["status"],
                    "message": result["message"],
                    "mode": "sync",
                },
            )
            return

        job = jobs.submit(
            "ingest_batch",
            {"files": [[name, data]]},
            kb_id=kb_id,
            user=self.user,
            title=f"入库：{name}",
        )
        oplog.log(
            "upload_async",
            target=name,
            user=self.user,
            ok=True,
            kb_id=kb_id,
            ip=self._ip(),
            detail=f"文件较大，转后台任务 {job.get('id', '')}",
        )
        self._send(
            202,
            {
                "job_id": job.get("id", ""),
                "name": name,
                "status": job.get("status", "queued"),
                "mode": "async",
                "total": 1,
                "message": "文件较大，已转后台入库，可在任务条里看进度",
            },
        )

    def _handle_upload_batch(self, parsed) -> None:
        """批量上传：一次请求多个文件，全部转后台。

        批量场景用户一选就是几十个文件，逐个同步解析既慢又会被浏览器
        的连接数限制拖住，所以这里不做同步分支，统一走队列。
        """
        content_type = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in content_type:
            raise ValueError("批量上传必须用 multipart/form-data")
        body = self._body()
        if not body:
            raise ValueError("请求体是空的")
        files = _parse_multipart_files(content_type, body)
        if not files:
            empty = _empty_uploads(content_type, body)
            if empty:
                raise ValueError(
                    f"选中的文件都是空的（0 字节）：{'、'.join(empty[:3])}"
                )
            raise ValueError("表单里没有找到任何文件")

        kb_id = self._current_kb()
        # 混在批次里的空文件会被解析层跳过：必须在回执里说出来，
        # 否则用户看到「已提交 2 个」而自己选了 3 个，会以为文件丢了。
        skipped = _empty_uploads(content_type, body)
        note = f"（跳过 {len(skipped)} 个空文件：{'、'.join(skipped[:3])}）" if skipped else ""
        job = jobs.submit(
            "ingest_batch",
            {"files": [[name, data] for name, data in files]},
            kb_id=kb_id,
            user=self.user,
            title=f"批量入库：{len(files)} 个文件",
        )
        oplog.log(
            "upload_batch",
            target=f"{len(files)} 个文件",
            user=self.user,
            ok=True,
            kb_id=kb_id,
            ip=self._ip(),
            detail=f"转后台任务 {job.get('id', '')}",
        )
        self._send(
            202,
            {
                "job_id": job.get("id", ""),
                "status": job.get("status", "queued"),
                "mode": "async",
                "total": len(files),
                "skipped": skipped,
                "message": f"已提交 {len(files)} 个文件到后台入库{note}",
            },
        )

    @staticmethod
    def _ingest_sync_ok(sizes: list[int]) -> bool:
        """同步还是异步：文件个数与单文件大小两条线，任一超了就转后台。"""
        if len(sizes) > INGEST_SYNC_MAX_FILES:
            return False
        return all(size <= INGEST_SYNC_MAX_BYTES for size in sizes)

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
                # Key 的 scope 只解决「这个 Key 能不能用这个库」，账号级别的 ACL
                # 还必须单独过一遍：否则普通用户只要把别人的库写进 kb_ids，
                # 就能在联合检索里拿到无权库的片段（越权召回）。
                access.assert_read(target, user=self.user)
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
            # 请求体与 trace 绑定，便于事后用 trace_id 还原「问了什么、命中几条」
            traces.record(
                tracing.current(),
                path="/search",
                question=question,
                kb_id=kb_id,
                kb_ids=union_kbs,
                extra={"mode": rag_mode, "hits": len(hits)},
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
                # 带上引用条数：日志里只写「命中缓存」时，检索成功率这类按
                # 「N 条引用」统计的地方只能把它当没命中。
                detail=f"命中缓存 · {len(cached.get('sources') or [])} 条引用",
            )
            traces.record(
                tracing.current(),
                path="/query",
                question=question,
                answer=cached.get("answer") or "",
                kb_id=kb_id,
                sources=cached.get("sources") or [],
                extra={"cached": True},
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
        traces.record(
            tracing.current(),
            path="/query",
            question=question,
            answer=result.get("answer") or "",
            kb_id=kb_id,
            kb_ids=union_kbs,
            sources=result.get("sources") or [],
            status=str(result.get("status") or ""),
            extra={"mode": rag_mode, "guard": result.get("guard") or {}},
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

        # 切片三段长度：长度 / 重叠 / 上限。0 表示「回到按文档类型自动分档」。
        size_patch = {}
        for key, label, low, high in (
            ("chunk_size", "切片长度", 80, 4000),
            ("chunk_overlap", "切片重叠", 0, 1000),
            ("chunk_max_size", "片段上限", 0, 8000),
        ):
            if key not in payload or payload.get(key) is None:
                continue
            raw = payload.get(key)
            # 空串 = 用户点了「自动」：写 0，之后按文档类型分档
            if isinstance(raw, str) and not raw.strip():
                size_patch[key] = 0
                continue
            try:
                value = int(raw)
            except (TypeError, ValueError):
                raise ValueError(f"{label}必须是整数")
            if not low <= value <= high:
                raise ValueError(f"{label}需在 {low} 到 {high} 之间")
            size_patch[key] = value

        if size_patch:
            before = chunker.custom_sizes()
            after = chunker.set_sizes(
                size=size_patch.get("chunk_size"),
                overlap=size_patch.get("chunk_overlap"),
                max_size=size_patch.get("chunk_max_size"),
            )
            if after != before:
                changed.append("chunk_size")
                needs_rebuild = True
                oplog.log(
                    "settings_update",
                    target="chunk_size",
                    user=self.user,
                    kb_id=kb_id,
                    detail=(
                        f"长度={after['size'] or '自动'} · "
                        f"重叠={after['overlap'] if after['overlap'] is not None else '自动'} · "
                        f"上限={after['max_size'] or '自动'}"
                    ),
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
        from src import doc_status as docstatus

        # 状态以登记表为准（撤回/草稿立即体现在列表上），不依赖建索引时的快照
        try:
            statuses = docstatus.status_map(self._current_kb())
        except Exception:
            statuses = {}
        documents = list_documents()
        for doc in documents:
            status = statuses.get(str(doc.get("id") or ""), "")
            doc["status"] = status or "active"
            doc["retrievable"] = not docstatus.is_excluded_status(status)
        self._send(200, {"documents": documents})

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

    def _r_get_documents_content(self, path, parsed) -> None:
        from src import preview as previewmod

        parts = [part for part in path.split("/") if part]
        doc_id = parts[1] if len(parts) >= 3 else ""
        access.assert_read(self._current_kb(), user=self.user)
        try:
            payload = previewmod.document_content(doc_id, kb_id=self._current_kb())
        except previewmod.PreviewError as exc:
            self._send(404, {"error": str(exc)})
            return
        self._send(200, payload)

    def _r_get_documents_image(self, path, parsed) -> None:
        """取一张 OCR 原图（返回 data URL，前端直接当 img src 用）。"""
        import base64

        from src import assets_store

        parts = [part for part in path.split("/") if part]
        image_key = parts[3] if len(parts) >= 4 else ""
        current = self._current_kb()
        access.assert_read(current, user=self.user)
        found = assets_store.read_image(current, image_key)
        if not found:
            self._send(404, {"error": "找不到这张原图（可能已被清理）。"})
            return
        data, mime = found
        self._send(200, {
            "image_id": image_key,
            "mime": mime,
            "bytes": len(data),
            "image": f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}",
        })

    def _r_get_documents_file(self, path, parsed) -> None:
        """下载原文（二进制流）。前端引用条与文档查看器上的「下载」按钮走这里。

        和 content/image 不同，这里必须直接写裸字节：base64 塞进 JSON 会让
        几十兆的 PDF 涨 33% 还把内存翻倍。所以绕过 `_send`，自己发头。
        """
        from urllib.parse import quote

        from src import ingest

        parts = [part for part in path.split("/") if part]
        doc_id = parts[1] if len(parts) >= 3 else ""
        current = self._current_kb()
        access.assert_read(current, user=self.user)
        try:
            found = ingest.resolve_document_file(doc_id, kb_id=current)
        except FileNotFoundError as exc:
            self._send(404, {"error": str(exc)})
            return
        except PermissionError as exc:
            self._send(403, {"error": str(exc)})
            return

        try:
            with open(found["path"], "rb") as handle:
                payload = handle.read()
        except OSError:
            self._send(404, {"error": "原始文件读取失败（可能已被移动或删除）。"})
            return

        # filename*=UTF-8'' 是为了中文名不乱码；再给一个 ASCII 兜底名给老客户端
        ascii_name = "document" + os.path.splitext(found["name"])[1].lower()
        self._send_bytes(
            200,
            payload,
            found["mime"],
            headers={
                "Content-Disposition": (
                    "attachment; filename=\"{}\"; filename*=UTF-8''{}".format(
                        ascii_name, quote(found["name"], safe="")
                    )
                ),
                # 浏览器不许猜类型：防止把 .txt 里的 HTML 当页面执行
                "X-Content-Type-Options": "nosniff",
            },
        )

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
        query = parse_qs(parsed.query)
        scope = (query.get("scope", [""])[0] or "").strip().lower()
        if scope == "ingest":
            # 知识管理页的任务条只要入库类，别把「生成摘要」这类小活也塞进去
            jobs_list = jobs.list_ingest_jobs(20, self.user)
        else:
            try:
                limit = max(1, min(200, int(query.get("limit", ["30"])[0])))
            except (TypeError, ValueError):
                limit = 30
            jobs_list = jobs.list_jobs(limit, self.user)
        self._send(
            200,
            {
                "jobs": jobs_list,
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

    def _r_post_query_plan(self, path, parsed) -> None:
        """只做查询理解，不检索、不生成。

        给前端做「这次准备怎么查」的预览：用户敲完问题就能看到系统
        拆出的子查询、抽到的过滤条件、判定的问题类型，检索不再是黑盒。
        """
        payload = json.loads(self._body() or b"{}")
        question = str(payload.get("question") or payload.get("query") or "").strip()
        if not question:
            self._send(400, {"error": "question 不能为空"})
            return
        history = payload.get("history")
        if not isinstance(history, list):
            history = None
        plan = build_plan(question, history)
        self._send(200, {
            "plan": plan,
            "labels": describe_filters(plan.get("filters") or {}),
        })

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

    def _r_post_documents_status(self, path, parsed) -> None:
        """改文档状态：撤回 / 转草稿 / 归档 / 重新发布。

        「撤回」是合规动作，必须**立即生效**：这里只改登记表标签，
        检索侧 `_post_filter` 每次都读登记表的当前状态（src/doc_status.py），
        所以不需要重建索引就能让片段退出召回。
        """
        from src import doc_status as docstatus

        parts = [part for part in parsed.path.split("/") if part]
        document_id = parts[1] if len(parts) >= 3 else ""
        payload = json.loads(self._body() or b"{}")
        kb_id = self._current_kb()
        access.assert_write(kb_id, user=self.user)
        try:
            result = docstatus.set_status(document_id, str(payload.get("status") or ""), kb_id=kb_id)
        except KeyError as exc:
            self._send(404, {"error": str(exc).strip("'\"")})
            return
        except ValueError as exc:
            self._send(400, {"error": str(exc)})
            return
        # 撤回后旧答案不能因为还在缓存 TTL 里继续被读走
        qa_cache.invalidate(kb_id)
        oplog.log(
            "doc_status",
            target=document_id,
            user=self.user,
            kb_id=kb_id,
            ip=self._ip(),
            detail=f"状态 → {result['status_label']}",
        )
        self._send(200, {"document": result})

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

    def _r_post_jobs_retry(self, path, parsed) -> None:
        job_id = parsed.path.split("/")[2]
        job = jobs.retry(job_id)
        oplog.log("job_retry", target=job.get("title", ""), user=self.user,
                  kb_id=job.get("kb_id", ""), ip=self._ip(), detail=f"重试任务 {job_id}")
        self._send(200, {"job": job})

    def _r_post_jobs_resolve(self, path, parsed) -> None:
        job_id = parsed.path.split("/")[2]
        payload = json.loads(self._body() or b"{}")
        job = jobs.resolve(job_id, str(payload.get("note") or ""))
        oplog.log("job_resolve", target=job.get("title", ""), user=self.user,
                  kb_id=job.get("kb_id", ""), ip=self._ip(), detail=f"人工结案 {job_id}")
        self._send(200, {"job": job})

    def _r_post_upload_batch(self, path, parsed) -> None:
        self._handle_upload_batch(parsed)

    def _r_delete_documents_prefix(self, path, parsed) -> None:
        doc_id = path.rsplit("/", 1)[-1]
        # 先确认这份文档真的在当前库：delete_document 对不存在的 id 是「静默不做事」，
        # 直接把 200 回给前端会让「删错了 ID / 已被别人删掉」看起来像成功。
        if not any(str(item.get("id")) == doc_id for item in list_documents()):
            raise KeyError(f"文档不存在或已被删除：{doc_id}")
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
