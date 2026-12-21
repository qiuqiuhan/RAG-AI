"""AI 智能决策弹窗：多 Agent / 规划 / 跨库 / 分析 / 建议 / 审批 / 运行记录。"""

from __future__ import annotations

from pathlib import Path
from src import access, auth
import json
import os
import streamlit as st

from ..components import (
    _ws_lead,
    _ws_stats,
    dialog_rerun,
    flash,
)

_DEC_ROLE_COLOR = {
    "planner": "#6B5BD2",
    "researcher": "#2C7BE5",
    "analyst": "#12A06B",
    "reviewer": "#D64545",
    "writer": "#B4690E",
    "advisor": "#0E9AA7",
    "approver": "#8D939D",
}

def _dec_plan_html(plan: dict, states: dict[str, str] | None = None) -> str:
    """计划节点图：每层一列，标出角色、依赖、状态。

    用 div + flex 画（st.html 会过滤内联 svg），与工作流图同一套思路。
    """
    import html as _html

    states = states or {}
    tasks = plan.get("tasks") or []
    if not tasks:
        return '<div style="color:#8D939D;font-size:12px">还没有计划</div>'

    color_of = {"完成": "#12A06B", "失败": "#D64545", "运行": "#3568C4", "补救": "#E09A2B"}
    rows = []
    for layer_index, layer in enumerate(plan.get("layers") or []):
        chips = []
        for task_id in layer:
            task = next((item for item in tasks if item["id"] == task_id), None)
            if not task:
                continue
            state = states.get(task_id, "")
            edge = color_of.get(state, "#B6BCC6")
            role_id = task.get("role") or "researcher"
            try:
                from src.decisions import roles as _roles

                role_name = _roles.get(role_id).name
            except Exception:
                role_name = role_id
            role_color = _DEC_ROLE_COLOR.get(role_id, "#3568C4")
            deps = "、".join(task.get("deps") or []) or "—"
            chips.append(
                f'<div style="flex:1;min-width:0;border:1px solid {edge if state else "#E3E6EA"};'
                f'border-radius:8px;padding:6px 9px;background:#FBFCFD">'
                f'<div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap">'
                f'<b style="font-size:12px;color:#1D2025">{_html.escape(str(task.get("title") or ""))}</b>'
                f'<span style="font-size:10px;color:{role_color};background:{role_color}18;'
                f'border-radius:4px;padding:1px 5px">{_html.escape(role_name)}</span>'
                f'<span style="font-size:10px;color:{edge};margin-left:auto">{_html.escape(state)}</span>'
                f'</div>'
                f'<div style="font-size:10.5px;color:#8B919B;margin-top:3px">'
                f'{_html.escape(task.get("kind", ""))} · 依赖 {_html.escape(deps)}</div>'
                f'</div>'
            )
        rows.append(
            f'<div style="display:flex;align-items:center;gap:8px">'
            f'<span style="font-size:10px;color:#A0A6B0;width:34px;flex:none">第{layer_index + 1}批</span>'
            f'<div style="flex:1;display:flex;gap:8px">{"".join(chips)}</div></div>'
        )
    return (
        '<div style="display:flex;flex-direction:column;gap:6px;padding:2px">'
        + "".join(rows)
        + "</div>"
    )

def _dec_run_events(goal: str, kb_ids: list[str], plan: dict | None, use_llm: bool, auto_replan: bool):
    """跑一次协作，把事件流式渲染到 st.status 里，返回最终结果。"""
    from src.decisions import collab

    status = st.status("协作执行中…", expanded=True)
    states: dict[str, str] = {}
    plan_holder = st.empty()
    current_plan: dict = plan or {}
    final: dict = {}
    for event in collab.run_team(
        goal,
        kb_ids=kb_ids,
        plan_data=plan,
        use_llm=use_llm,
        auto_replan=auto_replan,
    ):
        kind = event.get("type")
        if kind == "plan":
            current_plan = event["plan"]
            plan_holder.html(_dec_plan_html(current_plan, states))
        elif kind == "task_start":
            states[event["id"]] = "运行"
            plan_holder.html(_dec_plan_html(current_plan, states))
            status.write(f"▶ {event.get('role_name') or event.get('role')} · {event.get('title')}")
        elif kind == "task_done":
            states[event["id"]] = "完成" if event.get("ok") else "失败"
            flag = "✓" if event.get("ok") else "×"
            status.write(
                f"{flag} {event.get('title')} · {event.get('ms', 0)}ms"
                + ("（补救后成功）" if event.get("rescued") else "")
                + (f" · {event.get('error')}" if not event.get("ok") else "")
            )
        elif kind == "notice":
            status.write(f"· {event.get('text')}")
        elif kind == "done":
            final = event
            current_plan = event.get("plan") or current_plan
            plan_holder.html(_dec_plan_html(current_plan, states))
        elif kind == "error":
            status.update(label="执行失败", state="error")
            st.error(event.get("message"))
            return {}
    status.update(
        label=f"执行完成 · {final.get('run', {}).get('ms', 0)}ms" if final else "执行结束",
        state="complete" if final else "error",
        expanded=False,
    )
    return final

def _dec_team_panel(kb_id: str, kb_name: str) -> None:
    """多 Agent 协作 + 自动规划 + 自动执行工作流。"""
    from src import workflows as workflowstore
    from src.decisions import planner, roles

    _ws_lead(
        "一句话目标 → 拆任务 → 分角色并行 → 黑板汇总",
        "关掉「使用模型」后走纯规则链路，不消耗 token，可用于演练。",
    )
    with st.container(key="ws_form_dec_goal"):
        goal = st.text_area(
            "决策目标",
            key="dec_goal",
            height=80,
            placeholder="例如：对比售后手册与价格表里对 SC-55 保修期的说法，并给出对客户的统一口径建议",
        )

        kbs = access.visible_kbs(auth.current_user())
        options = [item["id"] for item in kbs]
        names = {item["id"]: item.get("name") or item["id"] for item in kbs}
        default = [kb_id] if kb_id in options else options[:1]
        picked = st.multiselect(
            "参与的知识库",
            options,
            default=default,
            format_func=lambda v: names.get(v, v),
            key="dec_kbs",
            help="多个库时，需要对比的任务会把它们分别检索",
        )

        # 开关与下拉底对齐：三个控件高度不同，不靠 vertical_alignment 会歪一行。
        c1, c2, c3 = st.columns([1, 1, 1.25], vertical_alignment="bottom")
        use_llm = c1.toggle("使用模型", value=True, key="dec_use_llm", help="关闭后全部走规则实现")
        auto_replan = c2.toggle("失败自动补救", value=True, key="dec_replan")
        mode = c3.selectbox(
            "目标类型",
            ["", "qa", "analysis", "advice", "review", "approval", "crosskb"],
            format_func=lambda v: "自动判断" if not v else {
                "qa": "通用问答", "analysis": "数据分析", "advice": "业务建议",
                "review": "一致性核对", "approval": "需要审批", "crosskb": "跨库对比",
            }[v],
            key="dec_mode",
        )

        # 两个按钮横排、按内容定宽：既不会拉成两条 400px 色块，
        # 也不会在助手打开时被分栏压到只显示「只规划…」。
        with st.container(horizontal=True, gap="small"):
            preview = st.button("只规划（不执行）", key="dec_preview", width="content")
            run = st.button(
                "规划并执行", key="dec_run", type="primary", width="content"
            )

    if preview:
        if not goal.strip():
            st.warning("先写下目标。")
        else:
            plan = planner.plan(
                goal,
                kb_names=[names.get(item, item) for item in picked],
                workflows=workflowstore.list_workflows(),
                mode=mode,
                use_llm=use_llm,
            )
            st.session_state["dec_plan"] = plan
            st.markdown(f"**计划来源**：{'模型规划' if plan.get('source') == 'llm' else '规则计划'}")
            st.caption(plan.get("rationale") or "")
            st.html(_dec_plan_html(plan))
            for task in plan.get("tasks") or []:
                st.caption(
                    f"`{task['id']}` {task['title']} · {roles.get(task['role']).name} · "
                    f"{task.get('note') or task.get('query', '')}"
                )

    if run:
        if not goal.strip():
            st.warning("先写下目标。")
            return
        final = _dec_run_events(goal, picked, None, use_llm, auto_replan)
        if not final:
            return
        st.session_state["dec_last_run"] = final.get("run")
        st.session_state["dec_last_answer"] = final.get("answer") or ""
        st.markdown("##### 决策结论")
        st.markdown(final.get("answer") or "（没有产出）")
        sources = final.get("sources") or []
        if sources:
            with st.expander(f"引用来源（{len(sources)}）"):
                for item in sources[:20]:
                    page = f" · p.{item['page']}" if item.get("page") else ""
                    st.caption(f"[{item['index']}] {item['source']}{page} — {item['snippet']}")
        run_row = final.get("run") or {}
        if run_row.get("failed"):
            st.warning("以下任务未取到证据：" + "、".join(run_row["failed"]))
        st.download_button(
            "下载结论（Markdown）",
            data=(final.get("answer") or "").encode("utf-8"),
            file_name=f"决策结论-{run_row.get('run_id', 'run')}.md",
            mime="text/markdown",
            key="dec_dl_answer",
        )

def _dec_crosskb_panel(kb_id: str, kb_name: str) -> None:
    """跨知识库推理：分库取证 → 共识 / 独有 / 冲突。"""
    from src.decisions import crosskb

    st.caption(
        "同一个问题分别去每个库取证，再对账：**多库共识**可信度高，"
        "**单库独有**要判断是否局部知识，**口径冲突**必须人工确认。"
    )
    question = st.text_input(
        "要横向对比的问题",
        key="dec_xkb_q",
        placeholder="例如：SC-55 的保修期是多久",
    )
    kbs = access.visible_kbs(auth.current_user())
    options = [item["id"] for item in kbs]
    names = {item["id"]: item.get("name") or item["id"] for item in kbs}
    picked = st.multiselect(
        "参与对比的知识库",
        options,
        default=options[: min(3, len(options))],
        format_func=lambda v: names.get(v, v),
        key="dec_xkb_kbs",
    )
    use_llm = st.toggle("用模型综合结论", value=True, key="dec_xkb_llm")
    if st.button("开始对比", key="dec_xkb_run", type="primary", use_container_width=True):
        if not question.strip():
            st.warning("先写下问题。")
            return
        if len(picked) < 2:
            st.warning("至少选两个知识库才有对比意义。")
            return
        with st.spinner("分库检索中…"):
            data = crosskb.reason(question, kb_ids=picked, use_llm=use_llm)
        st.session_state["dec_xkb_result"] = {
            **{key: value for key, value in data.items() if key != "per_kb"},
            "per_kb": [
                {key: value for key, value in item.items() if key != "evidence"}
                for item in data.get("per_kb") or []
            ],
        }
        st.markdown(data.get("answer") or "")
        rows = [
            {
                "知识库": item["name"],
                "命中": item["hits"],
                "最高分": item["best"],
                "主要来源": "、".join(
                    sorted({s["source"].split("/")[-1] for s in item["snippets"][:3] if s["source"]})
                ) or "—",
            }
            for item in data.get("per_kb") or []
        ]
        if rows:
            st.dataframe(rows, use_container_width=True, hide_index=True)
        if data.get("conflicts"):
            st.error(
                "跨库口径不一致："
                + "；".join(
                    f"{row['attribute']}（"
                    + "、".join(
                        f"{item['kb']}={'/'.join(str(v) for v in item['value'])}"
                        for item in row["values"]
                    )
                    + f"{row['unit']}）"
                    for row in data["conflicts"]
                )
            )
        st.download_button(
            "下载对比报告",
            data=(data.get("answer") or "").encode("utf-8"),
            file_name=f"跨库对比-{question[:12]}.md",
            mime="text/markdown",
            key="dec_xkb_dl",
        )

def _dec_analysis_panel(kb_id: str) -> None:
    """数据分析与报告生成：CSV/XLSX 或证据数字。"""
    from src.decisions import analytics

    st.caption(
        "统计全部由代码计算，模型只负责叙述 —— 报告里的数字不会被模型改写。"
        "支持上传 CSV / XLSX，也可以直接分析当前知识库证据里的数值口径。"
    )
    uploaded = st.file_uploader(
        "上传数据表", type=["csv", "tsv", "xlsx"], key="dec_data_file"
    )
    dataset = None
    if uploaded is not None:
        import tempfile

        handle, tmp_name = tempfile.mkstemp(suffix=Path(uploaded.name).suffix or ".csv")
        try:
            with os.fdopen(handle, "wb") as fh:
                fh.write(uploaded.getbuffer())
            dataset = analytics.load_dataset(tmp_name)
            dataset["name"] = uploaded.name
        except Exception as exc:
            st.error(f"读取失败：{exc}")
        finally:
            Path(tmp_name).unlink(missing_ok=True)

    if dataset:
        st.caption(
            f"《{dataset['name']}》· {dataset['row_count']} 行 · "
            f"列：{'、'.join(col['name'] for col in dataset['columns'][:8])}"
        )
        numeric = analytics.numeric_columns(dataset)
        dates = analytics.date_columns(dataset)
        all_columns = [col["name"] for col in dataset["columns"]]
        c1, c2 = st.columns(2)
        value_column = c1.selectbox(
            "主指标", numeric or [""], key="dec_data_value",
            format_func=lambda v: v or "（无可用数值列）",
        )
        group_by = c2.selectbox(
            "分组列", [""] + [col for col in all_columns if col != value_column],
            key="dec_data_group", format_func=lambda v: v or "自动",
        )
        if st.button("生成分析报告", key="dec_data_run", type="primary", use_container_width=True):
            analysis = analytics.analyze_table(
                dataset, value_column=value_column, group_by=group_by
            )
            st.session_state["dec_analysis"] = analysis
            chart = analytics.chart_data(analysis)
            if chart["labels"]:
                try:
                    import pandas as pd

                    frame = pd.DataFrame(
                        {chart["label"]: chart["values"]}, index=chart["labels"]
                    )
                    if chart["kind"] == "line":
                        st.line_chart(frame)
                    else:
                        st.bar_chart(frame)
                except Exception:
                    st.dataframe(
                        {"标签": chart["labels"], "数值": chart["values"]},
                        use_container_width=True,
                        hide_index=True,
                    )
            report = analytics.report_markdown(
                analysis,
                title=f"《{dataset['name']}》数据分析",
            )
            # 报告里已经含「关键发现」章节，这里不再重复渲染一遍要点
            st.markdown(report)
            st.download_button(
                "下载报告（Markdown）",
                data=report.encode("utf-8"),
                file_name=f"分析报告-{dataset['name']}.md",
                mime="text/markdown",
                key="dec_data_dl",
            )
            if st.button("存档到 exports 目录", key="dec_data_save"):
                info = analytics.save_report(report, f"分析报告-{dataset['name']}")
                flash("ok", f"已保存 {info['name']}")
                dialog_rerun()
    else:
        st.divider()
        st.markdown("##### 分析证据里的数值口径")
        st.caption("不传表格时，可以直接对当前问题的检索证据做数字整理，找出互相矛盾的口径。")
        question = st.text_input("问题", key="dec_ev_q", placeholder="例如：各文档里 SC-55 的保修期分别是多少")
        if st.button("分析证据", key="dec_ev_run", use_container_width=True):
            from src.retriever import retrieve

            if not question.strip():
                st.warning("先写下问题。")
                return
            with st.spinner("检索中…"):
                hits = retrieve(question, top_k=6, kb_id=kb_id)
            if not hits:
                st.warning("没有检索到片段，先确认索引已建。")
                return
            analysis = analytics.analyze_evidence(
                [
                    {
                        "source": (hit.get("metadata") or {}).get("source", ""),
                        "text": hit.get("text", ""),
                    }
                    for hit in hits
                ]
            )
            st.session_state["dec_analysis"] = analysis
            for finding in analysis.get("findings") or []:
                st.markdown(f"- {finding}")
            if analysis.get("tables"):
                st.markdown(analytics.tables_markdown(analysis["tables"]))
            if analysis.get("conflicts"):
                st.error(
                    "以下属性在不同文档里取值不同："
                    + "、".join(
                        f"{row['attribute']}（"
                        + "、".join(f"{v}{row['unit']}" for v in row["values"])
                        + "）"
                        for row in analysis["conflicts"]
                    )
                )

def _dec_advice_panel(kb_id: str, kb_name: str) -> None:
    """自动生成业务建议：运营问题 + 分析信号 → 可排序的建议卡。"""
    from src.decisions import advisor

    st.caption(
        "建议来自三路信号：知识库健康度、最近一次数据分析、用户差评。"
        "每条都带出处，按「影响 × 置信度 ÷ 成本」排序。"
    )
    goal = st.text_input("想解决什么问题（可留空）", key="dec_adv_goal")
    limit = st.slider("建议条数", 3, 10, 6, key="dec_adv_limit")
    if st.button("生成建议", key="dec_adv_run", type="primary", use_container_width=True):
        with st.spinner("汇总信号中…"):
            analysis = st.session_state.get("dec_analysis")
            comparison = st.session_state.get("dec_xkb_result")
            advice = advisor.advise(
                goal or f"{kb_name} 的知识运营改进",
                kb_id=kb_id,
                analysis=analysis,
                comparison=comparison,
                limit=limit,
            )
        st.session_state["dec_advice"] = advice
        for card in advice["cards"]:
            with st.container(border=True):
                c1, c2 = st.columns([3, 1])
                c1.markdown(f"**{card['id']}. {card['title']}**")
                c2.html(
                    '<div style="text-align:right;line-height:1.1">'
                    '<div style="font-size:10px;color:#8D939D">优先级</div>'
                    f'<div style="font-size:19px;font-weight:700;color:#1D2025">'
                    f'{card["priority"]}</div></div>'
                )
                st.markdown(f"**做什么**：{card['action']}")
                st.caption(f"为什么：{card['why']}")
                st.caption(
                    f"影响 {card['impact']} · 成本 {card['effort']} · "
                    f"置信度 {card['confidence']} · {card['owner']} · {card['horizon']}"
                )
                for item in card.get("evidence") or []:
                    st.caption(f"依据：{item.get('source', '')} — {item.get('snippet', '')}")
        report = advisor.to_markdown(advice)
        c3, c4 = st.columns(2)
        c3.download_button(
            "下载建议清单",
            data=report.encode("utf-8"),
            file_name="业务建议.md",
            mime="text/markdown",
            key="dec_adv_dl",
        )
        if c4.button("把首条建议提交审批", key="dec_adv_ticket"):
            from src.decisions import approval

            top = advice["cards"][0]
            ticket = approval.submit(
                title=top["title"],
                detail=f"{top['action']}\n\n依据：{top['why']}",
                risk="write",
                kind="advice",
                kb_id=kb_id,
            )
            flash("ok", f"已生成工单 {ticket['id']}（{ticket['status_label']}）")
            dialog_rerun()

def _dec_approval_panel(me) -> None:
    """人机协同审批：待办、历史、以及手动建单。"""
    from src.decisions import approval

    summary = approval.summary()
    cols = st.columns(4)
    cols[0].metric("待审批", summary["pending"])
    cols[1].metric("工单总数", summary["total"])
    cols[2].metric(
        "自动通过 ≤",
        approval.RISK_LABEL.get(summary["auto_threshold"], summary["auto_threshold"]),
    )
    cols[3].metric("审批时限", f"{summary['hours']:.0f}h")

    st.caption(
        f"不高于「{approval.RISK_LABEL.get(summary['auto_threshold'], summary['auto_threshold'])}」"
        "的风险自动通过；执行/对外发送必须人工点头，且不能自己批自己。"
    )

    with st.expander("手动建一张工单", expanded=False):
        title = st.text_input("事项", key="dec_tk_title")
        detail = st.text_area("说明", key="dec_tk_detail", height=70)
        risk = st.selectbox(
            "风险",
            ["read", "write", "external", "execute", "danger"],
            index=1,
            key="dec_tk_risk",
            format_func=lambda v: approval.RISK_LABEL.get(v, v),
        )
        if st.button("提交", key="dec_tk_submit", use_container_width=True):
            if not title.strip():
                st.warning("事项不能为空。")
            else:
                ticket = approval.submit(title=title, detail=detail, risk=risk, requester=me)
                flash("ok", f"已提交 {ticket['id']}（{ticket['status_label']}）")
                dialog_rerun()

    pending = approval.pending(limit=20)
    if not pending:
        st.caption("没有待审批的工单。")
    for ticket in pending:
        with st.container(border=True):
            c1, c2 = st.columns([3, 1])
            c1.markdown(
                f"**{ticket['title']}** · {ticket['risk_label']} · "
                f"{ticket.get('requester_name', '')}"
            )
            c2.caption(f"剩余 {approval.hours_left(ticket)}h")
            if ticket.get("detail"):
                st.caption(ticket["detail"][:300])
            comment = st.text_input(
                "审批意见", key=f"dec_tk_c_{ticket['id']}", label_visibility="collapsed",
                placeholder="可选：写一句理由",
            )
            d1, d2, d3 = st.columns(3)
            allow = approval.can_decide(me, ticket)
            for column, action, label in (
                (d1, "approve", "通过"),
                (d2, "reject", "驳回"),
                (d3, "changes", "退回修改"),
            ):
                if column.button(
                    label,
                    key=f"dec_tk_{action}_{ticket['id']}",
                    use_container_width=True,
                    disabled=not allow,
                    type="primary" if action == "approve" else "secondary",
                ):
                    try:
                        approval.decide(ticket["id"], action, comment=comment, user=me)
                        flash("ok", f"{ticket['title']}：{label}")
                        dialog_rerun()
                    except Exception as exc:
                        st.error(str(exc))
                        # 单机部署里人只有一个，自批被拦时给管理员一条显式通道，
                        # 但必须自己点第二次 —— 不做静默放行
                        if "不能由申请人自己批准" in str(exc) and me.is_admin:
                            if st.button(
                                "以管理员身份强制放行（会留审计）",
                                key=f"dec_tk_force_{ticket['id']}",
                                use_container_width=True,
                            ):
                                approval.decide(
                                    ticket["id"], action, comment=comment, user=me, force=True
                                )
                                flash("ok", f"已强制放行 {ticket['id']}")
                                dialog_rerun()
            if not allow:
                st.caption("你没有这张工单的审批权限（需要管理员或库负责人）。")

    st.divider()
    st.markdown("##### 历史工单")
    history = [row for row in approval.list_all(limit=30) if row.get("status") != "pending"]
    if not history:
        st.caption("还没有已处理的工单。")
    else:
        st.dataframe(
            [
                {
                    "时间": row.get("created_text", ""),
                    "事项": str(row.get("title", ""))[:40],
                    "风险": row.get("risk_label", ""),
                    "状态": approval.STATUS_LABEL.get(row.get("status"), ""),
                    "审批人": row.get("decided_name", ""),
                    "意见": str(row.get("comment", ""))[:30],
                }
                for row in history
            ],
            use_container_width=True,
            hide_index=True,
            height=240,
        )

def _dec_runs_panel() -> None:
    """运行记录：回看计划、各 Agent 产出与结论。"""
    from src.decisions import store

    runs = store.list_runs(limit=20)
    if not runs:
        st.caption("还没有决策运行记录。到「智能协作」里跑一次。")
        return
    st.dataframe(
        [
            {
                "时间": row["created_text"],
                "类型": row["kind"],
                "目标": row["goal"][:40],
                "任务": row["tasks"],
                "耗时(ms)": row["ms"],
                "结果": "成功" if row["ok"] else "有失败",
            }
            for row in runs
        ],
        use_container_width=True,
        hide_index=True,
        height=240,
    )
    picked = st.selectbox(
        "查看详情", [row["run_id"] for row in runs],
        format_func=lambda v: next(
            (f"{row['created_text']} · {row['goal'][:24]}" for row in runs if row["run_id"] == v), v
        ),
        key="dec_run_pick",
    )
    run = store.get_run(picked) or {}
    if not run:
        return
    st.html(_dec_plan_html(run.get("plan") or {}))
    st.markdown("##### 结论")
    st.markdown(run.get("answer") or "")
    with st.expander("各 Agent 产出"):
        for task_id, item in (run.get("agent_outputs") or {}).items():
            flag = "✓" if item.get("ok") else "×"
            st.markdown(f"**{flag} {item.get('title')}** · {item.get('role')} · {item.get('ms', 0)}ms")
            st.caption(item.get("output") or item.get("error") or "")
    c1, c2 = st.columns(2)
    c1.download_button(
        "导出本次运行（JSON）",
        data=json.dumps(run, ensure_ascii=False, indent=2).encode("utf-8"),
        file_name=f"{picked}.json",
        mime="application/json",
        key="dec_run_dl",
    )
    if c2.button("删除这条记录", key="dec_run_del", use_container_width=True):
        store.delete_run(picked)
        flash("ok", "已删除")
        dialog_rerun()

    st.divider()
    st.caption("最近事件")
    for row in store.events(limit=12):
        flag = "✓" if row.get("ok") else "×"
        st.caption(f"{flag} {row.get('ts')} · {row.get('kind')} · {str(row.get('detail') or '')[:70]}")

@st.dialog("AI 智能决策", width="large")
def decision_hub_dialog(kb_id: str, kb_name: str) -> None:
    """七项决策能力的统一入口。"""
    from src.config import DECISIONS_ENABLED
    from src.decisions import roles, store

    stats = store.stats()
    _ws_lead(
        "多角色协作与决策留痕",
        f"当前知识库：{kb_name} · 一句话目标即可拆任务、分角色推理、黑板汇总",
    )
    _ws_stats(
        [
            {"label": "参与角色", "value": len(roles.catalog()), "note": "固定角色池"},
            {"label": "运行记录", "value": stats["runs"], "note": "可回放每一步"},
            {"label": "审批单", "value": stats["tickets"], "note": "高风险动作先审批"},
            {"label": "待审批", "value": stats["pending"], "note": "等待人工放行",
             "tone": "warn" if stats["pending"] else "ok"},
        ],
        cols=4,
    )
    if not DECISIONS_ENABLED:
        st.warning("决策中心已关闭（DECISIONS_ENABLED=false），历史记录仍可查看。")

    tabs = st.tabs(
        ["智能协作", "跨库推理", "分析报告", "业务建议", "审批中心", "运行记录"]
    )
    with tabs[0]:
        _dec_team_panel(kb_id, kb_name)
    with tabs[1]:
        _dec_crosskb_panel(kb_id, kb_name)
    with tabs[2]:
        _dec_analysis_panel(kb_id)
    with tabs[3]:
        _dec_advice_panel(kb_id, kb_name)
    with tabs[4]:
        _dec_approval_panel(auth.current_user())
    with tabs[5]:
        _dec_runs_panel()
