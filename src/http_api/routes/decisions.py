"""AI 决策域路由：多 Agent、规划、分析、建议、审批工单。

作为 Handler 的 Mixin 使用：方法体从原 api.py 的 Handler 原样搬出，
`self` 上的公共能力（_send / _enter / _current_kb 等）见 base.HandlerBase。
"""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

from src import access
from src import workflows as workflowstore
from src import decisions as decisionstore
from src.decisions import analytics as decanalytics


class DecisionRoutes:
    """AI 决策域路由：多 Agent、规划、分析、建议、审批工单。"""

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

    def _r_get_decisions(self, path, parsed) -> None:
        self._send(
            200,
            {
                "capabilities": decisionstore.catalog(),
                **decisionstore.status(),
            },
        )

    def _r_get_decisions_runs(self, path, parsed) -> None:
        limit = int(parse_qs(urlparse(self.path).query).get("limit", ["20"])[0] or 20)
        kind = parse_qs(urlparse(self.path).query).get("kind", [""])[0] or ""
        self._send(200, {"runs": decisionstore.store.list_runs(limit, kind=kind)})

    def _r_get_decisions_runs_prefix(self, path, parsed) -> None:
        run_id = path.rsplit("/", 1)[-1]
        run = decisionstore.store.get_run(run_id)
        if run is None:
            self._send(404, {"error": f"找不到决策运行 {run_id}"})
        else:
            self._send(200, run)

    def _r_get_decisions_tickets(self, path, parsed) -> None:
        query = parse_qs(urlparse(self.path).query)
        rows = decisionstore.approval.list_all(
            status=query.get("status", [""])[0] or "",
            limit=int(query.get("limit", ["50"])[0] or 50),
        )
        self._send(200, {"tickets": rows, "summary": decisionstore.approval.summary()})

    def _r_get_decisions_tickets_prefix(self, path, parsed) -> None:
        ticket_id = path.split("/")[3]
        try:
            self._send(200, decisionstore.approval.get(ticket_id))
        except decisionstore.approval.ApprovalError as exc:
            self._send(404, {"error": str(exc)})

    def _r_get_decisions_plan(self, path, parsed) -> None:
        query = parse_qs(urlparse(self.path).query)
        goal = query.get("goal", [""])[0]
        plan = decisionstore.planner.plan(
            goal,
            kb_names=[self._current_kb()],
            mode=query.get("mode", [""])[0] or "",
            use_llm=query.get("llm", ["0"])[0] in {"1", "true", "yes"},
        )
        self._send(200, plan)

    def _r_get_decisions_crosskb(self, path, parsed) -> None:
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

    def _r_get_decisions_advice(self, path, parsed) -> None:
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

    def _r_post_decisions_team(self, path, parsed) -> None:
        self._handle_decision_team()

    def _r_post_decisions_plan(self, path, parsed) -> None:
        self._handle_decision_plan()

    def _r_post_decisions_analyze_decisions_crosskb(self, path, parsed) -> None:
        self._handle_decision_analyze(parsed.path == "/decisions/analyze")

    def _r_post_decisions_tickets(self, path, parsed) -> None:
        self._handle_ticket_create()

    def _r_post_decisions_tickets_decide(self, path, parsed) -> None:
        ticket_id = parsed.path.split("/")[3]
        payload = json.loads(self._body() or b"{}")
        ticket = decisionstore.approval.decide(
            ticket_id,
            str(payload.get("decision") or "approve"),
            comment=str(payload.get("comment") or ""),
            user=self.user,
        )
        self._send(200, ticket)

    def _r_delete_decisions_runs_prefix(self, path, parsed) -> None:
        run_id = path.rsplit("/", 1)[-1]
        if not decisionstore.store.delete_run(run_id):
            self._send(404, {"error": f"找不到决策运行 {run_id}"})
            return
        self._send(200, {"deleted": run_id})
