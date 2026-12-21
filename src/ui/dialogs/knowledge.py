"""知识管理弹窗：版本 / 摘要 / 图谱 / 权限。"""

from __future__ import annotations

from src.config import (
    JOBS_ENABLED,
)
from src import access, auth, nebula, oplog
from streamlit.components.v1 import html as components_html
import contextlib
from datetime import datetime
import html
import json
from src import kb as kbstore
import re
import streamlit as st

from ..deps import (
    ingeststore,
    jobs,
    kgstore,
    list_documents,
    qa_cache,
    statsmod,
    summarystore,
    versionstore,
)
from ..components import (
    _ws_chips,
    _ws_empty,
    _ws_lead,
    _ws_stats,
    _ws_table,
    dialog_rerun,
    flash,
    human_size,
)

_KM_COLORS = {
    "文档": "#1d6fe0", "章": "#ff0000", "条": "#ef5a12", "章节": "#e0206f",
    "人物": "#e0559c", "组织": "#0aa6d8",
    "地点": "#00a97a", "产品": "#c99a00", "型号": "#e08420", "指标": "#4b3ce0",
    "概念": "#9b1cf0", "事件": "#d81fb0", "条款": "#9c8440",
}

_KM_SUM_HEAD_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")

_KM_SUM_BOLD_HEAD_RE = re.compile(r"^\s*\*\*(.{2,24}?)\*\*\s*$")

_KM_SUM_ITEM_RE = re.compile(r"^\s*(?:[-*+•·]|(\d{1,2})[.)、])\s+(.+)$")

_KM_SUM_SKIP_HEADS = {"关键词", "关键字"}

_KM_SUM_FOLD_HEADS = {"章节目录", "文档结构", "目录", "其他说明", "备注"}

def _km_graph_html(entities: list[dict], relations: list[dict]) -> str:
    """纯 HTML/CSS 画一个环形关系图（不依赖外部 JS / 图数据库）。"""
    import math

    nodes = entities[:18]
    if not nodes:
        return ""
    width, height = 640, 360
    cx, cy = width // 2, height // 2
    positions: dict[str, tuple[int, int]] = {nodes[0]["id"]: (cx, cy)}
    others = nodes[1:]
    for index, item in enumerate(others):
        angle = 2 * math.pi * index / max(1, len(others)) - math.pi / 2
        positions[item["id"]] = (
            cx + int(255 * math.cos(angle)),
            cy + int(138 * math.sin(angle)),
        )
    by_name = {str(item.get("name") or ""): item["id"] for item in nodes}

    lines: list[str] = []
    seen_edges: set[tuple[str, str]] = set()
    for rel in relations:
        start = by_name.get(str(rel.get("source") or ""))
        end = by_name.get(str(rel.get("target") or ""))
        if not start or not end or start == end:
            continue
        key = tuple(sorted((start, end)))
        if key in seen_edges:
            continue
        seen_edges.add(key)
        x1, y1 = positions[start]
        x2, y2 = positions[end]
        length = math.hypot(x2 - x1, y2 - y1)
        angle = math.degrees(math.atan2(y2 - y1, x2 - x1))
        lines.append(
            '<div style="position:absolute;left:' + str(x1) + 'px;top:' + str(y1)
            + 'px;width:' + f"{length:.0f}" + 'px;height:1px;background:#cbd5e1;'
            + 'transform-origin:0 50%;transform:rotate(' + f"{angle:.1f}" + 'deg)"></div>'
        )
    # 没有关系边时至少画出中心辐射，图不至于只是一圈孤立的点
    if not lines:
        for item in others:
            x2, y2 = positions[item["id"]]
            length = math.hypot(x2 - cx, y2 - cy)
            angle = math.degrees(math.atan2(y2 - cy, x2 - cx))
            lines.append(
                '<div style="position:absolute;left:' + str(cx) + 'px;top:' + str(cy)
                + 'px;width:' + f"{length:.0f}" + 'px;height:1px;background:#cbd5e1;'
                + 'transform-origin:0 50%;transform:rotate(' + f"{angle:.1f}" + 'deg)"></div>'
            )

    dots: list[str] = []
    for item in nodes:
        x, y = positions[item["id"]]
        name = html.escape(str(item.get("name") or "")[:16])
        color = _KM_COLORS.get(str(item.get("type") or ""), "#475569")
        dots.append(
            '<div title="' + html.escape(str(item.get("name") or ""))
            + '" style="position:absolute;left:' + str(x) + 'px;top:' + str(y)
            + 'px;transform:translate(-50%,-50%);padding:4px 9px;border-radius:12px;'
            + 'background:' + color + ';color:#fff;font-size:11px;font-weight:600;'
            + 'white-space:nowrap;max-width:130px;overflow:hidden;text-overflow:ellipsis;'
            + 'box-shadow:0 1px 4px rgba(15,23,42,.18)">' + name + '</div>'
        )
    return (
        '<div style="width:' + str(width) + 'px;height:' + str(height)
        + 'px;position:relative;margin:8px auto;border:1px solid #e2e8f0;'
        + 'border-radius:12px;background:#f8fafc;overflow:hidden">'
        + "".join(lines) + "".join(dots) + "</div>"
    )

def render_nebula(
    entities: list[dict],
    relations: list[dict],
    kb_name: str,
    *,
    height: int = 560,
    fill: bool = False,
) -> None:
    """渲染交互式星云图谱（自包含 iframe，离线可用）。

    组件只是展示层：数据由调用方从 kgstore 取，权限已在 kgstore.get_graph 校验。
    HIG 要求图表配描述性文字，下方 caption 说明交互方式与图例含义。

    ``fill=True`` 用于沉浸式视图：舞台 100% 铺满 iframe，iframe 高度由 CSS
    按视口计算（``calc(100vh - …)``），打开即看到整张图，不需要滚动。
    """
    if not entities:
        return
    if fill:
        with st.container(key="nebula_canvas"):
            components_html(
                nebula.build_html(entities, relations, kb_name=kb_name, height=0),
                height=700,  # CSS 未生效时的兜底高度
                scrolling=False,
            )
        return
    components_html(
        nebula.build_html(entities, relations, kb_name=kb_name, height=height),
        height=height + 6,
        scrolling=False,
    )

def _km_pick_doc(docs: list[dict], default: dict | None, key: str) -> dict:
    ids = [str(item["id"]) for item in docs]
    index = ids.index(str(default["id"])) if default and default.get("id") in ids else 0
    picked = st.selectbox(
        "选择文档", ids, index=index, key=key,
        format_func=lambda value: next(
            (item["name"] for item in docs if item["id"] == value), value
        ),
    )
    return next(item for item in docs if item["id"] == picked)

def _km_overview(kb_id: str, kb_name: str) -> None:
    data = statsmod.kb_stats(kb_id)
    know = data.get("knowledge") or {}
    versions_info = know.get("versions") or {}
    summary_info = know.get("summaries") or {}
    graph_info = know.get("graph") or {}
    usage = data.get("usage") or {}

    docs_n = int(data.get("documents") or 0)
    stale_n = int(data.get("stale") or 0)
    chunks_n = int(data.get("chunks") or 0)
    summarized = int(summary_info.get("summarized") or 0)
    summary_docs = int(summary_info.get("documents") or 0) or docs_n
    entities = int(graph_info.get("entities") or 0)
    relations = int(graph_info.get("relations") or 0)
    rate = usage.get("retrieval_success_rate")
    asked = int(usage.get("queries") or 0)
    hits = int(usage.get("retrieval_hits") or 0)

    # 概览只回答三个问题：有多少东西、能不能用、最近在被怎么用。
    # 原来的 8 个 st.metric 直接铺开，数字 28px、绿色向上箭头标着「待重建 5」，
    # 语义正好相反；改成卡片后每个数字都能带一句人话注释。
    _ws_lead(kb_name, "内容规模与知识沉淀概览 · 数字取自当前登记表，不做估算")
    _ws_stats([
        {"label": "文档", "value": docs_n,
         "note": f"待重建 {stale_n} 份" if stale_n else "索引均为最新",
         "tone": "warn" if stale_n else "ok"},
        {"label": "切片", "value": chunks_n,
         "note": "索引为空，问答前先重建" if chunks_n == 0 else "已写入向量库",
         "tone": "warn" if chunks_n == 0 else ""},
        {"label": "版本快照", "value": int(versions_info.get("snapshots") or 0),
         "note": f"覆盖 {int(versions_info.get('documents') or 0)} 份文档"},
        {"label": "图谱实体", "value": entities,
         "note": f"{relations} 条关系" if entities else "还没有构建图谱",
         "tone": "" if entities else "warn"},
        {"label": "摘要覆盖", "value": f"{summarized}/{summary_docs}",
         "note": f"已完成 {summarized} 份" if summarized else "还没有生成摘要",
         "pct": (summarized / summary_docs) if summary_docs else 0.0},
        {"label": "原始文件", "value": human_size(data.get("storage_bytes") or 0),
         "note": f"向量索引 {human_size(data.get('vector_bytes') or 0)}"},
        {"label": "提问次数", "value": int(usage.get("questions") or 0), "note": "最近 7 天"},
        {"label": "检索成功率", "value": f"{rate * 100:.0f}%" if rate is not None else "—",
         "note": f"{hits}/{asked} 次命中" if asked else "还没有检索记录"},
    ])

    types = know.get("types") if "types" in know else (data.get("types") or {})
    tags = know.get("tags") or {}
    modalities = know.get("modalities") or {}
    _ws_chips([
        ("类型", " · ".join(f"{k} {v}" for k, v in sorted(types.items()))),
        ("模态", " · ".join(f"{k} {v}" for k, v in sorted(modalities.items()))),
        ("标签", " · ".join(f"{k} {v}" for k, v in list(tags.items())[:8]) or "未打标签"),
    ])

    largest = know.get("largest") or []
    st.markdown("#### 体积最大的文档")
    if largest:
        _ws_table(
            ["文件名", "大小", "切片"],
            [[item["name"], human_size(item["size_bytes"]), item["chunks"]] for item in largest],
            num_cols=(1, 2),
        )
    else:
        _ws_empty("知识库里还没有文档，导入后这里会按体积排出占用最大的几份。")

    daily = usage.get("daily") or {}
    if daily and any(item.get("questions") for item in daily.values()):
        st.markdown("#### 最近 7 天提问趋势")
        st.bar_chart(
            {day: item["questions"] for day, item in sorted(daily.items())}, height=140
        )

def _km_versions(kb_id: str, default_doc: dict | None) -> None:
    """版本管理：左边文档清单，右边这一份的版本时间线。

    旧版是一个整屏宽的下拉框 + 一条快照，页面下半屏整片留白，也看不出
    别份文档有没有快照。现在按 HIG 的「导航 + 内容」两层结构拆开：
    左边清单带每份文档的版本数，下面补上快照机制说明，空白区不再只是白纸。
    """
    docs = list_documents()
    if not docs:
        _ws_empty("知识库里还没有文档。导入文档后，这里会记录每次重新导入留下的快照。")
        return

    def _doc_key(doc: dict) -> str:
        return str(doc.get("doc_key") or versionstore.doc_key_for(doc.get("name", "")))

    rows_by_doc: dict[str, list[dict]] = {}
    labels: dict[str, str] = {}
    for doc in docs:
        items = versionstore.list_versions(kb_id, doc_key=_doc_key(doc))
        rows_by_doc[str(doc["id"])] = items
        labels[str(doc["id"])] = (
            str(doc.get("name") or doc["id"]) + (f" · {len(items)} 版" if items else " · 无快照")
        )
    ids = list(labels)
    default_id = str(default_doc["id"]) if default_doc and str(default_doc["id"]) in ids else ids[0]
    if st.session_state.get("km_ver_pick") not in ids:
        st.session_state["km_ver_pick"] = default_id

    with st.container(key="km_ver_split"):
        left, right = st.columns([0.92, 2.28], gap="large")
        with left:
            with st.container(border=False, key="km_ver_doclist"):
                picked = st.radio(
                    "文档", ids, key="km_ver_pick", label_visibility="collapsed",
                    format_func=lambda value: labels.get(value, value),
                )
            with_docs = sum(1 for items in rows_by_doc.values() if items)
            total_versions = sum(len(items) for items in rows_by_doc.values())
            st.html(
                '<div class="km-ver-aside">'
                '<div class="km-ver-aside-t">快照怎么来的</div>'
                '<div class="km-ver-aside-r">重新导入同一份文档时，旧内容会自动留成一条快照。</div>'
                '<div class="km-ver-aside-r">回滚会把那一版重新入库，成为新的当前版本。</div>'
                '<div class="km-ver-aside-r">删除只删快照，不影响当前文档和索引。</div>'
                f'<div class="km-ver-aside-f">全库 {len(docs)} 份文档 · {with_docs} 份有快照 · '
                f"共 {total_versions} 个版本</div>"
                "</div>"
            )

        target = next(doc for doc in docs if str(doc["id"]) == picked)
        rows = rows_by_doc[picked]

        with right:
            with st.container(border=True, key="km_ver_pane"):
                st.html(
                    '<div class="km-ver-head">'
                    f'<div class="km-ver-title">{html.escape(str(target.get("name") or ""))}</div>'
                    f'<div class="km-ver-sub">{len(rows)} 个快照 · 当前内容导入于 '
                    f'{html.escape(str(target.get("indexed_at") or "—"))}</div>'
                    "</div>"
                )

                if not rows:
                    st.html(
                        '<div class="km-empty">'
                        '<div class="km-empty-title">这份文档还没有版本快照</div>'
                        '<div class="km-empty-note">快照会在重新导入同一份文档时自动留下。'
                        "也可以先给当前内容建一个基线，之后覆盖错了还能回到这里。</div>"
                        "</div>"
                    )
                    if st.button("为当前内容创建版本基线", key="km_ver_baseline",
                                 type="primary", icon=":material/bookmark_add:"):
                        versionstore.record(kb_id, target, note="版本基线")
                        flash("ok", "已创建版本基线")
                        dialog_rerun()
                    return

                def _label(version_id: str) -> str:
                    return (f"v{next((item['version_no'] for item in rows if item['id'] == version_id), '?')}")

                latest = rows[0]["id"]
                for row in rows:
                    try:
                        raw = versionstore.read_version_file(kb_id, row["id"])
                    except Exception:
                        raw = b""
                    with st.container(border=False, key=f"km_ver_row_{row['id']}"):
                        cols = st.columns([0.34, 1.95, 1.05, 0.78], vertical_alignment="center")
                        cols[0].html(
                            f'<span class="km-ver-chip">v{int(row.get("version_no") or 0)}</span>'
                        )
                        cols[1].html(
                            '<div class="km-ver-line">'
                            f'<span class="km-ver-note">'
                            f'{html.escape(str(row.get("note") or "手动快照"))}</span>'
                            + ('<span class="km-ver-now">当前</span>' if row["id"] == latest else "")
                            + "</div>"
                            f'<div class="km-ver-time">'
                            f'{html.escape(str(row.get("indexed_at") or row.get("created_at") or "—"))}'
                            "</div>"
                        )
                        cols[2].html(
                            f'<div class="km-ver-meta">{int(row.get("chunks") or 0)} 个切片 · '
                            f'{html.escape(str(row.get("size") or "—"))}</div>'
                            f'<div class="km-ver-meta"><code>'
                            f'{html.escape(str(row.get("hash") or "")[:10] or "—")}</code></div>'
                        )
                        with cols[3]:
                            acts = st.columns([1, 1], gap="small", vertical_alignment="center")
                            acts[0].download_button(
                                "", data=raw, file_name=str(row.get("name") or "version.bin"),
                                disabled=not raw, key=f"km_dl_{row['id']}",
                                help="下载这一版的原文", icon=":material/download:",
                                use_container_width=True,
                            )
                            with acts[1]:
                                with st.popover("", icon=":material/more_horiz:",
                                                help="回滚或删除这一版", use_container_width=True):
                                    if st.button("回滚到此版", key=f"km_restore_{row['id']}",
                                                 icon=":material/history:", use_container_width=True):
                                        try:
                                            result = versionstore.restore(kb_id, row["id"])
                                            qa_cache.invalidate(kb_id)
                                            flash("ok", f"已回滚到 {_label(row['id'])}（{result.get('status')}）")
                                            dialog_rerun()
                                        except Exception as exc:
                                            flash("err", f"回滚失败：{exc}")
                                            dialog_rerun()
                                    st.caption("回滚会把这一版重新导入，成为当前文档。")
                                    st.divider()
                                    # 删除是不可逆动作，用暖红字区分，别和「回滚」长得一样
                                    with st.container(key=f"km_ver_danger_{row['id']}"):
                                        if st.button("删除这一版", key=f"km_vdel_{row['id']}",
                                                     icon=":material/delete:", use_container_width=True):
                                            try:
                                                versionstore.delete_version(kb_id, row["id"])
                                                flash("ok", f"已删除 {_label(row['id'])} 快照")
                                            except Exception as exc:
                                                flash("err", str(exc))
                                            dialog_rerun()
                                    st.caption("只删除这条快照，不影响当前文档与索引。")

                # 只有一版时右下角也是空的，用一句「下一版什么时候出现」把位置交代清楚
                if len(rows) == 1:
                    st.html(
                        '<div class="km-ver-tip">重新导入这份文档后会生成 v2，'
                        "两版的差异可以在这里直接对比。</div>"
                    )

                # 对比是低频动作，收进底部折叠区
                if len(rows) >= 2:
                    with st.expander("对比两个版本", expanded=False):
                        c_old, c_new, c_go = st.columns([1, 1, 0.66], vertical_alignment="bottom")
                        older = c_old.selectbox(
                            "旧版", [item["id"] for item in rows], index=len(rows) - 1,
                            format_func=_label, key="km_cmp_old",
                        )
                        newer = c_new.selectbox(
                            "新版", [item["id"] for item in rows], index=0,
                            format_func=_label, key="km_cmp_new",
                        )
                        if c_go.button("查看差异", key="km_cmp_go", use_container_width=True):
                            changes = versionstore.diff(kb_id, older, newer)
                            if changes:
                                st.dataframe(
                                    [{"字段": item["label"], "旧版": item["old"], "新版": item["new"]}
                                     for item in changes],
                                    hide_index=True, use_container_width=True,
                                    height=min(340, 38 * len(changes) + 38),
                                )
                            else:
                                st.caption("这两个版本没有明显差异。")

def _km_generate_summary(kb_id: str, document_id: str = "", force: bool = False) -> None:
    if document_id:
        title = f"生成摘要：{document_id[:8]}"
        kind, payload = "auto_summary", {"document_id": document_id, "force": force}
    else:
        title = "生成知识库总览摘要"
        kind, payload = "kb_summary", {"force": force}
    if JOBS_ENABLED:
        job = jobs.submit(kind, payload, kb_id=kb_id, user=auth.current_user(), title=title)
        flash("ok", f"已加入后台任务（{job.get('id')}），完成后回到这里查看。")
        return
    with st.spinner("正在生成摘要，请稍候…"):
        try:
            if document_id:
                summarystore.generate_document(document_id, force=force, kb_id=kb_id)
            else:
                summarystore.generate_kb(kb_id, force=force)
            flash("ok", "摘要已生成")
        except Exception as exc:
            flash("err", f"生成失败：{exc}")

def _km_summary_sections(content: str) -> list[dict]:
    """把摘要正文拆成「小节 = 标题 + 原始行」。

    模型写摘要时层级很随意（``## 摘要`` / ``**核心观点**`` / ``关键词：``），直接
    交给 st.markdown 的话，``##`` 在弹窗里会渲染成 32px 的巨幅标题，层级全反了。
    这里统一收成同一层小节，版式留给渲染阶段决定：首节做导语卡，其余做小节。
    """
    sections: list[dict] = []
    current = {"title": "", "lines": []}
    for raw in str(content or "").replace("\r\n", "\n").split("\n"):
        line = raw.rstrip()
        matched = _KM_SUM_HEAD_RE.match(line)
        bold = _KM_SUM_BOLD_HEAD_RE.match(line)
        title = matched.group(2).strip() if matched else (bold.group(1).strip() if bold else "")
        if title:
            if current["title"] or any(part.strip() for part in current["lines"]):
                sections.append(current)
            current = {"title": title, "lines": []}
        else:
            current["lines"].append(line)
    if current["title"] or any(part.strip() for part in current["lines"]):
        sections.append(current)
    return sections

def _km_inline(text: str) -> str:
    """行内标记：加粗、行内代码、斜体。先转义再替换，避免模型输出被当成 HTML。"""
    safe = html.escape(str(text))
    safe = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", safe)
    safe = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", safe)
    safe = re.sub(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", r"<i>\1</i>", safe)
    return safe

def _km_lines_html(lines: list[str]) -> str:
    """把小节里的行渲染成段落 / 无序列表 / 有序列表 / 引用。"""
    out: list[str] = []
    bullets: list[str] = []
    numbered: list[str] = []
    para: list[str] = []

    def flush_lists() -> None:
        if bullets:
            out.append("<ul>" + "".join(f"<li>{_km_inline(x)}</li>" for x in bullets) + "</ul>")
            bullets.clear()
        if numbered:
            out.append("<ol>" + "".join(f"<li>{_km_inline(x)}</li>" for x in numbered) + "</ol>")
            numbered.clear()

    def flush_para() -> None:
        if para:
            out.append("<p>" + _km_inline(" ".join(para)) + "</p>")
            para.clear()

    for raw in lines:
        line = raw.strip()
        if not line:
            flush_para()
            flush_lists()
            continue
        matched = _KM_SUM_ITEM_RE.match(line)
        if matched:
            flush_para()
            (numbered if matched.group(1) else bullets).append(matched.group(2).strip())
            continue
        if line.startswith(">"):
            flush_para()
            flush_lists()
            out.append(f"<blockquote>{_km_inline(line.lstrip('> '))}</blockquote>")
            continue
        flush_lists()
        para.append(line)
    flush_para()
    flush_lists()
    return "".join(out)

def _km_summary_body(content: str) -> str:
    """整篇摘要的 HTML：首节是导语卡，其余小节平铺，「关键词」小节交给标签行。"""
    parts: list[str] = []
    lead_done = False
    for section in _km_summary_sections(content):
        title = section["title"].strip("#* ").strip()
        if title in _KM_SUM_SKIP_HEADS:
            continue
        body = _km_lines_html(section["lines"])
        if not title and not body:
            continue
        heading = f"<h4>{_km_inline(title)}</h4>" if title else ""
        if title in _KM_SUM_FOLD_HEADS:
            parts.append(
                f'<details class="km-sec km-fold"><summary>{_km_inline(title)}</summary>'
                f'<div class="km-sec-body">{body}</div></details>'
            )
            lead_done = True
            continue
        cls = "km-sec" if lead_done else "km-sec lead"
        parts.append(f'<section class="{cls}">{heading}<div class="km-sec-body">{body}</div></section>')
        lead_done = True
    return '<div class="km-read">' + "".join(parts) + "</div>" if parts else ""

def _km_visible_sections(content: str) -> list[dict]:
    """实际会渲染的小节（去掉「关键词」这种已经变成标签行的块）。"""
    return [
        section
        for section in _km_summary_sections(content)
        if section["title"].strip("#* ").strip() not in _KM_SUM_SKIP_HEADS
        and (section["title"].strip() or _km_lines_html(section["lines"]))
    ]

def _km_keywords(item: dict) -> list[str]:
    """关键词只取一份：优先用入库时抽出的字段，没有再从「关键词」小节兜底。"""
    words = [str(word).strip() for word in (item.get("keywords") or []) if str(word).strip()]
    if words:
        return words[:24]
    for section in _km_summary_sections(item.get("content") or ""):
        if section["title"].strip("#* ").strip() in _KM_SUM_SKIP_HEADS:
            text = " ".join(part.strip() for part in section["lines"] if part.strip())
            found = re.split(r"[、,，;；/|]", text)
            return [word.strip("*` ").strip() for word in found if word.strip("*` ").strip()][:24]
    return []

def _km_keyword_chips(words: list[str]) -> str:
    chips = "".join(f'<span class="km-kw">{html.escape(word)}</span>' for word in words)
    return f'<div class="km-kws">{chips}</div>'

def _km_summary_meta(item: dict, extra: str = "") -> str:
    stamp = float(item.get("updated") or 0)
    when = datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M") if stamp else "—"
    words = len(re.sub(r"\s+", "", str(item.get("content") or "")))
    bits = [f"更新于 {when}"]
    if extra:
        bits.append(extra)
    # 模型名长度不可控（deepseek-flash / qwen-max…），放在这一行会在窄栏里从中间断词；
    # 它属于「想核对时再查」的信息，挪进「更多」弹层的说明里。
    bits.append(f"{words} 字")
    return " · ".join(bits)

def _km_safe_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", str(name or "")).strip() or "summary"

def _km_summary_panel(
    kb_id: str,
    kind: str,
    target_id: str,
    title: str,
    item: dict | None,
    *,
    meta_extra: str = "",
    empty_note: str = "",
    gen_label: str = "生成摘要",
    key_prefix: str = "km_sum",
    split_keywords: bool = False,
) -> None:
    """摘要阅读面板：抬头 + 动作同处一屏，正文按小节排版。

    旧版把生成/删除按钮放在整段正文之后，文档越长越难够到；现在「重新生成」固定在
    右上角，删除这类破坏性操作只收进「更多」，主按钮永远只有这一个。
    """
    if not item:
        st.html(
            '<div class="km-empty">'
            f'<div class="km-empty-title">{html.escape(title)}</div>'
            '<div class="km-empty-note">还没有生成摘要。'
            + html.escape(empty_note)
            + "</div></div>"
        )
        if st.button(
            gen_label,
            key=f"{key_prefix}_gen",
            type="primary",
            icon=":material/auto_awesome:",
            help="读取已入库的切片并调用当前模型，结果会缓存",
        ):
            _km_generate_summary(kb_id, target_id if kind == "document" else "", force=False)
            dialog_rerun()
        return

    content = str(item.get("content") or "")
    # 抬头和正文分成两块：抬头（标题/元信息/重新生成）留在滚动区外，
    # 正文再长也只有正文在动，读者不用为了点一次「重新生成」把页面拉回顶部。
    with st.container(key="km_sum_head"):
        head = st.columns([2.55, 0.95, 0.46], vertical_alignment="center")
        with head[0]:
            st.html(
                f'<div class="km-title">{html.escape(title)}</div>'
                f'<div class="km-meta">{html.escape(_km_summary_meta(item, meta_extra))}</div>'
            )
        if head[1].button(
            "重新生成",
            key=f"{key_prefix}_regen",
            type="primary",
            icon=":material/refresh:",
            use_container_width=True,
            help="重新调用模型并覆盖当前摘要",
        ):
            _km_generate_summary(kb_id, target_id if kind == "document" else "", force=True)
            dialog_rerun()
        with head[2]:
            with st.popover("", icon=":material/more_horiz:", use_container_width=True, help="更多操作"):
                st.download_button(
                    "下载 Markdown",
                    data=content.encode("utf-8"),
                    file_name=_km_safe_filename(title) + ".md",
                    mime="text/markdown",
                    icon=":material/download:",
                    use_container_width=True,
                )
                st.caption(
                    ("模型 " + str(item.get("model")) if item.get("model") else "模型未记录")
                    + f" · {len(_km_visible_sections(content))} 个小节"
                )
                with st.expander("查看原始 Markdown"):
                    st.code(content, language="markdown")
                st.divider()
                if st.button(
                    "删除摘要",
                    key=f"{key_prefix}_del",
                    icon=":material/delete:",
                    use_container_width=True,
                    help="只删除缓存的摘要，文档与索引不受影响",
                ):
                    summarystore.delete(kb_id, kind, target_id)
                    flash("ok", "摘要已删除，可以随时重新生成")
                    dialog_rerun()

    # 正文独立滚动：面板高度收在视口内，长摘要不再把整页撑成一条长卷轴。
    # 关键词放到正文之后：先读结论，标签属于「读完再核对」的元信息，
    # 摆在上面会平白把摘要往下推三四行。
    with st.container(key="km_sum_body"):
        body = _km_summary_body(content)
        if body:
            st.html(body)
        else:
            _ws_empty("摘要内容为空，重新生成一次即可。")
        words = _km_keywords(item)
        if words:
            chunk = '<div class="km-kw-label">关键词</div>' + _km_keyword_chips(words)
            # 宽屏时关键词搬到左栏，正文只管读；窄屏再落回正文末尾
            if split_keywords:
                chunk = f'<div class="km-kw-foot">{chunk}</div>'
            st.html(chunk)

def _km_summaries(kb_id: str) -> None:
    """知识摘要：左边挑文档，右边读摘要，选择与动作都在同一屏。"""
    docs = list_documents()
    try:
        saved = {str(entry["target_id"]): entry
                 for entry in summarystore.list_all(kb_id, "document")}
    except Exception:
        saved = {}
    # 摘要可能来自已经被删掉的文档：覆盖率只统计当前登记表里还在的
    doc_ids = {str(doc["id"]) for doc in docs}
    saved = {key: value for key, value in saved.items() if key in doc_ids}

    # 「文档摘要 / 知识库总览」是同一份内容的不同范围，用分段控件比二级 Tab 更轻，
    # 也让弹窗里只剩一层导航（HIG：不要在 Tab 里再套一层 Tab）。
    scope = st.segmented_control(
        "摘要范围",
        ["doc", "kb"],
        default="doc",
        key="km_sum_scope",
        format_func=lambda value: "文档摘要" if value == "doc" else "知识库总览",
        label_visibility="collapsed",
    ) or "doc"

    if scope == "kb":
        item = summarystore.get(kb_id, "kb", kb_id)
        with st.container(border=True, key="km_sum_pane"):
            _km_summary_panel(
                kb_id, "kb", kb_id, str((item or {}).get("title") or "知识库总览"), item,
                meta_extra=f"覆盖 {len(docs)} 份文档",
                empty_note="总览会跨全部文档归纳主题、共识与知识空白，汇报或交接前先看这一页。",
                gen_label="生成总览摘要",
                key_prefix="km_kbsum",
            )
        return

    if not docs:
        _ws_empty("知识库里还没有文档。导入文档后，这里会按文档生成摘要。")
        return

    # 工具栏：搜索、范围筛选、覆盖率。三件事都在列表上方，切换文档不必滚动正文。
    with st.container(key="km_sum_bar"):
        bar = st.columns([1.4, 1.15, 0.9], vertical_alignment="center")
        query = bar[0].text_input(
            "搜索文档", key="km_sum_q", placeholder="搜索文档名…", label_visibility="collapsed"
        )
        picked_filter = bar[1].segmented_control(
            "筛选",
            ["全部", "已摘要", "未生成"],
            default="全部",
            key="km_sum_filter",
            label_visibility="collapsed",
        ) or "全部"
        bar[2].progress(
            min(1.0, len(saved) / max(1, len(docs))),
            text=f"已生成 {len(saved)}/{len(docs)}",
        )

    visible = docs
    needle = query.strip().casefold()
    if needle:
        visible = [doc for doc in visible if needle in str(doc.get("name") or "").casefold()]
    if picked_filter == "已摘要":
        visible = [doc for doc in visible if str(doc["id"]) in saved]
    elif picked_filter == "未生成":
        visible = [doc for doc in visible if str(doc["id"]) not in saved]
    if not visible:
        _ws_empty("没有符合条件的文档，换个关键词或把筛选切回「全部」。")
        return

    labels = {
        str(doc["id"]): str(doc.get("name") or doc["id"])
        # 「未生成」整体不拆行：中文会在任意字间断行，长文件名下会裂成「· 未」/「生成」
        + ("" if str(doc["id"]) in saved else " ·\u00a0未\u2060生\u2060成")
        for doc in visible
    }
    ids = list(labels)
    # 筛选后原来选中的文档可能已经不在列表里，先清掉旧值再建控件，避免单选器报错
    if st.session_state.get("km_sum_pick") not in ids:
        st.session_state.pop("km_sum_pick", None)

    with st.container(key="km_sum_split"):
        left, right = st.columns([1.0, 2.2], gap="large")
        with left:
            # 高度交给 CSS（max-height + 内部滚动）：条数少时自然收短，
            # 不再出现「只有 1 份文档却留 400px 空白」的情况，窄屏也不会残留固定高度。
            with st.container(border=False, key="km_doclist"):
                picked = st.radio(
                    "文档",
                    ids,
                    key="km_sum_pick",
                    label_visibility="collapsed",
                    format_func=lambda value: labels.get(value, value),
                )
            target = next(doc for doc in visible if str(doc["id"]) == picked)
            item = saved.get(str(target["id"]))
            words = _km_keywords(item) if item else []
            # 左下角原来只有 5 条文档，下面一大片空；把「本篇关键词」放到这里，
            # 既填了空白，也省掉正文末尾那一屏标签——读摘要时先看结论。
            if item and words:
                model = str(item.get("model") or "").strip()
                st.html(
                    '<div class="km-kw-aside">'
                    '<div class="km-kw-aside-t">本篇关键词</div>'
                    + _km_keyword_chips(words)
                    + '<div class="km-kw-aside-f">'
                    + (f"模型 {html.escape(model)} · " if model else "")
                    + f"共 {len(words)} 个</div>"
                    "</div>"
                )
            elif item:
                st.html(
                    '<div class="km-kw-aside">'
                    '<div class="km-kw-aside-t">本篇关键词</div>'
                    '<div class="km-kw-aside-n">这份摘要没有抽出关键词。</div>'
                    "</div>"
                )
            else:
                st.html(
                    '<div class="km-kw-aside">'
                    '<div class="km-kw-aside-t">还没有摘要</div>'
                    '<div class="km-kw-aside-n">右侧可以直接生成；生成时会读取这份文档已入库的切片，'
                    "结果会缓存。</div>"
                    "</div>"
                )
        with right:
            with st.container(border=True, key="km_sum_pane"):
                _km_summary_panel(
                    kb_id,
                    "document",
                    str(target["id"]),
                    str(target.get("name") or ""),
                    item,
                    meta_extra=f"{int(target.get('chunks') or 0)} 个切片",
                    empty_note="生成时会读取这份文档已入库的切片，交给当前模型归纳主题、结论与关键数据，"
                               "结果会缓存，不会重复花钱。",
                    split_keywords=True,
                )

def _parse_graph_json(raw: bytes) -> tuple[list[dict], list[dict]]:
    """解析用户主动上传的图谱 JSON；不读取知识库文档，也不发网络请求。"""
    payload = json.loads(raw.decode("utf-8"))
    if isinstance(payload, dict):
        entities = payload.get("entities") or []
        relations = payload.get("relations") or []
    elif isinstance(payload, list):
        entities, relations = payload, []
    else:
        raise ValueError("顶层应为对象或数组")
    if not isinstance(entities, list) or not isinstance(relations, list):
        raise ValueError("entities / relations 必须是数组")
    return entities, relations

def _graph_source_panel(kb_id: str, key_prefix: str, rerun_fn, inline: bool = False) -> bool:
    """数据来源与隐私控制：默认本地、默认不上传，模型抽取需双重显式授权。

    ``inline=True`` 用于弹层内部（不能再套一层 expander），直接平铺内容。
    """
    ctx = (
        contextlib.nullcontext()
        if inline
        else st.expander("数据来源与隐私", expanded=False)
    )
    with ctx:
        if inline:
            st.markdown("**数据来源与隐私**")
        st.caption(
            "图谱只在你主动「本地构建」或「导入 JSON」时更新。上传文档不会自动建图；"
            "画布在浏览器本地绘制，不会把图谱或原文发送到外部服务。"
        )
        allow_remote = st.checkbox(
            "允许把文档内容发送给模型抽取（默认关闭）",
            key=f"{key_prefix}_allow_remote",
            value=False,
            help="开启后会在你点击构建时调用外部模型服务；还需管理员在 .env 设置 "
                 "GRAPH_REMOTE_EXTRACTION_ALLOWED=true 才会生效。",
        )
        if allow_remote:
            st.warning("模型抽取会把选中的文档内容发送到外部模型服务，请确认已获得授权。")
        uploaded = st.file_uploader(
            "导入自己的图谱 JSON", type=["json"], key=f"{key_prefix}_upload",
            help="只读取你选择的文件，不读取文档正文，不调用模型。",
        )
        c1, c2 = st.columns(2)
        if uploaded is not None:
            if c1.button("导入并替换", key=f"{key_prefix}_import_replace",
                         use_container_width=True):
                try:
                    entities, relations = _parse_graph_json(uploaded.getvalue())
                    report = kgstore.import_graph(
                        kb_id, entities, relations, replace=True
                    )
                    flash("ok", f"图谱已导入：实体 {report['entities']}，关系 {report['relations']}")
                except Exception as exc:
                    flash("err", f"导入失败：{exc}")
                rerun_fn()
            if c2.button("追加导入", key=f"{key_prefix}_import_append",
                         use_container_width=True):
                try:
                    entities, relations = _parse_graph_json(uploaded.getvalue())
                    report = kgstore.import_graph(
                        kb_id, entities, relations, replace=False
                    )
                    flash("ok", f"已追加：实体 {report['entities']}，关系 {report['relations']}")
                except Exception as exc:
                    flash("err", f"追加失败：{exc}")
                rerun_fn()
        st.caption(
            'JSON 格式：{"entities":[{"name":"A","type":"产品","mentions":3}],'
            '"relations":[{"from":"A","to":"B","type":"包含"}]}。关系两端需在实体列表中。'
        )
    return bool(allow_remote)

def _km_graph(kb_id: str, kb_name: str) -> None:
    st.caption(
        f"当前库：**{kb_name}** · 图谱只从你上传的文档在本地解析生成，"
        "浏览器本地绘制，不会自动外发内容。"
    )
    allow_remote = _graph_source_panel(kb_id, "km_kg", st.rerun)
    data = kgstore.get_graph(kb_id)
    graph = data["stats"]
    has_docs = bool(ingeststore.list_documents(kb_id))
    # 与独立星云视图共用同一套「概览卡 + 操作区」版式，避免两个入口长得不一样。
    _ws_stats([
        {"label": "实体", "value": graph["entities"],
         "note": "来自标题与章节" if graph["entities"] else "还没有构建图谱"},
        {"label": "关系", "value": graph["relations"],
         "note": f"{len(graph.get('types') or {})} 类实体"},
        {"label": "覆盖文档", "value": graph["documents"], "note": "参与抽取的文档"},
        {"label": "实体类型", "value": len(graph.get("types") or {}),
         "note": " · ".join(list(graph.get("types") or {})[:3]) or "—"},
    ])
    # 三个动作收进同一行：构建（主）、更多操作（次）、去星云看全图（导航）。
    # 之前是两个按钮平分整栏，主按钮被拉成一整条蓝色横杠，视觉重量失真。
    with st.container(key="nebula_actions"):
        act = st.columns([1.05, 0.9, 1.05], vertical_alignment="center")
        if act[0].button("本地构建图谱", key="km_kg_build", use_container_width=True,
                         type="primary", icon=":material/auto_graph:",
                         disabled=not has_docs,
                         help="从你上传的文档标题与章节在本地生成图谱；未上传文档时不可构建"):
            if JOBS_ENABLED:
                job = jobs.submit(
                    "build_graph", {"allow_remote": allow_remote}, kb_id=kb_id,
                    user=auth.current_user(), title="本地构建知识图谱",
                )
                flash("ok", f"图谱构建已排队（{job.get('id')}），稍后刷新查看。")
            else:
                with st.spinner("正在本机解析文档的标题与章节…"):
                    try:
                        report = kgstore.build(kb_id, allow_remote=allow_remote)
                        note = (
                            f"（其中 {report['from_files']} 份文档索引不可用，已直接读取原文件）"
                            if report.get("from_files") else ""
                        )
                        flash("ok", f"图谱已更新：实体 {report['entities']}，"
                                    f"关系 {report['relations']}{note}")
                    except Exception as exc:
                        flash("err", f"构建失败：{exc}")
            st.rerun()
        with act[1].popover("更多操作", use_container_width=True):
            if st.button("清空图谱", key="km_kg_clear", use_container_width=True,
                         icon=":material/delete_sweep:",
                         help="仅清空图谱数据，不影响文档与向量索引"):
                kgstore.clear(kb_id)
                flash("ok", "图谱已清空")
                st.rerun()
        if act[2].button("在星云图谱中查看", key="km_open_nebula",
                         use_container_width=True, icon=":material/hub:",
                         help="切换到独立工作区：画布更宽，交互与筛选更完整"):
            st.session_state.workspace_view = "nebula"
            st.rerun()

    term = st.text_input("查找实体", key="km_kg_search",
                         placeholder="输入名称或描述里的关键词…")
    if term:
        found = kgstore.search(kb_id, term)
        if found:
            st.dataframe(
                [{"实体": item["name"], "类型": item["type"],
                  "提及": item["mentions"], "文档数": len(item.get("documents") or [])}
                 for item in found[:30]],
                hide_index=True, use_container_width=True, height=200,
            )
        else:
            st.caption("没有匹配的实体。")
    entities, relations = data["entities"], data["relations"]
    if not entities:
        if has_docs:
            st.info("图谱还是空的。点「本地构建图谱」从你上传的文档标题与章节生成图谱，或导入你自己的 JSON。")
        else:
            st.info(
                "图谱还是空的：图谱只从你上传的文档生成。当前知识库还没有文档，"
                "请先上传文档，再点「本地构建图谱」。"
            )
        return
    if not has_docs:
        st.caption("当前库没有上传文档，下方图谱来自你主动导入的 JSON。")
    # 这里只有一栏宽度，塞一张 160 个节点的星图只会挤成一个亮团（用户实测过）。
    # HIG 的做法是：窄栏给结论和入口，完整可视化留到专门的工作区。
    st.markdown("#### 实体清单")
    st.caption(f"共 {len(entities)} 个实体，按提及次数排序，列出前 60 个。")
    st.dataframe(
        [{"实体": item["name"], "类型": item["type"], "提及": item["mentions"],
          "来源文档": len(item.get("documents") or [])} for item in entities[:60]],
        hide_index=True, use_container_width=True, height=220,
    )
    if relations:
        st.markdown("#### 关系清单")
        st.caption(f"共 {len(relations)} 条关系，列出前 100 条。")
        st.dataframe(
            [{"起点": item["source"], "关系": item["type"], "终点": item["target"]}
             for item in relations[:100]],
            hide_index=True, use_container_width=True, height=220,
        )

def _km_permissions(kb_id: str) -> None:
    info = access.summary(kb_id)
    level = access.level_of(auth.current_user(), kb_id)
    st.caption(f"你的权限：{access.LEVEL_LABEL.get(level, '无')} · 这里的设置只影响当前知识库")
    _ws_chips([
        ("所有者", info["owner"]),
        ("可见性", info["visibility_label"]),
        ("文档", f"{kbstore.document_count(kb_id)} 篇"),
        ("成员", f"{len(info.get('members') or [])} 人"),
    ])
    if info["members"]:
        st.markdown("#### 成员")
        _ws_table(
            ["用户", "账号", "权限"],
            [[row["name"], row["username"], row["level_label"]] for row in info["members"]],
        )
    else:
        _ws_empty("还没有添加成员，这个库目前只有所有者可见。")
    if not access.can_manage(auth.current_user(), kb_id):
        st.warning("你没有这个库的管理权限，只能查看权限设置。")
        return

    st.markdown("#### 可见性")
    visibility = st.radio(
        "可见性", [access.VIS_PRIVATE, access.VIS_PUBLIC],
        index=0 if info["visibility"] == access.VIS_PRIVATE else 1,
        format_func=lambda value: access.VIS_LABEL.get(value, value),
        horizontal=True, key=f"km_vis_{kb_id}", label_visibility="collapsed",
    )
    if visibility != info["visibility"]:
        access.set_visibility(kb_id, visibility)
        oplog.log("kb_visibility", target=kb_id, user=auth.current_user(), kb_id=kb_id,
                  detail=visibility)
        flash("ok", "可见性已更新")
        st.rerun()

    st.markdown("#### 添加成员")
    candidates = [user for user in auth.list_users() if user.id != info["owner_id"]]
    if not candidates:
        st.caption("没有可授权的其他用户。")
        return
    # 三个控件底对齐：授权按钮和下拉框落在同一条基线上，不会悬在半空。
    c1, c2, c3 = st.columns([2.2, 1.1, 0.9], vertical_alignment="bottom")
    target = c1.selectbox(
        "用户", [user.id for user in candidates], key=f"km_grant_user_{kb_id}",
        format_func=lambda value: next(
            (u.display + "（" + u.username + "）" for u in candidates if u.id == value),
            value,
        ),
    )
    level_choice = c2.selectbox(
        "权限", [access.LEVEL_READ, access.LEVEL_WRITE],
        format_func=lambda value: access.LEVEL_LABEL.get(value, value),
        key=f"km_grant_level_{kb_id}",
    )
    if c3.button("授权", key=f"km_grant_{kb_id}", use_container_width=True):
        access.grant(kb_id, target, level_choice, by=auth.current_user())
        oplog.log("kb_grant", target=kb_id, user=auth.current_user(), kb_id=kb_id,
                  detail=f"{target}:{level_choice}")
        flash("ok", "已授权")
        st.rerun()
    if info["members"]:
        st.markdown("#### 移除成员")
        rc1, rc2 = st.columns([2.2, 1.0], vertical_alignment="bottom")
        revoke = rc1.selectbox(
            "选择成员", [row["user_id"] for row in info["members"]],
            key=f"km_revoke_user_{kb_id}",
            format_func=lambda value: next(
                (row["name"] + " · " + row["level_label"]
                 for row in info["members"] if row["user_id"] == value),
                value,
            ),
        )
        if rc2.button("移除授权", key=f"km_revoke_{kb_id}", use_container_width=True):
            access.revoke(kb_id, revoke, by=auth.current_user())
            oplog.log("kb_revoke", target=kb_id, user=auth.current_user(), kb_id=kb_id,
                      detail=revoke)
            flash("ok", "已移除授权")
            st.rerun()

@st.dialog("知识管理", width="large")
def knowledge_hub_dialog(kb_id: str, kb_name: str, doc: dict | None = None) -> None:
    """版本 / 摘要 / 图谱 / 权限 / 统计的统一入口。"""
    st.caption(f"当前知识库：**{kb_name}** · 集中管理知识资产与访问权限")
    tabs = st.tabs(["概览", "版本管理", "知识摘要", "知识图谱", "权限管理"])
    with tabs[0]:
        _km_overview(kb_id, kb_name)
    with tabs[1]:
        _km_versions(kb_id, doc)
    with tabs[2]:
        _km_summaries(kb_id)
    with tabs[3]:
        _km_graph(kb_id, kb_name)
    with tabs[4]:
        _km_permissions(kb_id)
