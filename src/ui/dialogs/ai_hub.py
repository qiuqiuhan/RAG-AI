"""AI 能力中心弹窗：记忆 / 模型 / 工具 / 工作流 / 历史。"""

from __future__ import annotations

from src.agent.types import CONFIRM_RISKS, RISK_LABEL
from src import auth, oplog
import html
import streamlit as st
import time
from src.agent import registry as tool_registry

from ..deps import (
    chatstore,
    memorystore,
    models,
    workflowstore,
)
from ..components import (
    _ws_chips,
    _ws_empty,
    _ws_lead,
    _ws_stats,
    _ws_table,
    flash,
)

def _ai_memory_panel(user_id: str, kb_id: str) -> None:
    """长期记忆：列出、搜索、新增、固定、删除；展示自动抽取开关。"""
    from src.config import MEMORY_AUTO_EXTRACT, MEMORY_ENABLED

    stat = memorystore.stats(user_id)
    _ws_lead(
        "长期记忆",
        f"记住偏好与结论，问答时自动挑相关的注入；固定项优先召回。",
    )
    _ws_stats(
        [
            {"label": "已记住", "value": stat["total"], "note": "当前用户的记忆条数"},
            {"label": "已固定", "value": stat["pinned"], "note": "优先召回"},
            {"label": "自动注入", "value": "开" if MEMORY_ENABLED else "关", "small": True,
             "note": "MEMORY_ENABLED"},
            {"label": "自动抽取", "value": "开" if MEMORY_AUTO_EXTRACT else "关", "small": True,
             "note": "MEMORY_AUTO_EXTRACT"},
        ],
        cols=4,
    )
    if not MEMORY_ENABLED:
        st.warning("MEMORY_ENABLED=false，记忆不会被注入到对话。到 .env 打开后重启生效。")

    with st.expander("＋ 手动添加一条记忆", expanded=False):
        with st.form("ai_mem_add"):
            m_kind = st.selectbox(
                "类型",
                list(memorystore.KINDS),
                format_func=lambda k: memorystore.KIND_LABEL.get(k, k),
                key="ai_mem_kind",
            )
            m_text = st.text_area("内容（用陈述句，如「用户偏好简洁回答」）", key="ai_mem_text", height=70)
            m_scope = st.checkbox("仅在当前知识库生效", value=False, key="ai_mem_scope")
            if st.form_submit_button("记住", type="primary"):
                try:
                    memorystore.add(
                        user_id,
                        m_text,
                        kind=m_kind,
                        kb_id=kb_id if m_scope else "",
                    )
                    oplog.log("memory_add", target=m_text[:60], user=auth.current_user(), kb_id=kb_id)
                    flash("ok", "已记住")
                    st.rerun()
                except ValueError as exc:
                    st.error(str(exc))

    with st.container(key="mem_search_row"):
        search_col, count_col = st.columns([3.4, 1], vertical_alignment="bottom")
        keyword = search_col.text_input(
            "搜索记忆", key="ai_mem_search", placeholder="按内容搜索，留空显示全部",
            label_visibility="collapsed",
        )
        # 计数贴内容区右沿收尾（CSS 里把末列改成 flex 右对齐）
        count_col.caption(f"共 {len(memorystore.list_memories(user_id, kb_id=kb_id))} 条")
    items = memorystore.list_memories(user_id, kb_id=kb_id, keyword=keyword.strip())
    if not items:
        _ws_empty(
            "没有匹配的记忆。" if keyword.strip()
            else "还没有记忆。可以在上面手动添加，或打开自动抽取正常对话积累。"
        )
        return
    st.html('<div class="ws-sub">记忆条目</div>')

    for item in items:
        c1, c2, c3 = st.columns([0.5, 2.6, 0.9])
        with c1:
            icon = ":material/push_pin:" if item["pinned"] else ":material/circle:"
            if st.button(
                "",
                key=f"ai_mem_pin_{item['id']}",
                icon=icon,
                type="tertiary",
                help="固定后优先召回" if not item["pinned"] else "取消固定",
            ):
                memorystore.toggle_pin(user_id, item["id"])
                st.rerun()
        with c2:
            st.markdown(
                f"**{memorystore.KIND_LABEL.get(item['kind'], item['kind'])}** · "
                f"{html.escape(item['content'])}"
            )
            st.caption(
                f"来源：{item['source']} · 命中 {item['hits']} 次"
                + (f" · 库 {item['kb_id']}" if item["kb_id"] else " · 跨库")
            )
        with c3:
            if st.button(
                "删除",
                key=f"ai_mem_del_{item['id']}",
                type="tertiary",
                help="删除这条记忆",
            ):
                memorystore.delete(user_id, item["id"])
                oplog.log("memory_delete", target=item["content"][:60], user=auth.current_user(), kb_id=kb_id)
                flash("ok", "已删除")
                st.rerun()

    if st.button("清空全部记忆", key="ai_mem_clear", type="tertiary"):
        count = memorystore.clear(user_id)
        flash("ok", f"已清空 {count} 条记忆")
        st.rerun()

def _ai_models_panel() -> None:
    """多模型：任务级路由 + 一键体检 + A/B 对比。"""
    ids = [item["id"] for item in models.profiles()]
    labels = {item["id"]: item.get("label", item["id"]) for item in models.profiles()}
    routes = models.routes()

    _ws_lead(
        "五类模型一处查看",
        "远端能力（LLM / 图片理解）可按任务切换档案；本地模型改环境变量后重启生效。",
    )
    caps = models.capabilities()
    _ws_table(
        ["能力", "当前模型", "来源", "状态", "监控类型"],
        [
            [item["label"], item["model"] or "—", item["source"],
             "启用" if item["enabled"] else "未启用", item["telemetry_kind"]]
            for item in caps.values()
        ],
    )
    _ws_chips([
        ("档案", f"{len(ids)} 个"),
        ("可路由任务", f"{len(models.ROUTABLE_TASKS)} 个"),
    ])

    st.html('<div class="ws-sub">按任务选模型</div>')
    st.caption("留空表示跟随全局当前模型；不同任务可走不同档案（如总结用便宜的、Agent 用带函数调用的）。")
    tasks = list(models.ROUTABLE_TASKS)
    for start in range(0, len(tasks), 2):
        cols = st.columns(2, gap="small")
        for col, task in zip(cols, tasks[start:start + 2]):
            with col:
                picked = st.selectbox(
                    models.TASK_LABEL.get(task, task),
                    [""] + ids,
                    index=([""] + ids).index(routes.get(task, ""))
                    if routes.get(task, "") in ids else 0,
                    format_func=lambda v: "跟随全局" if not v else labels.get(v, v),
                    key=f"ai_route_{task}",
                )
            if picked != routes.get(task, ""):
                models.set_route(task, picked)
                oplog.log("model_switch", target=f"route:{task}={picked or 'global'}",
                          user=auth.current_user())
                flash("ok", f"{models.TASK_LABEL.get(task, task)} 模型已更新")
                st.rerun()

    st.html('<div class="ws-sub">模型体检</div>')
    if st.button("一键检查全部模型", key="ai_model_check"):
        with st.spinner("正在并发探测所有档案…"):
            checked = models.check_all()
        _ws_table(
            ["档案", "结果", "耗时ms", "错误"],
            [
                [row["label"], "连通" if row["ok"] else "失败",
                 row["ms"], (row.get("error") or "")[:80]]
                for row in checked
            ],
            num_cols=(2,),
        )

    st.html('<div class="ws-sub">模型 A/B 对比</div>')
    st.caption("同一个问题分别发给两个档案，并排看延迟与回答差异（不做检索，纯模型对比）。")
    with st.container(key="ws_form_ai_ab"):
        c1, c2 = st.columns(2)
        with c1:
            ma = st.selectbox("模型 A", ids, format_func=lambda v: labels.get(v, v), key="ai_cmp_a")
        with c2:
            mb = st.selectbox("模型 B", ids, format_func=lambda v: labels.get(v, v), key="ai_cmp_b")
        q = st.text_input("对比问题", key="ai_cmp_q", placeholder="用一句话解释什么是 RAG")
        if st.button("开始对比", key="ai_cmp_run", type="primary"):
            if not q.strip():
                st.warning("先输入一个问题。")
            else:
                with st.spinner("两个模型同时回答中…"):
                    results = []
                    for pid in (ma, mb):
                        started = time.time()
                        try:
                            from src import langchain_llm

                            answer = langchain_llm.chat_text(
                                [{"role": "user", "content": q.strip()}],
                                kind="compare",
                                profile_id=pid,
                                timeout=30,
                                retries=0,
                                max_tokens=400,
                                record=False,
                            ).strip()
                        except Exception as exc:
                            answer = f"调用失败：{exc}"
                        results.append(
                            {
                                "label": labels.get(pid, pid),
                                "answer": answer,
                                "ms": round((time.time() - started) * 1000),
                            }
                        )
                st.html(workflowstore.compare_html(results))
                oplog.log("model_compare", target=f"{ma} vs {mb}", user=auth.current_user())

def _ai_tools_panel() -> None:
    """多工具调用：展示工具清单、并行/重试设置说明，以及最近的调用审计。"""
    from src.config import AGENT_PARALLEL_TOOLS, AGENT_TOOL_RETRIES
    from src.agent import permissions as tool_perms

    specs = tool_registry.all_tools()
    enabled = sum(1 for spec in specs if tool_perms.is_enabled(spec))
    high_risk = sum(1 for spec in specs if spec.risk in CONFIRM_RISKS)
    _ws_lead(
        "多工具调用",
        "只读工具默认可跑；写文件、执行与对外发送需在「工具与权限」里单独打开。",
    )
    _ws_stats(
        [
            {"label": "工具总数", "value": len(specs), "note": "注册表里的全部工具"},
            {"label": "已启用", "value": enabled, "note": f"未启用 {len(specs) - enabled} 个",
             "pct": enabled / len(specs) if specs else 0},
            {"label": "需确认", "value": high_risk, "note": "执行 / 对外发送档"},
            {"label": "执行方式", "value": "并行" if AGENT_PARALLEL_TOOLS else "串行",
             "small": True, "note": f"失败重试 {AGENT_TOOL_RETRIES} 次"},
        ],
        cols=4,
    )
    _ws_table(
        ["工具", "风险", "状态", "说明"],
        [
            [spec.name, RISK_LABEL.get(spec.risk, str(spec.risk)),
             "已启用" if tool_perms.is_enabled(spec) else "未启用",
             (spec.description or "")[:70]]
            for spec in specs
        ],
    )
    st.caption("工具的启用与高危授权在右栏「工具与权限」里设置；每次调用都会写审计日志。")

def _ai_workflow_panel(kb_id: str) -> None:
    """工作流可视化：选一条工作流看节点图，或看表单编排入口。"""
    items = workflowstore.list_workflows()
    if not items:
        st.caption("还没有工作流。在右栏切到「工作流」模式点「新建」来编排步骤链。")
        return
    names = {item["id"]: item["name"] for item in items}
    picked = st.selectbox(
        "选择工作流",
        [item["id"] for item in items],
        format_func=lambda v: names.get(v, v),
        key="ai_wf_pick",
    )
    wf = workflowstore.get_workflow(picked)
    st.html(workflowstore.diagram_html(wf.steps, title=f"{wf.name} · {len(wf.steps)} 步"))

def _ai_history_panel(user_id: str, kb_id: str) -> None:
    """对话历史：搜索、导出 Markdown / JSON。"""
    _ws_lead("对话历史", "按标题或内容搜索；每条都可导出 Markdown / JSON 存档")
    keyword = st.text_input(
        "搜索对话", key="ai_hist_q", placeholder="标题或内容关键词",
        label_visibility="collapsed",
    )
    convs = chatstore.search_conversations(user_id, kb_id, keyword.strip())
    if not convs:
        _ws_empty(
            "没有匹配的对话。" if keyword.strip()
            else "这个知识库还没有对话。在右侧助手发起一次提问就会留下记录。"
        )
        return
    _ws_chips([("匹配", f"{len(convs)} 条对话")])
    for conv in convs:
        c1, c2 = st.columns([2.6, 1.5], vertical_alignment="center")
        with c1:
            star = "★ " if conv["starred"] else ""
            st.markdown(f"**{star}{html.escape(conv['title'])}**")
            st.caption(f"{conv['messages']} 条消息 · 可导出为 Markdown / JSON")
        with c2:
            md = chatstore.export_markdown(user_id, kb_id, conv["id"])
            js = chatstore.export_json(user_id, kb_id, conv["id"])
            b1, b2 = st.columns(2)
            b1.download_button(
                "Markdown",
                data=md.encode("utf-8"),
                file_name=f"{conv['title'][:20]}.md",
                mime="text/markdown",
                key=f"ai_hist_md_{conv['id']}",
            )
            b2.download_button(
                "JSON",
                data=js.encode("utf-8"),
                file_name=f"{conv['title'][:20]}.json",
                mime="application/json",
                key=f"ai_hist_js_{conv['id']}",
            )

@st.dialog("AI 能力中心", width="large")
def ai_hub_dialog(kb_id: str, kb_name: str) -> None:
    """Agent / 工作流 / 多工具 / 多模型 / 长期记忆的统一能力面板。"""
    _ws_lead("增强 AI 能力", "让助手记住你、按需选模型、编排工作流、回溯对话")
    tabs = st.tabs(["长期记忆", "模型与路由", "工具调用", "工作流", "对话历史"])
    with tabs[0]:
        _ai_memory_panel(auth.current_user().id, kb_id)
    with tabs[1]:
        _ai_models_panel()
    with tabs[2]:
        _ai_tools_panel()
    with tabs[3]:
        _ai_workflow_panel(kb_id)
    with tabs[4]:
        _ai_history_panel(auth.current_user().id, kb_id)
