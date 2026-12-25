"""前沿 RAG 能力域路由：GraphRAG、Agentic、评估、多模态、Swarm。

作为 Handler 的 Mixin 使用：方法体从原 api.py 的 Handler 原样搬出，
`self` 上的公共能力（_send / _enter / _current_kb 等）见 base.HandlerBase。
"""

from __future__ import annotations

import base64
import json
from urllib.parse import parse_qs, urlparse

from src import access
from src import frontier as frontstore
from src.frontier import store as frstore
from src.frontier import agentic as fragentic
from src.frontier import evaluation as freval
from src.frontier import graphrag as frgraph
from src.frontier import multimodal as frmedia
from src.frontier import swarm as frswarm


class FrontierRoutes:
    """前沿 RAG 能力域路由：GraphRAG、Agentic、评估、多模态、Swarm。"""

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

    def _r_get_frontier(self, path, parsed) -> None:
        self._send(200, frontstore.status())

    def _r_get_frontier_capabilities(self, path, parsed) -> None:
        self._send(200, {"capabilities": frontstore.catalog()})

    def _r_get_frontier_runs(self, path, parsed) -> None:
        query = parse_qs(urlparse(self.path).query)
        runs = frstore.list_runs(
            limit=int(query.get("limit", ["20"])[0]),
            kind=str(query.get("kind", [""])[0]),
        )
        self._send(200, {"runs": [row for row in runs if self._front_allowed(row)]})

    def _r_get_frontier_runs_prefix(self, path, parsed) -> None:
        row = frstore.get_run(path.rsplit("/", 1)[-1])
        if not row or not self._front_allowed(row):
            self._send(404, {"error": "找不到运行记录"})
        else:
            self._send(200, row)

    def _r_get_frontier_trend(self, path, parsed) -> None:
        self._send(200, freval.trend(limit=20))

    def _r_get_frontier_patches(self, path, parsed) -> None:
        self._send(200, {"patches": freval.patches()})

    def _r_get_frontier_media_capabilities(self, path, parsed) -> None:
        self._send(200, frmedia.capabilities())

    def _r_get_frontier_roles(self, path, parsed) -> None:
        self._send(200, {"roles": frswarm.roles()})

    def _r_post_frontier_prefix(self, path, parsed) -> None:
        self._handle_frontier()

    def _r_delete_frontier_runs_prefix(self, path, parsed) -> None:
        run_id = path.rsplit("/", 1)[-1]
        row = frstore.get_run(run_id)
        if not row or not self._front_allowed(row):
            self._send(404, {"error": "找不到运行记录"})
            return
        frstore.delete_run(run_id)
        self._send(200, {"deleted": run_id})
