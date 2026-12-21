"""MyRAG AI 界面层：左侧导航 / 中间知识库 / 右侧对话，三栏工作台。"""

import contextlib
import html
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import streamlit as st
from markdown_it import MarkdownIt
from streamlit.components.v1 import html as components_html

from src.config import (
    AUTH_ENABLED,
    LLM_MODEL,
    EMBEDDING_MODEL,
    CHUNK_SIZE,
    CHUNK_OVERLAP,
    TOP_K,
    MIN_SIMILARITY,
    MIN_RERANK_SCORE,
    MAX_UPLOAD_MB,
    JOBS_ENABLED,
    USE_RERANKER,
    RERANK_MODEL,
    HYBRID_CANDIDATES,
)
from src import access, api_keys, auth, nebula, oplog, tracing
from src import command_palette
from src import status_bar
from src import kb as kbstore
from src.profile import (
    avatar_data_uri,
    clear_avatar,
    load_profile,
    reset_profile,
    save_avatar,
    save_name,
)
from src import model_brand
from src import ui_motion
from src.agent import permissions as tool_permissions
from src.agent import registry as tool_registry
from src.agent.types import CONFIRM_RISKS, RISK_LABEL, ToolContext
from src.config import AGENT_ENABLED
from src.logging_setup import setup as _setup_logging

# 注意：chromadb / openai / pymupdf 这些重型模块（合计约 3~4 秒导入时间）
# 全部挪到登录门之后才 import —— 未登录的用户不该为没用到的东西等 4 秒。

# Streamlit 的脚本模式会反复执行本文件，setup() 内部做了幂等
_setup_logging()

# ---------------------------- 界面渲染耗时探针 ----------------------------
# Streamlit 每点一次按钮就把整个脚本从头跑一遍，切页"卡不卡"有一半取决于
# 这段 Python 要跑多久。默认关闭，设环境变量 MYRAG_UI_PROFILE=1 后每次
# rerun 会把各阶段耗时追加到 logs/ui_profile.log：
#     .venv\Scripts\python.exe -c "import os,streamlit.web.cli as c; os.environ['MYRAG_UI_PROFILE']='1'; c.main()"
# 或 PowerShell:  $env:MYRAG_UI_PROFILE="1"; python -m streamlit run app.py
_UI_PROFILE = os.environ.get("MYRAG_UI_PROFILE") == "1"
_UI_T0 = time.perf_counter() if _UI_PROFILE else 0.0


def _ui_mark(tag: str) -> None:
    """记录一次渲染阶段的相对耗时。没开开关时是一次布尔判断，可忽略。"""
    if not _UI_PROFILE:
        return
    try:
        logs = Path("logs")
        logs.mkdir(exist_ok=True)
        with open(logs / "ui_profile.log", "a", encoding="utf-8") as fh:
            fh.write(
                f"{datetime.now().strftime('%H:%M:%S.%f')[:-3]}  "
                f"+{(time.perf_counter() - _UI_T0) * 1000:7.1f}ms  {tag}\n"
            )
    except Exception:
        pass


_ui_mark("import 完成，脚本开始")

GREETING = (
    "你好！我是你的知识库助手。先把文档拖到中间的「上传知识」区域，"
    "建立索引后就可以在这里提问。\n\n"
    "我只依据文档内容回答，并在答案后标注出处。"
)

# commonmark 预设默认关掉表格，这里单独打开：模型很爱用 Markdown 表格输出
MD = MarkdownIt("commonmark", {"breaks": True}).enable("table")

# 文件类型 → (角标文字, 配色类名)
DOC_KINDS = {
    "pdf": ("PDF", "pdf"),
    "docx": ("DOC", "doc"),
    "doc": ("DOC", "doc"),
    "md": ("MD", "md"),
    "markdown": ("MD", "md"),
    "txt": ("TXT", "txt"),
    "xlsx": ("XLS", "sheet"),
    "xlsm": ("XLS", "sheet"),
    "xls": ("XLS", "sheet"),
    "csv": ("CSV", "sheet"),
    "png": ("IMG", "img"),
    "jpg": ("IMG", "img"),
    "jpeg": ("IMG", "img"),
    "webp": ("IMG", "img"),
    "bmp": ("IMG", "img"),
    "tif": ("IMG", "img"),
    "tiff": ("IMG", "img"),
}

FILTERS = (
    ("all", "全部文档", ":material/folder_open:"),
    ("pdf", "PDF 文档", ":material/picture_as_pdf:"),
    ("word", "Word 文档", ":material/description:"),
    ("text", "文本文件", ":material/article:"),
    ("sheet", "表格数据", ":material/table_chart:"),
    ("image", "图片与扫描件", ":material/image:"),
)

FILTER_LABEL = {
    "all": "全部", "pdf": "PDF", "word": "Word", "text": "文本",
    "sheet": "表格", "image": "图片",
}

st.set_page_config(page_title="MyRAG AI", page_icon="🧠", layout="wide")

BASE_DIR = Path(__file__).resolve().parent
_STYLES_DIR = BASE_DIR / "assets" / "styles"
# 样式集中在 assets/styles/ 下，改样式不用再在 13k 行的脚本里翻
CUSTOM_CSS = (_STYLES_DIR / "app.css").read_text(encoding="utf-8")

UPLOAD_HINT = (
    # 窄中栏里原来那句「支持 PDF / Word / TXT / Markdown / Excel / 图片 / CSV 等格式…」
    # 会被右沿切掉半截「20MB」，这里压成短句，任何一档宽度都能整行放下。
    f"PDF / Word / TXT / MD / Excel / 图片 / CSV · 单文件 ≤ {MAX_UPLOAD_MB:.0f}MB"
)
st.html(
    CUSTOM_CSS.replace("__UPLOAD_HINT__", UPLOAD_HINT))
# Apple 风格动效层：曲线 / 时长 / 模糊桥 / reduced-motion 统一放在
# assets/motion/apple-motion.css，这里只注入。必须排在 CUSTOM_CSS 之后，
# 才能覆盖 app.py 里 mx-* 那套旧动效。
ui_motion.inject()
# AI 头像用当前模型（DeepSeek）自己的 logo，没有对应品牌时留空走星号占位
_MODEL_CSS = model_brand.style()
if _MODEL_CSS:
    st.html(_MODEL_CSS)


# ---------------------------- 工作区版式原语 ----------------------------
# 这四支函数只负责「把同一份信息摆得好看」：指标格、标签行、表格、引导句。
# 全部走 st.html 输出静态 HTML —— 原生 st.metric 的 28px 数字和右对齐
# glid 表格在宽栏里很难控，样式统一放在 CUSTOM_CSS 的 .ws-* 里。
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


# ---------------------------- 小工具 ----------------------------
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


_CITE_RE = re.compile(r"\[(\d{1,2})\]")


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


_DOC_TAG_RE = re.compile(r"\[《([^》]{1,60})》\]")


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


# ---------------------------- Agent / 技能辅助 ----------------------------
_MIME = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pdf": "application/pdf",
}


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


# 检索链在气泡脚注里显示成「图谱扩展·混合召回·父子扩窗」这种短标签，
# 用户能一眼看出这次答案是怎么找来的，不用展开任何面板。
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
            shown_path = audit.relative_to(Path(__file__).resolve().parent)
        except ValueError:
            shown_path = audit
        st.caption(f"审计日志：{shown_path}")
        if audit.exists():
            size = audit.stat().st_size / 1024
            st.caption(f"当前 {size:.1f} KB，记录每次工具调用的参数摘要与结果。")


# ---------------------------- 预览 / 反馈 / 任务 / 统计 / 工作流 / 会话 ----------------------------


def human_size(num: float) -> str:
    value = float(num or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} GB"


@st.dialog("文档预览", width="large")
def preview_dialog(
    source_name: str,
    page: int = 0,
    chunk_text: str = "",
    document: dict | None = None,
    kb_id: str = "",
) -> None:
    """引用定位预览：PDF 画页、文本展原文窗口、图片直接显示，并支持改标签。"""
    from src import preview as previewstore  # 按需导入：pymupdf 只在预览时用

    data = previewstore.build_preview(
        source_name, page=page, chunk_text=chunk_text, kb_id=kb_id or None
    )
    doc = data["document"]

    if data["error"] and doc is None:
        st.warning(data["error"])
        return

    head = f"《{source_name}》"
    if data["page"]:
        head += f" · 第 {data['page']} 页"
    kind_label = {"pdf": "PDF", "word": "Word", "text": "文本",
                  "sheet": "表格", "image": "图片"}.get(
        data["kind"], data["kind"]
    )
    st.markdown(f"**{head}**（{kind_label} · {doc.get('chunks', 0)} 个片段）")

    note = parse_note(doc.get("parsed") or {})
    if note:
        st.caption("解析：" + note.lstrip("，"))

    if data["error"]:
        st.warning(data["error"])

    if data["image"]:
        st.image(data["image"], caption=f"第 {data['page']} 页" if data["kind"] == "pdf" else None)
    elif not data["blocks"] and chunk_text:
        st.info("没有定位到这段原文在文档中的位置，以下是引用片段本身：")

    if chunk_text:
        st.markdown("**AI 引用的原文**")
        st.markdown(
            f'<div style="background:#FFF8E1;border-left:3px solid #F5A623;'
            f'padding:8px 12px;border-radius:4px">{html.escape(chunk_text)}</div>',
            unsafe_allow_html=True,
        )

    if data["blocks"]:
        st.markdown("**原文上下文**（高亮行是引用命中处）")
        for block in data["blocks"][:6]:
            if block.get("matched"):
                st.markdown(
                    f'<div style="background:#E8F5E9;border-left:3px solid #4CAF50;'
                    f'padding:8px 12px;border-radius:4px;margin:4px 0">'
                    f"{html.escape(str(block.get('text', ''))[:1500])}</div>",
                    unsafe_allow_html=True,
                )
            else:
                st.caption(str(block.get("text", ""))[:400])

    # 标签编辑：预览顺手把文档管理也做了，不用另开入口
    st.divider()
    current_tags = list((document or doc or {}).get("tags") or [])
    tag_text = st.text_input(
        "文档标签（逗号分隔，按标签可收窄检索范围）",
        value="、".join(current_tags),
        key=f"pv_tags_{(doc or {}).get('id', '')}",
    )
    if st.button("保存标签", key=f"pv_tag_save_{(doc or {}).get('id', '')}", use_container_width=True):
        try:
            set_document_tags((doc or {}).get("id", ""), [t for t in re.split(r"[,，、]", tag_text) if t.strip()])
            flash("ok", f"《{source_name}》标签已更新")
            st.rerun()
        except (ValueError, KeyError) as exc:
            st.error(str(exc))


@st.dialog("答案反馈", width="large")
def feedback_dialog(
    question: str,
    answer: str,
    sources: list[dict],
    mode: str,
    kb_id: str,
) -> None:
    """点踩后的详情收集：哪里不对 + 正确答案（选填，会进评估用例）。"""
    st.caption("告诉我哪里不对，这些反馈会用来改进检索与答案质量。")
    reasons = st.multiselect("问题类型", feedbackstore.REASONS, key="fb_reasons")
    correct = st.text_area(
        "正确答案（选填）",
        key="fb_correct",
        help="填了的话，这条会导出成评估数据集，加入质量回归测试",
    )
    comment = st.text_input("补充说明（选填）", key="fb_comment")
    if st.button("提交反馈", type="primary", use_container_width=True):
        feedbackstore.record(
            rating="bad",
            question=question,
            answer=answer,
            sources=sources,
            reasons=reasons,
            correct_answer=correct,
            comment=comment,
            kb_id=kb_id,
            user=current_user.username,
            mode=mode,
        )
        flash("ok", "反馈已记录，感谢！")
        st.rerun()


def render_citation_rows(kb_id: str) -> None:
    """每条 AI 回答下方的原生操作行：查看引用原文 + 点赞点踩。

    气泡里的引用块是静态 HTML（流式期间就要显示），点击交互只能用原生控件，
    所以在气泡下方补一行小按钮。
    """
    for m_idx, message in enumerate(st.session_state.messages):
        if message.get("role") != "assistant" or message.get("error"):
            continue
        sources = message.get("sources") or []
        fb_key = f"fbdone_{m_idx}"

        with st.container(key=f"cite_row_{m_idx}"):
            if sources:
                # 引用编号单独一行：文件名后的 [1][2] 挨着排，不占反馈按钮的位置
                cite_cols = st.columns([0.14] + [0.1] * min(len(sources), 8))
                cite_cols[0].markdown('<span style="font-size:12px;color:#8D939D">引用原文</span>', unsafe_allow_html=True)
                for s_idx, item in enumerate(sources[:8]):
                    label = f"[{item['index']}]"
                    help_text = item["source"] + (f" · 第 {item['page']} 页" if item.get("page") else "")
                    if cite_cols[s_idx + 1].button(
                        label,
                        key=f"cite_{m_idx}_{s_idx}",
                        help=help_text,
                        type="tertiary",
                        use_container_width=True,
                    ):
                        preview_dialog(
                            item["source"],
                            page=item.get("page", 0),
                            chunk_text=item.get("snippet", ""),
                            kb_id=kb_id,
                        )

            # 两个反馈图标并排贴右沿：之前分在两个 8% 宽的列里，中间空出一大段
            need_good = st.session_state.get(fb_key) != "good"
            need_bad = st.session_state.get(fb_key) != "bad"
            if need_good or need_bad:
                with st.container(horizontal=True, gap="small", horizontal_alignment="right"):
                    if need_good and st.button(
                        "", key=f"fb_good_{m_idx}", icon=":material/thumb_up:",
                        help="这个答案有帮助", type="tertiary",
                    ):
                        feedbackstore.record(
                            rating="good",
                            question=next(
                                (m["content"] for m in reversed(st.session_state.messages[:m_idx]) if m["role"] == "user"),
                                "",
                            ),
                            answer=message.get("content", ""),
                            sources=sources,
                            kb_id=kb_id,
                            user=current_user.username,
                            mode=message.get("mode", "问答"),
                        )
                        st.session_state[fb_key] = "good"
                        st.rerun()
                    if need_bad and st.button(
                        "", key=f"fb_bad_{m_idx}", icon=":material/thumb_down:",
                        help="这个答案有问题", type="tertiary",
                    ):
                        st.session_state[fb_key] = "pending"
                        st.rerun()

            if st.session_state.get(fb_key) == "pending":
                last_question = next(
                    (m["content"] for m in reversed(st.session_state.messages[:m_idx]) if m["role"] == "user"),
                    "",
                )
                feedback_dialog(
                    last_question,
                    message.get("content", ""),
                    sources,
                    message.get("mode", "问答"),
                    kb_id,
                )


# ---------------------------- 任务中心 ----------------------------
# 这一页只服务一件事：看清队列里有什么、卡在哪、要不要动手。版式上做三件事：
#   1) 概览压成一行窄卡，数字是主角，语义色只出现在一枚 6px 圆点上；
#   2) 列表可按状态筛选，计数直接写在分段控件上，点一下就到；
#   3) 一张卡只留一个焦点 —— 进行中才画进度条，完成的任务不再重复十条绿条。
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
    rows = jobs.list_jobs(30, current_user)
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


def _stats_composition(data: dict) -> None:
    """统计页下半部分：类型分布 / 图谱规模 / 最大的文档 / 最近入库。

    上半回答「这个库多大、最近用得多不多」，这四块回答「里面装的是什么」。
    数据全部取 statsmod.kb_stats 已经算好的 types / knowledge，不额外扫盘。
    """
    know = data.get("knowledge") or {}
    graph = know.get("graph") or {}
    types = data.get("types") or {}

    total = sum(int(v) for v in types.values()) or 1
    rows = []
    for key, count in sorted(types.items(), key=lambda kv: -int(kv[1])):
        label = FILTER_LABEL.get(key, key)
        pct = round(int(count) / total * 100)
        rows.append(
            f'<div class="sp-bar"><span class="sp-bar-name">{html.escape(label)}</span>'
            f'<span class="sp-bar-track"><i style="width:{pct}%"></i></span>'
            f"<b>{count}</b></div>"
        )
    type_card = (
        '<div class="sp-card"><div class="sp-title">文档类型分布</div>'
        + ("".join(rows) or '<div class="sp-empty">还没有导入文档</div>')
        + "</div>"
    )

    def _num(value) -> int:
        if isinstance(value, (list, tuple, set, dict)):
            return len(value)
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    summaries = know.get("summaries") or {}
    summ_total = _num(summaries.get("documents")) or int(data.get("documents") or 0)
    summ_done = _num(summaries.get("summarized"))
    graph_card = (
        '<div class="sp-card"><div class="sp-title">知识图谱</div>'
        '<div class="sp-grid">'
        f'<div class="sp-kv"><span>实体</span><b>{_num(graph.get("entities"))}</b></div>'
        f'<div class="sp-kv"><span>关系</span><b>{_num(graph.get("relations"))}</b></div>'
        f'<div class="sp-kv"><span>已覆盖文档</span><b>{_num(graph.get("documents"))}</b></div>'
        f'<div class="sp-kv"><span>文档摘要</span><b>{summ_done}/{summ_total}</b></div>'
        "</div></div>"
    )

    largest = know.get("largest") or []
    large_card = (
        '<div class="sp-card"><div class="sp-title">最大的文档</div>'
        + (
            "".join(
                f'<div class="sp-row"><span class="sp-row-name" title="{html.escape(str(item.get("name") or ""))}">'
                f'{html.escape(str(item.get("name") or "未命名"))}</span>'
                f'<span class="sp-row-meta">{human_size(int(item.get("size_bytes") or 0))}</span></div>'
                for item in largest[:5]
            )
            or '<div class="sp-empty">暂无文档</div>'
        )
        + "</div>"
    )

    left, mid, right = st.columns(3, gap="small")
    with left:
        st.html(type_card)
    with mid:
        st.html(graph_card)
    with right:
        st.html(large_card)


@st.dialog("知识库统计", width="large")
def kb_stats_dialog(kb_id: str, kb_name: str) -> None:
    """内容规模 + 使用情况：文档 / 切片 / 存储 / 每日提问 / 检索成功率 / 费用。"""
    data = statsmod.kb_stats(kb_id, days=7)
    usage = data["usage"]

    _ws_lead(kb_name, "内容规模与最近 7 天的使用情况")
    _ws_stats([
        {"label": "文档总数", "value": data["documents"],
         "note": f"待重建 {data['stale']} 份" if data["stale"] else "索引均为最新",
         "tone": "warn" if data["stale"] else "ok"},
        {"label": "切片总数", "value": data["chunks"],
         "note": "已写入向量库" if data["chunks"] else "索引为空，问答前先重建",
         "tone": "" if data["chunks"] else "warn"},
        {"label": "原始文件", "value": human_size(data["storage_bytes"]),
         "note": "uploads 目录占用"},
        {"label": "向量索引", "value": human_size(data["vector_bytes"]),
         "note": "chroma 目录占用"},
    ])

    # 类型明细交给下面的「文档类型分布」卡片，这里不再重复一行英文 chips

    # 近 7 天用量：和 web/ 前端同一套视觉 —— 一条 spark 柱状（按 token 量
    # 归一化到 46px）+ 四行指标。原来这里是四张独立卡片加一个原生
    # st.bar_chart，卡片占满一整行但只有四个数字，图又只在「有提问」时
    # 才出现；合成一张卡之后，没数据的日子也能看到 7 根基线。
    daily = usage.get("daily") or {}
    ordered_days = sorted(daily.items())[-7:]
    peak = max([1] + [int((item or {}).get("tokens") or 0) for _, item in ordered_days])
    bars = []
    for day, item in ordered_days:
        tokens = int((item or {}).get("tokens") or 0)
        height = max(3, round(tokens / peak * 46))
        bars.append(
            f'<div class="k7-col" title="{html.escape(day)} · {tokens} tokens">'
            f'<div class="k7-bar" style="height:{height}px"></div>'
            f"<span>{(day[8:] or day[-2:])}</span></div>"
        )
    if not bars:
        bars.append('<div class="k7-empty">最近 7 天还没有使用记录</div>')
    rate = usage["retrieval_success_rate"]
    st.html(
        '<div class="k7-card">'
        '<div class="k7-title">近 7 天用量</div>'
        f'<div class="k7-spark">{"".join(bars)}</div>'
        '<div class="k7-rows">'
        f'<div class="k7-row"><span>问答次数</span><b>{usage["questions"]}</b></div>'
        f'<div class="k7-row"><span>Tokens</span><b>{usage["tokens"]:,}</b></div>'
        f'<div class="k7-row"><span>成本</span><b>¥{usage["cost"]:.4f}</b></div>'
        "<div class=\"k7-row\"><span>检索成功率</span><b>"
        f'{f"{rate * 100:.0f}%" if rate is not None else "—"}</b></div>'
        "</div></div>"
    )

    # ---- 页面下半部分：内容构成 ----
    # 上半是"这个库有多大、用得多不多"，下面是"里面是什么"：
    # 类型分布、图谱规模、最大的文档、最近入库。
    _stats_composition(data)

    chat_stat = chatstore.stats(current_user.id)
    if chat_stat["conversations"]:
        st.caption(
            f"你的会话：{chat_stat['conversations']} 个对话 · "
            f"共 {chat_stat['messages']} 条消息（全部知识库）"
        )


# ---------------------------- 工作流 ----------------------------

_WHEN_OPTIONS = [
    ("", "总是执行"),
    ("nonempty", "上一步有内容"),
    ("empty", "上一步无内容"),
    ("contains:", "包含指定文本…"),
    ("not_contains:", "不包含指定文本…"),
]


@st.dialog("编排工作流", width="large")
def workflow_builder() -> None:
    """创建 / 编辑工作流：添加技能与提示词步骤、设置条件分支。"""
    st.caption(
        "步骤模板变量：{input} 用户输入 · {prev} 上一步输出 · {step:步骤名} 指定步骤输出。"
        "条件不满足的步骤会被跳过，链路在执行图里可见。"
    )
    st.text_input("工作流名称", key="wf_name", max_chars=40)
    st.text_input("说明", key="wf_desc", max_chars=200)

    steps = st.session_state.wf_steps
    skill_ids = [s.id for s in skillstore.list_skills()] if AGENT_ENABLED else []

    for index, step in enumerate(steps):
        base_title = f"步骤 {index + 1}"
        with st.expander(f"{base_title}：{step.get('name') or '未命名'}", expanded=len(steps) <= 3):
            s1, s2 = st.columns([1, 1])
            step["name"] = s1.text_input(
                "步骤名（要唯一）", value=step.get("name", ""), key=f"wf_step_name_{index}"
            )
            step["type"] = s2.selectbox(
                "类型",
                ["llm", "skill"],
                index=0 if step.get("type", "llm") == "llm" else 1,
                format_func=lambda v: "提示词" if v == "llm" else "技能",
                key=f"wf_step_type_{index}",
            )
            if step["type"] == "llm":
                step["prompt"] = st.text_area(
                    "提示词（支持模板变量）",
                    value=step.get("prompt", ""),
                    height=110,
                    key=f"wf_step_prompt_{index}",
                )
                step["retrieval"] = st.text_input(
                    "检索知识库（选填，填了会先按该问题检索并把资料附给提示词）",
                    value=step.get("retrieval", ""),
                    key=f"wf_step_ret_{index}",
                )
            else:
                if not skill_ids:
                    st.warning("没有可用技能，先到 skills/ 目录添加 skill.json。")
                else:
                    if step.get("skill") not in skill_ids:
                        step["skill"] = skill_ids[0]
                    step["skill"] = st.selectbox(
                        "技能",
                        skill_ids,
                        index=skill_ids.index(step["skill"]) if step.get("skill") in skill_ids else 0,
                        key=f"wf_step_skill_{index}",
                    )
                    picked_skill = skillstore.get_skill(step["skill"])
                    values = step.setdefault("values", {})
                    st.caption(
                        "参数绑定（支持模板变量，留空的文本参数默认填上一步输出）"
                    )
                    for item in picked_skill.inputs:
                        values[item.key] = st.text_input(
                            f"{item.label}（{item.key}）",
                            value=str(values.get(item.key, "")),
                            key=f"wf_step_val_{index}_{item.key}",
                        )
            when_default = str(step.get("when", ""))
            matched_when = next(
                (i for i, (key, _) in enumerate(_WHEN_OPTIONS)
                 if when_default == key or (key and when_default.startswith(key))),
                0,
            )
            w1, w2 = st.columns([1, 1])
            picked_when = w1.selectbox(
                "执行条件",
                range(len(_WHEN_OPTIONS)),
                index=matched_when,
                format_func=lambda i: _WHEN_OPTIONS[i][1],
                key=f"wf_step_when_{index}",
            )
            keyword = ""
            if _WHEN_OPTIONS[picked_when][0].endswith(":"):
                keyword = w2.text_input(
                    "判断文本",
                    value=when_default.split(":", 1)[1] if ":" in when_default else "",
                    key=f"wf_step_when_kw_{index}",
                )
            step["when"] = _WHEN_OPTIONS[picked_when][0] + keyword if _WHEN_OPTIONS[picked_when][0] else ""

            if st.button("删除这个步骤", key=f"wf_step_del_{index}", type="tertiary"):
                st.session_state.wf_steps = [
                    s for i, s in enumerate(steps) if i != index
                ]
                st.rerun()

    add_col, save_col = st.columns([1, 1])
    if add_col.button("＋ 添加步骤", use_container_width=True):
        steps.append({"name": f"步骤{len(steps) + 1}", "type": "llm", "prompt": "", "when": ""})
        st.rerun()
    if save_col.button("保存工作流", type="primary", use_container_width=True):
        try:
            wf = workflowstore.save_workflow(
                {
                    "name": st.session_state.get("wf_name", ""),
                    "description": st.session_state.get("wf_desc", ""),
                    "steps": steps,
                }
            )
            st.session_state.wf_steps = []
            st.session_state.pop("wf_name", None)
            st.session_state.pop("wf_desc", None)
            flash("ok", f"工作流「{wf.name}」已保存，在右栏选择它即可运行")
            st.rerun()
        except workflowstore.WorkflowError as exc:
            st.error(str(exc))


def render_workflow_bar() -> dict | None:
    """工作流模式的工具条：选择已有工作流 / 新建 / 删除。返回选中的工作流。"""
    items = workflowstore.list_workflows()
    ops = st.columns([2.4, 0.8, 0.8])
    if not items:
        # 这里原来是一条 use_container_width + type="primary" 的按钮：
        # 主题的 primaryColor 是近黑 #26292E，铺满整栏就是一条「漆黑一坨」，
        # 还压在欢迎语上面。改成两行说明 + 内容宽度的次要按钮。
        st.html(
            '<div class="wf-empty"><b>还没有工作流</b>'
            "<span>把技能和提示词串成一条执行链，运行时按步骤依次产出。</span></div>"
        )
        if st.button("新建工作流", key="wf_create_empty", icon=":material/add:", width="content"):
            st.session_state.wf_steps = [{"name": "步骤1", "type": "llm", "prompt": "", "when": ""}]
            workflow_builder()
        return None

    names = [f"{item['name']}（{item['steps']} 步）" for item in items]
    picked = ops[0].selectbox(
        "工作流",
        range(len(items)),
        format_func=lambda i: names[i],
        key="wf_pick",
        label_visibility="collapsed",
    )
    if ops[1].button("新建", key="wf_create", use_container_width=True):
        st.session_state.wf_steps = [{"name": "步骤1", "type": "llm", "prompt": "", "when": ""}]
        workflow_builder()
    if ops[2].button("删除", key="wf_delete", use_container_width=True):
        workflowstore.delete_workflow(items[picked]["id"])
        flash("ok", f"已删除工作流「{items[picked]['name']}」")
        st.session_state.pop("wf_pick", None)
        st.rerun()
    return items[picked]


def render_history_menu() -> None:
    """聊天头部的「历史对话」浮层：搜索 / 续聊 / 重命名 / 收藏 / 删除。

    按钮全部走 on_click 回调：回调在下一轮控件实例化之前执行，
    可以安全地收起 popover（直接在浮层体里写状态会报 AlreadyInstantiated）。
    """
    user_id = current_user.id

    def _open(conv_id: str):
        conv = chatstore.get_conversation(user_id, kb_id, conv_id)
        if not conv:
            return
        st.session_state["hist_menu"] = False
        st.session_state.messages = conv.get("messages") or []
        st.session_state.conv_id = conv_id
        st.session_state.pending = None
        st.session_state.greeting_ts = time.time()

    def _star(conv_id: str):
        chatstore.toggle_star(user_id, kb_id, conv_id)

    def _remove(conv_id: str):
        chatstore.delete_conversation(user_id, kb_id, conv_id)
        if st.session_state.get("conv_id") == conv_id:
            st.session_state.conv_id = None
            st.session_state.messages = []
            st.session_state.greeting_ts = time.time()

    def _start_rename(conv_id: str):
        st.session_state["hist_renaming"] = conv_id

    keyword = st.text_input(
        "搜索历史对话",
        key="hist_search",
        placeholder="关键词（标题或消息内容）",
    )
    items = chatstore.search_conversations(user_id, kb_id, keyword)
    if not items:
        st.caption("这个知识库下还没有保存的对话。聊过一轮后自动出现在这里。")
        return
    for item in items:
        head_cols = st.columns([2.6, 0.4, 0.4, 0.4])
        title = ("★ " if item["starred"] else "") + item["title"]
        head_cols[0].button(
            title,
            key=f"hist_open_{item['id']}",
            use_container_width=True,
            help=(
                f"{item['messages']} 条消息 · 更新于 "
                f"{datetime.fromtimestamp(item['updated']).strftime('%m-%d %H:%M')}"
            ),
            on_click=_open,
            args=(item["id"],),
        )
        head_cols[1].button(
            "★" if not item["starred"] else "☆",
            key=f"hist_star_{item['id']}",
            help="收藏 / 取消收藏（收藏的排前面）",
            on_click=_star,
            args=(item["id"],),
        )
        head_cols[2].button(
            "✎", key=f"hist_rename_{item['id']}", help="重命名",
            on_click=_start_rename,
            args=(item["id"],),
        )
        head_cols[3].button(
            "🗑", key=f"hist_del_{item['id']}", help="删除这个对话",
            on_click=_remove,
            args=(item["id"],),
        )
        if st.session_state.get("hist_renaming") == item["id"]:
            new_name = st.text_input(
                "新名称",
                value=item["title"],
                key=f"hist_newname_{item['id']}",
            )

            def _save_rename(conv_id: str, name: str):
                chatstore.rename_conversation(user_id, kb_id, conv_id, name)
                st.session_state.pop("hist_renaming", None)

            rc = st.columns(2)
            rc[0].button(
                "保存",
                key=f"hist_rn_save_{item['id']}",
                type="primary",
                use_container_width=True,
                on_click=_save_rename,
                args=(item["id"], new_name),
            )
            if rc[1].button(
                "取消",
                key=f"hist_rn_cancel_{item['id']}",
                use_container_width=True,
            ):
                st.session_state.pop("hist_renaming", None)
                st.rerun()



# ---------------------------- 管理后台 ----------------------------


def _admin_users(me: auth.User) -> None:
    st.caption("创建账号、调整角色、禁用或重置密码。角色决定能看哪些库。")
    for user in auth.list_users():
        title = f"{user.display} · {auth.ROLE_LABEL.get(user.role, user.role)} · {user.username}"
        if user.disabled:
            title += " · 已禁用"
        with st.expander(title):
            cols = st.columns([1.2, 1, 1])
            role = cols[0].selectbox(
                "角色",
                list(auth.ROLE_RANK),
                index=list(auth.ROLE_RANK).index(user.role),
                format_func=lambda value: auth.ROLE_LABEL.get(value, value),
                key=f"adm_role_{user.id}",
            )
            if cols[0].button("保存角色", key=f"adm_saverole_{user.id}", use_container_width=True):
                try:
                    auth.set_role(user.id, role)
                    oplog.log("user_update", target=user.username, detail=f"角色 → {role}")
                    flash("ok", "角色已更新")
                    st.rerun()
                except auth.AuthError as exc:
                    st.error(str(exc))

            if cols[1].button(
                "启用" if user.disabled else "禁用",
                key=f"adm_toggle_{user.id}",
                use_container_width=True,
            ):
                try:
                    auth.set_disabled(user.id, not user.disabled)
                    oplog.log("user_update", target=user.username, detail="禁用/启用")
                    flash("ok", "状态已更新")
                    st.rerun()
                except auth.AuthError as exc:
                    st.error(str(exc))

            if cols[2].button("删除", key=f"adm_del_{user.id}", use_container_width=True):
                try:
                    auth.delete_user(user.id)
                    oplog.log("user_delete", target=user.username)
                    flash("ok", "用户已删除")
                    st.rerun()
                except auth.AuthError as exc:
                    st.error(str(exc))

            new_password = st.text_input(
                "重置密码", type="password", key=f"adm_pwd_{user.id}", placeholder="留空不改"
            )
            if st.button("保存新密码", key=f"adm_savepwd_{user.id}"):
                try:
                    auth.set_password(user.id, new_password)
                    flash("ok", "密码已重置")
                except auth.AuthError as exc:
                    st.error(str(exc))

    st.divider()
    with st.form("adm_new_user"):
        st.markdown("**新建用户**")
        c1, c2 = st.columns(2)
        username = c1.text_input("用户名", key="adm_new_username")
        name = c2.text_input("显示名称", key="adm_new_name")
        c3, c4 = st.columns(2)
        password = c3.text_input("初始密码", type="password", key="adm_new_password")
        role = c4.selectbox(
            "角色",
            list(auth.ROLE_RANK),
            index=1,
            format_func=lambda value: auth.ROLE_LABEL.get(value, value),
            key="adm_new_role",
        )
        if st.form_submit_button("创建", type="primary"):
            try:
                created = auth.create_user(username, password, role, name=name)
                oplog.log("user_create", target=created.username, detail=created.role)
                flash("ok", f"已创建用户「{created.username}」")
                st.rerun()
            except auth.AuthError as exc:
                st.error(str(exc))


def _admin_kb(me: auth.User) -> None:
    st.caption("租户隔离就落在这里：谁能看、谁能写、是否对全员开放。")
    all_kbs = kbstore.list_all_knowledge_bases()
    if not all_kbs:
        st.info("还没有知识库。")
        return

    kb_ids = [item["id"] for item in all_kbs]
    names = {item["id"]: item["name"] for item in all_kbs}
    if len(kb_ids) == 1:
        # 只有一个库时不必再摆个选择器，直接把库名当标题
        picked = kb_ids[0]
        st.markdown(
            "<div class='adm-kbname'>" + html.escape(names.get(picked, picked)) + "</div>",
            unsafe_allow_html=True,
        )
    else:
        picked = st.selectbox(
            "当前知识库",
            kb_ids,
            format_func=lambda value: names.get(value, value),
            key="adm_kb_pick",
        )
    info = access.summary(picked)
    m1, m2, m3 = st.columns(3)
    for col, label, value in (
        (m1, "所有者", info["owner"]),
        (m2, "文档", f"{kbstore.document_count(picked)} 篇"),
        (m3, "成员", f"{len(info['members'])} 人"),
    ):
        col.markdown(
            "<div class='adm-kv'><span>" + html.escape(label) + "</span><b>"
            + html.escape(str(value)) + "</b></div>",
            unsafe_allow_html=True,
        )

    if not access.can_manage(me, picked):
        st.warning("你没有这个库的管理权限，只能查看。")
        return

    visibility = st.radio(
        "可见性",
        [access.VIS_PRIVATE, access.VIS_PUBLIC],
        index=0 if info["visibility"] == access.VIS_PRIVATE else 1,
        format_func=lambda value: access.VIS_LABEL.get(value, value),
        horizontal=True,
        key=f"adm_vis_{picked}",
    )
    if visibility != info["visibility"]:
        access.set_visibility(picked, visibility)
        oplog.log("kb_visibility", target=names.get(picked, picked), kb_id=picked, detail=visibility)
        flash("ok", "可见性已更新")
        st.rerun()

    st.divider()
    st.markdown("**添加成员**")
    candidates = [user for user in auth.list_users() if user.id != info["owner_id"]]
    if not candidates:
        st.caption("没有可授权的其他用户。")
    else:
        c1, c2, c3 = st.columns([2, 1, 1], vertical_alignment="bottom")
        target = c1.selectbox(
            "用户",
            [user.id for user in candidates],
            format_func=lambda value: next(
                (u.display + "（" + u.username + "）" for u in candidates if u.id == value),
                value,
            ),
            key=f"adm_grant_user_{picked}",
        )
        level = c2.selectbox(
            "权限",
            [access.LEVEL_READ, access.LEVEL_WRITE],
            format_func=lambda value: access.LEVEL_LABEL.get(value, value),
            key=f"adm_grant_level_{picked}",
        )
        if c3.button("授权", key=f"adm_grant_{picked}", use_container_width=True):
            access.grant(picked, target, level, by=me)
            oplog.log("kb_grant", target=names.get(picked, picked), kb_id=picked, detail=f"{target}:{level}")
            flash("ok", "已授权")
            st.rerun()

    if info["members"]:
        st.markdown("**成员**")
        for row in info["members"]:
            c1, c2 = st.columns([3, 1], vertical_alignment="center")
            c1.caption(f"{row['name']}（{row['username']}） · {row['level_label']}")
            if c2.button("移除", key=f"adm_revoke_{picked}_{row['user_id']}"):
                access.revoke(picked, row["user_id"], by=me)
                oplog.log("kb_revoke", target=names.get(picked, picked), kb_id=picked, detail=row["username"])
                flash("ok", "已移除")
                st.rerun()


def _admin_keys(me: auth.User) -> None:
    st.caption("给外部应用用的访问凭据。明文只显示一次，服务端只存哈希。")
    plain = st.session_state.pop("adm_new_key", None)
    if plain:
        st.success("Key 已创建，请立刻保存——关闭后无法再次查看。")
        st.code(plain, language="text")

    users = auth.list_users()
    with st.form("adm_new_key_form"):
        st.markdown("**新建 Key**")
        c1, c2 = st.columns(2)
        name = c1.text_input("用途", key="adm_key_name", placeholder="例如：BI 报表只读")
        owner = c2.selectbox(
            "归属用户",
            [user.id for user in users],
            format_func=lambda value: next((u.display for u in users if u.id == value), value),
            key="adm_key_owner",
        )
        c3, c4 = st.columns(2)
        scopes = c3.text_input(
            "限定知识库（留空=该用户全部可见库）", key="adm_key_scopes", placeholder="kb-xxxxxxxx"
        )
        rpm = c4.number_input("每分钟上限", min_value=0, value=60, step=10, key="adm_key_rpm")
        if st.form_submit_button("创建", type="primary"):
            scope_list = [s.strip() for s in scopes.replace("，", ",").split(",") if s.strip()]
            entry, plaintext = api_keys.create_key(
                name or "API Key", owner, scopes=scope_list or ["*"], rpm=int(rpm) or None
            )
            oplog.log("key_create", target=entry["name"], detail=f"{owner} scope={entry['scopes']}")
            st.session_state.adm_new_key = plaintext
            st.rerun()

    keys = api_keys.list_keys(me)
    if not keys:
        st.caption("还没有 Key。")
        return
    for key in keys:
        with st.expander(f"{key['name']} · {key['preview']} · 调用 {key.get('calls', 0)} 次"):
            st.caption(
                f"归属：{key['user_id']} · scope：{key.get('scopes')} · "
                f"限流：{key.get('rpm') or '默认'} 次/分 · 最近使用：{key.get('last_used') or '从未'}"
            )
            if st.button("吊销", key=f"adm_revoke_key_{key['id']}"):
                api_keys.revoke(key["id"], me)
                oplog.log("key_revoke", target=key["name"])
                flash("ok", "已吊销")
                st.rerun()


def _admin_logs(me: auth.User) -> None:
    stats = oplog.stats()
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("今日操作", stats["today"])
    c2.metric("失败", stats["failed"])
    c3.metric("活跃用户", stats["users"])
    c4.metric("日志体积", f"{stats['file_mb']} MB")

    options = ["全部"] + list(oplog.ACTION_LABEL)
    picked = st.selectbox(
        "动作",
        options,
        format_func=lambda value: "全部" if value == "全部" else oplog.ACTION_LABEL[value],
        key="adm_log_action",
    )
    rows = oplog.recent(200, action=None if picked == "全部" else picked)
    if not rows:
        st.caption("没有记录。")
        return
    st.dataframe(
        [
            {
                "时间": row.get("ts"),
                "用户": row.get("username"),
                "动作": row.get("action_label"),
                "对象": row.get("target"),
                "知识库": row.get("kb_id"),
                "结果": "成功" if row.get("ok") else "失败",
                "耗时ms": row.get("ms"),
                "说明": row.get("detail"),
            }
            for row in rows
        ],
        use_container_width=True,
        hide_index=True,
        height=360,
    )


def _admin_jobs(me: auth.User) -> None:
    stats = jobs.stats()
    c1, c2, c3 = st.columns(3)
    c1.metric("排队中", stats["queued"] + stats["pending"])
    c2.metric("执行中", stats["running"])
    c3.metric("失败", stats["failed"])
    st.caption("大文件解析、批量导入、重建索引都会走这里，不阻塞界面。")

    rows = jobs.list_jobs(20, me)
    if not rows:
        st.caption("还没有任务。")
        return
    status_label = {"queued": "排队", "running": "执行中", "done": "完成", "failed": "失败", "cancelled": "已取消"}

    def _render_job(job: dict) -> None:
        text = (
            f"{job['title']} · {status_label.get(job['status'], job['status'])}"
            f" · {job.get('message', '')[:46]}"
        )
        pct = min(job.get("progress", 0), 100) / 100
        # 只有排队/失败才需要按钮，其余整行给进度条，不要留一列空白
        if job["status"] in ("queued", "failed"):
            bar_col, act_col = st.columns([1, 0.1], vertical_alignment="center")
            bar_col.progress(pct, text=text)
        else:
            act_col = None
            st.progress(pct, text=text)
        if job["status"] == "queued":
            if act_col.button("取消", key=f"adm_cancel_{job['id']}", use_container_width=True):
                jobs.cancel(job["id"])
                st.rerun()
        elif job["status"] == "failed":
            if act_col.button("重试", key=f"adm_retry_{job['id']}", use_container_width=True):
                try:
                    jobs.retry(job["id"])
                    flash("ok", f"已重新排队：{job['title']}")
                    st.rerun()
                except (KeyError, ValueError, PermissionError) as exc:
                    st.error(str(exc))

    # 在跑的和出错的留在明面上；已完成的会话记忆抽取一次几十条、内容还都一样，
    # 直接铺开会把整页吃掉，折起来只留一个计数。
    live = [job for job in rows if job["status"] in ("queued", "running", "failed")]
    finished = [job for job in rows if job["status"] not in ("queued", "running", "failed")]

    if live:
        for job in live:
            _render_job(job)
    else:
        st.caption("当前没有排队或执行中的任务。")

    if finished:
        with st.expander(f"已完成 · {len(finished)} 条", expanded=False):
            for job in finished:
                _render_job(job)


def _admin_models(me: auth.User) -> None:
    items = models.profiles()
    ids = [item["id"] for item in items]
    labels = {item["id"]: item.get("label", item["id"]) for item in items}
    current = models.active_id()
    picked = st.radio(
        "当前使用",
        ids,
        index=ids.index(current) if current in ids else 0,
        format_func=lambda value: labels.get(value, value),
        key="adm_model_pick",
    )
    if picked != current:
        models.set_active(picked)
        oplog.log("user_update", target=f"model:{picked}", detail="切换模型")
        flash("ok", f"已切换到 {labels.get(picked, picked)}")
        st.rerun()
    st.caption(
        f"当前模型名：{models.current_model_name()} · 切换后下一次提问立即生效，无需重启。"
    )

    st.divider()
    st.markdown("**连接测试**")
    test_target = st.selectbox(
        "测试档案",
        ids,
        index=ids.index(current) if current in ids else 0,
        format_func=lambda value: labels.get(value, value),
        key="adm_model_test_target",
    )
    if st.button("测试连接", key="adm_model_test", use_container_width=True):
        import time as _time

        with st.spinner("正在发送一条测试消息…"):
            started = _time.perf_counter()
            try:
                from src import langchain_llm

                reply = langchain_llm.chat_text(
                    [{"role": "user", "content": "回复「ok」两个字母即可。"}],
                    kind="probe",
                    profile_id=test_target,
                    timeout=20,
                    retries=0,
                    max_tokens=8,
                    record=False,
                ).strip()[:60]
                elapsed = (_time.perf_counter() - started) * 1000
                st.success(f"连接成功 · {elapsed:.0f} ms · 模型回复「{reply}」")
                oplog.log(
                    "model_switch",
                    target=f"test:{test_target}",
                    detail=f"连接测试 {elapsed:.0f}ms",
                )
            except Exception as exc:
                st.error(f"连接失败（{(_time.perf_counter() - started) * 1000:.0f} ms）：{exc}")

    st.divider()
    st.markdown("**调用状态（最近 24 小时）**")
    try:
        from src import telemetry as _telemetry

        day_stats = _telemetry.stats(24)
        if day_stats.get("calls"):
            st.dataframe(
                [
                    {
                        "模型": name or "（未标注）",
                        "次数": row["calls"],
                        "平均ms": row["avg_ms"],
                        "Token": row["tokens"],
                        "费用¥": row["cost"],
                    }
                    for name, row in day_stats.get("by_model", {}).items()
                ],
                use_container_width=True,
                hide_index=True,
            )
        else:
            st.caption("最近 24 小时还没有模型调用记录。")
    except Exception:
        st.caption("调用统计不可用。")

    st.caption(
        f"嵌入模型：{EMBEDDING_MODEL} · 切片 {CHUNK_SIZE}/{CHUNK_OVERLAP} · "
        f"重排：{RERANK_MODEL if USE_RERANKER else '未启用'}\n\n"
        "嵌入与重排模型绑定索引指纹，修改 .env 后需要「重建全部索引」才生效；"
        "LLM 档案则随时可切换。"
    )

    st.divider()
    with st.form("adm_model_form"):
        st.markdown("**新增 / 更新档案**")
        c1, c2 = st.columns(2)
        pid = c1.text_input("档案 id", key="adm_model_id", placeholder="local-ollama")
        label = c2.text_input("显示名称", key="adm_model_label", placeholder="本地 Qwen2.5")
        c3, c4 = st.columns(2)
        base_url = c3.text_input("base_url", key="adm_model_base", placeholder="http://127.0.0.1:11434/v1")
        model_name = c4.text_input("model", key="adm_model_name", placeholder="qwen2.5:7b")
        c5, c6 = st.columns(2)
        api_key = c5.text_input("api_key（本地可留空）", type="password", key="adm_model_key")
        temperature = c6.number_input(
            "temperature", min_value=0.0, max_value=1.5, value=0.2, step=0.1, key="adm_model_temp"
        )
        if st.form_submit_button("保存档案", type="primary"):
            try:
                models.save_profile(
                    {
                        "id": pid,
                        "label": label or pid,
                        "base_url": base_url,
                        "model": model_name,
                        "api_key": api_key,
                        "temperature": temperature,
                    }
                )
                flash("ok", "档案已保存")
                st.rerun()
            except models.ModelError as exc:
                st.error(str(exc))

    custom = [item for item in items if item["id"] != models.ENV_PROFILE_ID]
    if custom:
        target = st.selectbox(
            "删除自定义档案",
            [item["id"] for item in custom],
            format_func=lambda value: labels.get(value, value),
            key="adm_model_del",
        )
        if st.button("删除"):
            models.delete_profile(target)
            flash("ok", "已删除")
            st.rerun()


def _admin_monitor(me: auth.User) -> None:
    """模型调用量、延迟、Token 与费用；以及缓存 / 队列 / 存储后端状态。"""
    from src import db as dbmod
    from src import telemetry
    from src.vector_store import backend_info

    hours = st.selectbox(
        "时间窗口",
        [6, 24, 72, 168],
        index=1,
        format_func=lambda value: f"最近 {value} 小时",
        key="adm_mon_hours",
    )
    stats = telemetry.stats(hours)
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("模型调用", stats["calls"], f"失败 {stats['errors']}")
    c2.metric("平均延迟", f"{stats['latency_ms']['avg']:.0f} ms", f"P95 {stats['latency_ms']['p95']:.0f}")
    c3.metric("Token", f"{stats['tokens']['total']:,}")
    c4.metric("估算费用", f"¥{stats['cost']:.4f}")

    if stats["calls"] == 0:
        st.caption("这个窗口内还没有模型调用记录。问几个问题再回来看。")
    else:
        ttft = stats["ttft_ms"]["avg"]
        st.caption(
            f"流式首字平均 {ttft:.0f} ms · 未取到服务端 usage 的调用 "
            f"{stats['estimated_calls']} 条（已按字符估算）· 流水 {stats['log_mb']} MB"
        )
        if stats["hourly"]:
            st.bar_chart(
                {hour: value["calls"] for hour, value in stats["hourly"].items()},
                height=160,
            )

        left, right = st.columns(2)
        with left:
            st.markdown("**按调用类型**")
            st.dataframe(
                [
                    {
                        "类型": name,
                        "次数": row["calls"],
                        "平均ms": row["avg_ms"],
                        "Token": row["tokens"],
                        "费用¥": row["cost"],
                    }
                    for name, row in stats["by_kind"].items()
                ],
                use_container_width=True,
                hide_index=True,
            )
        with right:
            st.markdown("**按模型**")
            st.dataframe(
                [
                    {
                        "模型": name or "（未标注）",
                        "次数": row["calls"],
                        "平均ms": row["avg_ms"],
                        "Token": row["tokens"],
                        "费用¥": row["cost"],
                    }
                    for name, row in stats["by_model"].items()
                ],
                use_container_width=True,
                hide_index=True,
            )

        rows = telemetry.recent(30)
        st.markdown("**最近调用**")
        st.dataframe(
            [
                {
                    "时间": row.get("ts"),
                    "链路": row.get("trace") or "—",
                    "类型": row.get("kind"),
                    "模型": row.get("model"),
                    "耗时ms": row.get("latency_ms"),
                    "首字ms": row.get("ttft_ms"),
                    "Token": row.get("total_tokens"),
                    "费用¥": row.get("cost"),
                    "结果": "成功" if row.get("ok") else (row.get("error") or "失败"),
                }
                for row in reversed(rows)
            ],
            use_container_width=True,
            hide_index=True,
            height=240,
        )

    st.divider()
    st.markdown("**基础设施状态**")
    storage = dbmod.info()
    vector = backend_info()
    cache_stats = qa_cache.stats()
    job_stats = jobs.stats()
    st.dataframe(
        [
            {
                "组件": "业务数据",
                "后端": storage["label"],
                "状态": "正常" if storage["ok"] else "不可用",
                "说明": storage["target"],
            },
            {
                "组件": "向量库",
                "后端": vector.get("backend"),
                "状态": "正常" if vector.get("ready") else "不可用",
                "说明": vector.get("detail", ""),
            },
            {
                "组件": "问答缓存",
                "后端": cache_stats.get("backend"),
                "状态": "开启" if cache_stats.get("enabled") else "关闭",
                "说明": f"{cache_stats.get('entries')} 条，命中 {cache_stats.get('hits')} 次",
            },
            {
                "组件": "任务队列",
                "后端": job_stats.get("backend"),
                "状态": "开启" if job_stats.get("enabled") else "同步执行",
                "说明": f"排队 {job_stats.get('queued')}，执行中 {job_stats.get('running')}",
            },
        ],
        use_container_width=True,
        hide_index=True,
    )

    from src.logging_setup import paths as log_paths

    with st.expander("日志文件位置"):
        for name, path in log_paths().items():
            st.code(f"{name}: {path}", language="text")


def _admin_eval(me: auth.User) -> None:
    """检索指标与答案质量的自动评估。"""
    from src import evalkit

    evalkit.ensure_demo_dataset()
    items = evalkit.datasets()
    if not items:
        st.caption("还没有数据集。先在命令行执行：python eval.py init")
        return

    names = [item["name"] for item in items]
    picked = st.selectbox(
        "数据集",
        names,
        format_func=lambda name: f"{name}（{next(i['samples'] for i in items if i['name'] == name)} 条）",
        key="adm_eval_dataset",
    )
    path = next(item["path"] for item in items if item["name"] == picked)

    c1, c2, c3, c4, c5 = st.columns(
        [1.15, 0.8, 1.1, 0.9, 1], vertical_alignment="bottom"
    )
    mode = c1.selectbox("模式", ["both", "retrieval", "rag"], key="adm_eval_mode",
                        format_func=lambda v: {"both": "检索+答案", "retrieval": "只测检索",
                                               "rag": "只测答案"}[v])
    top_k = c2.number_input("Top K", 1, 20, TOP_K, key="adm_eval_topk")
    judge = c3.selectbox("答案判分", ["rule", "llm"], key="adm_eval_judge",
                         format_func=lambda v: "规则" if v == "rule" else "LLM 判分（花 token）")
    limit = c4.number_input("最多几条", 1, 200, 20, key="adm_eval_limit")
    # 主操作跟参数同一行，不再单独占一行、孤零零缩在左边
    run_now = c5.button(
        "运行评估", type="primary", key="adm_eval_run", use_container_width=True
    )

    st.caption(
        "检索指标需要数据集里标了 relevant_sources；答案指标需要 reference_answer / must_contain。"
        "演示数据集是占位符，请先用自己的问题替换。"
    )

    if run_now:
        with st.spinner("正在跑评估（只测检索很快，含生成会慢一些）…"):
            try:
                report = evalkit.run(
                    path,
                    kb_id=kbstore.active_kb_id(),
                    mode=mode,
                    top_k=int(top_k),
                    judge=judge,
                    limit=int(limit),
                )
                st.session_state["adm_eval_report"] = report
                oplog.log(
                    "eval",
                    target=report["id"],
                    user=me,
                    kb_id=report["kb_id"],
                    detail=f"{report['samples']} 条，综合 {report['summary'].get('overall_score')}",
                )
            except Exception as exc:
                st.error(f"评估失败：{exc}")

    report = st.session_state.get("adm_eval_report")
    if report:
        summary = report["summary"]
        retrieval = summary.get("retrieval") or {}
        answer = summary.get("answer") or {}

        def show(value, suffix=""):
            return "—" if value is None else f"{value}{suffix}"

        st.markdown(f"**{report['id']}** · {report['samples']} 条 · {report['duration_s']}s")
        c1, c2, c3, c4 = st.columns(4)
        c1.metric(f"Recall@{report['top_k']}", show(retrieval.get("recall@k")))
        c2.metric("MRR", show(retrieval.get("mrr")))
        c3.metric("NDCG", show(retrieval.get("ndcg@k")))
        c4.metric("综合分", show(summary.get("overall_score")))

        c5, c6, c7, c8 = st.columns(4)
        c5.metric("关键词覆盖", show(answer.get("keyword_coverage")))
        c6.metric("引用准确率", show(answer.get("citation_precision")))
        c7.metric("答案相似度", show(answer.get("similarity")))
        c8.metric("检索平均", show(retrieval.get("avg_ms"), " ms"))

        rows = []
        for item in report.get("items") or []:
            ret = item.get("retrieval") or {}
            ans = item.get("answer") or {}
            rows.append(
                {
                    "问题": item["question"][:40],
                    "Recall": ret.get("recall"),
                    "MRR": ret.get("mrr"),
                    "NDCG": ret.get("ndcg"),
                    "关键词": ans.get("contains"),
                    "引用准确": ans.get("citation_precision"),
                    "相似度": ans.get("similarity"),
                    "耗时ms": (ret.get("ms") or 0) + (ans.get("ms") or 0),
                }
            )
        st.dataframe(rows, use_container_width=True, hide_index=True, height=260)

    st.divider()
    st.markdown("**历史批次**")
    runs = evalkit.list_runs(10)
    if not runs:
        st.caption("还没有历史批次。")
    else:
        st.dataframe(
            [
                {
                    "批次": row["id"],
                    "知识库": row["kb_id"],
                    "模式": row["mode"],
                    "条数": row["samples"],
                    "综合分": (row.get("summary") or {}).get("overall_score"),
                    "时间": row["created_at"],
                }
                for row in runs
            ],
            use_container_width=True,
            hide_index=True,
        )

    st.divider()
    st.markdown("**用户反馈（答案质量）**")
    from src import feedback as feedback_store

    fb = feedback_store.summary()
    f1, f2, f3, f4 = st.columns(4)
    f1.metric("反馈总数", fb["total"])
    f2.metric("点赞", fb["good"])
    f3.metric("点踩", fb["bad"], f"差评率 {fb['bad_rate'] * 100:.0f}%")
    f4.metric("附正确答案", fb["corrected"], "可导出为评估用例")
    if fb["reasons"]:
        st.caption(
            "常见问题：" + " · ".join(f"{k} {v} 次" for k, v in fb["reasons"].items())
        )
    if st.button("把「点踩 + 正确答案」导出为评估数据集", key="adm_fb_export"):
        try:
            path = feedback_store.export_eval_dataset()
            flash("ok", f"已导出：{path.name}，评估数据集下拉框里选择它即可运行")
            st.rerun()
        except ValueError as exc:
            st.error(str(exc))
    recent_fb = feedback_store.list_recent(10)
    if recent_fb:
        st.dataframe(
            [
                {
                    "时间": datetime.fromtimestamp(item.get("ts", 0)).strftime("%m-%d %H:%M"),
                    "评价": "👍" if item.get("rating") == "good" else "👎",
                    "问题": str(item.get("question", ""))[:36],
                    "原因": "、".join(item.get("reasons") or []),
                    "库": item.get("kb_id", ""),
                }
                for item in recent_fb
            ],
            use_container_width=True,
            hide_index=True,
            height=220,
        )


# 管理后台的门面样式。全部选择器都以 .st-key-admin_shell 打头，
# 元素不在页面上时不产生任何影响，所以放在全局也不会污染工作台。
_ADMIN_CSS = (_STYLES_DIR / "admin.css").read_text(encoding="utf-8")


@st.dialog("管理后台", width="large")
def open_admin() -> None:
    me = auth.peek_user() or auth.SYSTEM
    role_label = auth.ROLE_LABEL.get(me.role, me.role)
    # 8 个分区各配一个两字短名：分段控件里放得下，也不会被折叠进「更多」。
    sections = [
        ("用户", "users", _admin_users),
        ("知识库", "kb", _admin_kb),
        ("Key", "keys", _admin_keys),
        ("日志", "logs", _admin_logs),
        ("任务", "jobs", _admin_jobs),
        ("模型", "models", _admin_models),
        ("监控", "monitor", _admin_monitor),
        ("评估", "eval", _admin_eval),
    ]
    with st.container(key="admin_shell"):
        st.html(_ADMIN_CSS)
        st.html(
            '<div class="adm-sub">'
            f'<span class="adm-pill">{html.escape(me.display)}</span>'
            + (
                ""
                if str(role_label) == me.display
                else f'<span class="adm-pill">{html.escape(str(role_label))}</span>'
            )
            + f'<span class="adm-pill">{html.escape(models.describe())}</span>'
            "</div>"
        )
        tabs = st.tabs([label for label, _, _ in sections])
        for (_, slug, render), tab in zip(sections, tabs):
            with tab, st.container(key=f"admcard_{slug}"):
                render(me)


# ---------------------------- 登录 ----------------------------
SESSION_PARAM = "s"


def _query_token() -> str:
    try:
        return str(st.query_params.get(SESSION_PARAM, "") or "")
    except Exception:
        return ""


def _drop_query_token() -> None:
    try:
        if SESSION_PARAM in st.query_params:
            del st.query_params[SESSION_PARAM]
    except Exception:
        pass


def render_login() -> None:
    """登录页。整页居中的一张卡片，不带工作台的任何东西。"""
    st.html(
        '''<style>
        /* 登录页只在含 login_page 容器时生效，不影响登录后的工作台 */
        div[data-testid="stMainBlockContainer"]:has(.st-key-login_page) {
            display: flex; align-items: center; justify-content: center;
            min-height: calc(100vh - 20px);
        }
        div.st-key-login_page {width: 340px; margin: 0 auto;}
        div[data-testid="stForm"] {border:1px solid #E7EAEE; border-radius:14px;
            padding:20px 20px 8px; background:#fff;}
        .login-head {text-align:center; padding:26px 0 14px;}
        .login-head .t {font-size:20px; font-weight:700; color:#1D2025; letter-spacing:.2px;}
        .login-head .s {font-size:12px; color:#8B919B; margin-top:6px;}
        .login-foot {text-align:center; font-size:11px; color:#A3A9B3; padding-top:10px;}
        </style>'''
    )
    with st.container(key="login_page"):
        st.html(
            '<div class="login-head"><div class="t">MyRAG AI</div>'
            '<div class="s">企业知识库平台 · 请登录后使用</div></div>'
        )
        remembered = auth.load_remembered_session()
        with st.form("login_form"):
            username = st.text_input(
                "用户名", value=remembered.get("username", ""), placeholder="admin"
            )
            password = st.text_input("密码", type="password", placeholder="••••••")
            remember = st.checkbox(
                "在此设备保持登录", value=True,
                help="只保存会话令牌，不保存密码；退出登录会立即清除。",
            )
            submitted = st.form_submit_button(
                "登录", type="primary", use_container_width=True
            )
        if submitted:
            try:
                user, token = auth.login(username, password, ip="local")
            except auth.AuthError as exc:
                st.error(str(exc))
            else:
                # 取消勾选时同时作废旧的本地令牌，仅保留用户名方便下次填写。
                old_token = remembered.get("token", "")
                if old_token and not remember:
                    auth.drop_session(old_token)
                auth.save_remembered_session(
                    token if remember else "", user.username
                )
                oplog.log("login", target=user.username, user=user, ip="local")
                st.query_params[SESSION_PARAM] = token
                auth.set_current_user(user)
                st.rerun()

        if auth.user_count() <= 1:
            st.html(
                '<div class="login-foot">首次使用：账号 admin，密码在 data/auth/initial_admin.txt</div>'
            )
        else:
            st.html('<div class="login-foot">账号由管理员在「管理后台 → 用户」中创建</div>')


def _warm_imports() -> None:
    """后台线程预热重型模块与模型。

    登录页先把界面交给用户；等用户输完账号密码点登录时，
    模块和模型多半已经在后台装好了，登录后工作台与首次提问都几乎无等待。
    embedding 每次提问都要用，默认预热；
    reranker 约 1GB 内存，由 PRELOAD_RERANKER 开关决定（默认关）。
    """
    import threading

    from src.config import PRELOAD_EMBEDDING, PRELOAD_RERANKER

    def _load():
        for name in (
            "src.vector_store",
            "src.retriever",
            "src.ingest",
            "src.rag",
            "src.models",
            "src.skills",
            "src.agent.loop",
        ):
            try:
                __import__(name)
            except Exception:
                return
        if PRELOAD_EMBEDDING:
            try:
                from src.vector_store import get_embedding_model

                get_embedding_model()
            except Exception:
                pass
        if PRELOAD_RERANKER:
            try:
                from src.retriever import get_reranker

                get_reranker()
            except Exception:
                pass

    threading.Thread(target=_load, name="warm-models", daemon=True).start()


def _gate() -> auth.User:
    """解析登录态。未登录时直接渲染登录页并中止本次渲染。"""
    user = auth.peek_user()
    if user is None:
        token = _query_token()
        if not token:
            # 「保持登录」：URL 没有令牌时，用本机保存的会话自动恢复。
            saved = auth.load_remembered_session()
            token = saved.get("token", "")
            if token:
                user = auth.resolve_session(token, renew=True)
                if user is not None:
                    auth.set_current_user(user)
                    st.query_params[SESSION_PARAM] = token
                else:
                    auth.clear_remembered_session()
                    token = ""
        if token and user is None:
            user = auth.resolve_session(token)
            if user is not None:
                auth.set_current_user(user)
            else:
                _drop_query_token()
    if user is None and AUTH_ENABLED:
        render_login()
        _warm_imports()
        st.stop()
    if user is None:
        # 单机模式（AUTH_ENABLED=false）：本机即管理员
        user = auth.SYSTEM
        auth.set_current_user(user)
    return user


current_user = _gate()

# ---------- 重型导入（登录后才加载，登录页不用等） ----------
from src import cache as qa_cache  # noqa: E402
from src import jobs  # noqa: E402
from src import models  # noqa: E402
from src import skills as skillstore  # noqa: E402
from src import chats as chatstore  # noqa: E402
from src import feedback as feedbackstore  # noqa: E402
from src import workflows as workflowstore  # noqa: E402
# stats 需要 chromadb（ingest 本来就要加载），性价比高，保持直接导入；
# preview 连带 pymupdf，只在打开预览弹窗时用，改成函数内按需导入。
from src import stats as statsmod  # noqa: E402


class _LazyModule:
    """按需导入的模块代理。

    ``src.rag`` 会连带 openai（约 0.9s），但首屏只是渲染工作台，根本用不到它；
    等真正提问/预览时再导入，首次着色能快一步。用法与真实模块完全一致。
    """

    __slots__ = ("_name", "_mod")

    def __init__(self, name: str) -> None:
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_mod", None)

    def __getattr__(self, attr: str):
        mod = object.__getattribute__(self, "_mod")
        if mod is None:
            import importlib

            mod = importlib.import_module(object.__getattribute__(self, "_name"))
            object.__setattr__(self, "_mod", mod)
        return getattr(mod, attr)


_rag = _LazyModule("src.rag")
from src.ingest import (  # noqa: E402
    ingest_uploaded_file,
    list_documents,
    delete_document,
    rebuild_index,
    reindex_document,
    stale_documents,
    current_fingerprint,
    orphan_chunks,
    purge_orphans,
    all_tags,
    document_ids_by_tags,
    set_document_tags,
)
from src.chunker import (  # noqa: E402
    STRATEGIES as CHUNK_STRATEGIES,
    current_strategy as current_chunk_strategy,
    set_strategy as set_chunk_strategy,
)
from src.vector_store import EmbeddingError, count_chunks  # noqa: E402
from src.retriever import reranker_status  # noqa: E402
from src.advanced_rag import MODE_LABELS as RAG_MODES, normalize_mode  # noqa: E402
# Agent 执行链连带 src.rag → openai（约 1.3s）；只在真正跑 Agent 时才需要，
# 首屏（看文档、读指标）不该为它等，改成按需导入。
_agent_loop = _LazyModule("src.agent.loop")
from src import versions as versionstore  # noqa: E402
from src import summaries as summarystore  # noqa: E402
from src import kg as kgstore  # noqa: E402
from src import ingest as ingeststore  # noqa: E402
from src import memory as memorystore  # noqa: E402
from src import api_usage as apiusage  # noqa: E402
from src import usage as usagestore  # noqa: E402
from src import rbac as rbacstore  # noqa: E402
from src import log_viewer as logviewer  # noqa: E402
from src import faithfulness as faithfulstore  # noqa: E402
from src import resilience as resilstore  # noqa: E402
from src import backup as backupstore  # noqa: E402
from src import db as dbmod  # noqa: E402
from src import migrations as migrationstore  # noqa: E402
from src import knowledge_ops as opsstore  # noqa: E402
from src import integrations as integ  # noqa: E402
from src import ecosystem as ecosys  # noqa: E402
from src import frontier as frontstore  # noqa: E402
from src.ecosystem import billing as ecbilling  # noqa: E402
from src.ecosystem import developer as ecdeveloper  # noqa: E402
from src.ecosystem import market as ecmarket  # noqa: E402
from src.ecosystem import tenant as ectenant  # noqa: E402

# ====================================================================
# 知识管理：版本 / 摘要 / 图谱 / 权限，集中在一个大对话框里
# ====================================================================
_KM_COLORS = {
    "文档": "#1d6fe0", "章": "#ff0000", "条": "#ef5a12", "章节": "#e0206f",
    "人物": "#e0559c", "组织": "#0aa6d8",
    "地点": "#00a97a", "产品": "#c99a00", "型号": "#e08420", "指标": "#4b3ce0",
    "概念": "#9b1cf0", "事件": "#d81fb0", "条款": "#9c8440",
}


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
        job = jobs.submit(kind, payload, kb_id=kb_id, user=current_user, title=title)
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


_KM_SUM_HEAD_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_KM_SUM_BOLD_HEAD_RE = re.compile(r"^\s*\*\*(.{2,24}?)\*\*\s*$")
_KM_SUM_ITEM_RE = re.compile(r"^\s*(?:[-*+•·]|(\d{1,2})[.)、])\s+(.+)$")
_KM_SUM_SKIP_HEADS = {"关键词", "关键字"}
# 目录、备注这类小节默认折叠：摘要是拿来「看结论」的，细节按需展开，
# 不折叠的话光章节目录就能把正文推出去两屏。
_KM_SUM_FOLD_HEADS = {"章节目录", "文档结构", "目录", "其他说明", "备注"}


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


def _km_graph(kb_id: str) -> None:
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
                    user=current_user, title="本地构建知识图谱",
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


def nebula_view(kb_id: str, kb_name: str) -> None:
    """沉浸式星云视图：一条工具栏 + 一张铺满剩余视口的大画布。

    旧版把指标卡、说明、操作区、搜索框、结论、清单全堆在画布上方，
    720px 的画布在 842px 窗口里只能露出半张图。现在只在顶部留一行工具栏，
    其余信息收进「更多」弹层，画布高度按视口计算，打开即见全图、不产生整页滚动。
    """
    try:
        data = kgstore.get_graph(kb_id)
    except (ValueError, KeyError) as exc:
        st.warning(f"无法读取图谱：{exc}")
        return
    graph = data["stats"]
    entities, relations = data["entities"], data["relations"]
    # 图谱只从用户上传的文档生成：空库时既不允许构建，也不展示历史残留。
    has_docs = bool(ingeststore.list_documents(kb_id))
    try:
        stale = ingeststore.stale_documents()
    except Exception:
        stale = []

    with st.container(key="nebula_head"):
        head = st.columns([0.34, 1.86, 0.6, 0.66], vertical_alignment="center")
    with head[0]:
        if st.button(
            "", key="nebula_back", icon=":material/arrow_back:",
            type="tertiary", help="返回知识库",
        ):
            st.session_state.workspace_view = ""
            dialog_rerun()
    with head[1]:
        meta = (
            f"{kb_name} · {graph['entities']} 实体 · {graph['relations']} 关系 · "
            f"{graph['documents']} 份文档"
        )
        st.html(
            '<div class="nb-head"><span class="nb-title">星云知识图谱</span>'
            f'<span class="nb-meta">{html.escape(meta)}</span></div>'
        )

    allow_remote = False
    with head[2]:
        with st.popover("更多", icon=":material/more_horiz:", use_container_width=True):
            st.caption(
                "图谱只在你主动构建或导入时更新。画布在浏览器本地绘制，"
                "不会把图谱或原文发送到外部服务。"
            )
            if stale and graph["entities"]:
                st.caption(
                    f"有 {len(stale)} 份文档的索引待重建；构建时会直接读取上传的原文件解析。"
                )
            term = st.text_input(
                "查找实体", key="nebula_search",
                placeholder="名称或描述关键词",
                label_visibility="visible",
            )
            if term:
                found = kgstore.search(kb_id, term)
                if found:
                    st.caption(f"命中 {len(found)} 个实体 · 按提及次数排序")
                    st.dataframe(
                        [{"实体": item["name"], "类型": item["type"],
                          "提及": item["mentions"]} for item in found[:20]],
                        hide_index=True, use_container_width=True, height=160,
                    )
                else:
                    st.caption("没有匹配的实体。")
            st.divider()
            allow_remote = _graph_source_panel(kb_id, "nebula", dialog_rerun, inline=True)

            if entities:
                st.divider()
                with st.expander("实体与关系清单", expanded=False):
                    st.dataframe(
                        [{"实体": item["name"], "类型": item["type"],
                          "提及": item["mentions"],
                          "来源文档": len(item.get("documents") or [])}
                         for item in entities[:60]],
                        hide_index=True, use_container_width=True, height=220,
                    )
                    if relations:
                        st.dataframe(
                            [{"起点": item["source"], "关系": item["type"],
                              "终点": item["target"]} for item in relations[:100]],
                            hide_index=True, use_container_width=True, height=220,
                        )
            st.divider()
            if st.button(
                "清空图谱", key="nebula_clear", use_container_width=True,
                icon=":material/delete_sweep:",
                help="仅清空图谱数据，不影响文档与向量索引",
            ):
                kgstore.clear(kb_id)
                flash("ok", "图谱已清空")
                dialog_rerun()

    with head[3]:
        with st.container(key="nebula_actions"):
            if st.button(
                "构建图谱", key="nebula_build", use_container_width=True,
                type="primary", icon=":material/auto_graph:",
                disabled=not has_docs,
                help="从你上传的文档标题与章节在本地生成图谱；未上传文档时不可构建",
            ):
                if JOBS_ENABLED:
                    job = jobs.submit(
                        "build_graph", {"allow_remote": allow_remote}, kb_id=kb_id,
                        user=current_user, title="本地构建星云知识图谱",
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
                dialog_rerun()

    if not entities:
        if has_docs:
            st.info(
                "图谱还是空的。点右上「构建图谱」从你上传的文档标题与章节生成图谱，"
                "也可以在「更多 › 数据来源与隐私」里导入自己的 JSON。"
            )
        else:
            st.info(
                "图谱还是空的：图谱只从你上传的文档生成。当前知识库还没有文档，"
                "请先上传文档，再点右上「构建图谱」。"
            )
        return
    if not has_docs:
        st.caption("当前库没有上传文档，下方图谱来自你主动导入的 JSON。")

    render_nebula(entities, relations, kb_name, fill=True)


def _km_permissions(kb_id: str) -> None:
    info = access.summary(kb_id)
    level = access.level_of(current_user, kb_id)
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
    if not access.can_manage(current_user, kb_id):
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
        oplog.log("kb_visibility", target=kb_id, user=current_user, kb_id=kb_id,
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
        access.grant(kb_id, target, level_choice, by=current_user)
        oplog.log("kb_grant", target=kb_id, user=current_user, kb_id=kb_id,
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
            access.revoke(kb_id, revoke, by=current_user)
            oplog.log("kb_revoke", target=kb_id, user=current_user, kb_id=kb_id,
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
        _km_graph(kb_id)
    with tabs[4]:
        _km_permissions(kb_id)


# ====================================================================
# 智能运营：缺口 / 冲突 / 过期 / 重复 / 质量 / 反馈 / 自动更新
# ====================================================================


def _ops_badge(level: str) -> str:
    return {
        "high": "🔴 高",
        "medium": "🟠 中",
        "low": "🟡 低",
    }.get(level, level)


def _ops_overview(kb_id: str) -> None:
    report = opsstore.report(kb_id)
    counts = report["counts"]

    grade = str(report.get("grade") or "—")
    health = max(0.0, min(100.0, float(report.get("health") or 0)))
    # 健康度是这一页的总开关，单独做成一张横贯卡片：数字、进度、口径说明在一起，
    # 比「一个 metric + 一条裸进度条 + 一行 caption」更容易读懂。
    st.html(
        '<div class="ops-health">'
        '<div class="ops-health-head">'
        '<span class="ops-health-label">知识健康度</span>'
        f'<b class="ops-health-value">{health:.0f}</b>'
        f'<span class="ops-health-grade">等级 {html.escape(grade)}</span>'
        "</div>"
        f'<div class="ops-health-bar"><i style="width:{health:.1f}%"></i></div>'
        '<div class="ops-health-note">'
        "健康度 = 100 减去问题扣分：索引缺失与冲突最伤信任，缺口影响可用性，"
        "重复只是浪费存储和注意力。它不是精确指标，是「这一周该先干什么」的排序依据。"
        "</div></div>"
    )

    _ws_stats([
        {"label": "知识缺口", "value": counts["gaps"],
         "note": "按覆盖率与反馈排序" if counts["gaps"] else "未发现明显缺口",
         "tone": "warn" if counts["gaps"] else ""},
        {"label": "数值冲突", "value": counts["conflicts"],
         "note": f"其中高严重度 {counts['conflicts_high']} 处"},
        {"label": "过期 / 待复核", "value": counts["stale"],
         "note": f"建议优先处理 {counts['stale_high']} 份"},
        {"label": "重复文档", "value": counts["duplicate_documents"],
         "note": "内容哈希已拦住完全相同的文件"},
        {"label": "平均质量分", "value": counts["quality_average"],
         "note": "六个维度加权"},
        {"label": "差评率", "value": f"{counts['bad_rate']:.0%}",
         "note": "问答反馈中点的踩"},
        {"label": "待补问答", "value": counts["drafts"],
         "note": "用户提供了正确答案"},
        {"label": "文档总数", "value": counts["documents"],
         "note": "当前知识库"},
    ], cols=4)

    st.markdown("#### 建议动作")
    if not report["actions"]:
        _ws_empty("没有发现需要立即处理的问题，索引、冲突与缺口都在可控范围内。")
    else:
        st.caption("按影响排序：先修索引与冲突，再看缺口，重复与质量放在最后。")
        cards = []
        for index, action in enumerate(report["actions"], start=1):
            priority = int(action.get("priority") or 3)
            cards.append(
                '<div class="ops-action">'
                f'<span class="ops-pill p{min(3, max(1, priority))}">P{priority}</span>'
                '<div class="ops-action-body">'
                f'<div class="ops-action-title">{index}. {html.escape(str(action["title"]))}</div>'
                f'<div class="ops-action-detail">{html.escape(str(action["detail"]))}</div>'
                "</div></div>"
            )
        st.html('<div class="ops-actions">' + "".join(cards) + "</div>")

    foot1, foot2 = st.columns([3, 1], vertical_alignment="center")
    foot1.caption(f"数据生成于 {report['generated_at']} · 内容变更后会自动重算")
    if foot2.button("重新分析", key="ops_refresh"):
        opsstore.invalidate(kb_id)
        st.rerun()


def _ops_gaps(kb_id: str) -> None:
    result = opsstore.gap_analysis(kb_id)
    stats = result["stats"]
    if result.get("index_empty"):
        st.warning(result.get("message") or "向量索引为空，先重建索引再看缺口。")
        return
    st.caption(
        f"扫描了 {stats['scanned_questions']} 个问过的题目："
        f"{stats['gap_questions']} 个答得不好 · {stats['zero_hit']} 次检索 0 命中 · "
        f"{stats['bad_feedback']} 次点踩。缺口按「术语覆盖率 + 反馈信号」排序。"
    )
    if not result["gaps"]:
        st.success(
            "没有发现明显缺口。这个判断依赖真实提问记录：多问几句、"
            "或在问答里点几次踩，缺口的排序会更有意义。"
        )
        return

    for gap in result["gaps"]:
        title = f"{gap['topic']} · 覆盖率 {gap['coverage']:.0%} · 影响 {gap['asked']} 次提问"
        with st.expander(title, expanded=gap is result["gaps"][0]):
            st.progress(min(1.0, gap["severity"]))
            st.markdown(f"**典型问法**：{html.escape(gap['question'])}")
            if len(gap["variants"]) > 1:
                st.caption("其他问法：" + " ｜ ".join(gap["variants"][1:]))
            if gap.get("whole_missing"):
                st.caption("整句都没有在正文里出现过 —— 库里没有这个主题的记录。")
            elif gap["missing"]:
                st.markdown(
                    "**库中缺失的表述**："
                    + "、".join(f"`{html.escape(term)}`" for term in gap["missing"])
                )
            st.markdown("**判断依据**：" + "；".join(gap["reasons"]))
            st.info(gap["suggestion"])


def _ops_conflicts(kb_id: str) -> None:
    sub = st.tabs(["数值冲突", "过期知识"])
    with sub[0]:
        result = opsstore.conflicts(kb_id)
        stats = result["stats"]
        st.caption(
            f"从 {stats['documents']} 份文档里抽出 {stats['claims']} 条「属性 = 数值 + 单位」断言，"
            f"归并成 {stats['attributes']} 个属性后比对，发现 {stats['conflicts']} 处不一致。"
            "工具只摆事实，不判断哪个数值对：那需要权威来源和时间上下文。"
        )
        if not result["conflicts"]:
            st.success("没有发现同一属性给出不同数值的情况。")
        for row in result["conflicts"]:
            with st.expander(
                f"{_ops_badge(row['severity'])} · {row['attribute']}（{row['unit']}）",
                expanded=row is result["conflicts"][0],
            ):
                if row["aliases"]:
                    st.caption("相关表述：" + "、".join(row["aliases"]))
                for value in row["values"]:
                    st.markdown(
                        f"**{value['value']} {row['unit']}** —— "
                        + "、".join(html.escape(name) for name in value["documents"])
                    )
                    for quote in value["quotes"]:
                        st.caption("原文：" + quote)
                st.info(row["suggestion"])
    with sub[1]:
        _ops_stale(kb_id)


def _ops_stale(kb_id: str) -> None:
    result = opsstore.stale_documents(kb_id)
    stats = result["stats"]
    st.caption(
        f"按 {stats['days']} 天未更新为基准，结合正文有效期、标题年份、"
        "「暂行/试行」表述与用户「内容过时」反馈打分。共 "
        f"{stats['stale']} 份待复核，其中 {stats['high']} 份建议优先处理。"
    )
    if not result["stale"]:
        st.success("没有发现明显过期的文档。")
    for row in result["stale"]:
        with st.expander(
            f"{_ops_badge(row['level'])} · {row['name']}（{row['score']:.0%}）",
            expanded=row["level"] == "high",
        ):
            st.progress(min(1.0, row["score"]))
            st.caption(
                f"导入于 {row['indexed_at']}"
                + (f" · 已 {row['age_days']} 天" if row["age_days"] is not None else "")
                + f" · {row['chunks']} 个片段"
            )
            for reason in row["reasons"]:
                st.markdown(f"- {reason}")
            st.info(row["suggestion"])


def _ops_duplicates(kb_id: str) -> None:
    result = opsstore.duplicates(kb_id)
    st.caption(
        f"文档级用正文 3-gram 相似度（阈值 {result['stats']['threshold']:.0%}），"
        "并额外看「包含度」——改个模板、加一节附则的同一份文件，Jaccard 会偏低但包含度接近 100%。"
        "完全相同的文件在入库阶段就被内容哈希拦住了，所以这里抓的是近似重复。"
    )
    if result["documents"]:
        st.markdown("**重复文档**")
        for row in result["documents"]:
            with st.expander(
                f"{row['similarity']:.0%} · 《{row['a']['name']}》 ≈ 《{row['b']['name']}》",
                expanded=row is result["documents"][0],
            ):
                st.caption(
                    f"Jaccard {row['jaccard']:.0%} · 包含度 {row['containment']:.0%}"
                    + (" · 内容完全相同" if row["same_content"] else "")
                )
                st.info(row["suggestion"])
                confirm = st.checkbox(
                    f"我确认删除《{row['b']['name']}》",
                    key=f"ops_dup_ok_{row['b']['document_id']}",
                )
                if st.button(
                    "删除这份重复文档",
                    key=f"ops_dup_del_{row['b']['document_id']}",
                    disabled=not confirm,
                    use_container_width=True,
                ):
                    try:
                        done = opsstore.remove_duplicate(
                            kb_id, row["b"]["document_id"], dry_run=False
                        )
                        opsstore.invalidate(kb_id)
                        oplog.log(
                            "ops_dedup_delete",
                            target=done.get("name", ""),
                            user=current_user,
                            kb_id=kb_id,
                            detail="界面确认删除重复文档",
                        )
                        flash("ok", f"已删除重复文档《{done.get('name', '')}》")
                        st.rerun()
                    except Exception as exc:
                        st.error(f"删除失败：{exc}")
    if result["chunks"]:
        st.markdown("**重复片段**")
        for row in result["chunks"][:10]:
            st.markdown(
                f"- {'完全重复' if row['kind'] == 'exact' else '内容近似'} ×{row['count']}"
                f"（{'、'.join(html.escape(name) for name in row['documents'])}）"
            )
            st.caption(row["text"])
    if not result["documents"] and not result["chunks"]:
        st.success("没有发现重复内容。")


def _ops_quality(kb_id: str) -> None:
    result = opsstore.quality_scores(kb_id)
    stats = result["stats"]
    cols = st.columns(5)
    cols[0].metric("平均分", stats["average"], help=f"等级 {stats['grade']}")
    for index, grade in enumerate("ABCD"):
        cols[index + 1].metric(f"{grade} 级", stats["by_grade"].get(grade, 0))
    st.caption(
        "六个维度全部来自已有事实：完整性（字符量/片段数）、结构（章节与页码）、"
        "可检索性（片段长度是否落在切片目标的合理区间）、新鲜度、丰富度（标签/摘要/图表）、"
        "可信度（被引用后的好评率）。分数低不代表文档没价值，只代表「以现在的形态不好用」。"
    )
    for row in result["documents"]:
        mark = " · ⚠ 索引缺失" if row.get("index_missing") else ""
        with st.expander(f"{row['grade']} · {row['score']:.1f} 分 · {row['name']}{mark}"):
            st.progress(min(1.0, row["score"] / 100))
            st.caption(f"{row['chars']} 字 · {row['chunks']} 片 · 导入于 {row['indexed_at']}")
            for key, dim in row["dimensions"].items():
                st.markdown(
                    f"- **{dim['label']}** {dim['score']} 分 · {dim['note']}"
                    + ("  ← 短板" if key == row["weakest"] else "")
                )
            st.info(row["advice"])


def _ops_feedback(kb_id: str) -> None:
    result = opsstore.feedback_insights(kb_id)
    stats = result["stats"]
    st.caption(
        f"共 {stats['total']} 条反馈：好评 {stats['good']} · 差评 {stats['bad']}"
        f"（差评率 {stats['bad_rate']:.0%}）· 其中 {stats['drafts']} 条附了正确答案。"
    )
    if stats["total"] == 0:
        st.info("还没有反馈。问答时点一下 👍 / 👎，这里才会积累出可执行结论。")

    if stats["reasons"]:
        st.markdown(
            "**差评原因分布**："
            + " · ".join(f"{reason} {count}" for reason, count in stats["reasons"].items())
        )

    if result["topics"]:
        st.markdown("**问题聚类**")
        for topic in result["topics"]:
            with st.expander(f"{topic['topic']} · {topic['count']} 条"):
                for example in topic["examples"]:
                    st.markdown(f"- {html.escape(example)}")
                if topic["sources"]:
                    st.caption("涉及文档：" + "、".join(topic["sources"]))
                st.info("建议：" + topic["action"])

    if result["documents"]:
        st.markdown("**文档口碑**")
        for doc in result["documents"][:8]:
            st.markdown(
                f"- {html.escape(doc['name'])}：好评 {doc['good']} · 差评 {doc['bad']}"
            )

    if result["drafts"]:
        st.markdown("**可以入库的补充知识**")
        for draft in result["drafts"][:5]:
            st.markdown(f"- **{html.escape(draft['question'])}**")
            st.caption(draft["answer"])
        if st.button("整理成《问答补充》放进投放目录", key="ops_draft_make",
                     use_container_width=True):
            try:
                made = opsstore.draft_from_feedback(kb_id, dry_run=False)
                flash("ok", f"已生成 {made['name']}，到「自动更新」里同步入库")
                st.rerun()
            except Exception as exc:
                st.error(str(exc))


def _ops_inbox(kb_id: str) -> None:
    plan = opsstore.scan_inbox(kb_id)
    st.caption(
        "把新版本文件放进投放目录，点一次同步就走标准导入流程："
        "去重、版本快照、缓存失效、摘要排队全部与手动上传一致，成功后文件移入 .done/。"
        "这是「知识自动更新」的落点 —— 目录对接到共享盘或定时任务即可无人值守。"
    )
    st.code(plan["inbox"], language=None)

    cols = st.columns(3)
    cols[0].metric("待新增", len(plan["new"]))
    cols[1].metric("待更新", len(plan["changed"]))
    cols[2].metric("已一致", len(plan["same"]))

    for label, items in (("新增", plan["new"]), ("内容变更", plan["changed"])):
        if items:
            st.markdown(f"**{label}**")
            for item in items[:12]:
                st.markdown(
                    f"- {html.escape(item['name'])} · {human_size(item['size_bytes'])}"
                    f" · {item['modified']}"
                )
    if plan["same"]:
        st.caption("内容未变（不会重复向量化）：" + "、".join(x["name"] for x in plan["same"][:8]))

    if plan["pending"] == 0:
        st.success("投放目录里没有需要同步的文件。")
        return
    if st.button(f"同步 {plan['pending']} 个文件", key="ops_sync_run",
                 type="primary", use_container_width=True):
        with st.spinner("正在解析并重建索引…"):
            report = opsstore.sync_inbox(kb_id, dry_run=False)
        opsstore.invalidate(kb_id)
        for item in report["applied"]:
            st.markdown(f"- ✅ {item['name']}（{item['status']}）{item['message']}")
        for item in report["failed"]:
            st.error(f"{item['name']}：{item['error']}")
        if report["applied"]:
            flash("ok", f"已同步 {len(report['applied'])} 个文件")
            oplog.log("ops_sync", target=f"{len(report['applied'])} 个文件",
                      user=current_user, kb_id=kb_id, detail="界面同步投放目录")
            st.rerun()


@st.dialog("智能运营", width="large")
def knowledge_ops_dialog(kb_id: str, kb_name: str) -> None:
    """把「用户问了什么」和「库里写了什么」对上账。"""
    st.caption(
        f"当前知识库：**{kb_name}** · 七项运营能力全部基于已有事实，默认零 token"
    )
    state = opsstore.index_state(kb_id)
    if state["index_empty"]:
        st.warning(
            f"登记表里有 {state['documents']} 份文档（{state['registry_chunks']} 个片段），"
            "但向量库里检索不到内容 —— 缺口、冲突、质量分会全部失真。"
            "请先在「检索与索引设置」里重建索引。"
        )
    tabs = st.tabs(
        ["运营总览", "知识缺口", "冲突与过期", "重复清理", "质量评分", "反馈优化", "自动更新"]
    )
    with tabs[0]:
        _ops_overview(kb_id)
    with tabs[1]:
        _ops_gaps(kb_id)
    with tabs[2]:
        _ops_conflicts(kb_id)
    with tabs[3]:
        _ops_duplicates(kb_id)
    with tabs[4]:
        _ops_quality(kb_id)
    with tabs[5]:
        _ops_feedback(kb_id)
    with tabs[6]:
        _ops_inbox(kb_id)


# ====================================================================
# AI 能力中心：长期记忆 / 多模型路由 / 工具调用 / 工作流可视化 / 对话导出
# ====================================================================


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
                    oplog.log("memory_add", target=m_text[:60], user=current_user, kb_id=kb_id)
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
                oplog.log("memory_delete", target=item["content"][:60], user=current_user, kb_id=kb_id)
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
                          user=current_user)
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
                oplog.log("model_compare", target=f"{ma} vs {mb}", user=current_user)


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
        _ai_memory_panel(current_user.id, kb_id)
    with tabs[1]:
        _ai_models_panel()
    with tabs[2]:
        _ai_tools_panel()
    with tabs[3]:
        _ai_workflow_panel(kb_id)
    with tabs[4]:
        _ai_history_panel(current_user.id, kb_id)


# ====================================================================
# 产品化：用户角色 / API Key / 调用统计 / 用量配额 / 日志监控
# ====================================================================
def _sys_roles_panel(me) -> None:
    """功能级 RBAC：查看/编辑每个角色的能力点。"""
    summary = rbacstore.summary()
    _ws_lead(
        "角色与功能权限",
        "数据权限（谁能看哪些知识库）在「管理后台 → 知识库权限」；这里管谁能进哪个模块。",
    )
    _ws_chips([
        ("功能级 RBAC", "已开启" if summary["enabled"] else "未开启（仅管理员可进管理类模块）"),
        ("角色", f"{len(summary['roles'])} 个"),
        ("能力点", f"{len(summary['caps'])} 项"),
        ("总开关", ".env 的 RBAC_ENABLED"),
    ])
    roles = summary["roles"]
    cap_labels = {c["id"]: c["label"] for c in summary["caps"]}
    for role, info in roles.items():
        # 「访客 · 访客」这种重复标题没必要——两个名字一样时只留一个
        role_label = auth.ROLE_LABEL.get(role, role)
        shown = info["label"] if info["label"] == role_label else f"{info['label']} · {role_label}"
        with st.expander(
            f"{shown} — 已授权 {len(info['caps'])}/{len(cap_labels)} 项",
            expanded=(role == auth.ROLE_GUEST),
        ):
            current = set(info["caps"])
            picked = st.multiselect(
                "授权的能力",
                options=list(cap_labels),
                default=[c for c in cap_labels if c in current],
                format_func=lambda c: cap_labels.get(c, c),
                key=f"rbac_caps_{role}",
                disabled=not me.is_admin,
            )
            if me.is_admin:
                save, _pad = st.columns([1, 4], vertical_alignment="center")
                if save.button("保存", key=f"rbac_save_{role}", type="primary"):
                    rbacstore.set_role_caps(role, picked)
                    oplog.log("role_update", target=role, user=me)
                    flash("ok", f"已更新「{auth.ROLE_LABEL.get(role, role)}」的能力")
                    st.rerun()
    if me.is_admin and st.button("恢复默认角色能力", key="rbac_reset"):
        rbacstore.reset()
        flash("ok", "已恢复默认角色能力")
        st.rerun()


def _sys_keys_panel(me) -> None:
    """API Key：过期 / 轮转 / 用量，补齐管理后台 tab 的缺口。"""
    keys = api_keys.list_keys(me, include_revoked=True)
    active = sum(1 for k in keys if not k.get("revoked") and not api_keys._expired(k))
    _ws_lead("API Key 生命周期", "新建与吊销在「管理后台 → API Key」；这里补过期、轮转与调用明细")
    _ws_stats(
        [
            {"label": "Key 总数", "value": len(keys), "note": f"有效 {active} 个"},
            {"label": "已吊销", "value": sum(1 for k in keys if k.get("revoked")), "note": "不可恢复"},
            {"label": "已过期",
             "value": sum(1 for k in keys if not k.get("revoked") and api_keys._expired(k)),
             "note": "需要轮转"},
            {"label": "累计调用",
             "value": sum(int(k.get("calls") or 0) for k in keys), "note": "所有 Key 合计"},
        ],
        cols=4,
    )
    if not keys:
        _ws_empty("还没有 API Key。到「管理后台 → API Key」创建第一个。")
        return
    for key in keys[:30]:
        expired = api_keys._expired(key)
        state = "已吊销" if key.get("revoked") else ("已过期" if expired else "有效")
        with st.expander(f"{key['name']} · {key.get('preview', '')} · {state}"):
            _ws_stats(
                [
                    {"label": "累计调用", "value": key.get("calls", 0), "note": "创建至今"},
                    {"label": "创建", "value": str(key.get("created_at", ""))[:10], "small": True},
                    {"label": "过期", "value": key.get("expires_at") or "永不过期", "small": True},
                ],
                cols=3,
            )
            if not (me.is_admin or key.get("user_id") == me.id):
                st.caption("只能管理自己的 Key。")
                continue
            # 新过期日期
            new_expiry = st.text_input(
                "过期日期（YYYY-MM-DD，留空=永不过期）",
                value=key.get("expires_at", ""),
                key=f"kexp_{key['id']}",
            )
            if st.button("保存过期日期", key=f"kexpsave_{key['id']}"):
                try:
                    api_keys.extend_expiry(key["id"], new_expiry.strip(), me)
                    oplog.log("key_update", target=key["id"], user=me)
                    flash("ok", "过期日期已更新")
                    st.rerun()
                except ValueError as exc:
                    flash("error", str(exc))
            if not key.get("revoked"):
                if st.button("🔄 轮转（旧 Key 立即失效）", key=f"krotate_{key['id']}"):
                    _, plaintext = api_keys.rotate(key["id"], me)
                    oplog.log("key_rotate", target=key["id"], user=me)
                    st.code(plaintext, language="text")
                    st.warning("请把新 Key 复制保存好——它只显示这一次。")
                    st.rerun()
                # 用量明细
                hours = st.select_slider(
                    "统计时间窗", options=[24, 72, 168, 720],
                    value=168, format_func=lambda h: f"{h // 24} 天",
                    key=f"kusageh_{key['id']}",
                )
                usage_info = api_keys.usage_for_key(key["id"], hours=hours)
                st.caption(
                    f"近 {hours // 24} 天调用 {usage_info['requests']} 次 · "
                    f"状态分布 {usage_info['by_status']} · "
                    f"热门端点 {list(usage_info['by_endpoint'].items())[:5]}"
                )


def _sys_api_stats_panel() -> None:
    """HTTP 调用统计：endpoint / status / 延迟 / 趋势。"""
    _ws_lead("HTTP API 调用统计", "每个请求一条流水（含 401/403/429/500），与 LLM 调用监控是两个维度")
    hours = st.select_slider(
        "统计范围", options=[1, 6, 24, 72, 168], value=24,
        format_func=lambda h: f"近 {h} 小时", key="sys_api_hours",
    )
    stats = apiusage.stats(hours=hours)
    _ws_stats(
        [
            {"label": "请求总数", "value": stats["total"], "note": f"近 {hours} 小时"},
            {"label": "错误率", "value": f"{stats['error_rate'] * 100:.1f}%",
             "note": "含 4xx/5xx",
             "tone": "warn" if stats["error_rate"] >= 0.05 else "ok"},
            {"label": "P50 延迟", "value": f"{stats['p50_ms']} ms", "note": "中位数"},
            {"label": "P95 延迟", "value": f"{stats['p95_ms']} ms", "note": "长尾"},
        ],
        cols=4,
    )
    if stats["hourly"]:
        st.bar_chart(stats["hourly"])
    tabs = st.tabs(["按端点", "按用户", "按 Key", "状态码", "最近请求"])
    with tabs[0]:
        _ws_table(
            ["端点", "请求", "错误", "平均ms", "峰值ms"],
            [
                [k, v["calls"], v["errors"], v["avg_ms"], v["max_ms"]]
                for k, v in stats["by_endpoint"].items()
            ],
            num_cols=(1, 2, 3, 4),
        )
    with tabs[1]:
        _ws_table(
            ["用户", "请求", "错误"],
            [[k, v["calls"], v["errors"]] for k, v in stats["by_user"].items()],
            num_cols=(1, 2),
        )
    with tabs[2]:
        _ws_table(
            ["Key", "请求", "错误"],
            [[k or "（会话/无 Key）", v["calls"], v["errors"]] for k, v in stats["by_key"].items()],
            num_cols=(1, 2),
        )
    with tabs[3]:
        _ws_table(
            ["状态码", "次数"],
            [[k, v] for k, v in stats["by_status"].items()],
            num_cols=(1,),
        )
    with tabs[4]:
        rows = apiusage.recent(80)
        _ws_table(
            ["时间", "方法", "端点", "状态", "耗时ms", "用户"],
            [
                [r.get("ts", ""), r.get("method", ""), r.get("endpoint", ""),
                 r.get("status", ""), r.get("latency_ms", ""), r.get("username", "")]
                for r in rows
            ],
            num_cols=(3, 4),
        )
    if st.button("清理 30 天前的调用流水", key="sys_api_prune"):
        deleted = apiusage.prune()
        flash("ok", f"已清理 {deleted} 条过期流水")


def _sys_usage_panel(me) -> None:
    """按用户使用量 + 配额。普通用户看自己，管理员可设配额。"""
    _ws_lead("用户使用量与配额", "请求/Token/费用按周期汇总；配额硬限制由 .env 的 QUOTA_ENFORCE 控制")
    period = st.selectbox(
        "统计周期", options=["today", "week", "month", "quarter", "all"],
        format_func=lambda p: {"today": "今天", "week": "本周", "month": "本月",
                                "quarter": "本季度", "all": "全部"}[p],
        key="sys_usage_period",
    )
    only = "" if me.is_admin else me.id
    overview = usagestore.overview(period)
    _ws_stats(
        [
            {"label": "活跃用户", "value": overview["users"], "note": "有调用记录的用户"},
            {"label": "API 请求", "value": overview["api_requests"], "note": "HTTP 入站"},
            {"label": "Token", "value": overview["tokens"], "note": "LLM 进出合计"},
            {"label": "估算费用", "value": f"¥{overview['cost']:.2f}",
             "note": "按模型单价折算"},
        ],
        cols=4,
    )
    if overview["warnings"]:
        st.warning(f"有 {len(overview['warnings'])} 位用户超出配额：" +
                   "、".join(w["username"] for w in overview["warnings"][:5]))
    _ws_chips([
        ("配额硬限制", "开启" if overview["enforced"] else "关闭（超额仅告警）"),
        ("周期", period),
    ])
    rows = usagestore.by_user(period, user_id=only)
    st.html('<div class="ws-sub">按用户明细</div>')
    _ws_table(
        ["用户", "角色", "API请求", "LLM调用", "Token", "费用"],
        [
            [r["username"], r.get("role", ""), r["api_requests"], r["llm_calls"],
             r["tokens"], f"¥{r['cost']:.2f}"]
            for r in rows
        ],
        num_cols=(2, 3, 4, 5),
    )
    if me.is_admin:
        with st.container(key="ws_form_sys_quota"):
            st.html('<div class="ws-sub">设置用户配额（0 = 不限）</div>')
            users = auth.list_users()
            pick = st.selectbox(
                "用户", options=[u.id for u in users],
                format_func=lambda uid: next(
                    (u.display for u in users if u.id == uid), uid
                ),
                key="sys_quota_user",
            )
            quota = usagestore.get_quota(pick)
            status = usagestore.quota_status(pick, period)
            st.caption("当前用量：" + " · ".join(
                f"{c['name']} {c['used']}/{c['limit'] or '∞'}" for c in status["checks"]
            ))
            col1, col2, col3 = st.columns(3)
            req = col1.number_input("请求数上限", 0, 10_000_000, quota["requests_limit"], key="sys_q_req")
            tok = col2.number_input("Token 上限", 0, 10_000_000_000, quota["tokens_limit"], key="sys_q_tok")
            cost = col3.number_input("费用上限（元）", 0.0, 1_000_000.0, float(quota["cost_limit"]), key="sys_q_cost")
            enabled = st.checkbox("启用该配额", value=quota["enabled"], key="sys_q_enabled")
            if st.button("保存配额", key="sys_q_save", type="primary"):
                usagestore.set_quota(
                    pick, requests_limit=req, tokens_limit=tok, cost_limit=cost, enabled=enabled
                )
                oplog.log("quota_set", target=pick, user=me)
                flash("ok", "配额已保存")
                st.rerun()


def _sys_logs_panel() -> None:
    """系统运行日志：按文件/级别/关键字筛选。"""
    st.markdown("##### 系统日志")
    st.caption("读取 logging_setup 写入的 app / error / query / llm 日志（含轮转历史）。")
    file_info = logviewer.files()
    picks = list(file_info)
    log = st.selectbox(
        "日志文件", options=picks,
        format_func=lambda n: f"{n}.log · {file_info[n]['count']} 个文件 · {file_info[n]['bytes'] // 1024} KB",
        key="sys_log_file",
    )
    col1, col2, col3 = st.columns([1, 1.4, 0.6])
    level = col1.selectbox(
        "最低级别", options=["", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        format_func=lambda x: x or "全部", key="sys_log_level",
    )
    keyword = col2.text_input("关键字过滤（正文）", key="sys_log_kw")
    limit = col3.number_input("最多", 50, 2000, 300, key="sys_log_limit")
    counts = logviewer.level_summary(log)
    st.caption("级别分布：" + " · ".join(f"{k} {v}" for k, v in counts.items() if v))
    lines = logviewer.read(log, level=level, keyword=keyword, limit=int(limit))
    if not lines:
        st.info("没有匹配的日志行。")
    else:
        st.code(
            "\n".join(f"{r['ts']} {r['level']:<8} [{r['logger']}] {r['message']}" for r in lines),
            language="text",
        )
    st.caption("提示：日志写入路径与轮转策略在 .env 的 LOG_LEVEL / LOG_MAX_BYTES / LOG_BACKUPS。")


# ====================================================================
# 企业集成：企业微信 / 钉钉 / 飞书 / 邮件 / 数据库 / 业务系统 / 内部系统 / MCP
# ====================================================================

_INTEG_TABS = [
    ("wecom", "企业微信"),
    ("dingtalk", "钉钉"),
    ("feishu", "飞书"),
    ("email", "邮件接入"),
    ("database", "数据库"),
    ("rest", "业务系统"),
    ("internal", "内部系统"),
    ("mcp", "MCP"),
]

_INTEG_FIELDS = {
    "wecom": ["webhook", "token", "aes_key", "kb_id"],
    "dingtalk": ["webhook", "secret", "app_secret", "kb_id", "verify_mode"],
    "feishu": ["webhook", "secret", "verification_token", "encrypt_key", "app_id", "app_secret", "kb_id"],
    "email": ["host", "port", "user", "password", "folder", "only_unread", "kb_id", "tags"],
    "database": ["driver", "dsn", "query", "key_column", "watermark_column", "name_prefix", "kb_id", "tags"],
    "rest": ["url", "method", "headers", "json_path", "key_field", "title_field", "body_fields", "name_prefix", "kb_id", "tags"],
    "internal": ["callback_url", "secret", "events"],
    "mcp": ["expose_kb", "kb_id", "servers"],
}

_INTEG_HINTS = {
    "wecom": "群机器人 webhook 用来**回发答案**；token + aes_key 用来**校验并解密**回调解密。",
    "dingtalk": "webhook 用于回发；若你的应用不校验签名，把 verify_mode 设成 token 或 none。",
    "feishu": "未配 Encrypt Key 时走明文事件，只需 verification_token；配了加密才需要 AES。",
    "email": "密码建议放环境变量 INTEGRATIONS_EMAIL_PASSWORD；only_unread=true 只取未读邮件。",
    "database": "SQL 只允许 SELECT/WITH。可用占位符 {watermark} 与 {limit} 做增量。",
    "rest": "json_path 支持 data.items 这种点号路径；body_fields 留空表示整条记录都入库。",
    "internal": "知识库入库/问答时推事件给内部系统，带 X-MyRAG-Signature（HMAC-SHA256）。",
    "mcp": "把本平台当 MCP server 用；下面的片段可直接贴到 Claude Desktop / Cursor 配置里。",
}

_INTEG_BADGE = {"im": "消息入口", "pull": "内容入口", "both": "双向"}

# 事件流水里的 kind 跟集成项名字不是一一对应（db_sync / rest_sync / callback …），
# 界面上要按标签页筛对应类型，否则永远显示「还没有事件记录」
_INTEG_EVENT_KIND = {
    "wecom": "callback", "dingtalk": "callback", "feishu": "callback",
    "email": "email_sync", "database": "db_sync", "rest": "rest_sync",
    "internal": "internal_push", "mcp": "mcp",
}


def _integ_events(kind: str = "", limit: int = 5, source: str = "") -> None:
    """按事件类型筛最近流水。

    入库类事件统一记成 `ingest`（带 source 字段），所以邮件/数据库这些
    「内容入口」要同时认 source，否则永远显示「还没有事件记录」。
    """
    rows = integ.status().get("events") or []
    if kind or source:
        rows = [
            row
            for row in rows
            if (kind and kind in str(row.get("kind") or ""))
            or (source and str(row.get("source") or "") == source)
        ]
    if not rows:
        st.caption("还没有事件记录。")
        return
    for row in rows[:limit]:
        flag = "✓" if row.get("ok") else "×"
        st.caption(
            f"{flag} {row.get('ts')} · {row.get('kind')} · {str(row.get('detail') or '')[:70]}"
        )


def _integ_editor(name: str, kb_id: str) -> None:
    """JSON 配置编辑器：字段少、变化快，写小表单反而不如直接给 JSON 清楚。"""
    cfg = (integ.load_config().get(name) or {})
    keep = {key: cfg.get(key) for key in _INTEG_FIELDS[name] if key in cfg}
    st.caption("配置字段：" + "、".join(f"`{f}`" for f in _INTEG_FIELDS[name]))
    text = st.text_area(
        "配置 JSON",
        value=json.dumps(keep, ensure_ascii=False, indent=2),
        height=215,
        key=f"integ_cfg_{name}",
        help="密钥在这里填写也可以，但更推荐用环境变量；展示时会自动打码。",
    )
    # 两个动作按钮放进同一条横排：按内容定宽、间距 12px。
    # 之前按 [1,1,3] 分栏，两个按钮之间空出 90px，看着像两件事；
    # 改成 use_container_width 又会在助手打开（中栏 447px）时把字挤成「保存…」。
    with st.container(horizontal=True, gap="small"):
        save_clicked = st.button(
            "保存配置", key=f"integ_save_{name}", type="primary", width="content"
        )
        test_clicked = st.button("测试连通", key=f"integ_test_{name}", width="content")
    if save_clicked:
        try:
            payload = json.loads(text or "{}")
            if not isinstance(payload, dict):
                raise ValueError("必须是 JSON 对象")
            integ.save_section(name, payload)
            flash("ok", f"{_INTEG_TABS[[k for k, _ in _INTEG_TABS].index(name)][1]}配置已保存")
            st.rerun()
        except Exception as exc:
            st.error(f"保存失败：{type(exc).__name__}: {exc}")
    if test_clicked:
        with st.spinner("正在测试…"):
            result = integ.test(name)
        if result.get("ok"):
            st.success("连通正常：" + json.dumps(result.get("detail") or {}, ensure_ascii=False)[:300])
        else:
            st.error(result.get("error") or "测试失败")


def _integ_pull_panel(name: str, kb_id: str) -> None:
    """内容入口（邮件 / 数据库 / 业务系统）的预览 + 同步。"""
    limit = st.number_input(
        "本次最多同步条数", 1, 200, 20, 1, key=f"integ_limit_{name}"
    )
    c1, c2, _pad = st.columns([1, 1, 3])
    if c1.button("预览（不入库）", key=f"integ_preview_{name}"):
        with st.spinner("读取中…"):
            if name == "email":
                result = integ.sync("email", dry_run=True, limit=int(limit))
            elif name == "database":
                from src.integrations import db_source

                result = db_source.preview(limit=3)
            else:
                from src.integrations import rest_source

                result = rest_source.preview(limit=3)
        if not result.get("ok"):
            st.error(result.get("error") or "预览失败")
        elif name == "email":
            st.caption(f"待处理 {result.get('scanned', 0)} 封邮件")
            for item in (result.get("items") or [])[:5]:
                st.markdown(
                    f"- 《{item['subject']}》 · {item.get('from', '')} · {item.get('date', '')}"
                    f" · 正文 {item.get('body_chars', 0)} 字 · 附件 {len(item.get('attachments') or [])}"
                )
        else:
            st.caption(f"取到 {result.get('count', result.get('records', 0))} 条")
            st.json(result.get("rows") or result.get("records") or [])

    if c2.button("同步入库", key=f"integ_sync_{name}", type="primary", use_container_width=True):
        with st.spinner("同步中，首次会比较慢…"):
            result = integ.sync(name, dry_run=False, limit=int(limit))
        if not result.get("ok"):
            st.error(result.get("error") or "同步失败")
        else:
            applied = result.get("applied") or []
            failed = result.get("failed") or []
            st.success(f"入库 {len(applied)} 条" + (f"，失败 {len(failed)} 条" if failed else ""))
            for row in applied[:8]:
                st.caption(f"· {row.get('name') or row.get('key')} → {row.get('status')}")
            for row in failed[:5]:
                st.caption(f"× {row}")
            st.rerun()


def _integ_im_panel(name: str, kb_id: str) -> None:
    row = (integ.status().get("items") or {}).get(name) or {}
    # 三个都是布尔状态，用「小字号状态卡」而不是 st.metric：
    # 23px 的「无」既不好读，也不该和真正的大数字平起平坐。
    _ws_stats([
        {"label": "配置", "value": "已就绪" if row.get("configured") else "待配置",
         "note": "密钥与回调参数" if row.get("configured") else "填入下方 JSON 后保存",
         "small": True, "tone": "" if row.get("configured") else "warn"},
        {"label": "出站（回发）", "value": "有" if row.get("outbound") else "无",
         "note": "助手主动推送到群", "small": True},
        {"label": "入站（回调）", "value": "有" if row.get("inbound") else "无",
         "note": "平台事件回传入库", "small": True},
    ], cols=3)
    path = row.get("path") or f"/webhook/{name}"
    st.caption(
        "回调地址：`https://<你的公网域名>" + path + "`  —— 把它填到平台后台的事件订阅里。"
        "本地调试可用内网穿透，签名校验用的是同一套算法。"
    )
    _integ_editor(name, kb_id)


@st.dialog("企业集成", width="large")
def integrations_hub_dialog(kb_id: str, kb_name: str) -> None:
    summary = integ.summary()
    # 配置路径只显示末两级目录：整条 C:\Users\... 有 90 多字符，一行铺满还会折行，
    # 把标题区挤成两行灰字，页面上最显眼的反而是一个本机路径。
    conf_path = str(integ.status().get("config_path") or "")
    short_path = "…/" + "/".join(Path(conf_path).parts[-2:]) if conf_path else ""
    st.caption(
        f"当前知识库：**{kb_name}** · {summary['configured']}/{summary['total']} 项已配置 · "
        f"配置在 `{short_path}`（密钥建议走环境变量，界面只显示打码值）"
    )
    if not summary["enabled"]:
        st.warning("集成总开关已关闭（INTEGRATIONS_ENABLED=false），回调会直接返回 503。")

    tabs = st.tabs([label for _, label in _INTEG_TABS])
    for tab, (name, label) in zip(tabs, _INTEG_TABS):
        with tab:
            meta = next(x for x in integ.catalog() if x["id"] == name)
            st.markdown(
                f"**{meta['summary']}** · {_INTEG_BADGE.get(meta['kind'], meta['kind'])}"
            )
            st.caption(_INTEG_HINTS[name] + f" 密钥环境变量前缀：`{meta['env']}_*`")

            if name in {"wecom", "dingtalk", "feishu"}:
                _integ_im_panel(name, kb_id)
            elif name in {"email", "database", "rest"}:
                _integ_editor(name, kb_id)
                st.divider()
                _integ_pull_panel(name, kb_id)
            elif name == "internal":
                _integ_editor(name, kb_id)
                st.divider()
                if st.button("发一条测试事件", key="integ_internal_test", use_container_width=True):
                    from src.integrations import rest_source

                    result = rest_source.push_event("integration_test", {"message": "连通性测试"})
                    if result.get("sent"):
                        st.success("已推送，对方应能收到 integration_test 事件。")
                    else:
                        st.warning(result.get("reason") or "推送失败")
            else:  # mcp
                st.code(
                    json.dumps(
                        integ.mcp_config_snippet(kb_id, current_user.username),
                        ensure_ascii=False,
                        indent=2,
                    ),
                    language="json",
                )
                tools = (integ.status().get("items") or {}).get("mcp", {}).get("tools") or []
                st.caption("暴露的工具：" + "、".join(f"`{t}`" for t in tools))
                clients = (integ.status().get("items") or {}).get("mcp", {}).get("clients") or []
                st.caption(
                    "已接的外部 MCP server：" + ("、".join(clients) if clients else "无（在 data/agent/mcp_servers.json 里加）")
                )
                st.caption(
                    "命令行直连自测：`echo '{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/list\"}' "
                    "| python -m src.integrations.mcp_server`"
                )

            st.divider()
            st.caption("最近事件")
            _integ_events(kind=_INTEG_EVENT_KIND.get(name, name), source=name)


# ====================================================================
# AI 智能决策：多 Agent 协作 / 自动规划 / 执行工作流 / 跨库推理
#               / 分析报告 / 业务建议 / 人机协同审批
# ====================================================================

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

        kbs = access.visible_kbs(current_user)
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
    kbs = access.visible_kbs(current_user)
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
        _dec_approval_panel(current_user)
    with tabs[5]:
        _dec_runs_panel()


# ====================================================================
# 平台生态：四类市场 + 开发者平台 + 多租户 + 订阅计费
# ====================================================================
def _eco_card_head(
    icon: str, name: str, meta: str, status: str = "", desc: str = "", note: str = ""
) -> None:
    """市场卡片的抬头 + 简介 + 元信息。

    简介走静态 HTML 而不是 st.caption：卡片在网格里要等高，交给 flex 排的
    caption 会被压扁成两行叠字，纯 HTML 段落用 line-clamp 收尾才稳。
    """
    st.html(
        '<div class="eco-head">'
        f'<span class="eco-ico">{html.escape(icon)}</span>'
        '<div class="eco-ttl">'
        f"<b>{html.escape(name)}</b>"
        f"<em>{html.escape(meta)}</em>"
        "</div>"
        + (f'<span class="eco-flag">{html.escape(status)}</span>' if status else "")
        + "</div>"
        + (f'<div class="eco-desc">{html.escape(desc)}</div>' if desc else "")
        + (f'<div class="eco-note">{html.escape(note)}</div>' if note else "")
    )


def _eco_grid(items: list[dict], key: str, cols: int = 0):
    """把市场条目摆成卡片网格，逐张 yield（单元格, 条目）由调用方填内容。

    列数封顶 2：三列时每张卡只有一百六七像素，「安装」两个字都放不下，
    按钮被压成一个没字的蓝块（截图里就是这样）。宁可右下角空一个位子，
    也不能让卡片里的字被裁掉。
    """
    if not cols:
        cols = min(2, len(items)) or 1
    for start in range(0, len(items), cols):
        cells = st.columns(cols, gap="small")
        for cell, item in zip(cells, items[start:start + cols]):
            with cell, st.container(key=f"eco_card_{key}_{item['id']}"):
                yield item


def _eco_plugin_panel() -> None:
    items = ecmarket.catalog("plugin")
    installed = sum(1 for item in items if item.get("installed"))
    _ws_lead("插件市场", f"{len(items)} 个插件 · 已装 {installed} 个 · 卸载只删市场装出来的文件")
    if not items:
        _ws_empty("插件市场还没有条目。")
        return
    for item in _eco_grid(items, "plugin"):
        _eco_card_head(
            item.get("icon") or "🧩", item["name"],
            f"{item['version']} · {item['category']}",
            "已安装" if item.get("installed") else "",
            desc=item["description"],
            note=f"需要权限：{', '.join(item.get('requires') or []) or '无'} · 风险：{item.get('risk')}",
        )
        # 两列均分：原来是 [1,1,2]，第三列是空的，等于把两个按钮又挤窄了一截
        is_installed = bool(item.get("installed"))
        actions = st.columns(
            [1, 1] if is_installed else [1], gap="small", vertical_alignment="center"
        )
        if actions[0].button("安装", key=f"eco_inst_plugin_{item['id']}", type="primary"):
            try:
                row = ecmarket.install_plugin(item["id"], current_user)
                flash("ok", f"已安装 {row['name']}，含 {len(row.get('items') or [])} 个条目。")
                dialog_rerun()
            except Exception as exc:
                st.error(str(exc))
        if is_installed and actions[1].button(
            "卸载", key=f"eco_uninst_plugin_{item['id']}"
        ):
            try:
                row = ecmarket.uninstall_plugin(item["id"], current_user)
                flash("ok", f"已卸载；保留 {len(row.get('kept') or [])} 项用户数据。")
                dialog_rerun()
            except Exception as exc:
                st.error(str(exc))


def _eco_skill_panel() -> None:
    items = ecmarket.catalog("skill")
    _ws_lead("技能市场", f"{len(items)} 个技能 · 装好后「AI 能力中心」与 run_skill 都能直接用")
    if not items:
        _ws_empty("技能市场还没有条目。")
        return
    for item in _eco_grid(items, "skill"):
        _eco_card_head(
            item.get("icon") or "✦", item["name"], item["category"],
            "已安装" if item.get("installed") else "",
            desc=item["description"],
        )
        if item.get("installed"):
            st.button("已在本机技能目录", key=f"eco_inst_skill_{item['id']}", disabled=True)
        elif st.button("安装技能", key=f"eco_inst_skill_{item['id']}", type="primary"):
            try:
                ecmarket.install_skill(item["id"], current_user)
                flash("ok", "安装完成")
                dialog_rerun()
            except Exception as exc:
                st.error(str(exc))


def _eco_agent_panel() -> None:
    items = ecmarket.catalog("agent")
    _ws_lead("Agent 模板", f"{len(items)} 个模板 · 只给工具白名单和系统提示，执行仍走 Agent 主循环")
    if not items:
        _ws_empty("Agent 模板还没有条目。")
        return
    for item in _eco_grid(items, "agent"):
        _eco_card_head(
            item.get("icon") or "🤖", item["name"],
            f"风险 {item.get('risk')} · {item.get('role')}",
            desc=item["description"],
            note=f"工具：{', '.join(item.get('tools') or []) or '无'}",
        )
        if st.button("安装模板", key=f"eco_inst_agent_{item['id']}", type="primary"):
            try:
                row = ecmarket.install_agent_template(item["id"], current_user)
                flash("ok", f"已安装模板 {row['id']}")
                dialog_rerun()
            except Exception as exc:
                st.error(str(exc))


def _eco_kbtemplate_panel(kb_id: str, kb_name: str) -> None:
    items = ecmarket.catalog("kbtemplate")
    _ws_lead("知识库模板", f"{len(items)} 个模板 · 检索参数按库保存，不会偷偷改全局切片策略")
    new_name = st.text_input("新库名称", key="eco_kbt_name", placeholder="留空则用模板名")
    if not items:
        _ws_empty("还没有知识库模板。")
        return
    for item in _eco_grid(items, "kbt"):
        _eco_card_head(
            "📚", item["name"],
            f"切片 {item.get('chunk_strategy')} · Top-K {item.get('top_k')}",
            desc=item["description"],
            note=f"标签：{', '.join(item.get('tags') or []) or '无'}",
        )
        if st.button("照此模板建库", key=f"eco_kbt_create_{item['id']}", type="primary"):
            try:
                row = ecmarket.create_kb_from_template(
                    item["id"], new_name or item["name"], current_user
                )
                flash("ok", f"已创建知识库 {row['kb_id']}")
                dialog_rerun()
            except Exception as exc:
                st.error(str(exc))
    config = ecmarket.kb_config(kb_id)
    if config:
        st.html('<div class="ws-sub">当前库的模板配置</div>')
        _ws_chips([
            ("模板", str(config.get("template_id") or "未套用")),
            ("Top-K", str(config.get("top_k") or "—")),
            ("标签", ", ".join(config.get("tags") or []) or "无"),
        ])


def _eco_developer_panel() -> None:
    st.caption("开发者 → 应用 → API Key → Webhook。Key 与密钥只在签发那一次显示明文。")
    left, right = st.columns(2)
    with left:
        st.markdown("**注册开发者**")
        name = st.text_input("名称", key="eco_dev_name")
        email = st.text_input("邮箱", key="eco_dev_email")
        org = st.text_input("组织", key="eco_dev_org")
        if st.button("提交注册", key="eco_dev_submit", use_container_width=True):
            try:
                row = ecdeveloper.register(name, email, org, current_user)
                st.success(f"已登记 {row['id']}，等待管理员审核。")
            except Exception as exc:
                st.error(str(exc))
        st.markdown("**创建应用**")
        devs = ecdeveloper.developers(current_user)
        dev_options = {f"{row['name']}（{row['status']}）": row["id"] for row in devs}
        if dev_options:
            chosen = st.selectbox("所属开发者", list(dev_options), key="eco_app_dev")
            app_name = st.text_input("应用名称", key="eco_app_name")
            if st.button("创建应用", key="eco_app_submit", use_container_width=True):
                try:
                    app, secret = ecdeveloper.create_app(
                        dev_options[chosen], app_name, user=current_user
                    )
                    st.warning("client_secret 只显示这一次，请立刻保存：")
                    st.code(secret)
                    st.caption(f"client_id = `{app['client_id']}`")
                except Exception as exc:
                    st.error(str(exc))
        else:
            st.info("先注册一个开发者账号。")
    with right:
        st.markdown("**应用与审核**")
        apps = ecdeveloper.apps(current_user)
        if not apps:
            st.info("还没有应用。")
        for app in apps:
            with st.expander(f"{app['name']} · {app['status']}"):
                st.caption(f"client_id `{app['client_id']}` · scope {app.get('scopes')}")
                if app.get("key_preview"):
                    st.caption(f"Key：{app['key_preview']}")
                if st.button("签发 Key", key=f"eco_app_key_{app['id']}"):
                    try:
                        _, plaintext = ecdeveloper.issue_key(app["id"], current_user)
                        st.warning("API Key 只显示这一次：")
                        st.code(plaintext)
                    except Exception as exc:
                        st.error(str(exc))
                if st.button("停用应用", key=f"eco_app_susp_{app['id']}"):
                    try:
                        ecdeveloper.suspend(app["id"], "界面操作", current_user)
                        st.warning("已停用，并吊销了已签发的 Key。")
                    except Exception as exc:
                        st.error(str(exc))
        if current_user.is_admin:
            pending = [
                row for row in ecdeveloper.developers(current_user)
                if row.get("status") == "pending"
            ]
            for row in pending:
                if st.button(f"审核通过 {row['name']}", key=f"eco_dev_ok_{row['id']}"):
                    try:
                        ecdeveloper.approve(row["id"], True, current_user)
                        st.success("已通过")
                        dialog_rerun()
                    except Exception as exc:
                        st.error(str(exc))
        with st.expander("接口文档 / OpenAPI"):
            st.markdown(ecdeveloper.docs_markdown())
            st.json(ecdeveloper.openapi()["info"])


def _eco_tenant_panel() -> None:
    _ws_lead(
        "租户与成员",
        "租户只管归属；能否读库仍由既有 ACL 决定，加入租户不会自动获得资料权限。",
    )
    tenants = ectenant.visible(current_user)
    options = {f"{row['name']}（{row['slug']}）": row["id"] for row in tenants}
    left, right = st.columns([1, 1.15], gap="medium")
    with left:
        with st.container(key="ws_form_eco_tenant"):
            st.html('<div class="ws-sub">新建租户</div>')
            name = st.text_input("租户名称", key="eco_ten_name")
            slug = st.text_input("标识（英文）", key="eco_ten_slug")
            if st.button("创建", key="eco_ten_submit", type="primary"):
                try:
                    row = ectenant.create(name, slug, current_user)
                    flash("ok", f"已创建 {row['slug']}（{row['id']}）")
                    dialog_rerun()
                except Exception as exc:
                    st.error(str(exc))
        with st.container(key="ws_form_eco_member"):
            st.html('<div class="ws-sub">成员与建库</div>')
            if not tenants:
                _ws_empty("还没有租户，先在左边建一个。")
            else:
                chosen = st.selectbox("租户", list(options), key="eco_ten_pick")
                tenant_id = options[chosen]
                who = st.text_input("用户 id 或用户名", key="eco_ten_member")
                if st.button("加入为成员", key="eco_ten_add"):
                    try:
                        ectenant.add_member(tenant_id, who, "member", current_user)
                        flash("ok", "已加入（尚未授予任何知识库权限）")
                        dialog_rerun()
                    except Exception as exc:
                        st.error(str(exc))
                kb_name = st.text_input("新库名称", key="eco_ten_kb_name")
                if st.button("为该租户建库", key="eco_ten_kb"):
                    try:
                        row = ectenant.create_kb(tenant_id, kb_name, current_user)
                        flash("ok", f"已建库 {row['kb_id']}")
                        dialog_rerun()
                    except Exception as exc:
                        st.error(str(exc))
    with right:
        st.html('<div class="ws-sub">租户概况</div>')
        if not tenants:
            # 没有租户时右栏也要有内容，否则整页一半是空白
            _ws_empty("还没有租户。先在左边建一个，这里会显示成员、知识库与本月用量。")
            return
        try:
            usage = ectenant.usage(tenant_id, user=current_user)
        except Exception as exc:
            st.error(str(exc))
            return
        _ws_stats(
            [
                {"label": "成员", "value": usage["members"], "note": chosen},
                {"label": "知识库", "value": usage["kbs"], "note": "归属该租户"},
                {"label": "Token", "value": usage["tokens"],
                 "note": f"LLM {usage['llm_calls']} 次 · API {usage['api_requests']} 次"},
                {"label": "本月费用", "value": f"¥{usage['cost']:.2f}", "note": "按计量汇总"},
            ],
            cols=2,
        )
        if usage["by_member"]:
            _ws_table(
                ["用户", "调用", "Token", "费用"],
                [
                    [row["username"], row["llm_calls"], row["tokens"], f"¥{row['cost']:.2f}"]
                    for row in usage["by_member"]
                ],
                num_cols=(1, 2, 3),
            )
        else:
            _ws_empty("该租户还没有成员用量。")


def _eco_billing_panel() -> None:
    _ws_lead(
        "套餐与账单",
        "金额全部由代码按套餐与计量算出；预览不算欠费，存档后才进入账单列表。",
    )
    plans = ecbilling.plans()
    _ws_table(
        ["套餐", "月费", "请求", "Token", "知识库", "席位"],
        [
            [row["name"], row["price_label"], row["requests"], row["tokens"],
             row["kbs"], row["members"]]
            for row in plans
        ],
        num_cols=(2, 3, 4, 5),
    )
    tenants = ectenant.visible(current_user)
    if not tenants:
        _ws_empty("先建一个租户，再给它订阅套餐。")
        return
    options = {f"{row['name']}（{row['slug']}）": row["id"] for row in tenants}
    with st.container(key="ws_form_eco_bill"):
        st.html('<div class="ws-sub">变更订阅</div>')
        pick, months_col = st.columns([2.4, 1], vertical_alignment="bottom")
        chosen = pick.selectbox("租户", list(options), key="eco_bill_tenant")
        tenant_id = options[chosen]
        sub = ecbilling.current(tenant_id)
        plan_keys = {row["name"]: row["id"] for row in plans}
        plan_name = st.selectbox(
            "目标套餐", list(plan_keys), key="eco_bill_plan",
            index=list(plan_keys).index(sub["plan_name"])
            if sub.get("plan_name") in plan_keys else 0,
        )
        months = months_col.number_input(
            "月数", min_value=1, max_value=36, value=1, key="eco_bill_months"
        )
        if st.button("变更订阅", key="eco_bill_submit", type="primary"):
            try:
                ecbilling.subscribe(tenant_id, plan_keys[plan_name], months, current_user)
                flash("ok", "订阅已更新")
                dialog_rerun()
            except Exception as exc:
                st.error(str(exc))
    try:
        preview = ecbilling.invoice(tenant_id, save=False)
        st.html(f'<div class="ws-sub">账单预览 · ¥{preview["amount"]:.2f}</div>')
        _ws_table(
            ["项目", "数量", "单价", "金额"],
            [
                [line["item"], line["qty"], line["unit"], line["amount"]]
                for line in preview["lines"]
            ],
            num_cols=(1, 2, 3),
        )
        st.caption(preview["note"])
        actions = st.columns([1, 1, 2.2], vertical_alignment="center")
        if actions[0].button("应用配额预览", key="eco_bill_quota"):
            try:
                st.json(ecbilling.apply_quotas(tenant_id, current_user))
            except Exception as exc:
                st.error(str(exc))
        if actions[1].button("存档账单", key="eco_bill_save", type="primary"):
            saved = ecbilling.invoice(tenant_id, save=True, user=current_user)
            flash("ok", f"已存档 {saved['id']}")
            dialog_rerun()
    except Exception as exc:
        st.error(str(exc))


@st.dialog("平台生态", width="large")
def ecosystem_hub_dialog(kb_id: str, kb_name: str) -> None:
    """七项生态能力的统一入口。"""
    from src.config import ECOSYSTEM_ENABLED

    status = ecosys.status()
    _ws_lead(
        "市场、开发者、租户与计费",
        f"当前知识库：{kb_name} · 市场 {status.get('catalog', 0)} 个条目 · "
        f"事件 {status.get('events', 0)} 条",
    )
    _ws_stats(
        [
            {"label": "已装插件", "value": status.get("installed_plugins", 0),
             "note": f"技能 {status.get('installed_skills', 0)} 个"},
            {"label": "Agent 模板", "value": status.get("installed_agents", 0),
             "note": f"库模板 {status.get('installed_kbtemplates', 0)} 个"},
            {"label": "开发者", "value": status.get("developers", 0),
             "note": f"待审核 {status.get('pending_developers', 0)} 个",
             "tone": "warn" if status.get("pending_developers") else ""},
            {"label": "应用", "value": status.get("apps", 0),
             "note": f"启用 {status.get('active_apps', 0)} 个"},
            {"label": "租户", "value": status.get("tenants", 0),
             "note": f"成员 {status.get('members', 0)} 人"},
            {"label": "Webhook", "value": status.get("webhooks", 0), "note": "出站事件订阅"},
        ],
        cols=3,
    )
    if not ECOSYSTEM_ENABLED:
        st.warning("平台生态已关闭（ECOSYSTEM_ENABLED=false），历史记录仍可查看。")

    # 七个 tab 用两字名：原来的「知识库模板 / 开发者平台 / 订阅计费」
    # 加起来超过主区宽度，Streamlit 会把末尾折进一个 › 里，反而看不到。
    tabs = st.tabs(["插件", "技能", "Agent", "库模板", "开发者", "租户", "计费"])
    with tabs[0]:
        _eco_plugin_panel()
    with tabs[1]:
        _eco_skill_panel()
    with tabs[2]:
        _eco_agent_panel()
    with tabs[3]:
        _eco_kbtemplate_panel(kb_id, kb_name)
    with tabs[4]:
        _eco_developer_panel()
    with tabs[5]:
        _eco_tenant_panel()
    with tabs[6]:
        _eco_billing_panel()


# ====================================================================
# 前沿 RAG：GraphRAG / Agentic RAG / 自动评估 / 多模态 / 多智能体
# ====================================================================
def _front_graph_panel(kb_id: str, kb_name: str) -> None:
    """图推理：种子实体 → 社区 → 多跳路径 → 跨文档结论。"""
    from src.frontier import graphrag

    st.caption(f"当前库：**{kb_name}** · 从实体图里找「没有写在同一段文字里」的关联")
    # 提问 + 参数 + 执行收进一张表单卡：三行控件散在白底上时，
    # 那个整行宽的蓝色按钮会把整页压成一个「大色块」。
    with st.container(key="ws_form"):
        question = st.text_input(
            "要推理的问题",
            value="保修政策和上门服务之间有什么关系",
            key="fr_graph_q",
        )
        col1, col2 = st.columns(2)
        with col1:
            hops = st.number_input("最大跳数", min_value=1, max_value=4, value=2, key="fr_graph_hops")
        with col2:
            limit = st.number_input("种子实体上限", min_value=1, max_value=10, value=5, key="fr_graph_limit")
        # 按内容定宽：之前 use_container_width 会在助手打开、中栏只有 447px 时
        # 把「开始图推理」压成「开始图…」。Streamlit 的按钮默认就是内容宽度。
        run = st.button("开始图推理", key="fr_graph_run", type="primary")
    if run:
        if not question.strip():
            st.warning("先写一个问题。")
        else:
            with st.spinner("正在沿实体图多跳推理…"):
                try:
                    st.session_state["fr_graph_result"] = graphrag.graph_query(
                        question.strip(), kb_id, hops=int(hops), limit=int(limit)
                    )
                except Exception as exc:
                    st.error(f"图推理失败：{type(exc).__name__}: {exc}")
    result = st.session_state.get("fr_graph_result")
    if not result:
        # 空态占位：说明跑完会得到什么，顺带把这张只有表单的页面撑住，
        # 不然卡片下面直接是一整屏白页。
        _ws_empty(
            "还没有图推理结果。填好问题后点「开始图推理」，会返回命中实体、实体社区、"
            "多跳关系路径和跨文档结论，每一条都带文档来源。"
        )
        return

    stats = result.get("stats") or {}
    _ws_stats([
        {"label": "实体", "value": stats.get("entities", 0)},
        {"label": "关系", "value": stats.get("relations", 0)},
        {"label": "社区", "value": stats.get("communities", 0)},
        {"label": "路径", "value": stats.get("paths", 0)},
    ])

    if result.get("seeds"):
        st.markdown("**命中的实体**  \n" + "、".join(f"`{item}`" for item in result["seeds"]))
    if result.get("communities"):
        st.markdown("**实体社区**")
        for item in result["communities"][:5]:
            st.caption(
                f"{item['label']} · {item['size']} 个实体 · 跨 {len(item['documents'])} 份文档"
            )
    paths = result.get("paths") or []
    if paths:
        st.markdown("**多跳关系路径**")
        st.dataframe(
            [
                {
                    "跳数": item["hops"],
                    "路径": item.get("text") or "",
                    "文档数": len(item.get("documents") or []),
                    "可信度": item.get("confidence"),
                }
                for item in paths[:12]
            ],
            use_container_width=True,
            hide_index=True,
        )
        subgraph = result.get("subgraph") or {}
        if subgraph.get("entities"):
            try:
                render_nebula(
                    subgraph["entities"], subgraph["relations"], kb_name, height=480
                )
            except Exception:
                pass
    st.markdown("**跨文档推理结论**")
    st.markdown(result.get("reasoning", {}).get("text") or "无结论")


def _front_agentic_panel(kb_id: str, kb_names: dict[str, str]) -> None:
    """展示自主检索的每一步决策：查不查、查哪、重不重、调什么、何时停。"""
    from src.frontier import agentic

    ids = list(kb_names)
    if not ids:
        st.warning("当前没有可见的知识库。")
        return
    question = st.text_input("问题", value="SC-55 的整机保修期是多久", key="fr_ag_q")
    chosen = st.multiselect(
        "参与的知识库",
        ids,
        default=[kb_id] if kb_id in ids else ids[:1],
        format_func=lambda value: kb_names.get(value, value),
        key="fr_ag_kbs",
    )
    # 和 GraphRAG 面板同一套动作行：按钮按内容定宽，不拉成整条蓝色横杠
    if st.button("自主检索", key="fr_ag_run", type="primary"):
        if not question.strip():
            st.warning("先写一个问题。")
        else:
            with st.spinner("正在判断是否需要检索并多轮取证…"):
                try:
                    st.session_state["fr_ag_result"] = agentic.execute(question.strip(), chosen)
                except Exception as exc:
                    st.error(f"自主检索失败：{type(exc).__name__}: {exc}")
    result = st.session_state.get("fr_ag_result")
    if not result:
        _ws_empty(
            "还没有检索记录。点「自主检索」后会逐行列出每一步决策：查不查、查哪个库、"
            "要不要重写问题、调不调工具、什么时候停。"
        )
        return
    decision = result.get("decision") or {}
    st.caption(
        f"策略 **{decision.get('strategy')}** · 停止原因 **{result.get('stop')}** · "
        f"共 {len(result.get('hits') or [])} 条证据 · {result.get('elapsed_ms')} ms"
    )
    st.markdown("**决策轨迹**")
    st.dataframe(
        [
            {
                "步骤": item.get("label"),
                "决定": str(item.get("decision") or ""),
                "依据": item.get("detail"),
                "耗时(ms)": item.get("ms"),
            }
            for item in decision.get("trace") or []
        ],
        use_container_width=True,
        hide_index=True,
    )
    if decision.get("tool", {}).get("needed"):
        tool = decision["tool"]
        if (result.get("tool_result") or {}).get("error"):
            st.info(f"工具 {tool['tool']}：{result['tool_result']['error']}")
        else:
            st.success(f"已调用工具：{tool['tool']}")
    hits = result.get("hits") or []
    if hits:
        st.markdown("**命中的证据**")
        for index, hit in enumerate(hits[:6], start=1):
            meta = hit.get("metadata") or {}
            st.caption(
                f"#{index} {meta.get('source') or hit.get('kb_id') or '未知来源'} · "
                f"{str(hit.get('text') or '')[:160]}"
            )


def _front_eval_panel(kb_id: str) -> None:
    """评估闭环：趋势 → 最近一次诊断 → 建议 → 补丁台账。"""
    from src.frontier import evaluation

    st.caption("自动出题 · 检索/答案/引用三层指标 · 诊断成可执行建议（不自动改生产配置）")
    trend = evaluation.trend(limit=12)
    if trend.get("points"):
        points = trend["points"]
        st.line_chart(
            {
                "综合分": [item.get("overall_score") or 0 for item in points],
                "召回": [
                    (item.get("recall") or 0) * 100 for item in points
                ],
            }
        )
        st.caption(f"最近一批：{points[-1].get('at')} · 综合分 {points[-1].get('overall_score')}")
    else:
        st.info("还没有评估记录。可以先跑一轮，或用示例数据体验诊断。")

    col1, col2 = st.columns(2)
    with col1:
        if st.button("运行一轮评估", key="fr_eval_run", use_container_width=True):
            with st.spinner("评估中（会真实调用检索与问答）…"):
                result = evaluation.evaluate(kb_id)
            if result.get("error"):
                st.error(result["error"])
            else:
                st.success(f"综合分 {result.get('overall_score')} · {result.get('samples')} 条样本")
                dialog_rerun()
    with col2:
        if st.button("自动出题", key="fr_eval_boot", use_container_width=True):
            with st.spinner("从真实片段生成题目…"):
                result = evaluation.bootstrap(kb_id, 10)
            if result.get("error"):
                st.error(result["error"])
            else:
                st.success(f"已生成题集：{result.get('path')}（需人工校对）")

    full_report = evaluation.latest_report()
    latest = (trend.get("latest") or {})
    demo = {
        "samples": 5,
        "summary": {
            "overall_score": latest.get("overall_score") or 61.5,
            "retrieval": {"recall@k": latest.get("recall") if latest.get("recall") is not None else 0.42,
                          "mrr": 0.55},
            "answer": {"citation_precision": latest.get("citation") if latest.get("citation") is not None else 0.38,
                       "faithfulness_score": 0.62, "refusal_accuracy": 0.9, "p95_ms": 1800},
        },
    }
    # 有真实评估就看真实的；没有才用示例数据演示诊断长什么样
    findings = evaluation.diagnose(full_report if full_report else demo)
    if not full_report:
        st.caption("下面是示例数据的诊断结果（还没有真实评估记录）。")
    st.markdown("**改进建议**")
    for item in findings.get("suggestions") or []:
        with st.expander(f"[{item['severity']}] {item['title']}", expanded=False):
            st.caption(item.get("detail") or "")
            st.code(item.get("config_hint") or "", language="text")
            if st.button("记录到补丁台账", key=f"fr_eval_patch_{item['id']}"):
                result = evaluation.apply_suggestion(item["id"])
                st.info(result.get("message") or result.get("error") or "")
    patches = evaluation.patches()
    if patches:
        st.caption(f"补丁台账：{len(patches)} 条（已记录，不会自动修改配置）")


def _front_media_panel() -> None:
    """多模态：能力状态 + 真解析上传文件。"""
    from src.frontier import multimodal

    caps = multimodal.capabilities()
    labels = {
        "text": "文本", "table": "表格", "image_vision": "图片视觉",
        "image_ocr": "图片 OCR", "chart": "图表特征", "audio_meta": "音频元数据",
        "audio_asr": "语音转写", "video_frames": "视频抽帧",
    }
    st.dataframe(
        [
            {"能力": labels.get(key, key), "状态": "可用" if value else "未就绪"}
            for key, value in caps.items()
            if key != "asr_configured"
        ],
        use_container_width=True,
        hide_index=True,
    )
    st.caption(
        "语音转写需显式设置 FRONTIER_ASR_MODEL 并安装 faster-whisper / whisper；"
        "没有视觉模型时图片只降级为元数据，不会假装识别成功。"
    )
    upload = st.file_uploader(
        "上传图片 / 表格 / 音频 / 视频 / 文档",
        type=sorted(
            multimodal.IMAGE_SUFFIXES | multimodal.SHEET_SUFFIXES
            | multimodal.AUDIO_SUFFIXES | multimodal.VIDEO_SUFFIXES
            | multimodal.DOC_SUFFIXES
        ),
        key="fr_media_upload",
    )
    if upload is not None and st.button("解析成检索块", key="fr_media_run", use_container_width=True):
        with st.spinner("解析中…"):
            try:
                st.session_state["fr_media_result"] = multimodal.parse(upload.name, upload.getvalue())
            except Exception as exc:
                st.error(f"解析失败：{type(exc).__name__}: {exc}")
    result = st.session_state.get("fr_media_result")
    if not result:
        return
    if result.get("error"):
        st.error(result["error"])
        return
    st.success(
        f"模态 **{result.get('modality')}** · {result.get('block_count')} 个文本块 · "
        f"{result.get('elapsed_ms')} ms"
    )
    if result.get("note"):
        st.caption(result["note"])
    st.json(result.get("meta") or {})
    st.markdown("**解析出的文本块**")
    for index, block in enumerate(result.get("blocks") or [], start=1):
        st.caption(f"#{index} [{block.get('modality')}] {str(block.get('text') or '')[:240]}")


def _front_swarm_panel(kb_id: str, kb_name: str) -> None:
    """多智能体：消息时间线、正反证据、投票排名。"""
    from src.frontier import swarm

    st.caption(f"当前库：**{kb_name}** · 资料员 → 分析员 → 审核员 → 裁判，每个观点都挂证据编号")
    question = st.text_input("议题", value="整机保修 3 年是否适用于全部机型", key="fr_sw_q")
    mode = st.radio(
        "协作模式",
        ["debate", "vote", "pipeline"],
        horizontal=True,
        key="fr_sw_mode",
        format_func=lambda value: {"debate": "辩论裁决", "vote": "加权投票", "pipeline": "任务流水线"}[value],
    )
    candidates: list[str] = []
    if mode == "vote":
        raw = st.text_area("候选结论（每行一个）", value="整机保修 3 年\n仅限部分机型", key="fr_sw_cands")
        candidates = [line.strip() for line in raw.splitlines() if line.strip()]
    if st.button("开始协作", key="fr_sw_run", use_container_width=True):
        if not question.strip():
            st.warning("先写一个议题。")
        elif mode == "vote" and len(candidates) < 2:
            st.warning("投票至少需要两个候选结论。")
        else:
            with st.spinner("多个 Agent 正在取证、质疑与裁决…"):
                try:
                    st.session_state["fr_sw_result"] = swarm.run(
                        question.strip(), [kb_id], mode=mode, candidates=candidates
                    )
                except Exception as exc:
                    st.error(f"协作失败：{type(exc).__name__}: {exc}")
    result = st.session_state.get("fr_sw_result")
    if not result:
        return
    if result.get("error"):
        st.error(result["error"])
        return
    st.success(
        f"模式 **{result.get('mode')}** · "
        f"{result.get('verdict') or result.get('winner') or '完成'} · "
        f"{result.get('elapsed_ms')} ms"
    )
    st.markdown("**结论**")
    st.markdown(str(result.get("answer") or "")[:1800])
    if result.get("ranking"):
        st.dataframe(result["ranking"], use_container_width=True, hide_index=True)
    messages = result.get("messages") or []
    if messages:
        st.markdown("**Agent 消息时间线**")
        for item in messages:
            evidence = item.get("evidence_ids") or []
            label = f"#{item.get('round')} " if item.get("round") else ""
            st.caption(
                f"{label}**{item.get('from_name') or item.get('role')}** → {item.get('to', 'all')} "
                f"· 证据 {evidence}  \n{str(item.get('content') or '')[:500]}"
            )


@st.dialog("前沿 RAG 能力中心", width="large")
def frontier_hub_dialog(kb_id: str, kb_name: str) -> None:
    """五项前沿 RAG 能力的统一入口。"""
    from src.config import FRONTIER_ENABLED

    status = frontstore.status()
    st.caption(
        f"GraphRAG · Agentic RAG · 自动评估 · 多模态 · 多智能体 · "
        f"已保存 {status.get('runs', {}).get('runs', 0)} 次运行"
    )
    if not FRONTIER_ENABLED:
        st.warning("前沿 RAG 已关闭（FRONTIER_ENABLED=false），历史记录仍可查看。")
    visible = access.visible_kbs()
    names = {str(item.get("id")): str(item.get("name") or item.get("id")) for item in visible}
    tabs = st.tabs(["GraphRAG", "Agentic RAG", "自动评估", "多模态 RAG", "多智能体"])
    with tabs[0]:
        _front_graph_panel(kb_id, kb_name)
    with tabs[1]:
        _front_agentic_panel(kb_id, names)
    with tabs[2]:
        _front_eval_panel(kb_id)
    with tabs[3]:
        _front_media_panel()
    with tabs[4]:
        _front_swarm_panel(kb_id, kb_name)


# ====================================================================
# 生产化中心：质量评估 / 可信度幻觉 / 高可用熔断 / 备份恢复
# ====================================================================
def _prod_quality_panel() -> None:
    """RAG 质量：分级相关性、可信度、引用句支撑的说明 + 最近一次评估摘要。"""
    # evalkit 之前没在这个函数里 import，整页只显示 name 'evalkit' is not defined。
    try:
        from src import evalkit

        runs = evalkit.list_runs(limit=6)
    except Exception as exc:
        st.warning(f"评估批次暂不可用：{exc}")
        runs = []

    _ws_lead(
        "三层评估：检索、答案、可信度",
        "python eval.py run --judge faithful 一次跑完三层，--assert 不达标时退出码 2。",
    )

    def _fmt(value, digits: int = 3) -> str:
        return f"{value:.{digits}f}" if isinstance(value, (int, float)) else "—"

    if not runs:
        # 没有批次时这页只剩一句灰字，下面整屏留白。改成三步引导卡：
        # 现状 + 建集 + 跑三层 + 卡门槛，都是这个功能真实存在的入口。
        st.html(
            '<div class="ws-guide">'
            '<div class="ws-guide-title">还没有评估批次：先建数据集，再跑三层评估</div>'
            '<div class="ws-guide-steps">'
            '<div class="ws-guide-step"><b>STEP 1</b><code>python eval.py init</code>'
            "<span>按模板生成检索/答案样本，填 relevance_grades</span></div>"
            '<div class="ws-guide-step"><b>STEP 2</b><code>python eval.py run --judge faithful</code>'
            "<span>一次跑完检索、答案、可信度三层</span></div>"
            '<div class="ws-guide-step"><b>STEP 3</b><code>--assert grounded&gt;=0.7</code>'
            "<span>不达标退出码 2，可直接挂到 CI</span></div>"
            "</div></div>"
        )
    else:
        latest = runs[0]
        summary = latest.get("summary") or {}
        retrieval = summary.get("retrieval") or {}
        answer = summary.get("answer") or {}
        hall = answer.get("hallucination") or {}
        risky = (hall.get("high_risk") or 0) + (hall.get("medium_risk") or 0)
        grounded = hall.get("groundedness")
        _ws_stats(
            [
                {"label": "综合得分", "value": _fmt(summary.get("overall_score"), 1),
                 "note": f"{latest.get('kb_id', '')} · {latest.get('created_at', '')}"},
                {"label": "Recall@K", "value": _fmt(retrieval.get("recall@k")),
                 "note": f"样本 {retrieval.get('evaluated', 0)} 条"},
                {"label": "MRR", "value": _fmt(retrieval.get("mrr")),
                 "note": f"nDCG {_fmt(retrieval.get('ndcg@k'))}"},
                {"label": "命中@1", "value": _fmt(retrieval.get("hit@1")),
                 "note": f"检索 {retrieval.get('avg_ms', 0)} ms"},
                {"label": "证据支撑度",
                 "value": _fmt(grounded),
                 "note": "门槛 0.70", "pct": grounded,
                 "tone": "ok" if isinstance(grounded, (int, float)) and grounded >= 0.7 else "warn"},
                {"label": "数字一致性", "value": _fmt(hall.get("number_consistency")),
                 "note": "门槛 0.90",
                 "tone": "ok" if isinstance(hall.get("number_consistency"), (int, float))
                 and hall.get("number_consistency") >= 0.9 else "warn"},
                {"label": "引用句支撑", "value": _fmt(answer.get("citation_sentence_support")),
                 "note": f"引用准确率 {_fmt(answer.get('citation_precision'))}"},
                {"label": "幻觉风险", "value": risky, "note": "高风险 + 中风险句数",
                 "tone": "warn" if risky else "ok"},
            ],
            cols=4,
        )
        st.html('<div class="ws-sub">最近评估批次</div>')
        _ws_table(
            ["时间", "知识库", "样本", "综合", "Recall@K", "高风险"],
            [
                [
                    str(row.get("created_at", ""))[:16],
                    row.get("kb_id", ""),
                    row.get("samples", 0),
                    _fmt((row.get("summary") or {}).get("overall_score"), 1),
                    _fmt((((row.get("summary") or {}).get("retrieval") or {}).get("recall@k"))),
                    ((row.get("summary") or {}).get("answer") or {}).get("hallucination", {}).get("high_risk", 0)
                    if isinstance(((row.get("summary") or {}).get("answer") or {}).get("hallucination"), dict)
                    else 0,
                ]
                for row in runs
            ],
            num_cols=(2, 3, 4, 5),
        )

    with st.expander("评估口径说明", expanded=False):
        st.markdown(
            "**检索**：Recall@K / MRR / 分级 nDCG（数据集标 `relevance_grades`）\n\n"
            "**答案**：关键词覆盖 / 引用准确率 / **引用句支撑**\n\n"
            "**可信度**：证据支撑度 / 数字一致性 / LLM 忠实度 / 幻觉风险\n\n"
            "**幻觉检测**：答案每句与检索证据做字面对齐，抽出的数字/型号若证据里不存在"
            "即判高风险；该拒答却作答同样计入。纯启发式零成本，`judge=faithful` 时再加一次 LLM 蕴含判分。\n\n"
            "质量门槛：`--assert grounded>=0.7,num_consist>=0.9` 不达标退出码 2。"
        )


def _prod_detector_panel() -> None:
    """对一段答案实时跑幻觉检测，便于人工验证。"""
    _ws_lead("幻觉检测（不调模型）", "输入答案与证据片段，立即看逐句支撑与数字核验结果")
    with st.container(key="ws_form_prod_detector"):
        answer = st.text_area("答案", key="prod_det_answer", height=90,
                              placeholder="SC-55 分辨率 3840×2160")
        evidence = st.text_area("证据片段", key="prod_det_evidence", height=90,
                                placeholder="SC-55 显示器分辨率为 3840×2160")
        if st.button("检测", key="prod_det_run", type="primary"):
            if not answer.strip():
                st.warning("请先填答案。")
            else:
                sources = [{"text": line} for line in evidence.splitlines() if line.strip()]
                result = faithfulstore.detect_hallucination(answer, sources)
                badge = {"low": "低", "medium": "中", "high": "高"}[result["risk"]]
                _ws_stats(
                    [
                        {"label": "幻觉风险", "value": badge, "small": True,
                         "note": f"综合 {result['score']}",
                         "tone": "ok" if result["risk"] == "low" else "warn"},
                        {"label": "证据支撑度", "value": result["groundedness"]["score"],
                         "note": "逐句比对", "pct": result["groundedness"]["score"]},
                        {"label": "数字一致性", "value": result["numbers"]["ratio"],
                         "note": "证据中可核验的数字比例"},
                        {"label": "无据数字", "value": len(result["numbers"]["unsupported"]),
                         "note": "、".join(result["numbers"]["unsupported"][:4]) or "无"},
                    ],
                    cols=4,
                )
                for signal in result["signals"]:
                    st.warning(signal)
                with st.expander("逐句判定明细", expanded=False):
                    _ws_table(
                        ["句子", "支撑度"],
                        [[row.get("text", ""), row.get("score", "")] for row in result["groundedness"]["sentences"]],
                        num_cols=(1,),
                    )


def _prod_resilience_panel() -> None:
    """熔断状态 + 手动复位。"""
    try:
        state = resilstore.status()
    except Exception as exc:
        st.warning(f"熔断状态暂不可用：{exc}")
        return
    _ws_lead("模型调用熔断与故障转移", "连续失败自动熔断，冷却后半开探测；故障转移按档案链跳过熔断中的档案")
    _ws_stats(
        [
            {"label": "熔断开关", "value": "已开启" if state["enabled"] else "未开启", "small": True,
             "note": "CIRCUIT_BREAKER_ENABLED"},
            {"label": "失败阈值", "value": state["threshold"], "note": "连续失败次数"},
            {"label": "冷却", "value": f"{state['recovery_s']}s", "note": "之后半开探测"},
            {"label": "档案", "value": len(state["profiles"]), "note": "有状态记录的档案数"},
        ],
        cols=4,
    )
    _ws_chips([("故障转移顺序", " → ".join(state["chain"]))])
    if state["profiles"]:
        _ws_table(
            ["档案", "状态", "失败数", "冷却剩余", "最近错误"],
            [
                [item["id"], item["state"], item["fails"], f"{item['cooldown_s']}s",
                 (item["last_error"] or "")[:60]]
                for item in state["profiles"]
            ],
            num_cols=(2, 3),
        )
    else:
        _ws_empty("还没有熔断记录（模型调用正常时这里是空的）。")
    if st.button("复位全部熔断", key="prod_cb_reset"):
        count = resilstore.reset()
        flash("ok", f"已复位 {count} 个档案")
        st.rerun()


def _prod_backup_panel() -> None:
    """备份 / 校验 / 恢复演练 / 执行恢复（管理员确认）。"""
    st.caption("备份整个数据目录 + 清单校验 + 恢复演练；恢复前自动存快照。")
    try:
        stats = backupstore.stats()
    except Exception as exc:
        st.warning(f"备份目录暂不可用：{exc}")
        return
    st.markdown(
        f"**目录** `{stats['dir']}` · 共 {stats['count']} 份 / {stats['total_mb']} MB · 保留 {stats['keep']} 份"
    )
    if st.button("立即备份", key="prod_bk_create", use_container_width=True):
        with st.spinner("打包中…"):
            result = backupstore.create(kind="manual")
        st.success(f"备份完成：{result['id']}（{result['files']} 个文件）")
        st.rerun()
    items = backupstore.list_backups(limit=20)
    if not items:
        st.info("还没有备份。")
        return
    st.markdown("**备份列表**")
    options = {item["id"]: item for item in items}
    picked = st.selectbox("选择备份", list(options.keys()), key="prod_bk_pick")
    chosen = options[picked]
    st.caption(
        f"创建 {chosen.get('created_at')} · {chosen.get('files')} 文件 · "
        f"{round(int(chosen.get('archive_bytes') or 0) / 1024 / 1024, 2)} MB · "
        f"后端 {chosen.get('database_backend')}"
    )
    ver = chosen.get("schema_version")
    st.caption(
        f"schema v{ver if ver is not None else '?'} · "
        f"索引指纹 {chosen.get('index_fingerprint') or '?'} · "
        f"{'含 .env' if chosen.get('has_config_env') else '无 .env'}"
    )
    if chosen.get("needs_pg_dump"):
        st.warning("PostgreSQL 部署：本备份只含数据卷，还需 `deploy/backup.sh` 单独做 pg_dump。")
    col1, col2 = st.columns(2)
    with col1:
        if st.button("校验完整性", key="prod_bk_verify", use_container_width=True):
            result = backupstore.verify(picked)
            if result["ok"]:
                st.success("校验通过：" + "；".join(result["details"]))
            else:
                st.error("校验失败：" + "；".join(result["details"]))
            compat = result.get("compatibility") or {}
            if compat.get("level") == "older":
                st.info("这是旧版本备份：恢复后会自动执行 schema 迁移升级。")
            elif compat.get("level") == "newer":
                st.warning("此备份来自更高代码版本，请先升级程序再恢复。")
    with col2:
        if st.button("恢复演练（dry-run）", key="prod_bk_dry", use_container_width=True):
            result = backupstore.restore(picked, dry_run=True)
            if result["ok"]:
                st.info(f"演练通过，将恢复 {result['would_restore_files']} 个文件（未写入）。")
            else:
                st.error(result.get("error") or "演练失败")
    if chosen.get("kind") == "pre-restore":
        st.caption("这是恢复前自动快照，不建议手动恢复。")
    confirm = st.checkbox("我了解：恢复会覆盖当前数据目录", key="prod_bk_confirm")
    config_env = st.checkbox(
        "异机恢复：同时还原归档里的 .env 到项目根（会先备份现有 .env.bak）",
        key="prod_bk_env",
    ) if chosen.get("has_config_env") else False
    allow_newer = st.checkbox("强制恢复更高 schema 版本的备份（不推荐）", key="prod_bk_newer")
    if st.button("执行恢复", key="prod_bk_restore", disabled=not confirm, use_container_width=True):
        with st.spinner("恢复中…"):
            result = backupstore.restore(
                picked, config_env=config_env, allow_newer=allow_newer,
                rollback=(chosen.get("kind") == "pre-restore"),
            )
        if result["ok"]:
            extra = []
            if result.get("config_env_restored"):
                extra.append(".env 已还原（重启后生效）")
            if result.get("schema_version"):
                extra.append(f"schema v{result['schema_version']}（迁移 {result['migration_steps']} 步）")
            st.success(
                f"恢复完成，{result['restored_files']} 个文件已还原"
                + (" · " + "；".join(extra) if extra else "") + "。请刷新页面。"
            )
            st.rerun()
        else:
            st.error(result.get("error") or "恢复失败")


def _prod_migration_panel() -> None:
    """数据库版本迁移：状态 / 计划 / 升级 / 回滚 / 索引指纹。"""
    st.caption("旧版本升级 · 版本审计 · 可逆回滚 · 解析配置指纹；结构回滚请优先用备份恢复。")
    try:
        state = migrationstore.status(dbmod.database())
    except Exception as exc:
        st.warning(f"读取 schema 状态失败：{exc}")
        return
    healthy = state["healthy"]
    mark = "🟢" if healthy else "🔴"
    st.markdown(
        f"{mark} **当前 v{state['current']}** / 最新 v{state['latest']} · "
        f"后端 {state['backend']} · 待迁移 {state['pending'] or '无'}"
    )
    if state["failures"]:
        st.error("存在迁移失败记录：")
        for fail in state["failures"][:5]:
            st.caption(f"v{fail['version']} {fail['name']} · {fail['applied']} · {fail['detail']}")
    st.markdown("**迁移历史**")
    for item in state["applied"]:
        applied = item["applied"] or "未执行"
        st.caption(f"- v{item['version']} {item['name']} — {applied}")
    col1, col2 = st.columns(2)
    with col1:
        steps = migrationstore.plan(dbmod.database())
        st.caption("待执行计划：" + ("、".join(f"v{s['version']} {s['name']}" for s in steps) or "无"))
        if st.button("执行升级到最新", key="prod_mig_up", use_container_width=True):
            try:
                result = migrationstore.migrate(dbmod.database())
                st.success(f"升级 v{result['from']} → v{result['to']}（{len(result['steps'])} 步）")
                st.rerun()
            except Exception as exc:
                st.error(f"升级失败：{exc}")
    with col2:
        target = st.number_input("回滚目标版本", min_value=0, max_value=int(state["current"]),
                                 value=0, step=1, key="prod_mig_target")
        if st.button("执行回滚", key="prod_mig_down", use_container_width=True):
            st.warning("结构性回滚不撤销数据导入，完整回滚请用「备份与恢复」里的 pre-restore 快照。")
            try:
                result = migrationstore.downgrade(dbmod.database(), int(target))
                st.success(f"回滚 v{result['from']} → v{result['to']}")
                st.rerun()
            except Exception as exc:
                st.error(f"回滚失败：{exc}")

    st.markdown("**索引指纹（解析配置）**")
    try:
        from src import vector_store as vs

        st.code(vs.index_fingerprint(), language="text")
        st.json(vs.index_fingerprint_fields())
        st.caption("上述任一字段变化都会生成新集合名，旧索引自动失效需重建。")
    except Exception as exc:
        st.warning(f"读取指纹失败：{exc}")


@st.dialog("生产化中心", width="large")
def production_hub_dialog() -> None:
    """企业级生产化能力：质量评估 / 可信度 / 高可用 / 备份恢复。"""
    _ws_lead(
        "质量、可信度与高可用",
        "自动化测试 · RAG 质量评估 · 检索与答案可信度 · 幻觉检测 · 熔断 · 备份恢复",
    )
    tabs = st.tabs(
        ["质量评估", "幻觉检测", "高可用熔断", "备份与恢复", "数据库迁移"]
    )
    with tabs[0]:
        _prod_quality_panel()
    with tabs[1]:
        _prod_detector_panel()
    with tabs[2]:
        _prod_resilience_panel()
    with tabs[3]:
        _prod_backup_panel()
    with tabs[4]:
        _prod_migration_panel()


@st.dialog("系统管理", width="large")
def system_hub_dialog(me) -> None:
    """产品化能力统一面板：角色 / Key / 调用统计 / 用量 / 日志监控。"""
    _ws_lead(
        "用户、Key、用量与日志",
        "多用户与角色 · API Key 生命周期 · 调用统计 · 用量配额 · 系统日志",
    )
    tabs = st.tabs(["用户与角色", "API Key", "API 调用统计", "用户使用量", "系统日志"])
    with tabs[0]:
        _sys_roles_panel(me)
    with tabs[1]:
        _sys_keys_panel(me)
    with tabs[2]:
        _sys_api_stats_panel()
    with tabs[3]:
        _sys_usage_panel(me)
    with tabs[4]:
        _sys_logs_panel()


@st.dialog("删除选中文档", width="small")
def bulk_delete_confirm(ids: list[str]) -> None:
    st.warning(f"将删除选中的 {len(ids)} 份文档及其向量索引，此操作不可恢复。")
    c1, c2 = st.columns(2)
    if c1.button("确认删除", type="primary", use_container_width=True):
        removed = 0
        for doc_id in ids:
            try:
                delete_document(doc_id)
                removed += 1
            except Exception as exc:
                flash("err", f"删除失败：{exc}")
        qa_cache.invalidate(kb_id)
        oplog.log("delete_document", target=f"批量 {removed} 份", kb_id=kb_id)
        st.session_state.pop("bulk_delete_pending", None)
        st.session_state.pop("bulk_delete_ids", None)
        flash("ok", f"已删除 {removed} 份文档")
        st.rerun()
    if c2.button("取消", use_container_width=True):
        st.session_state.pop("bulk_delete_pending", None)
        st.session_state.pop("bulk_delete_ids", None)
        st.rerun()


# ---------------------------- 常驻侧栏导航 ----------------------------
# 一组功能面板既可作为大弹窗打开（保留旧入口 / 文档行下钻），也能在主区
# 以「工作区视图」呈现。这里只描述菜单与到原函数的映射，不复制任何业务 UI。
#
# group: 侧栏分组；key: session_state.workspace_view 的值；
# title: 主区标题；call: 原 dialog 函数的包装器（用 __wrapped__ 取到裸函数体）。
WORKSPACE_VIEWS: dict[str, dict] = {
    "stats": {
        "label": "数据统计", "group": "工作台", "icon": ":material/bar_chart:",
        "title": "知识库统计", "call": kb_stats_dialog,
    },
    "knowledge": {
        "label": "知识管理", "group": "工作台", "icon": ":material/inventory_2:",
        "title": "知识管理", "call": knowledge_hub_dialog,
    },
    "nebula": {
        "label": "星云图谱", "group": "工作台", "icon": ":material/hub:",
        "title": "星云知识图谱", "call": nebula_view,
        # 沉浸式视图：自己画标题栏，不要再叠一层通用标题与返回按钮。
        "subtitle": "", "bare": True,
    },
}
WORKSPACE_GROUPS = ("工作台", "能力", "连接")


# ---------------------------- 命令面板 ----------------------------
# 侧栏每多一项，菜单就更挤一分。命令面板是另一条路：功能不进侧栏，
# 靠关键词搜出来。加新功能只要往 _build_commands 里补一行，不用再动导航。
#
# 这里只描述「有哪些命令」，执行统一走 _exec_command —— 集中在一处的好处是
# 以后要加权限判断、埋点或操作日志，只改一个地方。
_COMMAND_HINTS = {
    "stats": ("知识库统计", "文档数、切片数、每日提问、Token 费用", ["统计", "数据", "用量", "费用"]),
    "knowledge": ("知识管理", "版本、摘要、图谱、标签", ["版本", "摘要", "标签"]),
    "nebula": ("星云图谱", "实体与关系环形图", ["图谱", "实体", "关系", "graph"]),
}


def _build_commands(docs: list[dict]) -> list[dict]:
    """把页面、文档、对话、操作拼成一张可搜索的表。

    每次渲染都重建：文档和对话随时会变，做缓存反而要处理失效，
    这点数据量不值得。
    """
    items: list[dict] = []

    for key, spec in WORKSPACE_VIEWS.items():
        label, hint, kw = _COMMAND_HINTS.get(
            key, (spec.get("label", key), spec.get("title", ""), [])
        )
        items.append({
            "id": f"view:{key}",
            "label": label,
            "hint": hint,
            "keywords": list(kw) + [str(spec.get("label", ""))],
            "group": "页面",
        })

    # 文档：把文件类型也塞进关键词，输入「pdf 手册」能同时命中两段
    for doc in docs[:200]:
        name = str(doc.get("name") or "").strip()
        if not name:
            continue
        items.append({
            "id": f"doc:{doc['id']}",
            "label": name,
            "hint": "打开文档详情",
            "keywords": [kind_key(name)],
            "group": "文档",
        })

    # 对话：只取当前库最近 50 条，再多面板会变慢，也搜不过来
    try:
        for conv in chatstore.list_conversations(current_user.id, kb_id)[:50]:
            items.append({
                "id": f"conv:{conv['id']}",
                "label": str(conv.get("title") or "未命名对话"),
                "hint": "继续这段对话",
                "keywords": ["对话", "历史", "续聊"],
                "group": "对话",
            })
    except Exception:
        # 历史读不出来（目录没权限、旧格式）不该让整个面板不可用
        pass

    items.extend([
        {
            "id": "action:admin",
            "label": "打开管理后台",
            "hint": "用户、知识库权限、API Key、日志、任务、模型、监控、评估",
            "keywords": ["后台", "设置", "管理", "admin", "模型", "用户", "key", "密钥"],
            "group": "操作",
        },
        {
            "id": "action:clear_chat",
            "label": "开始新对话",
            "hint": "清空当前上下文，文档和索引不受影响",
            "keywords": ["新对话", "清空", "重开", "reset"],
            "group": "操作",
        },
        {
            "id": "action:toggle_nav",
            "label": "收起 / 展开侧栏",
            "hint": "给内容区腾出宽度",
            "keywords": ["侧栏", "收起", "折叠"],
            "group": "操作",
        },
    ])
    return items


def _exec_command(cmd_id: str) -> None:
    """执行命令面板的选中项。

    每个分支只改 session_state，最后统一 rerun 一次 ——
    避免在命令内部直接渲染，导致和现有布局打架。
    """
    kind, _, value = cmd_id.partition(":")

    if kind == "view":
        st.session_state.workspace_view = value
        st.session_state["assist_open"] = False
        st.session_state["_panel_in_main"] = False
        st.rerun()

    if kind == "doc":
        st.session_state.detail_doc_id = value
        st.session_state.workspace_view = ""
        st.session_state["assist_open"] = False
        st.rerun()

    if kind == "conv":
        conv = chatstore.get_conversation(current_user.id, kb_id, value)
        if conv:
            st.session_state.messages = conv.get("messages") or []
            st.session_state.conv_id = value
            st.session_state.pending = None
            st.session_state.greeting_ts = time.time()
            st.session_state.workspace_view = ""
        st.rerun()

    if kind == "action":
        if value == "admin":
            st.session_state["show_admin"] = True
        elif value == "clear_chat":
            st.session_state.messages = []
            st.session_state.conv_id = None
            st.session_state.pending = None
            st.session_state.greeting_ts = time.time()
            flash("ok", "已开始新对话")
        elif value == "toggle_nav":
            st.session_state.nav_collapsed = not bool(st.session_state.nav_collapsed)
        st.rerun()


def _detail_activity(doc: dict, kb_id: str, limit: int = 4) -> list[dict]:
    """取与该文档相关的最近操作日志（按文件名匹配 target）。"""
    rows = oplog.recent(limit=200, kb_id=kb_id)
    name = doc.get("name", "")
    matched = [r for r in rows if name and name in str(r.get("target", ""))]
    return (matched or rows)[:limit]


def render_source_detail_panel(doc: dict, kb_id: str, fingerprint: str) -> None:
    """右栏「文档详情」面板：对齐设计稿 Source Details 的信息密度。

    所有数值都来自真实登记项 / 日志 / 统计，不用占位数字：
      - 片段数 = 登记表 chunks；覆盖率 = 是否已按当前指纹索引
      - 最近活动 = oplog 里与该文档相关的条目
    """
    if not doc:
        st.html(
            '<div class="detail-wrap"><div class="detail-empty"><div class="detail-empty-ic">▤</div>'
            "<b>还没有选中文档</b>"
            '<span>在中间列表点文件名，这里会显示它的索引状态与活动记录</span></div></div>'
        )
        return

    st.html('<div class="detail-wrap">')
    name = doc.get("name", "未命名")
    label, cls = DOC_KINDS.get(suffix(name), ("FILE", "txt"))
    ok_index = doc.get("index") == fingerprint
    chunks = int(doc.get("chunks", 0) or 0)
    parsed = doc.get("parsed") or {}

    # 头部：文件名 + 域名（这里用知识库名当来源）+ 状态徽章
    st.html(
        '<div class="detail-head">'
        f'<div class="detail-docico {cls}">{label}</div>'
        '<div class="detail-idtxt">'
        f'<div class="detail-name" title="{html.escape(name)}">{html.escape(name)}</div>'
        f'<div class="detail-domain">{html.escape(kb_name)} · {html.escape(doc.get("path", "").split(chr(92))[-1].split("/")[-1] or name)}</div>'
        "</div>"
        + ('<span class="detail-badge ok">已索引</span>'
           if ok_index else '<span class="detail-badge warn">待重建</span>')
        + "</div>"
    )

    # 三个指标：片段 / 大小 / 状态
    st.html(
        '<div class="detail-metrics">'
        f'<div class="dm"><span>索引片段</span><b>{chunks}</b><i>个</i></div>'
        f'<div class="dm"><span>文件大小</span><b>{html.escape(str(doc.get("size", "—")))}</b></div>'
        f'<div class="dm"><span>索引状态</span><b>{"最新" if ok_index else "过期"}</b></div>'
        "</div>"
    )

    # 详情字段
    fields = [
        ("类型", label),
        ("连接器", "本地文件解析"),
        ("解析", parse_note(parsed) or "纯文本"),
        ("最后索引", human_time(doc.get("indexed_at", ""))),
        ("指纹", str(doc.get("index", ""))[:12] or "—"),
    ]
    st.html(
        '<div class="detail-fields">'
        + "".join(
            f'<div class="df"><span>{html.escape(k)}</span><b title="{html.escape(str(v))}">{html.escape(str(v))}</b></div>'
            for k, v in fields
        )
        + "</div>"
    )

    # 两条进度条：覆盖率（是否按当前指纹索引）/ 解析完整度（识别到的表格/图述数）
    coverage = 100 if ok_index else 0
    detail_bits = (1 if parsed.get("tables") else 0) + (1 if parsed.get("vision") else 0) + (1 if parsed.get("ocr") else 0)
    richness = min(100, detail_bits * 34)
    st.html(
        '<div class="detail-bars">'
        f'<div class="db"><div class="db-top"><span>索引覆盖率</span><b>{coverage}%</b></div>'
        f'<div class="db-track"><i class="{"ok" if ok_index else "warn"}" style="width:{coverage}%"></i></div></div>'
        f'<div class="db"><div class="db-top"><span>结构化解析</span><b>{richness}%</b></div>'
        f'<div class="db-track"><i style="width:{richness}%"></i></div></div>'
        "</div>"
    )

    # 标签
    tag_bits = "".join(
        f'<span class="detail-tag">{html.escape(t)}</span>' for t in (doc.get("tags") or [])[:5]
    )
    st.html(
        '<div class="detail-section-title">标签</div>'
        '<div class="detail-tags">'
        + (tag_bits or '<span class="detail-tag muted">无标签</span>')
        + "</div>"
    )

    # 最近活动
    acts = _detail_activity(doc, kb_id)
    act_rows = "".join(
        f'<div class="da"><i class="dot {"ok" if a.get("ok") else "warn"}"></i>'
        f'<div><b>{html.escape(str(a.get("action_label") or a.get("action", "操作")))}</b>'
        f'<span>{html.escape(str(a.get("detail") or a.get("target", ""))[:60])}</span></div>'
        f'<time>{html.escape(str(a.get("ts", ""))[5:16])}</time></div>'
        for a in acts
    )
    st.html(
        '<div class="detail-section-title">最近活动</div>'
        '<div class="detail-activity">' + (act_rows or '<div class="da muted">暂无记录</div>') + "</div>"
    )

    # 底部操作：同步索引 / 管理版本摘要（复用 knowledge_hub_dialog）
    st.html('<div class="detail-actions">')
    act_cols = st.columns([1.2, 1], gap="small")
    with act_cols[0]:
        if st.button(
            "同步索引", key="detail_sync", icon=(":material/sync:" if ok_index else ":material/restart_alt:"),
            type="primary", use_container_width=True,
            help="重新解析这份文档并更新向量，即使指纹未变",
        ):
            with st.spinner("正在重建这份文档的索引…"):
                try:
                    result = reindex_document(doc["id"], kb_id=kb_id)
                    qa_cache.invalidate(kb_id)
                    oplog.log("rebuild", target=name, kb_id=kb_id,
                              detail=f"单文档同步 {result.get('chunks', 0)} 片段")
                    flash("ok", f"已同步《{name}》，共 {result.get('chunks', 0)} 个片段")
                except Exception as exc:
                    flash("err", f"同步失败：{exc}")
            st.rerun()
    with act_cols[1]:
        if st.button(
            "版本与摘要", key="detail_km", icon=":material/manage_history:",
            use_container_width=True, help="查看版本、摘要与知识图谱",
        ):
            knowledge_hub_dialog(kb_id, kb_name, doc=doc)
    st.html("</div>")  # detail-actions
    st.html("</div>")  # detail-wrap


def render_workspace_view(view: str, kb_id: str, kb_name: str, me) -> None:
    """在主区渲染一个工作区视图，复用对应 dialog 的原函数体。"""
    spec = WORKSPACE_VIEWS.get(view)
    if not spec:
        return
    # key 带 view：切换导航时节点重建才有入场动画；同一视图内 rerun 则不会反复闪
    with st.container(key=f"workspace_view_{view}"):
        if not spec.get("bare"):
            # 统一的工具栏：左侧返回、中间标题、右侧「问助手」。
            # 之前返回按钮挂在整块内容最下面，21px 大标题又单独占一行，
            # 层级像网页而不像 Apple 的工具栏；现在对齐到同一条 44px 基线上。
            opened = bool(st.session_state.get("assist_open"))
            with st.container(key="view_bar"):
                # 返回按钮只占一小格，标题紧挨着它左对齐铺开，右侧动作贴内容区右沿。
                # 之前三栏等宽、标题居中，副标题和标签页却从左沿起排，顶部看着是歪的。
                bar = st.columns(
                    # 助手打开时中栏只剩 447px，返回键那格要留够 130px，
                    # 否则「返回知识库」会被截成「返回知…」
                    [1.5, 3.6] if opened else [0.88, 5.5, 0.95],
                    vertical_alignment="center",
                )
                with bar[0]:
                    if st.button(
                        "返回知识库",
                        key="panel_back",
                        icon=":material/arrow_back:",
                        type="tertiary",
                    ):
                        st.session_state.workspace_view = ""
                        st.session_state["assist_open"] = False
                        st.rerun()
                with bar[1]:
                    st.html(
                        f'<div class="lib-title panel-title is-start">'
                        f'{html.escape(spec["title"])}</div>'
                        + (f'<div class="panel-sub is-start">'
                           f'{html.escape(spec["subtitle"])}</div>'
                           if spec.get("subtitle") else "")
                    )
                if not opened:
                    with bar[2]:
                        # 末列由 CSS 收成 flex 右对齐，按钮按内容定宽，贴在右沿上
                        if st.button(
                            "问助手",
                            key="view_assist_toggle",
                            icon=":material/forum:",
                            help="在右侧调出 AI 助手，边看页面边提问",
                        ):
                            st.session_state["assist_open"] = True
                            st.rerun()
        fn = getattr(spec["call"], "__wrapped__", spec["call"])
        st.session_state["_panel_in_main"] = True
        try:
            if view in ("tasks", "production"):
                fn()
            elif view == "system":
                fn(me)
            else:
                fn(kb_id, kb_name)
        finally:
            st.session_state["_panel_in_main"] = False


# 登出：放在登录门之后、控件实例化之前处理
if st.session_state.pop("logout_pending", False):
    token = _query_token()
    if token:
        auth.drop_session(token)
    # 显式退出必须同时清掉本机保持登录的令牌，否则下次打开又自动进去了。
    auth.clear_remembered_session()
    _drop_query_token()
    auth.reset_current_user()
    oplog.log("logout", target=current_user.username, user=current_user, ip="local")
    st.session_state.messages = []
    st.rerun()


# ---------------------------- 状态 ----------------------------
st.session_state.setdefault("messages", [])
st.session_state.setdefault("pending", None)
st.session_state.setdefault("greeting_ts", time.time())
st.session_state.setdefault("doc_filter", "all")
# 工作区视图默认占满右侧两栏；用户点「问助手」才把右栏调出来
st.session_state.setdefault("assist_open", False)
st.session_state.setdefault("avatar_saved", None)
# 对话模式：问答（原生 RAG）/ 技能（固定流程）/ Agent（模型自己选工具）/ 工作流（自编排）
st.session_state.setdefault("chat_mode", "问答")
# 右栏面板：助手（问答）/ 详情（选中文档的 Source Details）
st.session_state.setdefault("right_panel", "助手")
st.session_state.setdefault("detail_doc_id", "")
st.session_state.setdefault("skill_pick", None)
st.session_state.setdefault("last_skill", None)
st.session_state.setdefault("mode_notice", "")
# 对话历史：当前会话 id（首条消息时落盘创建）
st.session_state.setdefault("conv_id", None)
# 文档标签筛选（左栏点标签即启用，检索范围同步收窄）
st.session_state.setdefault("tag_filter", "")
# 工作流编辑草稿：dialog 里增删步骤的暂存区
st.session_state.setdefault("wf_steps", [])

# 「恢复默认」要清掉控件状态，必须赶在任何控件实例化之前处理
if st.session_state.pop("profile_reset_pending", False):
    reset_profile()
    for widget_key in ("profile_name", "profile_avatar", "avatar_saved"):
        st.session_state.pop(widget_key, None)
    st.rerun()

profile = load_profile()

active_kb = kbstore.active_kb()
kb_id = active_kb["id"]
kb_name = active_kb["name"]

docs = list_documents()
st.session_state.docs_cache = docs
chunk_total = count_chunks()
stale = stale_documents()
st.session_state.stale_count = len(stale)
fingerprint = current_fingerprint()

counts = {"all": len(docs), "pdf": 0, "word": 0, "text": 0, "sheet": 0, "image": 0}
for doc in docs:
    key = kind_key(doc.get("name", ""))
    if key in counts:
        counts[key] += 1

if st.session_state.doc_filter not in counts:
    st.session_state.doc_filter = "all"

visible = [
    doc for doc in docs
    if st.session_state.doc_filter == "all"
    or kind_key(doc.get("name", "")) == st.session_state.doc_filter
]

# 标签筛选：与类型筛选叠加，同时作用于列表与问答范围
if st.session_state.get("tag_filter"):
    visible = [
        doc for doc in visible
        if st.session_state.tag_filter in (doc.get("tags") or [])
    ]

orphans = orphan_chunks()


# 批量删除二次确认（在三栏渲染前处理，避免与对话框嵌套冲突）
if st.session_state.pop("bulk_delete_pending", False):
    bulk_delete_confirm(list(st.session_state.get("bulk_delete_ids") or []))


# ---------------------------- 命令面板 ----------------------------
# 面板是模态的：只要 cmd_open 还开着，每一次 rerun 都由它接管渲染。
# 选中项写进 cmd_pick 后立刻消费——放在三栏之前，命令跳转后整页重绘更自然。
if st.session_state.get("cmd_open"):
    command_palette.render(_build_commands(docs))

_cmd_pick = st.session_state.pop("cmd_pick", None)
if _cmd_pick:
    _exec_command(_cmd_pick)


# ---------------------------- 三栏 ----------------------------
# 侧栏收起：不是「把文字藏起来」，而是真的换成图标轨。
# 靠 CSS 隐藏文字会留下两个箭头、被截断的 selectbox、换行的开关，观感很糟；
# 这里按 _nav_collapsed 分支渲染，宽度也收紧到 73px。
_ui_mark("数据/状态准备完成 → 开始三栏渲染")
st.session_state.setdefault("nav_collapsed", False)
_nav_collapsed = bool(st.session_state.nav_collapsed)
_nav_ratio = 0.17 if _nav_collapsed else 0.8
with st.container(key="shell"):
    # 工作区视图默认占满右侧两栏：用户点菜单是想「做这件事」，
    # 不是想在旁边继续聊天。只有主动点「问助手」才恢复三栏（中栏 + 助手）。
    _view_key = st.session_state.get("workspace_view") or ""
    _assist_open = bool(st.session_state.get("assist_open"))
    _split = (not _view_key) or (_assist_open and _view_key != "nebula")
    if _split:
        nav_col, lib_col, chat_col = st.columns([_nav_ratio, 1.24, 1.5], gap="small")
    else:
        nav_col, lib_col = st.columns([_nav_ratio, 2.74], gap="small")
        chat_col = None
        # Streamlit 切视图时旧 DOM 可能残留一帧，显式隐藏右栏避免闪现。
        st.html("<style>div.st-key-chat_col{display:none !important;}</style>")

    # ======================= 左栏 =======================
    with nav_col:
        with st.container(key="nav_col"):
            with st.container(key="nav_top"):

                st.html(brand_style(profile))
                # 品牌行：展开态是「logo + 搜索 + 收起」，收起态只留一枚标记与展开按钮
                if _nav_collapsed:
                    st.html(
                        '<div class="brand-logo brand-logo--rail">'
                        '<span class="brand-mark">✦</span></div>'
                    )
                    if st.button(
                        "展开侧栏",
                        key="nav_collapse_btn",
                        icon=":material/chevron_right:",
                        type="tertiary",
                        use_container_width=True,
                        help="展开侧栏",
                    ):
                        st.session_state.nav_collapsed = False
                        st.rerun()
                else:
                    brand_row = st.columns([1.55, 0.42, 0.42], vertical_alignment="center")
                    with brand_row[0]:
                        st.html(
                            '<div class="brand-logo"><span class="brand-mark">✦</span>'
                            '<span class="brand-text">MyRAG AI</span></div>'
                        )
                    with brand_row[1]:
                        if st.button(
                            "搜索",
                            key="nav_search_btn",
                            icon=":material/search:",
                            type="tertiary",
                            use_container_width=True,
                            help="命令面板：搜页面、文档、对话和操作",
                        ):
                            # 先清查询词再开：面板里的 text_input 还没实例化，
                            # 此刻赋值是安全的（反过来在面板里清会踩 widget 锁）
                            st.session_state["cmd_q"] = ""
                            st.session_state["cmd_open"] = True
                            st.rerun()
                    with brand_row[2]:
                        if st.button(
                            "收起侧栏",
                            key="nav_collapse_btn",
                            icon=":material/chevron_left:",
                            type="tertiary",
                            use_container_width=True,
                            help="收起侧栏",
                        ):
                            st.session_state.nav_collapsed = True
                            st.rerun()

                with st.popover(
                    profile["name"],
                    key="brand_menu",
                    on_change="rerun",
                    use_container_width=True,
                ):
                    st.caption(
                        f"{current_user.display} · "
                        f"{auth.ROLE_LABEL.get(current_user.role, current_user.role)}"
                        + (f" · {current_user.email}" if current_user.email else "")
                    )
                    if current_user.is_admin:

                        def _open_admin_cb():
                            # 回调在下一轮渲染、控件实例化之前执行：
                            # 先收起弹出菜单（否则浮层会压在对话框上面），再打开管理后台
                            st.session_state["brand_menu"] = False
                            st.session_state.show_admin = True

                        st.button(
                            "管理后台",
                            key="open_admin_btn",
                            icon=":material/admin_panel_settings:",
                            on_click=_open_admin_cb,
                            use_container_width=True,
                        )
                    st.divider()
                    st.caption("账号资料")
                    uploaded_avatar = st.file_uploader(
                        "头像",
                        type=["png", "jpg", "jpeg", "webp"],
                        key="profile_avatar",
                    )
                    if (
                        uploaded_avatar is not None
                        and st.session_state.get("avatar_saved") != uploaded_avatar.file_id
                    ):
                        st.session_state.avatar_saved = uploaded_avatar.file_id
                        try:
                            save_avatar(uploaded_avatar.getvalue())
                            flash("ok", "头像已更新")
                        except ValueError as exc:
                            flash("err", str(exc))
                        st.rerun()

                    st.text_input(
                        "显示名称",
                        value=profile["name"],
                        key="profile_name",
                        max_chars=24,
                    )
                    save_col, reset_col = st.columns(2)
                    if save_col.button(
                        "保存", key="profile_save", use_container_width=True, type="primary"
                    ):
                        save_name(st.session_state.profile_name)
                        flash("ok", "名称已保存")
                        st.rerun()
                    if reset_col.button(
                        "恢复默认", key="profile_reset", use_container_width=True
                    ):
                        st.session_state.profile_reset_pending = True
                        st.rerun()
                    st.caption("自动裁成正方形并缩到 128px，只保存在本机 data/ 下。")
                    if AUTH_ENABLED:
                        st.divider()
                        if st.button(
                            "退出登录",
                            key="logout_btn",
                            icon=":material/logout:",
                            use_container_width=True,
                        ):
                            st.session_state.logout_pending = True
                            st.rerun()

            with st.container(key="nav_mid"):

                # ---------- 导航辅助：场景分组 / 统一按钮 ----------
                st.session_state.setdefault("workspace_view", "")
                # 菜单裁剪后，旧会话里可能还残留已下线视图的 key，落回首页。
                if st.session_state["workspace_view"] not in WORKSPACE_VIEWS:
                    st.session_state["workspace_view"] = ""

                def _nav_head(title: str) -> None:
                    """场景分组：展开态是一行弱化的小标签，收起态只留一条发丝分隔线。"""
                    if _nav_collapsed:
                        st.html('<div class="nav-rail-sep"></div>')
                        return
                    st.html(f'<div class="nav-sec-title">{html.escape(title)}</div>')

                def _nav_go(view_key: str) -> None:
                    """导航点击的实际动作，挂在按钮的 on_click 上。

                    原来写成 if st.button(...): 改 state; st.rerun()。那个
                    st.rerun() 会把当前这一轮脚本直接掐断、再从头跑一遍，
                    等于每切一次页面要跑两轮完整脚本 + 两次 websocket 往返
                    （探针日志里能看到成对的 rerun：第一轮只跑到左栏就停）。
                    on_click 回调是在下一次 rerun 之前执行的，state 改完这轮
                    直接渲染新页面，选中态和主区同时正确，只付一次成本。
                    """
                    cur = st.session_state.get("workspace_view") or ""
                    st.session_state.workspace_view = "" if cur == view_key else view_key
                    st.session_state["_panel_in_main"] = False
                    # 换页面时把助手收起：默认铺满两栏，需要再点「问助手」。
                    st.session_state["assist_open"] = False

                def _nav_home() -> None:
                    """回到「全部文档」首页。同样走 on_click 回调，省一轮 rerun。"""
                    st.session_state.doc_filter = "all"
                    st.session_state.workspace_view = ""
                    st.session_state["assist_open"] = False

                def _nav_filter(doc_type: str) -> None:
                    """侧栏文档类型筛选。回调里改 state，本轮直接按新类型渲染。"""
                    st.session_state.doc_filter = doc_type

                def _nav_btn(view_key: str, key_suffix: str = "") -> None:
                    spec = WORKSPACE_VIEWS[view_key]
                    current = st.session_state.workspace_view
                    st.button(
                        spec["label"],
                        key=f"nav_btn_{key_suffix or view_key}",
                        icon=spec["icon"],
                        use_container_width=True,
                        type="primary" if current == view_key else "secondary",
                        # 展开态按钮上已经写着页面名，再挂 help 只会在鼠标停留
                        # 时弹一个浮层挡住下面的菜单项，切换时看着界面一直在动。
                        help=spec["label"] if _nav_collapsed else None,
                        on_click=_nav_go,
                        args=(view_key,),
                    )

                # ---------- 场景 1：工作台 ----------
                with st.container(key="nav_sec_workbench"):
                    _nav_head("工作台")
                    if _nav_collapsed:
                        if st.button(
                            "搜索",
                            key="nav_search",
                            icon=":material/search:",
                            use_container_width=True,
                            help="命令面板",
                        ):
                            st.session_state["cmd_q"] = ""
                            st.session_state["cmd_open"] = True
                            st.rerun()

                    st.button(
                        "全部文档",
                        key="nav_all",
                        icon=":material/description:",
                        use_container_width=True,
                        # 只有「停在知识库首页」时首页才是选中态。
                        # 之前只看 doc_filter，于是点开任务中心后首页和任务中心会同时高亮。
                        type="primary"
                        if (
                            not st.session_state.get("workspace_view")
                            and st.session_state.doc_filter == "all"
                        )
                        else "secondary",
                        help="全部文档" if _nav_collapsed else "全部文档（含待重建的索引提示）",
                        on_click=_nav_home,
                    )

                    _nav_btn("stats")

                # ---------- 场景 2：知识资产 ----------
                with st.container(key="nav_sec_knowledge"):
                    _nav_head("知识资产")
                    kbs = kbstore.list_knowledge_bases()
                    kb_ids = [item["id"] for item in kbs]
                    if kb_id in kb_ids:
                        kb_index = kb_ids.index(kb_id)
                    else:
                        kb_index = 0

                    # 一个弹层收掉「切库 / 联合检索 / 建库改名删库」，
                    # 侧栏不再出现 selectbox + 开关 + 弹层三行叠在一起。
                    # 卡片按 HIG 重排：先确认「我在哪个库」，再是切换/联合检索、
                    # 新建、重命名、删除；每段一条发丝线，字段名升为分组标题，
                    # 全卡只留一个主操作（创建并切换），删除改用红色警示角色。
                    with st.popover(
                        kb_name,
                        key="kb_menu",
                        icon=":material/folder_open:",
                        use_container_width=True,
                    ):
                        st.html('<div class="kb-card-mark"></div>')
                        st.html(
                            '<div class="kb-card-head">'
                            '<div class="kb-card-eyebrow">当前知识库</div>'
                            f'<div class="kb-card-title">{html.escape(kb_name)}</div>'
                            f'<div class="kb-card-meta">{len(docs)} 篇文档 · {chunk_total} 个片段</div>'
                            "</div>"
                        )

                        with st.container(key="kb_sec_switch"):
                            st.html('<div class="kb-sec-title">切换知识库</div>')
                            picked_kb = st.selectbox(
                                "切换知识库",
                                kb_ids,
                                index=kb_index,
                                format_func=lambda value: (
                                    f"{next((k['name'] for k in kbs if k['id'] == value), value)}"
                                    f" · {kbstore.document_count(value)} 篇"
                                ),
                                key="kb_pick",
                                label_visibility="collapsed",
                            )
                            if picked_kb and picked_kb != kb_id:
                                goto_kb(picked_kb)

                            union_on = st.toggle(
                                "联合检索",
                                key="kb_union",
                                help=(
                                    "同时检索多个知识库：每个库各自走向量 + BM25，"
                                    "再用 RRF 统一排名，引用会标注来自哪个库。"
                                ),
                            )
                            union_kbs: list[str] = []
                            if union_on:
                                union_kbs = st.multiselect(
                                    "参与联合检索的知识库",
                                    kb_ids,
                                    default=[kb_id] if kb_id in kb_ids else kb_ids[:1],
                                    format_func=lambda value: next(
                                        (k["name"] for k in kbs if k["id"] == value), value
                                    ),
                                    key="kb_union_list",
                                    placeholder="选择 2 个以上知识库",
                                    label_visibility="collapsed",
                                )
                                if len(union_kbs) < 2:
                                    st.html(
                                        '<div class="kb-sec-note">'
                                        "至少选择 2 个知识库才会触发联合检索。"
                                        "</div>"
                                    )
                                elif st.session_state.get("tag_filter") or st.session_state.get("scope_idx"):
                                    st.html(
                                        '<div class="kb-sec-note">'
                                        "联合检索下忽略标签/问答范围筛选（那些范围只属于当前库）。"
                                        "</div>"
                                    )

                        with st.container(key="kb_sec_create"):
                            st.html('<div class="kb-sec-title">新建知识库</div>')
                            st.text_input(
                                "新建知识库",
                                placeholder="例如：产品手册",
                                key="new_kb_name",
                                max_chars=30,
                                label_visibility="collapsed",
                            )
                            if st.button(
                                "创建并切换",
                                key="kb_create",
                                icon=":material/add:",
                                use_container_width=True,
                                type="primary",
                            ):
                                try:
                                    created = kbstore.create_knowledge_base(
                                        st.session_state.new_kb_name
                                    )
                                    flash("ok", f"已创建知识库「{created['name']}」")
                                    goto_kb(created["id"])
                                except ValueError as exc:
                                    flash("err", str(exc))
                                    st.rerun()

                        with st.container(key="kb_sec_rename"):
                            st.html('<div class="kb-sec-title">重命名</div>')
                            rename_col, save_col = st.columns(
                                [2.5, 1], vertical_alignment="bottom"
                            )
                            with rename_col:
                                st.text_input(
                                    "重命名当前知识库",
                                    value=kb_name,
                                    key="rename_kb_name",
                                    max_chars=30,
                                    label_visibility="collapsed",
                                )
                            with save_col:
                                if st.button(
                                    "保存", key="kb_rename", use_container_width=True
                                ):
                                    try:
                                        kbstore.rename_knowledge_base(
                                            kb_id, st.session_state.rename_kb_name
                                        )
                                        flash("ok", "知识库名称已更新")
                                        st.session_state.pop("rename_kb_name", None)
                                        st.rerun()
                                    except ValueError as exc:
                                        flash("err", str(exc))
                                        st.rerun()

                        with st.container(key="kb_sec_danger"):
                            # 删除是低频且不可逆的动作：默认折叠，标题用警示红，
                            # 展开后仍需勾选确认。既让卡片矮下来（常规态一屏放得下），
                            # 也符合 HIG「破坏性操作不该和主操作争注意力」。
                            with st.expander("删除知识库", expanded=False):
                                st.html(
                                    '<div class="kb-sec-note">'
                                    "会连同该库的文档与向量索引一起移除，不可恢复。"
                                    "</div>"
                                )
                                st.checkbox(
                                    "我确认删除这个知识库",
                                    key="kb_del_confirm",
                                    disabled=len(kbs) <= 1,
                                )
                                if st.button(
                                    "删除当前知识库",
                                    key="kb_delete",
                                    icon=":material/delete:",
                                    use_container_width=True,
                                    disabled=len(kbs) <= 1
                                    or not st.session_state.get("kb_del_confirm"),
                                ):
                                    try:
                                        from src.vector_store import drop_kb_cache

                                        kbstore.delete_knowledge_base(kb_id, confirm=True)
                                        drop_kb_cache(kb_id)
                                        flash("ok", f"已删除知识库「{kb_name}」")
                                        goto_kb(kbstore.active_kb_id())
                                    except (ValueError, KeyError) as exc:
                                        flash("err", str(exc))
                                        st.rerun()

                    _nav_btn("knowledge")
                    _nav_btn("nebula")

                    # 文档类型是最高频的筛选维度，直接铺在侧栏常显，
                    # 不再藏进「筛选与状态」弹层里、每次多点一次。
                    # 收起态（73px 轨道）整段不渲染：HTML 标题不会跟着隐藏，
                    # 按钮又只剩图标，堆在一起会变成一串空心胶囊。
                    if not _nav_collapsed:
                        st.html('<div class="nav-mini-title">文档类型</div>')
                        st.html(
                            '<div class="tree-head"><span class="ic">'
                            + nav_icon(
                                "M3 7.5A1.5 1.5 0 0 1 4.5 6h4l2 2h9A1.5 1.5 0 0 1 21 9.5v8"
                                "A1.5 1.5 0 0 1 19.5 19h-15A1.5 1.5 0 0 1 3 17.5z"
                            )
                            + f'</span><span class="lbl">知识库文件</span><b>{len(docs)}</b></div>'
                        )
                        for key, _label, _icon in FILTERS[1:]:
                            st.button(
                                FILTER_LABEL[key],
                                key=f"navsub_{key}",
                                use_container_width=True,
                                type="primary"
                                if st.session_state.doc_filter == key
                                else "secondary",
                                # 同样用回调：文档类型是点得最频的几个键之一
                                on_click=_nav_filter,
                                args=(key,),
                            )

                        # 索引状态原来藏在「标签与状态」弹层里，要点击才看得到；
                        # 但「有没有待重建」直接决定要不要去重建索引，属于一看就
                        # 该知道的库级状态，跟文档类型一样常显。
                        indexed = max(len(docs) - len(stale), 0)
                        cov = round(indexed / len(docs) * 100) if docs else 0
                        state_rows = [("ok", "已索引", indexed)]
                        if stale:
                            state_rows.append(("warn", "待重建", len(stale)))
                        if orphans:
                            state_rows.append(("warn", "孤立片段", orphans))
                        state_rows.append(("", "片段总数", chunk_total))
                        cov_tone = "#12A06B" if cov >= 80 else ("#E09A2B" if cov > 0 else "#C6CBD3")
                        st.html(
                            '<div class="nav-mini-title">索引状态</div>'
                            + "".join(
                                f'<div class="tag"><i class="dot {tone}"></i>{html.escape(label)}'
                                f"<b>{value}</b></div>"
                                for tone, label, value in state_rows
                            )
                            + '<div class="mini-health">'
                            f'<div class="mini-health-bar"><span style="width:{cov}%;background:{cov_tone}"></span></div>'
                            '<div class="mini-health-text"><span>索引健康度</span>'
                            f"<b>{cov}%</b></div></div>"
                        )

                    # 只剩「文档标签」还需要弹层：没打过标签的库直接不渲染，
                    # 不留一个点进去空空的入口。
                    tag_map = all_tags()
                    if tag_map:
                        with st.popover(
                            f"文档标签 · {len(tag_map)}",
                            icon=":material/label:",
                            use_container_width=True,
                            help="按标签收窄列表与问答范围",
                        ):
                            for tag_name, count in list(tag_map.items())[:10]:
                                active_tag = st.session_state.get("tag_filter") == tag_name
                                if st.button(
                                    f"{tag_name}",
                                    key=f"navtag_{tag_name}",
                                    icon=":material/label:" if active_tag else None,
                                    use_container_width=True,
                                    type="primary" if active_tag else "secondary",
                                    help=(
                                        f"{count} 份文档 · 点击后列表与问答范围都收窄到这个标签"
                                        if not active_tag
                                        else "再次点击取消标签筛选"
                                    ),
                                ):
                                    st.session_state.tag_filter = "" if active_tag else tag_name
                                    st.rerun()

                # 数量右对齐：按当前统计动态注入伪元素内容
                st.html(
                    "<style>"
                    + "".join(
                        f'[class*="st-key-navsub_{k}"] button p::after{{content:"{counts[k]}";}}'
                        for k in ("pdf", "word", "text", "sheet", "image")
                    )
                    + f'[class*="st-key-nav_all"] button p::after{{content:"{counts["all"]}";}}'
                    + f'div[class*="st-key-kb_menu"] button p::after{{content:"{len(docs)} 篇";}}'
                    + "</style>"
                )

                # 原「AI 能力」「连接与治理」两组（前沿 RAG / AI 决策 / 平台生态）
                # 已下线；对应实现代码保留在 app.py 内，需要时可随时恢复入口。

            retrieval_filters: dict = {}

            with st.popover(
                "检索与索引设置",
                icon=":material/tune:",
                use_container_width=True,
                help="检索与索引设置",
            ):
                if len(docs) > 1:
                    options = [("全部文档", None)] + [
                        (doc["name"], [doc["id"]]) for doc in docs
                    ]
                    if st.session_state.get("scope_idx", 0) >= len(options):
                        st.session_state.scope_idx = 0
                    picked = st.selectbox(
                        "问答范围",
                        range(len(options)),
                        format_func=lambda i: options[i][0],
                        key="scope_idx",
                    )
                    scope_ids = options[picked][1]
                else:
                    scope_ids = None
                    st.caption("问答范围：全部文档")

                top_k = st.slider("召回片段数", 1, 10, TOP_K, key="top_k")
                default_gate = MIN_RERANK_SCORE if USE_RERANKER else MIN_SIMILARITY
                min_score = st.slider(
                    "相关度阈值",
                    0.0,
                    0.9,
                    float(default_gate),
                    0.05,
                    key="min_score",
                    help="低于该分数的片段会被丢弃；调高更严格，调低更宽松。",
                )

                _mode_keys = list(RAG_MODES)
                _mode_default = normalize_mode("")
                rag_mode = st.selectbox(
                    "检索架构",
                    _mode_keys,
                    index=_mode_keys.index(_mode_default),
                    format_func=lambda key: RAG_MODES[key],
                    key="rag_mode",
                    help=(
                        "自动：按问题类型选链（推荐）。\n"
                        "分层检索适合「总结类」，父子检索让上下文更完整，"
                        "图谱扩展适合问关系，多轮检索适合对比类问题。\n"
                        "高级模式用向量相似度做相关度判断，阈值含义与基线略有不同。"
                    ),
                )

                st.caption("元数据筛选（同时作用于列表与检索）")
                date_cols = st.columns(2)
                date_from = date_cols[0].date_input(
                    "导入起",
                    value=None,
                    key="date_from",
                    format="YYYY-MM-DD",
                )
                date_to = date_cols[1].date_input(
                    "导入止",
                    value=None,
                    key="date_to",
                    format="YYYY-MM-DD",
                )

                retrieval_filters: dict = {}
                if st.session_state.doc_filter != "all":
                    retrieval_filters["doc_types"] = [st.session_state.doc_filter]
                if date_from:
                    retrieval_filters["date_from"] = date_from.isoformat()
                if date_to:
                    retrieval_filters["date_to"] = date_to.isoformat()

                # 列表也按日期收窄：文案说「同时作用于列表与检索」就得做到
                if date_from or date_to:
                    low = date_from.isoformat() if date_from else ""
                    high = date_to.isoformat() if date_to else "9999-12-31"
                    visible = [
                        doc for doc in visible
                        if low <= str(doc.get("indexed_at", ""))[:10] <= high
                    ]

                active_bits = []
                if retrieval_filters.get("doc_types"):
                    active_bits.append(
                        "类型 " + "/".join(
                            FILTER_LABEL.get(t, t) for t in retrieval_filters["doc_types"]
                        )
                    )
                if date_from or date_to:
                    active_bits.append(
                        f"日期 {date_from or '不限'} ~ {date_to or '不限'}"
                    )
                st.caption(
                    "检索范围："
                    + ("、".join(active_bits) if active_bits else "当前库全部文档")
                )

                # 切片策略紧跟检索参数：改完就在同一屏，不用滚到底再回头
                st.divider()
                strategy_now = current_chunk_strategy()
                strategy_keys = list(CHUNK_STRATEGIES)
                if st.session_state.get("chunk_strategy_pick") not in strategy_keys:
                    st.session_state.chunk_strategy_pick = strategy_now
                st.selectbox(
                    "切片策略",
                    strategy_keys,
                    format_func=lambda key: CHUNK_STRATEGIES[key],
                    key="chunk_strategy_pick",
                    on_change=apply_chunk_strategy,
                    help=(
                        "段落优先：通用文档；按标题层级：手册 / 规范（片段带章节路径）；"
                        "按句子聚合：条款 / 法规（不切断整句）；固定窗口：排版混乱；"
                        "表格独立成块：参数表 / 报价单（大表按行切并重复表头）"
                    ),
                )

                if USE_RERANKER:
                    state, detail = reranker_status()
                    if state in ("missing", "error"):
                        st.caption(f"⚠️ {detail}：本次只用「向量 + BM25」融合结果。")

                # 重建按钮紧贴切片策略（换策略 / 换模型后第一件事就是重建），
                # 技术信息压到后面并合成两行，弹层才不至于把按钮挤到滚动区外
                st.divider()
                rebuild_cols = st.columns(2)
                if rebuild_cols[0].button(
                    "只更新过期文档",
                    use_container_width=True,
                    help="只重算索引指纹不一致的文档，其余不动",
                ):
                    with st.spinner("正在更新过期文档…"):
                        try:
                            report = rebuild_index(full=False)
                            qa_cache.invalidate(kb_id)
                            oplog.log("rebuild", target="过期文档", kb_id=kb_id,
                                      detail=f"更新 {report['rebuilt']} 份")
                            if report["rebuilt"]:
                                flash(
                                    "ok",
                                    f"已更新 {report['rebuilt']} 份文档，"
                                    f"跳过 {report['skipped']} 份，"
                                    f"新增 {report['chunks']} 个片段。",
                                )
                            elif report["skipped"]:
                                flash("ok", f"全部 {report['skipped']} 份文档索引都是最新的。")
                            else:
                                flash("warn", "知识库还是空的，无需重建。")
                            for name, reason in report.get("failed", []):
                                flash("err", f"{name}：{reason}")
                        except EmbeddingError as exc:
                            flash("err", str(exc))
                    st.rerun()

                if rebuild_cols[1].button(
                    "重建全部索引",
                    use_container_width=True,
                    type="primary",
                    help="清空当前库的向量后全部重算，换模型或改切片参数后使用",
                ):
                    with st.spinner("正在重新解析并向量化…"):
                        try:
                            report = rebuild_index(full=True)
                            qa_cache.invalidate(kb_id)
                            oplog.log("rebuild", target="全量重建", kb_id=kb_id,
                                      detail=f"重建 {report['rebuilt']} 份")
                            if report["rebuilt"]:
                                flash("ok", f"已重建 {report['rebuilt']} 份文档，共 {report['chunks']} 个片段。")
                            else:
                                flash("warn", "知识库还是空的，无需重建。")
                            for name, reason in report.get("failed", []):
                                flash("err", f"{name}：{reason}")
                        except EmbeddingError as exc:
                            flash("err", str(exc))
                    st.rerun()

                st.caption("提示：追问可以直接说「它多少钱」，系统会先改写成完整问题再检索。")

                if stale:
                    st.caption(
                        f"⚠️ {len(stale)} 份文档的索引来自旧参数，点上面的「只更新过期文档」即可修复。"
                    )

                # 技术信息放最末：换行聚成两组，省下弹层高度
                st.caption(
                    f"嵌入 {EMBEDDING_MODEL.split('/')[-1]} · "
                    f"切片 {CHUNK_SIZE}/{CHUNK_OVERLAP} · "
                    f"召回候选 {HYBRID_CANDIDATES}"
                    + (
                        f" · 重排 {RERANK_MODEL.split('/')[-1]}"
                        if USE_RERANKER
                        else " · 未启用重排"
                    )
                    + f"\n\n生成 {models.describe()} · 单文件上限 {MAX_UPLOAD_MB:.0f} MB"
                    f" · 索引指纹 {fingerprint}"
                )

            # 标签筛选同样收窄问答范围：scope_ids ∩ 标签文档
            if st.session_state.get("tag_filter"):
                tag_ids = set(document_ids_by_tags([st.session_state.tag_filter]))
                if scope_ids is None:
                    scope_ids = sorted(tag_ids)
                else:
                    scope_ids = [doc_id for doc_id in scope_ids if doc_id in tag_ids]

    # ======================= 中栏 =======================
    _ui_mark("左栏渲染完成 → 开始中栏")
    with lib_col:
        with st.container(key="lib_col"):
            if st.session_state.get("workspace_view"):
                render_workspace_view(
                    st.session_state.workspace_view, kb_id, kb_name, current_user
                )
                _ui_mark(f"中栏视图渲染完成：{st.session_state.workspace_view}")
            else:
                # ---- 顶部：面包屑 + 导入操作（设计稿的知识库 › 全部文档）----
                with st.container(key="lib_top"):
                    topbar = st.columns([1.0, 0.9, 0.7], vertical_alignment="center")
                    with topbar[0]:
                        st.html(
                            f'<div class="crumb">知识库 <span>›</span> {html.escape(kb_name)}</div>'
                        )
                    with topbar[1]:
                        st.button(
                            "新建文件夹",
                            key="new_folder_btn",
                            icon=":material/create_new_folder:",
                            help="在当前知识库下新建一个文件夹（用标签归类文档）",
                        )
                    with topbar[2]:
                        do_import = st.button(
                            "导入",
                            key="import_top_btn",
                            icon=":material/add:",
                            type="primary",
                            help="把选中的文件切片、向量化并写入知识库",
                        )

                # ---- 指标卡：文档总数 / 已索引 / 待重建 / 总大小 ----
                total_size = sum(
                    doc.get("size_bytes", 0) or 0 for doc in docs
                )
                indexed_count = max(len(docs) - len(stale), 0)
                cover_pct = round(indexed_count / len(docs) * 100) if docs else 0
                kind_count = len({kind_key(doc.get("name", "")) for doc in docs})
                size_text = human_size(total_size)
                size_val, _, size_unit = size_text.partition(" ")
                # 图标用 Material 连字：st.html 会过滤 <svg>，之前四张卡的
                # 图标全被剥成空方块，只剩四个彩色小方块浮在标签左边。
                _stat_ico = {
                    "doc": "description",
                    "ok": "check_circle",
                    "warn": "warning",
                    "size": "database",
                }

                def _stat_card(cls: str, icon: str, label: str, value: str, sub: str) -> str:
                    return (
                        f'<div class="stat-card"><div class="stat-label">'
                        f'<span class="stat-ic {cls}"><i class="ms">{_stat_ico[icon]}</i></span>'
                        f'{label}</div><div class="stat-val">{value}</div>'
                        f'<div class="stat-sub">{sub}</div></div>'
                    )

                st.html(
                    '<div class="stat-grid">'
                    + _stat_card("sheet", "doc", "文档总数", str(len(docs)),
                                 f"{kind_count} 种格式" if docs else "还没有文件")
                    + _stat_card("ok", "ok", "已索引", str(indexed_count),
                                 f"覆盖率 {cover_pct}%")
                    + _stat_card("warn", "warn", "待重建", str(len(stale)),
                                 "需要处理" if stale else "全部最新")
                    + _stat_card("size", "size", "总大小",
                                 f'{size_val}<span class="stat-unit">{html.escape(size_unit)}</span>',
                                 f"{chunk_total} 个片段")
                    + "</div>"
                )

                uploads = st.file_uploader(
                    "上传文档",
                    type=[
                        "pdf", "txt", "md", "markdown", "docx",
                        "xlsx", "xlsm", "xls", "csv",
                        "png", "jpg", "jpeg", "webp", "bmp", "tif", "tiff",
                    ],
                    accept_multiple_files=True,
                    label_visibility="collapsed",
                    help=(
                        "支持 PDF、TXT、Markdown、DOCX、Excel(.xlsx/.xls/.csv)，"
                        "以及 PNG/JPG 等图片；"
                        f"单个文件不超过 {MAX_UPLOAD_MB:.0f} MB。"
                    ),
                )

                if do_import and not uploads:
                    flash("warn", "先在上方选择要导入的文件，再点「＋ 导入」。")
                    st.rerun()

                if do_import and uploads:
                    heavy = len(uploads) > 2 or sum(
                        getattr(item, "size", 0) or 0 for item in uploads
                    ) > 4 * 1024 * 1024
                    if heavy and JOBS_ENABLED:
                        job = jobs.submit(
                            "ingest_batch",
                            {"files": [(item.name, item.getvalue()) for item in uploads]},
                            kb_id=kb_id,
                            user=current_user,
                            title=f"批量导入 {len(uploads)} 个文件",
                        )
                        oplog.log(
                            "upload",
                            target=f"{len(uploads)} 个文件",
                            user=current_user,
                            kb_id=kb_id,
                            detail=f"后台任务 {job.get('id')}",
                        )
                        flash(
                            "ok",
                            f"已加入后台队列（{len(uploads)} 个文件），"
                            "进度见「管理后台 → 任务」，可以先继续用。",
                        )
                        st.rerun()

                    bar = st.progress(0.0, text="准备中…")
                    ok, skipped, failed = 0, 0, 0
                    for i, uploaded in enumerate(uploads):
                        bar.progress(i / len(uploads), text=f"正在处理 {uploaded.name}")
                        try:
                            result = ingest_uploaded_file(uploaded)
                            if result["status"] == "skipped":
                                flash("warn", result["message"])
                                skipped += 1
                            elif result["status"] in {"updated", "reindexed"}:
                                flash(
                                    "ok",
                                    (result["message"]
                                     or f"{uploaded.name}：已更新为 {result['chunks']} 个片段")
                                    + parse_note(result.get("parsed") or {}),
                                )
                                ok += 1
                            else:
                                flash(
                                    "ok",
                                    f"{uploaded.name}：已建立 {result['chunks']} 个片段"
                                    + parse_note(result.get("parsed") or {}),
                                )
                                ok += 1
                        except Exception as exc:
                            flash("err", f"{uploaded.name} 处理失败：{exc}")
                            failed += 1
                    bar.progress(1.0, text="处理完成")
                    qa_cache.invalidate(kb_id)
                    oplog.log(
                        "upload",
                        target=f"{len(uploads)} 个文件",
                        user=current_user,
                        kb_id=kb_id,
                        detail=f"成功 {ok} · 跳过 {skipped} · 失败 {failed}",
                    )
                    parts = []
                    if ok:
                        parts.append(f"导入 {ok} 个文件")
                    if skipped:
                        parts.append(f"{skipped} 个内容重复已跳过")
                    if failed:
                        parts.append(f"{failed} 个失败")
                    if parts:
                        flash("ok", "，".join(parts) + "。")
                    st.rerun()

                render_flash()

                if stale:
                    st.html(
                        f'<div class="notice warn">{len(stale)} 份文档索引待重建，'
                        "在左下角「检索与索引」里重建即可。</div>")

                if orphans:
                    st.html(
                        f'<div class="notice warn">发现 {orphans} 个孤立片段：文档登记表里没有'
                        "对应文件，可能是上次导入中断留下的，它们仍可能出现在引用里。</div>"
                    )
                    if st.button("清理孤立片段", key="purge_orphans", use_container_width=True):
                        removed = purge_orphans()
                        flash("ok", f"已清理 {removed} 个孤立片段")
                        st.rerun()

                # ---- 文件类型 Tab（全部 / 文档 / 表格 / 图片）----
                tab_defs = [
                    ("all", "全部文件", len(docs)),
                    ("doc", "文档", counts["pdf"] + counts["word"] + counts["text"]),
                    ("sheet", "表格", counts["sheet"]),
                    ("image", "图片", counts["image"]),
                ]
                with st.container(key="file_tabs"):
                    tab_cols = st.columns(len(tab_defs), gap="small")
                    for idx, (tab_key, tab_label, tab_count) in enumerate(tab_defs):
                        with tab_cols[idx]:
                            if st.button(
                                f"{tab_label} {tab_count}",
                                key=f"filetab_{tab_key}",
                                type="primary"
                                if st.session_state.doc_filter == tab_key
                                else "tertiary",
                            ):
                                st.session_state.doc_filter = tab_key
                                st.rerun()

                # ---- 工具栏：搜索 / 类型 / 状态 / 刷新 ----
                with st.container(key="lib_tools"):
                    tools = st.columns([1.55, 0.92, 0.92, 0.34], vertical_alignment="center")
                    with tools[0]:
                        st.text_input(
                            "搜索文件",
                            placeholder="搜索文件名、内容或标签",
                            key="lib_search",
                            label_visibility="collapsed",
                        )
                    with tools[1]:
                        st.selectbox(
                            "全部类型",
                            ["全部类型", "PDF", "Word", "文本", "表格", "图片"],
                            key="lib_type_filter",
                            label_visibility="collapsed",
                        )
                    with tools[2]:
                        st.selectbox(
                            "全部状态",
                            ["全部状态", "已索引", "待重建"],
                            key="lib_status_filter",
                            label_visibility="collapsed",
                        )
                    with tools[3]:
                        if st.button(
                            "", key="lib_refresh", icon=":material/refresh:",
                            type="tertiary", help="刷新列表",
                        ):
                            st.rerun()

                # 搜索/类型/状态三重筛选（叠加在左栏 doc_filter 之上）
                if st.session_state.get("lib_search"):
                    needle = st.session_state.lib_search.lower()
                    visible = [
                        doc for doc in visible
                        if needle in doc.get("name", "").lower()
                        or any(needle in str(t).lower() for t in (doc.get("tags") or []))
                    ]
                if st.session_state.get("lib_type_filter", "全部类型") != "全部类型":
                    type_map = {
                        "PDF": "pdf", "Word": "word", "文本": "text",
                        "表格": "sheet", "图片": "image",
                    }
                    want = type_map[st.session_state.lib_type_filter]
                    visible = [
                        doc for doc in visible if kind_key(doc.get("name", "")) == want
                    ]
                if st.session_state.get("lib_status_filter", "全部状态") != "全部状态":
                    want_indexed = st.session_state.lib_status_filter == "已索引"
                    visible = [
                        doc for doc in visible
                        if (doc.get("index") == fingerprint) == want_indexed
                    ]

                # 7 列：勾选 / 文件名 / 类型 / 状态 / 大小 / 更新于 / 操作。
                # 文件名给到 ~39%：宽屏下（>560）七列同时出现，2.4 的比例只剩 194px，
                # 「05-子软件对接接口规范(2…」几乎没法辨认。
                _doc_cols = [0.3, 3.0, 0.7, 0.88, 0.8, 0.9, 1.1]
                with st.container(key="tbl_head"):
                    head = st.columns(_doc_cols, vertical_alignment="center")
                    head[1].html('<div class="th">文件名</div>')
                    head[2].html('<div class="th">类型</div>')
                    head[3].html('<div class="th">状态</div>')
                    head[4].html('<div class="th">大小</div>')
                    head[5].html('<div class="th">更新于</div>')
                    head[6].html('<div class="th th-right">操作</div>')

                if not visible:
                    if docs:
                        st.html(
                            '<div class="empty"><b>这个分类下没有文档</b>切换到「全部文档」看看</div>')
                    else:
                        st.html(
                            '<div class="empty"><b>知识库还是空的</b>'
                            "上传 PDF、Word、TXT、Markdown 或图片开始</div>")
                else:
                    checked_ids: list[str] = []
                    for doc in visible:
                        label, cls = DOC_KINDS.get(suffix(doc["name"]), ("FILE", "txt"))
                        ok_index = doc.get("index") == fingerprint
                        with st.container(key=f"docrow_{doc['id']}"):
                            row = st.columns(_doc_cols, vertical_alignment="center")
                            if row[0].checkbox(
                                "", key=f"pick_{doc['id']}", label_visibility="collapsed"
                            ):
                                checked_ids.append(doc["id"])
                            tag_bits = "".join(
                                f'<span class="pill warn">{html.escape(t)}</span>'
                                for t in (doc.get("tags") or [])[:3]
                            )
                            parsed = doc.get("parsed") or {}
                            if parsed.get("tables"):
                                tag_bits += f'<span class="pill soft">{parsed["tables"]} 表</span>'
                            if parsed.get("vision"):
                                tag_bits += f'<span class="pill soft">{parsed["vision"]} 图述</span>'
                            if parsed.get("ocr"):
                                tag_bits += '<span class="pill soft">OCR</span>'
                            # 文件名做成按钮：点中即在右栏切到 Source Details
                            if row[1].button(
                                doc["name"],
                                key=f"detail_{doc['id']}",
                                type="tertiary",
                                use_container_width=True,
                                help="在右栏查看这份文档的详情与活动记录",
                            ):
                                st.session_state.detail_doc_id = doc["id"]
                                st.session_state.right_panel = "详情"
                                st.rerun()
                            if tag_bits:
                                row[1].html(f'<div class="tagline">{tag_bits}</div>')
                            row[2].html(f'<span class="cell">{label}</span>')
                            row[3].html(
                                '<span class="pill ok" style="background:#ECFDF3;color:#067647">已索引</span>'
                                if ok_index
                                else '<span class="pill warn" style="background:#FFFAEB;color:#B54708">待重建</span>'
                            )
                            row[4].html(
                                f'<span class="cell size">{doc.get("size", "—")}</span>'
                            )
                            row[5].html(
                                f'<span class="cell">{human_time(doc.get("indexed_at", ""))}</span>'
                            )
                            if row[6].button(
                                "",
                                key=f"view_{doc['id']}",
                                icon=":material/visibility:",
                                type="tertiary",
                                help="预览文档并管理标签",
                            ):
                                preview_dialog(
                                    doc["name"],
                                    page=0,
                                    chunk_text="",
                                    document=doc,
                                    kb_id=kb_id,
                                )
                            if row[6].button(
                                "",
                                key=f"km_doc_{doc['id']}",
                                icon=":material/manage_history:",
                                type="tertiary",
                                help="查看版本 / 摘要 / 图谱",
                            ):
                                knowledge_hub_dialog(kb_id, kb_name, doc=doc)
                            if row[6].button(
                                "",
                                key=f"del_{doc['id']}",
                                icon=":material/delete:",
                                type="tertiary",
                                help="删除这份文档及其索引",
                            ):
                                delete_document(doc["id"])
                                qa_cache.invalidate(kb_id)
                                oplog.log("delete_document", target=doc["name"], kb_id=kb_id)
                                flash("ok", f"已删除 {doc['name']}")
                                st.rerun()

                    # 批量操作条：选中文件后可删除（需二次确认）
                    if checked_ids:
                        st.html(
                            f'<div class="bulk-bar">已选择 {len(checked_ids)} 个文件</div>'
                        )
                        if st.button(
                            "删除选中", key="bulk_delete", icon=":material/delete:",
                            type="secondary",
                        ):
                            st.session_state.bulk_delete_ids = checked_ids
                            st.session_state.bulk_delete_pending = True
                            st.rerun()

                if visible:
                    st.html(
                        f'<div class="pager"><span>共 {len(visible)} 条</span>'
                        '<span class="pg-btns"><i class="pg-prev">‹</i>'
                        '<i class="pg-now">1</i><i class="pg-next">›</i></span>'
                        f'<span>{chunk_total} 个片段 · 单页显示全部</span></div>')

    # ======================= 右栏（星云视图时收起） =======================
    with (chat_col if chat_col is not None else contextlib.nullcontext()):
        with st.container(key="chat_col"):
            # ---------- 右栏面板切换：助手 / 文档详情 ----------
            # 收到右上角的轻量分段控件里，不再是一条占满整栏的灰药丸：
            # 它下面是「问答/技能/Agent/工作流」的主要切换，两块同款并排会互相抢。
            with st.container(key="panel_switch"):
                right_panel = st.segmented_control(
                    "右栏面板", ["助手", "详情"],
                    key="right_panel", label_visibility="collapsed",
                    help="助手：知识库问答｜详情：选中文档的索引状态与活动记录",
                )
            if right_panel == "详情":
                _detail_doc = next(
                    (d for d in docs if d["id"] == st.session_state.get("detail_doc_id")),
                    None,
                )
                render_source_detail_panel(_detail_doc, kb_id, fingerprint)
            else:
                # 设计稿右栏：绿点 + 「已连接到：默认知识库」
                connected_kb = next(
                    (k["name"] for k in kbstore.list_knowledge_bases() if k["id"] == kb_id),
                    kb_name,
                )
                dot = "ok" if not stale else "warn"
                state_text = f"已连接到：{connected_kb}"

                # 模式在页首读取：segmented_control 带 key 会把值写回 session_state，
                # 下一轮 rerun 时这里拿到的就是最新值。
                mode = st.session_state.get("chat_mode", "问答")

                with st.container(key="chat_head"):
                    head_l, head_r = st.columns([1, 0.95], vertical_alignment="center")
                    with head_l:
                        st.html(
                            '<div class="chat-head">'
                            f'<div class="chat-ava{model_brand.avatar_class()}">'
                            f'{"" if model_brand.has_logo() else "✦"}</div>'
                            '<div><div class="chat-name">AI 助手</div>'
                            f'<div class="chat-state"><span class="dot {dot}"></span>{state_text}</div>'
                            "</div></div>")
                    # 右侧控件同属一个 flex 行，间距由 CSS 的 gap 统一控制
                    with head_r:
                        if mode == "Agent" and AGENT_ENABLED:
                            with st.popover(
                                "工具与权限",
                                icon=":material/handyman:",
                                use_container_width=False,
                                help="决定模型在 Agent 模式里能用哪些插件",
                            ):
                                render_tool_panel()
                        with st.popover(
                            "历史对话",
                            key="hist_menu",
                            icon=":material/history:",
                            use_container_width=False,
                            on_change="rerun",
                            help="搜索、续聊、重命名、收藏或删除历史对话",
                        ):
                            render_history_menu()
                        if st.button(
                            "",
                            key="new_chat",
                            icon=":material/add:",
                            type="tertiary",
                            help="开始新对话",
                            disabled=not st.session_state.messages,
                        ):
                            st.session_state.messages = []
                            st.session_state.pending = None
                            st.session_state.conv_id = None
                            st.session_state.greeting_ts = time.time()
                            st.rerun()
                        # 助手是被「问助手」临时调出来的：给它一个自己的收起按钮，
                        # 不必再回到页面工具栏找开关。
                        if st.session_state.get("workspace_view"):
                            if st.button(
                                "",
                                key="assist_collapse",
                                icon=":material/keyboard_double_arrow_right:",
                                type="tertiary",
                                help="收起助手，回到整页视图",
                            ):
                                st.session_state["assist_open"] = False
                                st.rerun()

                # ---------- 模式切换 ----------
                with st.container(key="mode_bar"):
                    st.segmented_control(
                        "对话模式",
                        ["问答", "技能", "Agent", "工作流"] if AGENT_ENABLED else ["问答", "技能", "工作流"],
                        key="chat_mode",
                        label_visibility="collapsed",
                        help=(
                            "问答：只检索文档作答｜技能：按固定流程产出（总结/对比/抽取/报告）｜"
                            "Agent：模型自己决定调用哪些工具｜工作流：按你编排的步骤链执行"
                        ),
                    )

                # ---------- 工作流选择 ----------
                active_workflow = None
                if mode == "工作流" and AGENT_ENABLED:
                    # 外面这层只负责左右内缩：这一块原来是直接挂在 chat_col 上的，
                    # 而 chat_col 自己没有左右内边距（其它子块各自带 16/18px），
                    # 结果「还没有工作流」和它下面那个按钮都贴在栏的左沿，
                    # 比上面的 tab、下面的气泡往左多出 16px。
                    with st.container(key="wf_bar"):
                        active_workflow = render_workflow_bar()

                # 技能模式下面那条技能胶囊会占两行（30px + 8px 间距），
                # 工作流空态多了一句说明 + 36px 主按钮，对话区相应让位，
                # 否则底部输入框会被顶出可视区。
                chat_h = {"技能": 472, "工作流": 506}.get(mode, 520)
                chat_area = st.container(height=chat_h, key="chat_area")
                with chat_area:
                    st.html(transcript_html(st.session_state.messages))
                    # 设计稿「你可以试试」：首轮给出 4 个引导问题，点击即提问
                    if not st.session_state.messages and mode == "问答":
                        suggestions = [
                            "总结一下知识库中的文档内容",
                            "查找软件分类相关的资料",
                            "文档里有哪些接口说明？",
                            "生成一份项目文档的结构大纲",
                        ]
                        st.html('<div class="suggest-title">你可以试试</div>')
                        for si, question_text in enumerate(suggestions):
                            if st.button(
                                question_text,
                                key=f"suggest_{si}",
                                # chevron_right 表示「进入这一条」；原来的 north_east
                                # 是「跳出/外链」的语义，看着像拒绝你点。
                                icon=":material/chevron_right:",
                                use_container_width=True,
                            ):
                                st.session_state.messages.append(
                                    {"role": "user", "content": question_text, "ts": time.time()}
                                )
                                st.session_state.pending = question_text
                                st.rerun()
                    # 引用原文 / 点赞点踩：气泡里的引用是静态 HTML，交互靠这一行原生控件
                    # 「引用」开关关闭时隐藏这一行（答案气泡内的编号仍保留）
                    if st.session_state.get("show_citations", True):
                        render_citation_rows(kb_id)
                    trace_box = st.empty()
                    live = st.empty()
                    last_bot = next(
                        (
                            item
                            for item in reversed(st.session_state.messages)
                            if item["role"] == "assistant"
                        ),
                        None,
                    )
                    if last_bot and last_bot.get("artifacts"):
                        render_artifacts(last_bot["artifacts"], "hist")

                # ---------- 技能选择（贴着输入框，选完直接发就行） ----------
                active_skill = None
                skill_values: dict = {}

                if mode == "技能" and AGENT_ENABLED:
                    skills_list = skillstore.list_skills()
                    if not skills_list:
                        with st.container(key="skill_bar"):
                            st.caption("还没有可用技能：在 skills/ 下放一个 skill.json 就会出现在这里。")
                    else:
                        # 胶囊强制单行，所以标签取短名，完整名称放到下面的说明里。
                        # 标签里不再拼 skill.icon：八个 emoji 并排是这套灰白界面里
                        # 最跳的一块，Apple 的分段/芯片用纯文字就够区分了。
                        def _short(skill):
                            name = (
                                skill.name.replace("文档", "").replace("知识库", "").strip()
                                or skill.name
                            )
                            return name[:5]

                        labels = {item.id: _short(item) for item in skills_list}
                        with st.container(key="skill_bar"):
                            picked = st.pills(
                                "技能",
                                list(labels),
                                format_func=lambda value: labels[value],
                                key="skill_pick",
                                label_visibility="collapsed",
                            )
                        active_skill = skillstore.get_skill(picked) if picked else None

                        if active_skill:
                            doc_inputs = [
                                item for item in active_skill.inputs if item.type == "document"
                            ]
                            question_inputs = [
                                item for item in active_skill.inputs
                                if item.type in {"text", "question"}
                            ]
                            with st.container(key="skill_docs"):
                                st.caption(f"{active_skill.name}：{active_skill.description}")
                                doc_map = {doc["id"]: doc["name"] for doc in docs}
                                if doc_inputs and not doc_map:
                                    st.caption("当前知识库还没有文档，先上传一份再使用这个技能。")
                                    active_skill = None
                                elif doc_inputs:
                                    cols = st.columns(len(doc_inputs))
                                    for index, item in enumerate(doc_inputs):
                                        with cols[index]:
                                            skill_values[item.key] = st.selectbox(
                                                item.label,
                                                list(doc_map),
                                                format_func=lambda value: doc_map[value],
                                                key=f"skdoc_{active_skill.id}_{item.key}",
                                            )

                            # 问题非必填的技能，给一个「直接生成」，不用硬编一句话
                            if active_skill and not any(
                                item.required for item in question_inputs
                            ):
                                if st.button(
                                    "直接按默认要求生成",
                                    key="skill_run",
                                    type="primary",
                                    help="不补充要求，直接执行这个技能",
                                ):
                                    st.session_state.pending = "（无补充要求，按默认要求处理）"
                                    st.session_state.skill_values = skill_values
                                    st.session_state.last_skill = active_skill.id
                                    st.rerun()

                # 技能区占多少高度不用算：消息列表是 flex 项，会自动让位（见上方样式）

                if mode == "技能" and active_skill:
                    hint = next(
                        (
                            item.placeholder
                            for item in active_skill.inputs
                            if item.type in {"text", "question"} and item.placeholder
                        ),
                        "",
                    )
                    placeholder = hint or f"{active_skill.name}：补充你的要求…"
                elif mode == "Agent":
                    placeholder = "让 AI 调工具干活，例如：总结这份报告并导出 Excel"
                elif mode == "工作流":
                    placeholder = "输入起点内容，交给编排好的步骤链处理…"
                else:
                    placeholder = "针对你的文档提问…"

                # 设计稿输入区工具行：引用开关
                with st.container(key="chat_tools_bar"):
                    tc1, tc2 = st.columns([0.6, 1.4], vertical_alignment="center")
                    with tc1:
                        st.toggle(
                            "引用",
                            key="show_citations",
                            value=True,
                            help="在答案下方显示引用来源片段",
                        )
                    with tc2:
                        st.html('<div class="input-tools-hint">基于知识库内容作答 · 逐句标注出处</div>')

                with st.container(key="chat_input_wrap"):
                    question = st.chat_input(placeholder)
                if question:
                    st.session_state.messages.append(
                        {"role": "user", "content": question, "ts": time.time()}
                    )
                    st.session_state.pending = question
                    st.session_state.skill_values = skill_values
                    st.session_state.last_skill = active_skill.id if active_skill else None
                    st.rerun()

                pending = st.session_state.pending
                if pending:
                    # 先清空，避免流式过程中抛异常导致下一轮重复回答
                    st.session_state.pending = None
                    # 一条提问 = 一条链路：检索日志、LLM 流水、操作日志能串起来
                    tracing.new_trace()
                    history = [
                        {"role": m["role"], "content": m["content"]}
                        for m in st.session_state.messages[:-1]
                    ]

                    answer, sources, note = "", [], ""
                    artifacts: list[dict] = []
                    prepared = None
                    reply_ts = time.time()
                    skill_id = st.session_state.get("last_skill") if mode == "技能" else None
                    tool_rows: list[dict] = []

                    # 任务级模型路由：让 client()/request_kwargs() 自动走当前模式的档案。
                    # 追问改写发生在 prepare_answer 内部，也归到同一任务，避免答复用 A、改写用 B。
                    _task = (
                        "agent" if mode == "Agent" and AGENT_ENABLED
                        else "workflow" if mode == "工作流" and AGENT_ENABLED
                        else "skill" if skill_id
                        else "qa"
                    )
                    _task_token = models.use_task(_task)
                    try:
                        if mode == "Agent" and AGENT_ENABLED:
                            ctx_agent = ToolContext(
                                kb_id=kb_id,
                                kb_name=kb_name,
                                filters=retrieval_filters,
                                top_k=st.session_state.get("top_k", TOP_K),
                                min_score=st.session_state.get("min_score"),
                                document_ids=scope_ids,
                                memory_user_id=current_user.id,
                            )
                            buffer = ""
                            for event in _agent_loop.run_agent(
                                pending, ctx_agent, history=history
                            ):
                                kind = event["type"]
                                if kind == "delta":
                                    buffer += event["text"]
                                    live.html(bubble_html("assistant", buffer, ts=reply_ts))
                                elif kind == "tool_call":
                                    tool_rows.append(
                                        {
                                            "name": event["name"],
                                            "ok": None,
                                            "ms": 0,
                                            "desc": _trace_desc(event.get("args") or {}),
                                        }
                                    )
                                    trace_box.html(render_agent_trace(tool_rows))
                                elif kind == "tool_result":
                                    if tool_rows:
                                        marker = ""
                                        if event.get("parallel"):
                                            marker += " ∥"
                                        if event.get("retries"):
                                            marker += f" ↻{event['retries']}"
                                        tool_rows[-1].update(
                                            ok=event["ok"],
                                            ms=event["duration_ms"],
                                            desc=(event["summary"] + marker) if marker else event["summary"],
                                        )
                                    trace_box.html(render_agent_trace(tool_rows))
                                elif kind == "notice":
                                    note = f"{note} {event['text']}".strip()
                                elif kind == "error":
                                    raise _rag.RAGError(event["message"])
                                elif kind == "done":
                                    answer = event["answer"] or buffer
                                    sources = event.get("sources") or []
                                    artifacts = event.get("artifacts") or []

                            answer = answer or buffer or "（模型没有返回内容）"
                            live.html(
                                bubble_html(
                                    "assistant", answer, sources, ts=reply_ts, note=note
                                )
                            )
                            if artifacts:
                                render_artifacts(artifacts, "live")

                        elif mode == "工作流" and active_workflow:
                            try:
                                wf = workflowstore.get_workflow(active_workflow["id"])
                            except workflowstore.WorkflowError as exc:
                                raise _rag.RAGError(str(exc))
                            note = f"工作流：{wf.name} · {len(wf.steps)} 步"
                            wf_rows: list[dict] = []
                            buffer = ""
                            for event in workflowstore.run_workflow(
                                wf,
                                pending,
                                {
                                    "kb_id": kb_id,
                                    "filters": retrieval_filters,
                                    "top_k": st.session_state.get("top_k", TOP_K),
                                    "min_score": st.session_state.get("min_score"),
                                    "document_ids": scope_ids,
                                },
                                history=history,
                            ):
                                kind = event["type"]
                                if kind == "step_start":
                                    wf_rows.append({"name": event["name"], "state": "…"})
                                    trace_box.html(render_wf_trace(wf_rows, note, steps=wf.steps))
                                elif kind == "step_delta":
                                    buffer += event["text"]
                                    live.html(
                                        bubble_html(
                                            "assistant", buffer, ts=reply_ts, note=note
                                        )
                                    )
                                elif kind == "step_done":
                                    if wf_rows:
                                        wf_rows[-1]["state"] = f"完成 {event['ms']:.0f}ms"
                                    trace_box.html(render_wf_trace(wf_rows, note, steps=wf.steps))
                                    buffer = ""  # 下一步从干净画布开始
                                elif kind == "step_skipped":
                                    if wf_rows:
                                        wf_rows[-1]["state"] = "跳过"
                                    trace_box.html(render_wf_trace(wf_rows, note, steps=wf.steps))
                                    buffer = ""
                                elif kind == "sources":
                                    sources = _rag._build_sources(event["sources"])
                                elif kind == "done":
                                    answer = event["output"] or "（工作流没有产出内容）"
                            answer = answer or "（工作流没有产出内容）"
                            live.html(
                                bubble_html(
                                    "assistant", answer, sources, ts=reply_ts, note=note
                                )
                            )

                        elif skill_id:
                            # 输入框里的这句话就是这个技能的「问题」参数
                            skill = skillstore.get_skill(skill_id)
                            values = dict(st.session_state.get("skill_values") or {})
                            values[skill.question_key] = pending
                            prepared = skillstore.prepare_skill(
                                skill_id,
                                values,
                                history=history,
                                filters=retrieval_filters,
                                top_k=st.session_state.get("top_k", TOP_K),
                                min_score=st.session_state.get("min_score"),
                            )
                            note = f"技能：{prepared['skill'].name}"
                            if prepared.get("doc_names"):
                                note += " · " + "、".join(prepared["doc_names"])
                            if not prepared["messages"]:
                                answer = prepared["message"]
                                live.html(
                                    bubble_html("assistant", answer, ts=reply_ts, note=note)
                                )
                            else:
                                sources = prepared["sources"]
                                answer = (
                                    stream_into(
                                        live,
                                        prepared["messages"],
                                        reply_ts,
                                        note=note,
                                        sources=sources,
                                    )
                                    or "（模型没有返回内容）"
                                )

                        else:
                            params = {
                                "top_k": st.session_state.get("top_k", TOP_K),
                                "min_score": st.session_state.get("min_score"),
                                "filters": retrieval_filters,
                                # 架构进缓存 key：同一问题在不同架构下答案可能不同
                                "mode": st.session_state.get("rag_mode") or normalize_mode(""),
                            }
                            union_scope = union_kbs if len(union_kbs) >= 2 else None
                            model_name = models.current_model_name()

                            # 长期记忆：注入与本次问题相关的用户事实 / 偏好。
                            # 缓存键已带 user_id，正常问答不会跨用户串答案；
                            # 带记忆的答案仍不缓存 —— 记忆是本轮实时拼的，缓存过后
                            # 用户新增/删除事实不会反映到旧答案里。
                            from src.config import MEMORY_ENABLED as _MEM_ON
                            _mem_block = (
                                memorystore.prompt_block(current_user.id, pending, kb_id=kb_id)
                                if _MEM_ON else ""
                            )
                            # 多轮对话不进缓存：同一个问题在不同上下文里答案不同；
                            # 联合检索的组合面太多，也不走缓存（收益低、key 易错）
                            cached = (
                                qa_cache.get(
                                    kb_id, pending, params, model_name, user_id=current_user.id
                                )
                                if not history and not union_scope and not _mem_block
                                else None
                            )
                            if cached:
                                answer = cached["answer"]
                                sources = cached["sources"]
                                note = "缓存命中 · 知识库未变更，直接复用上次答案"
                                live.html(
                                    bubble_html(
                                        "assistant", answer, sources, ts=reply_ts, note=note
                                    )
                                )
                            else:
                                prepared = _rag.prepare_answer(
                                    pending,
                                    history,
                                    top_k=params["top_k"],
                                    # 标签/文档范围是「当前库」的筛选，联合检索时套到别的库上会全部落空
                                    document_ids=None if union_scope else scope_ids,
                                    min_score=params["min_score"],
                                    filters=retrieval_filters,
                                    kb_ids=union_scope,
                                    mode=params["mode"],
                                )
                                if prepared.get("rewrite_method") in {"llm", "rule"}:
                                    short = " ".join(prepared["retrieval_query"].split())
                                    if len(short) > 48:
                                        short = short[:48] + "…"
                                    note = f"检索已改写为「{short}」"
                                _rag_trace = _rag_note(prepared.get("advanced"))
                                if _rag_trace:
                                    note = f"{note} · {_rag_trace}".strip(" ·")

                                if not prepared["hits"] and not prepared["messages"]:
                                    answer = prepared["message"]
                                    live.html(
                                        bubble_html("assistant", answer, ts=reply_ts, note=note)
                                    )
                                else:
                                    sources = prepared["sources"]
                                    # 把相关记忆作为 system 消息插到最前面（在检索上下文之外）
                                    qa_messages = prepared["messages"]
                                    if _mem_block:
                                        qa_messages = [
                                            {"role": "system", "content": _mem_block},
                                            *qa_messages,
                                        ]
                                        note = (note + " · 已结合长期记忆").strip()
                                    answer = (
                                        stream_into(
                                            live,
                                            qa_messages,
                                            reply_ts,
                                            note=note,
                                            sources=sources,
                                        )
                                        or "（模型没有返回内容）"
                                    )
                                    # 带记忆的回答不缓存：不同用户的记忆不同
                                    if not history and sources and not _mem_block:
                                        qa_cache.put(
                                            kb_id,
                                            pending,
                                            answer,
                                            sources,
                                            params=params,
                                            model=model_name,
                                            user_id=current_user.id,
                                        )

                    except (EmbeddingError, _rag.RAGError) as exc:
                        answer = f"处理失败：{exc}"
                        live.html(
                            bubble_html("assistant", str(exc), ts=reply_ts, error=True)
                        )
                    except Exception as exc:
                        answer = f"处理失败：{type(exc).__name__}: {exc}"
                        live.html(
                            bubble_html("assistant", answer, ts=reply_ts, error=True)
                        )
                    finally:
                        models.reset_task(_task_token)

                    oplog.log(
                        "agent" if mode == "Agent" else ("skill" if skill_id else "query"),
                        target=str(pending)[:120],
                        user=current_user,
                        ok=not answer.startswith("处理失败"),
                        kb_id=kb_id,
                        detail=f"{len(sources)} 条引用",
                    )
                    st.session_state.messages.append(
                        {
                            "role": "assistant",
                            "content": answer,
                            "sources": sources,
                            "artifacts": artifacts,
                            "ts": reply_ts,
                            "note": note,
                            "mode": (
                                "工作流" if mode == "工作流"
                                else ("Agent" if mode == "Agent" else ("技能" if skill_id else "问答"))
                            ),
                            "rewrite_query": (
                                prepared.get("retrieval_query", "")
                                if (prepared and mode not in {"Agent", "工作流"} and note.startswith("检索已改写"))
                                else ""
                            ),
                        }
                    )

                    # 对话历史：一问一答完成后自动落盘，历史菜单里随时续聊
                    try:
                        if st.session_state.messages and not st.session_state.get("conv_id"):
                            conv = chatstore.create_conversation(current_user.id, kb_id)
                            st.session_state.conv_id = conv["id"]
                        if st.session_state.get("conv_id"):
                            chatstore.save_conversation(
                                current_user.id,
                                kb_id,
                                st.session_state.conv_id,
                                st.session_state.messages,
                            )
                    except OSError:
                        # 历史落盘失败不影响主流程，下次回答会再试
                        pass

                    # 长期记忆：把这一轮的稳定事实后台抽取，不阻塞界面。
                    # 失败或没配好模型都静默跳过，绝不影响主对话。
                    try:
                        from src.config import MEMORY_AUTO_EXTRACT, MEMORY_ENABLED, MEMORY_MODEL_PROFILE

                        if MEMORY_ENABLED and MEMORY_AUTO_EXTRACT and JOBS_ENABLED:
                            jobs.submit(
                                "extract_memory",
                                {
                                    "messages": st.session_state.messages[-4:],
                                    "conv_id": st.session_state.get("conv_id") or "",
                                    "profile_id": MEMORY_MODEL_PROFILE,
                                },
                                kb_id=kb_id,
                                user=current_user,
                                title="抽取长期记忆",
                            )
                    except Exception:
                        pass

                    # 回答完成后整页重绘一次：气泡下方的引用原文 / 反馈按钮
                    # 是这一轮才进 messages 的，不重绘会晚一轮才出现
                    st.rerun()

                with st.container(key="chat_foot"):
                    st.html(
                        '<div class="chat-foot-text">AI 生成内容可能有误，请对照引用资料核对原文</div>')

# ---------------------------- 底部状态栏 ----------------------------
_ui_mark("三栏渲染完成 → 底部状态栏")
# 一条 26px 的固定条：当前库 · 文档数 · 切片数 · 模型 · 索引状态。
# 不占版面，但用户随时能确认「我在哪个库、索引是不是好的」——
# 传了文档忘了重建索引，是所有 RAG 工具最常见的困惑。
try:
    from src import models as _modelstore

    _status_model = _modelstore.current_model_name()
except Exception:
    _status_model = LLM_MODEL

status_bar.render(
    kb_name=kb_name,
    doc_count=len(docs),
    chunk_count=chunk_total,
    model_name=_status_model,
    pending_count=int(st.session_state.get("stale_count") or 0),
)

# 管理后台用 dialog 呈现：不打断三栏布局，关掉就回到原来的位置
if st.session_state.pop("show_admin", False):
    open_admin()

