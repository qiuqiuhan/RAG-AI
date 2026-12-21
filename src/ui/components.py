"""界面公共组件：版式原语、小工具、提示 flash、重跑辅助。"""

from __future__ import annotations

from src.profile import (
    avatar_data_uri,
)
from datetime import datetime
import html
from src import kb as kbstore
from urllib.parse import quote
import streamlit as st
import time

from src.chunker import STRATEGIES as CHUNK_STRATEGIES, set_strategy as set_chunk_strategy

def _ws_lead(title: str, note: str = "") -> None:
    st.html(
        '<div class="ws-lead">'
        f"<b>{html.escape(title)}</b>"
        + (f"<span>{html.escape(note)}</span>" if note else "")
        + "</div>"
    )

def _ws_stats(items: list[dict], cols: int = 4) -> None:
    """一排指标卡片。item: label / value / note / tone(ok|warn) / pct(0~1)。"""
    cells = []
    for item in items:
        note = str(item.get("note") or "")
        tone = str(item.get("tone") or "")
        bar = ""
        if item.get("pct") is not None:
            pct = max(0.0, min(1.0, float(item["pct"])))
            bar = f'<div class="ws-stat-bar"><i style="width:{pct * 100:.1f}%"></i></div>'
        value = item.get("value")
        # 注意 0 是合法数值：不能用 `or "—"`，否则所有「0 个缺口」都会显示成一条横线。
        value_text = "—" if value is None or value == "" else str(value)
        # 文字型状态（「已就绪」「无」）用 15px，和 23px 的数字区分开，
        # 否则三个布尔值会抢掉整页的视觉重量。
        value_cls = "ws-stat-value sm" if item.get("small") else "ws-stat-value"
        cells.append(
            '<div class="ws-stat">'
            f'<div class="ws-stat-label">{html.escape(str(item.get("label") or ""))}</div>'
            f'<div class="{value_cls}">{html.escape(value_text)}</div>'
            + (f'<div class="ws-stat-note {tone}">{html.escape(note)}</div>' if note else "")
            + bar
            + "</div>"
        )
    st.html(
        f'<div class="ws-stats" style="--ws-cols:{max(1, int(cols))}">'
        + "".join(cells)
        + "</div>"
    )

def _ws_chips(groups: list[tuple[str, str]]) -> None:
    """标签行：('类型', 'sheet 1 · text 3') —— 键用浅灰、值用深色。"""
    chips = "".join(
        f'<span class="ws-chip"><b>{html.escape(str(label))}</b><em>{html.escape(str(value))}</em></span>'
        for label, value in groups
        if str(value).strip()
    )
    if chips:
        st.html(f'<div class="ws-chiprow">{chips}</div>')

def _ws_table(headers: list[str], rows: list[list], num_cols: tuple[int, ...] = ()) -> None:
    """轻量表格：首列自适应并省略，其余列按内容收窄，数字列右对齐。"""
    if not rows:
        return
    head = "".join(
        f'<th class="{"num" if i in num_cols else ""}">{html.escape(str(text))}</th>'
        for i, text in enumerate(headers)
    )
    body = []
    for row in rows:
        cells = []
        for i, value in enumerate(row):
            cls = "num" if i in num_cols else ("name" if i == 0 else "")
            cells.append(f'<td class="{cls}" title="{html.escape(str(value))}">{html.escape(str(value))}</td>')
        body.append("<tr>" + "".join(cells) + "</tr>")
    st.html(
        '<table class="ws-table"><thead><tr>' + head + "</tr></thead><tbody>"
        + "".join(body)
        + "</tbody></table>"
    )

def _ws_empty(text: str) -> None:
    st.html(f'<div class="ws-empty">{html.escape(text)}</div>')

def nav_icon(path: str, color: str = "#8D939D", size: int = 15) -> str:
    """行内小图标：st.html 会过滤内联 <svg>，只能走 data-URI 的 <img>。"""
    uri = (
        "data:image/svg+xml;charset=utf-8,"
        "%3Csvg xmlns='http://www.w3.org/2000/svg' width='24' height='24' "
        "viewBox='0 0 24 24' fill='none' stroke='%23"
        + color.lstrip("#")
        + "' stroke-width='1.7' stroke-linecap='round' stroke-linejoin='round'%3E"
        "%3Cpath d='" + quote(path) + "'/%3E%3C/svg%3E"
    )
    return f'<img class="ic-img" width="{size}" height="{size}" src="{uri}" alt="">'

def suffix(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""

def kind_key(name: str) -> str:
    ext = suffix(name)
    if ext == "pdf":
        return "pdf"
    if ext in {"docx", "doc"}:
        return "word"
    if ext in {"md", "markdown", "txt"}:
        return "text"
    if ext in {"xlsx", "xlsm", "xls", "csv"}:
        return "sheet"
    if ext in {"png", "jpg", "jpeg", "webp", "bmp", "tif", "tiff"}:
        return "image"
    return "all"

def human_time(value: str) -> str:
    try:
        when = datetime.strptime(value, "%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return "—"
    days = (datetime.now().date() - when.date()).days
    if days <= 0:
        return "今天"
    if days == 1:
        return "昨天"
    if days < 7:
        return f"{days} 天前"
    return when.strftime("%m-%d")

def flash(level: str, text: str) -> None:
    st.session_state.setdefault("flash", []).append((level, text))

def dialog_rerun() -> None:
    """刷新当前功能面板：弹窗里只重跑 fragment，主区里整页重跑。

    弹窗本身是一个 fragment，整页 st.rerun() 会把弹窗一起关掉 ——
    用户刚点完「提交」窗口就没了，体验上像操作失败。
    同一批函数体现在也复用在左侧导航的主区视图里；主区没有 fragment 上下文，
    fragment 级 rerun 会直接抛 StreamlitAPIException，因此按上下文分流。
    """
    if st.session_state.get("_panel_in_main", False):
        st.rerun()
        return
    try:
        st.rerun(scope="fragment")
    except TypeError:  # 旧版 Streamlit 没有 scope 参数
        st.rerun()

def parse_note(parsed: dict) -> str:
    """把解析摘要变成一句人话：「，识别 2 张表、1 段图片理解」。"""
    if not parsed:
        return ""
    bits = []
    if parsed.get("tables"):
        bits.append(f"{parsed['tables']} 张表格")
    if parsed.get("ocr"):
        bits.append(f"{parsed['ocr']} 处 OCR")
    if parsed.get("vision"):
        bits.append(f"{parsed['vision']} 段图片理解")
    if parsed.get("headings"):
        bits.append(f"{parsed['headings']} 个标题")
    return "，识别 " + "、".join(bits) if bits else ""

def apply_chunk_strategy() -> None:
    """切片策略切换回调：写设置后索引指纹会变，必须提示重建。"""
    picked = st.session_state.get("chunk_strategy_pick")
    if not picked:
        return
    try:
        applied = set_chunk_strategy(picked)
    except Exception as exc:
        flash("err", f"切片策略保存失败：{exc}")
        return
    flash(
        "warn",
        f"切片策略已切换为「{CHUNK_STRATEGIES.get(applied, applied)}」。"
        "已有文档的索引仍来自旧策略，点「重建全部索引」后生效。",
    )

def goto_kb(new_id: str) -> None:
    """切换知识库：换库等于换一整套上下文，对话与筛选都要清空。"""
    kbstore.set_active_kb(new_id)
    st.session_state.messages = []
    st.session_state.pending = None
    st.session_state.greeting_ts = time.time()
    st.session_state.doc_filter = "all"
    st.session_state.tag_filter = ""
    st.session_state.conv_id = None
    for widget_key in (
        "kb_pick",
        "kb_union_list",
        "date_from",
        "date_to",
        "scope_idx",
        "new_kb_name",
        "rename_kb_name",
        "kb_del_confirm",
    ):
        st.session_state.pop(widget_key, None)
    st.rerun()

def brand_style(profile: dict) -> str:
    """头像与名称是运行时数据，只能动态生成伪元素的样式。"""
    avatar = profile.get("avatar")
    if avatar:
        decl = (
            'content: "";'
            f'background-image: url("{avatar_data_uri(avatar)}");'
        )
    else:
        letter = (profile.get("name") or "M").strip()[:1].upper() or "M"
        decl = (
            f'content: "{letter}";'
            "background-image: linear-gradient(140deg, #2B2E34 0%, #4B5058 100%);"
        )
    return (
        "<style>div.st-key-nav_col div.st-key-brand_menu button > div::before{"
        + decl
        + "}</style>"
    )

def render_flash() -> None:
    for level, text in st.session_state.pop("flash", []):
        st.html(
            f'<div class="notice {level}">{html.escape(text)}</div>')

def human_ts(ts: float | None) -> str:
    """「刚刚 / 3 分钟前 / 15:04 / 11-15 15:04」——参考图里气泡下的 Just now。"""
    if not ts:
        return ""
    dt = datetime.fromtimestamp(ts)
    now = datetime.now()
    delta = (now - dt).total_seconds()
    if delta < 60:
        return "刚刚"
    if delta < 3600:
        return f"{int(delta // 60)} 分钟前"
    if dt.date() == now.date():
        return dt.strftime("%H:%M")
    return dt.strftime("%m-%d %H:%M")

def human_size(num: float) -> str:
    value = float(num or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} GB"
