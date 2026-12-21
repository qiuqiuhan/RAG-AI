"""文档处理任务中心弹窗。"""

from __future__ import annotations

from src import auth
from datetime import datetime
import html
import streamlit as st
import time

from ..deps import (
    jobs,
)
from ..components import (
    _ws_empty,
    dialog_rerun,
    flash,
)

_JOB_KIND_LABEL = {
    "ingest_batch": "文档导入",
    "rebuild": "重建索引",
    "delete_document": "删除文档",
    "auto_summary": "文档摘要",
    "kb_summary": "总览摘要",
    "build_graph": "构建图谱",
    "extract_memory": "记忆抽取",
}

_TC_FILTER_LABEL = {"all": "全部", "active": "进行中", "failed": "失败", "done": "已完成"}

def _tc_span(seconds) -> str:
    """秒数→人话。短任务看毫秒，长任务看分秒，再长看时分。"""
    try:
        total = max(0.0, float(seconds))
    except (TypeError, ValueError):
        return ""
    if total < 1:
        return f"{total * 1000:.0f}ms"
    if total < 60:
        return f"{total:.1f}s"
    minutes, rest = divmod(int(total), 60)
    if minutes < 60:
        return f"{minutes}m{rest:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"

def _tc_when(job: dict) -> tuple[str, str]:
    """返回（日期分组，MM-DD HH:MM）。分组按本地日期算。"""
    try:
        stamp = datetime.fromtimestamp(float(job.get("created") or 0))
    except (TypeError, ValueError, OSError):
        return "更早", "—"
    days = (datetime.now().date() - stamp.date()).days
    if days <= 0:
        group = "今天"
    elif days == 1:
        group = "昨天"
    elif days < 7:
        group = "最近 7 天"
    else:
        group = "更早"
    return group, stamp.strftime("%m-%d %H:%M")

def _tc_elapsed(job: dict) -> str:
    """耗时口径：跑完看总耗时，在跑看已运行，排队看已等待。"""
    status = str(job.get("status") or "")
    try:
        created = float(job.get("created") or 0)
        started = float(job.get("started") or 0)
        finished = float(job.get("finished") or 0)
    except (TypeError, ValueError):
        return ""
    if status in {"done", "failed"} and started and finished:
        span = _tc_span(finished - started)
        return f"耗时 {span}" if status == "done" else f"{span} 后失败"
    if status == "running" and (started or created):
        return "已运行 " + _tc_span(time.time() - (started or created))
    if status == "queued" and created:
        return "已等待 " + _tc_span(time.time() - created)
    return ""

def _tc_overview(items: list[dict]) -> None:
    """四张窄卡：语义色圆点 + 标签、大数字、口径说明。0 不用抢视觉重量。"""
    cells = []
    for item in items:
        value = str(item.get("value") if item.get("value") is not None else "—")
        cells.append(
            '<div class="tc-stat">'
            f'<div class="tc-stat-top"><i class="tc-dot {item.get("tone", "")}"></i>'
            f'<span class="tc-stat-label">{html.escape(str(item.get("label") or ""))}</span></div>'
            f'<div class="tc-stat-value{" zero" if value in {"0", "—"} else ""}">'
            f'{html.escape(value)}</div>'
            f'<div class="tc-stat-note {item.get("note_tone", "")}">'
            f'{html.escape(str(item.get("note") or ""))}</div>'
            "</div>"
        )
    st.html('<div class="tc-overview">' + "".join(cells) + "</div>")

def _tc_row_html(job: dict) -> str:
    """一张任务卡的静态部分：标题 + 状态、元信息、消息，进行中再补一条进度。"""
    status = str(job.get("status") or "")
    title = str(job.get("title") or "未命名任务")
    label = str(job.get("status_label") or status)
    _, when = _tc_when(job)
    meta = [_JOB_KIND_LABEL.get(str(job.get("kind") or ""), "任务"), when]
    elapsed = _tc_elapsed(job)
    if elapsed:
        meta.append(elapsed)
    total = int(job.get("total") or 0)
    done = int(job.get("done") or 0)
    if status in {"running", "done"} and total > 1:
        meta.append(f"{done}/{total} 项")
    meta_html = '<em>·</em>'.join(html.escape(bit) for bit in meta)

    message = str(job.get("message") or "").strip()
    message_html = (
        f'<div class="tc-msg{" error" if status == "failed" else ""}">{html.escape(message)}</div>'
        if message else ""
    )

    bar_html = ""
    if status == "running":
        progress = max(0, min(100, int(job.get("progress") or 0)))
        bar_html = (
            '<div class="tc-bar is-indeterminate"><i></i></div>' if progress <= 0
            else f'<div class="tc-bar"><i style="width:{progress}%"></i></div>'
        )

    return (
        '<div class="tc-head">'
        f'<span class="tc-title" title="{html.escape(title)}">{html.escape(title)}</span>'
        f'<span class="tc-pill {status}">{html.escape(label)}</span>'
        "</div>"
        f'<div class="tc-meta">{meta_html}</div>'
        + message_html
        + bar_html
    )

def _tc_match(job: dict, key: str) -> bool:
    status = str(job.get("status") or "")
    if key == "active":
        return status in {"queued", "running"}
    if key == "failed":
        return status == "failed"
    if key == "done":
        return status == "done"
    return True

def _tc_block_jobs(block: dict) -> list[dict]:
    return block["jobs"] if block["type"] == "group" else [block["job"]]

def _tc_cluster(rows_: list[dict]) -> list[dict]:
    """把相邻的、同类型同标题的已完成任务并成一块。

    「抽取长期记忆」每轮对话都会落一条，30 条列表里能占到一半，
    全是同样三行字。合并后它们收成一行「×10」，列表立刻变短，
    而其他任务的时间顺序一点不受影响（只合并相邻且同名的）。
    失败 / 排队 / 执行中的任务永远单独成卡 —— 它们各自要能直接操作。
    """
    blocks: list[dict] = []
    for job in rows_:
        groupable = str(job.get("status") or "") == "done"
        key = (str(job.get("kind") or ""), str(job.get("title") or "")) if groupable else None
        if groupable and blocks and blocks[-1]["type"] == "group" and blocks[-1]["key"] == key:
            blocks[-1]["jobs"].append(job)
            continue
        if groupable:
            blocks.append({"type": "group", "key": key, "jobs": [job]})
        else:
            blocks.append({"type": "job", "job": job})
    return blocks

def _tc_when_range(jobs_: list[dict]) -> str:
    """组内首尾时间：同一天只写时分，跨天写全。"""
    _, newest = _tc_when(jobs_[0])
    _, oldest = _tc_when(jobs_[-1])
    if newest == oldest:
        return newest
    if newest[:5] == oldest[:5]:
        return f"{oldest[6:]}–{newest[6:]}"
    return f"{oldest} – {newest}"

def _tc_total_span(jobs_: list[dict]) -> str:
    """组内各条任务的实际执行时间之和。"""
    total = 0.0
    for job in jobs_:
        try:
            total += max(0.0, float(job.get("finished") or 0) - float(job.get("started") or 0))
        except (TypeError, ValueError):
            continue
    return _tc_span(total)

def _tc_item_span(job: dict) -> str:
    """明细里的耗时统一成两位小数秒，竖排时数字才对得齐。"""
    try:
        span = float(job.get("finished") or 0) - float(job.get("started") or 0)
    except (TypeError, ValueError):
        return "—"
    return f"{span:.2f}s" if span > 0 else "—"

def _tc_render_job(job: dict) -> None:
    """单张任务卡：静态内容 + 底部动作行 + 可展开的处理日志。"""
    status = str(job.get("status") or "")
    with st.container(key=f"job_row_{job['id']}"):
        st.html(_tc_row_html(job))
        # 动作收在卡片底部同一行：左边「查看日志」，右边「重试 / 取消」。
        # 一张卡压在 100px 左右，扫一屏能看到更多任务。
        log_key = f"tc_log_{job['id']}"
        opened = bool(st.session_state.get(log_key))
        has_log = bool(job.get("detail"))
        has_action = status in {"queued", "failed"}
        if has_log or has_action:
            foot = st.columns([1.0, 0.9, 5.6], vertical_alignment="center")
            if has_log:
                with foot[0]:
                    with st.container(key=f"tc_logbtn_{job['id']}"):
                        if st.button(
                            "收起日志" if opened else "查看日志",
                            key=f"tc_log_toggle_{job['id']}", type="tertiary",
                        ):
                            st.session_state[log_key] = not opened
                            dialog_rerun()
            if has_action:
                with foot[1]:
                    with st.container(key=f"tc_act_{job['id']}"):
                        if status == "queued" and st.button(
                            "取消", key=f"tc_cancel_{job['id']}", type="tertiary",
                            help="从队列里撤掉这条任务",
                        ):
                            try:
                                jobs.cancel(job["id"])
                                dialog_rerun()
                            except (KeyError, ValueError) as exc:
                                st.error(str(exc))
                        if status == "failed" and st.button(
                            "重试", key=f"tc_retry_{job['id']}", type="tertiary",
                            help="用保留的原始内容重新排队",
                        ):
                            try:
                                jobs.retry(job["id"])
                                flash("ok", f"已重新排队：{job['title']}")
                                dialog_rerun()
                            except (KeyError, ValueError, PermissionError) as exc:
                                st.error(str(exc))
            if has_log and opened:
                st.code(str(job["detail"]), language="text")

def _tc_render_group(jobs_: list[dict]) -> None:
    """同名已完成任务合成一张折叠卡：默认只占一行，展开才列出每一条。"""
    newest = jobs_[0]
    title = str(newest.get("title") or "未命名任务")
    kind = _JOB_KIND_LABEL.get(str(newest.get("kind") or ""), "任务")
    meta = [kind, f"{len(jobs_)} 次", _tc_when_range(jobs_)]
    total = _tc_total_span(jobs_)
    if total:
        meta.append(f"合计 {total}")
    meta_html = "<em>·</em>".join(html.escape(bit) for bit in meta)

    # 组内结果一模一样时（记忆抽取最常见），只在组头写一次；
    # 展开后每条只剩「时间 + 耗时」，不再把同一句话刷十一遍。
    messages = {str(item.get("message") or "").strip() for item in jobs_}
    shared = next(iter(messages)) if len(messages) == 1 else ""
    message_html = f'<div class="tc-msg">{html.escape(shared)}</div>' if shared else ""

    open_key = f"tc_grp_{newest['id']}"
    opened = bool(st.session_state.get(open_key))
    with st.container(key=f"job_row_grp_{newest['id']}"):
        st.html(
            '<div class="tc-head">'
            f'<span class="tc-title" title="{html.escape(title)}">{html.escape(title)}</span>'
            f'<span class="tc-count">×{len(jobs_)}</span>'
            '<span class="tc-pill done">完成</span>'
            "</div>"
            f'<div class="tc-meta">{meta_html}</div>'
            + message_html
        )
        with st.container(key=f"tc_grpbtn_{newest['id']}"):
            # 展开状态挂在最新那条任务的 id 上：又跑出新任务时会自动收起，
            # 不会让上一次展开的旧内容一直摊着。
            if st.button(
                f"收起 {len(jobs_)} 条" if opened else f"展开 {len(jobs_)} 条",
                key=f"tc_grp_toggle_{newest['id']}", type="tertiary",
            ):
                st.session_state[open_key] = not opened
                dialog_rerun()
        if opened:
            items_html = "".join(
                '<div class="tc-item">'
                f'<b>{html.escape(_tc_when(item)[1][6:])}</b>'
                f'<span>{html.escape(_tc_item_span(item))}</span>'
                + ("" if shared else
                   f'<em>{html.escape(str(item.get("message") or "—"))}</em>')
                + "</div>"
                for item in jobs_
            )
            # 结果一致时只剩「时间 + 耗时」，宽卡片上按网格铺开；
            # 每条带不同消息时退回单列，消息才不会被挤成省略号。
            cls = "tc-items" if shared else "tc-items tc-items-flat"
            st.html(f'<div class="{cls}">{items_html}</div>')

def _tc_render_block(block: dict) -> None:
    if block["type"] == "job":
        _tc_render_job(block["job"])
        return
    if len(block["jobs"]) == 1:
        _tc_render_job(block["jobs"][0])
        return
    _tc_render_group(block["jobs"])

@st.dialog("任务中心", width="large")
def task_center_dialog() -> None:
    """文档处理任务：上传 / 解析 / 索引进度，失败可看原因、可重试。"""
    rows = jobs.list_jobs(30, auth.current_user())
    runtime = jobs.stats()

    # 概览按「当前列表口径」统计，点筛选时数字和卡片对得上；
    # 全局正在跑多少条放在下面的口径说明里，两套口径不混在一起。
    count = {"queued": 0, "running": 0, "failed": 0, "done": 0}
    for job in rows:
        key = str(job.get("status") or "")
        if key in count:
            count[key] += 1

    _tc_overview([
        {"label": "排队中", "value": count["queued"], "tone": "queued",
         "note": "等待调度" if count["queued"] else "队列是空的"},
        {"label": "执行中", "value": count["running"], "tone": "running",
         "note": "后台线程正在处理" if count["running"] else "当前没有任务在跑"},
        {"label": "失败", "value": count["failed"], "tone": "failed",
         "note": "可在任务上重试" if count["failed"] else "没有失败任务",
         "note_tone": "warn" if count["failed"] else ""},
        {"label": "已完成", "value": count["done"], "tone": "done", "note": "最近 30 条口径"},
    ])
    st.caption("上传、批量导入、重建索引都会进入这里；大任务在后台跑，不阻塞问答。")

    queue_name = "Redis 队列" if runtime.get("backend") == "redis" else "本地队列"
    if runtime.get("enabled"):
        runtime_note = f"{queue_name} · {runtime.get('workers', 1)} 个工作线程"
    else:
        runtime_note = "异步已关闭，任务会同步执行"
    st.html(
        f'<div class="tc-sub">{html.escape(runtime_note)} · '
        f'全局执行中 {int(runtime.get("running") or 0)} · '
        f'更新于 {datetime.now().strftime("%H:%M")}</div>'
    )

    if not rows:
        _ws_empty("还没有任务记录。上传文档或重建索引后，这里会按时间列出每一次处理。")
        return

    # 分段筛选：计数写在选项上，看到数字就知道值不值得点进去
    # 「查看全部任务」要先把筛选拨回 all，但控件 key 已经存在时不能再赋值，
    # 所以用一个中转标记，在控件实例化之前改。
    if st.session_state.pop("tc_reset_filter", False):
        st.session_state["tc_filter"] = "all"
    st.session_state.setdefault("tc_filter", "all")
    tally = {
        "all": len(rows),
        "active": count["queued"] + count["running"],
        "failed": count["failed"],
        "done": count["done"],
    }
    toolbar = st.columns([4.8, 0.5], vertical_alignment="center")
    picked = toolbar[0].segmented_control(
        "任务筛选",
        options=list(_TC_FILTER_LABEL),
        format_func=lambda key: f"{_TC_FILTER_LABEL[key]} {tally[key]}",
        key="tc_filter",
        label_visibility="collapsed",
    ) or "all"
    if toolbar[1].button(
        "刷新", key="tc_refresh", icon=":material/refresh:",
        use_container_width=True, help="重新读取任务列表",
    ):
        dialog_rerun()

    shown = [job for job in rows if _tc_match(job, picked)]
    if not shown:
        _ws_empty("这个筛选下没有任务。切回「全部」看看最近的处理记录。")
        if picked != "all" and st.button("查看全部任务", key="tc_show_all", type="tertiary"):
            st.session_state["tc_reset_filter"] = True
            dialog_rerun()
        return

    blocks = _tc_cluster(shown)
    current_group = ""
    for block in blocks:
        members = _tc_block_jobs(block)
        group, _ = _tc_when(members[0])
        if group != current_group:
            current_group = group
            # 分组数字按「任务条数」算：折叠组里的每一条都要计入
            size = sum(
                len(_tc_block_jobs(item)) for item in blocks
                if _tc_when(_tc_block_jobs(item)[0])[0] == group
            )
            st.html(f'<div class="tc-group"><b>{group}</b><span>{size}</span></div>')
        _tc_render_block(block)
