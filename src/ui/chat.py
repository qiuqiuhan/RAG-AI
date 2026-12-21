"""对话渲染：来源卡片、气泡、引用标注、流式输出、Agent/工作流轨迹、工具面板。"""

from __future__ import annotations

from src.agent.types import CONFIRM_RISKS, RISK_LABEL
from markdown_it import MarkdownIt
from pathlib import Path
import html
from src import model_brand
import re
import streamlit as st
import time
from src.agent import permissions as tool_permissions
from src.agent import registry as tool_registry

from .deps import (
    _rag,
    workflowstore,
)
from .components import (
    flash,
    human_ts,
)

MD = MarkdownIt("commonmark", {"breaks": True}).enable("table")

_CITE_RE = re.compile(r"\[(\d{1,2})\]")

_DOC_TAG_RE = re.compile(r"\[《([^》]{1,60})》\]")

_MIME = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pdf": "application/pdf",
}

_RAG_STEP_LABELS = {
    "hybrid": "混合召回",
    "parent": "父子扩窗",
    "graph": "图谱扩展",
    "hierarchical": "分层检索",
    "agentic": "多轮检索",
    "multimodal": "图文融合",
    "crag": "纠错重检",
    "self_rag": "自评",
    "assess": "结果自评",
    "skip": "未检索",
}

def _sources_html(sources: list[dict]) -> str:
    if not sources:
        return ""
    # 只有当引用真的跨了多个库时才标注库名，单库检索保持原来的干净样式
    kb_names = {item.get("kb_name") for item in sources if item.get("kb_name")}
    show_kb = len(kb_names) > 1
    blocks = []
    for item in sources:
        location = item["source"]
        if item.get("page"):
            location += f" · 第 {item['page']} 页"
        if item.get("section"):
            location += f" · {item['section']}"

        metrics = f"相似度 {item['similarity'] * 100:.0f}%"
        if item.get("rerank_score") is not None:
            metrics += f" · 重排 {item['rerank_score']:.2f}"
        if item.get("bm25"):
            metrics += " · 关键词命中"
        prefix = ""
        if show_kb and item.get("kb_name"):
            prefix = f'<span class="src-kb">{html.escape(str(item["kb_name"]))}</span>'
        blocks.append(
            f'<div class="src-item">{prefix}<b>[{item["index"]}] {html.escape(location)}</b>'
            f'<span class="src-meta">{metrics}</span>'
            f"{html.escape(item['snippet'])}</div>"
        )
    return (
        f'<details class="src-box"><summary>引用资料 · {len(sources)} 段</summary>'
        + "".join(blocks)
        + "</details>"
    )

def _mark_citations(rendered: str) -> str:
    """把答案里的 [1] 标成蓝色引用编号，跟参考图里的文件链接同一套配色。"""
    rendered = _DOC_TAG_RE.sub(r'<span class="doc-ref">《\1》</span>', rendered)
    return _CITE_RE.sub(r'<span class="cite">[\1]</span>', rendered)

def bubble_html(
    role: str,
    content: str,
    sources: list[dict] | None = None,
    ts: float | None = None,
    error: bool = False,
    note: str = "",
) -> str:
    """自己画气泡：Streamlit 原生气泡遇到单行文本会把高度算成 6px。"""
    if role == "user":
        avatar = '<div class="ava user">你</div>'
        body = f"<p>{html.escape(content)}</p>"
    else:
        avatar = (
            f'<div class="ava bot{model_brand.avatar_class()}">'
            f'{"" if model_brand.has_logo() else "✦"}</div>'
        )
        if error:
            body = f"<p>{html.escape(content)}</p>"
        else:
            body = _mark_citations(MD.render(content)) if content.strip() else ""
    cls = " error" if error else ""
    stamp = human_ts(ts)
    meta_bits = [stamp] if stamp else []
    if note:
        meta_bits.append(note)
    time_html = (
        f'<div class="msg-time">{" · ".join(meta_bits)}</div>' if meta_bits else ""
    )
    return (
        f'<div class="msg {role}">{avatar}<div class="msg-body">'
        f'<div class="bubble{cls}">{body}{_sources_html(sources or [])}</div>'
        f"{time_html}</div></div>"
    )

def greeting_text(docs: list[dict]) -> str:
    """设计稿欢迎语：点出文档数与待重建数，并给出索引建议。"""
    stale_count = st.session_state.get("stale_count", 0)
    head = (
        f"你好！我是你的知识库助手。当前知识库包含 {len(docs)} 个文档，"
        f"其中 {stale_count} 个待重建索引。"
        "\n\n你可以向我提问，我会基于知识库内容回答，并标注引用来源。"
    )
    if not docs:
        return head
    if stale_count:
        # 不用 ⚠️ 这类 emoji：它在这套灰白配色里是一块高饱和贴纸，
        # 而且各平台字形差异很大。改成一句普通的次级说明。
        head += "\n\n索引还没建好。先在左下角「检索与索引」里重建一次，回答会更准。"
    return head

def transcript_html(messages: list[dict]) -> str:
    docs = st.session_state.get("docs_cache") or []
    blocks = [
        bubble_html(
            "assistant",
            greeting_text(docs),
            ts=st.session_state.get("greeting_ts"),
        )
    ]
    for message in messages:
        note = message.get("note") or ""
        if not note and message.get("rewrite_query"):
            note = f"检索已改写为「{message['rewrite_query']}」"
        blocks.append(
            bubble_html(
                message["role"],
                message["content"],
                message.get("sources") or [],
                message.get("ts"),
                note=note,
            )
        )
    return '<div class="chat-list">' + "".join(blocks) + "</div>"

def stream_into(live, messages: list[dict], ts: float, note: str = "", sources=None) -> str:
    """流式写进气泡：每 80ms 重绘一次，避免每个字都触发一次前端更新。"""
    buffer, stamp = "", 0.0
    for piece in _rag.stream_completion(messages):
        buffer += piece
        now = time.time()
        if now - stamp >= 0.08:
            live.html(bubble_html("assistant", buffer, ts=ts, note=note))
            stamp = now
    live.html(bubble_html("assistant", buffer, sources or [], ts=ts, note=note))
    return buffer

def _trace_desc(args: dict) -> str:
    parts = []
    for key, value in (args or {}).items():
        text = value if isinstance(value, str) else str(value)
        if len(text) > 26:
            text = text[:26] + "…"
        parts.append(f"{key}={text}")
    return ", ".join(parts)

def _rag_note(advanced: dict | None) -> str:
    """把 advanced 结果压成一句脚注；basic 模式不打扰用户。"""
    if not advanced:
        return ""
    mode = advanced.get("mode")
    if mode == "basic":
        return ""
    plan = [
        _RAG_STEP_LABELS.get(name, name)
        for name in advanced.get("plan") or []
        if name in _RAG_STEP_LABELS and name != "skip"
    ]
    text = "·".join(plan)
    if advanced.get("skipped"):
        text = "未检索（寒暄类问题）"
    if advanced.get("low_confidence"):
        text = (text + " · 证据匹配度低").strip(" ·")
    return text

def render_wf_trace(rows: list[dict], note: str = "", steps: list[dict] | None = None) -> str:
    """工作流执行图：节点流程图，状态实时着色（执行中 / 完成 / 跳过 / 失败）。"""
    states = [
        ("完成" if str(row.get("state", "")).startswith("完成")
         else "跳过" if row.get("state") == "跳过"
         else "失败" if row.get("state") == "失败"
         else "运行" if row.get("state") in {"…", "执行中"}
         else "")
        for row in rows
    ]
    source = steps or [
        {"name": row.get("name", ""), "type": "llm", "prompt": "", "when": ""}
        for row in rows
    ]
    return workflowstore.diagram_html(source, states, title=note)

def render_agent_trace(rows: list[dict]) -> str:
    """工具调用轨迹：一行一个工具，失败标红，右侧显示耗时。"""
    if not rows:
        return ""
    lines = ['<div class="agent-trace">']
    for row in rows:
        ok = row.get("ok")
        tag = "执行中" if ok is None else ("完成" if ok else "失败")
        cls = "" if ok is None else ("ok" if ok else "err")
        ms = row.get("ms") or 0
        lines.append(
            f'<div class="at-row"><span class="at-tag {cls}">{tag}</span>'
            f'<b>{html.escape(str(row.get("name", "")))}</b>'
            f'<span class="at-ms">{ms} ms</span>'
            f'<span class="at-desc">{html.escape(str(row.get("desc", "")))}</span></div>'
        )
    lines.append("</div>")
    return "".join(lines)

def render_artifacts(artifacts: list[dict], key_prefix: str = "art") -> None:
    """生成的文件给下载按钮。文件不在磁盘上就跳过，避免界面报错。"""
    items = [item for item in artifacts or [] if Path(item.get("path", "")).exists()]
    if not items:
        return
    st.html('<div class="artifacts"><div class="art-title">本次生成的文件</div></div>')
    for index, item in enumerate(items):
        path = Path(item["path"])
        st.download_button(
            f"下载 {item['name']}",
            data=path.read_bytes(),
            file_name=item["name"],
            mime=_MIME.get(item.get("kind", ""), "application/octet-stream"),
            key=f"{key_prefix}_{index}_{item['name']}",
            icon=":material/download:",
        )

def render_tool_panel() -> None:
    """工具与权限面板：用「启用 / 停用」按钮而不是开关。

    按钮每次都按文件里的真实状态渲染，不会出现「开关看着是开、
    实际权限没给」这种幽灵状态；高危工具必须先勾选风险说明才能点启用。
    """
    with st.container(key="tool_panel"):
        specs = tool_registry.all_tools()
        on = sum(1 for spec in specs if tool_permissions.is_enabled(spec))
        st.html(
            f'<div class="tool-cap">已启用 <b>{on}</b> / {len(specs)}'
            '<span>只读与写文件默认开启；访问外网、执行代码、对外发送默认关闭，'
            "开启后每次调用都会写审计日志。</span></div>"
        )

        category = None
        for spec in specs:
            if spec.category != category:
                category = spec.category
                count = sum(1 for s in specs if s.category == category)
                st.html(f'<div class="sec">{category}<i>{count}</i></div>')

            enabled = tool_permissions.is_enabled(spec)
            high_risk = spec.risk in CONFIRM_RISKS
            acknowledged = True
            if high_risk:
                acknowledged = st.checkbox(
                    f"我了解风险：{spec.summary}",
                    value=tool_permissions.is_confirmed(spec),
                    key=f"ack_{spec.name}",
                )

            # 一行一个工具：左边名字（等宽字体）+ 权限标签，右边贴边一个 24px 小按钮。
            # 原来用 [1, 0.3] 两列 + use_container_width，按钮被拉成 80px 宽，
            # 名字和按钮中间空出一大段，整块看着像没排过版。
            with st.container(key=f"tool_row_{spec.name}"):
                label_col, act_col = st.columns([1, 0.16], vertical_alignment="center")
                with label_col:
                    st.html(
                        f'<div class="tool-name">{spec.name}'
                        f'<em>{RISK_LABEL.get(spec.risk, spec.risk)}</em></div>'
                    )
                with act_col:
                    if enabled:
                        if st.button("停用", key=f"off_{spec.name}", width="content"):
                            tool_permissions.set_enabled(spec, False)
                            flash("warn", f"已停用「{spec.name}」")
                            st.rerun()
                    elif st.button(
                        "启用",
                        key=f"on_{spec.name}",
                        type="secondary",
                        width="content",
                        disabled=high_risk and not acknowledged,
                        help=spec.description,
                    ):
                        tool_permissions.set_enabled(spec, True, confirm=acknowledged)
                        flash("ok", f"已启用「{spec.name}」")
                        st.rerun()

        st.divider()
        audit = tool_permissions.audit_path()
        # MYRAG_DATA_DIR 可以指向项目外（多实例部署），relative_to 会抛错
        try:
            shown_path = audit.relative_to(Path(__file__).resolve().parents[2])
        except ValueError:
            shown_path = audit
        st.caption(f"审计日志：{shown_path}")
        if audit.exists():
            size = audit.stat().st_size / 1024
            st.caption(f"当前 {size:.1f} KB，记录每次工具调用的参数摘要与结果。")
