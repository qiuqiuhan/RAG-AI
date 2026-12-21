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
from src.ui.components import (  # noqa: E402,F401
    _ws_lead,
    _ws_stats,
    _ws_chips,
    _ws_table,
    _ws_empty,
    nav_icon,
    suffix,
    kind_key,
    human_time,
    flash,
    dialog_rerun,
    parse_note,
    apply_chunk_strategy,
    goto_kb,
    brand_style,
    render_flash,
    human_ts,
    human_size,
)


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










# ---------------------------- 小工具 ----------------------------
























_CITE_RE = re.compile(r"\[(\d{1,2})\]")




_DOC_TAG_RE = re.compile(r"\[《([^》]{1,60})》\]")










# ---------------------------- Agent / 技能辅助 ----------------------------
_MIME = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pdf": "application/pdf",
}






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












# ---------------------------- 预览 / 反馈 / 任务 / 统计 / 工作流 / 会话 ----------------------------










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




































# ---------------------------- 工作流 ----------------------------

_WHEN_OPTIONS = [
    ("", "总是执行"),
    ("nonempty", "上一步有内容"),
    ("empty", "上一步无内容"),
    ("contains:", "包含指定文本…"),
    ("not_contains:", "不包含指定文本…"),
]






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


















# 管理后台的门面样式。全部选择器都以 .st-key-admin_shell 打头，
# 元素不在页面上时不产生任何影响，所以放在全局也不会污染工作台。
_ADMIN_CSS = (_STYLES_DIR / "admin.css").read_text(encoding="utf-8")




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

from src.ui.deps import (  # noqa: E402,F401
    CHUNK_STRATEGIES,
    EmbeddingError,
    RAG_MODES,
    _LazyModule,
    _agent_loop,
    _rag,
    all_tags,
    apiusage,
    backupstore,
    chatstore,
    count_chunks,
    current_chunk_strategy,
    current_fingerprint,
    dbmod,
    delete_document,
    document_ids_by_tags,
    ecbilling,
    ecdeveloper,
    ecmarket,
    ecosys,
    ectenant,
    faithfulstore,
    feedbackstore,
    frontstore,
    ingest_uploaded_file,
    ingeststore,
    integ,
    jobs,
    kgstore,
    list_documents,
    logviewer,
    memorystore,
    migrationstore,
    models,
    normalize_mode,
    opsstore,
    orphan_chunks,
    purge_orphans,
    qa_cache,
    rbacstore,
    rebuild_index,
    reindex_document,
    reranker_status,
    resilstore,
    set_chunk_strategy,
    set_document_tags,
    skillstore,
    stale_documents,
    statsmod,
    summarystore,
    usagestore,
    versionstore,
    workflowstore,
)

from src.ui.chat import (  # noqa: E402,F401
    _sources_html,
    _mark_citations,
    bubble_html,
    greeting_text,
    transcript_html,
    stream_into,
    _trace_desc,
    _rag_note,
    render_wf_trace,
    render_agent_trace,
    render_artifacts,
    render_tool_panel,
)
from src.ui.dialogs.preview import (  # noqa: E402,F401
    preview_dialog,
    feedback_dialog,
    render_citation_rows,
)
from src.ui.dialogs.task_center import (  # noqa: E402,F401
    _tc_span,
    _tc_when,
    _tc_elapsed,
    _tc_overview,
    _tc_row_html,
    _tc_match,
    _tc_block_jobs,
    _tc_cluster,
    _tc_when_range,
    _tc_total_span,
    _tc_item_span,
    _tc_render_job,
    _tc_render_group,
    _tc_render_block,
    task_center_dialog,
)
from src.ui.dialogs.stats import (  # noqa: E402,F401
    _stats_composition,
    kb_stats_dialog,
)
from src.ui.dialogs.workflow import (  # noqa: E402,F401
    workflow_builder,
    render_workflow_bar,
)
from src.ui.dialogs.admin import (  # noqa: E402,F401
    _admin_users,
    _admin_kb,
    _admin_keys,
    _admin_logs,
    _admin_jobs,
    _admin_models,
    _admin_monitor,
    _admin_eval,
    open_admin,
)
from src.ui.dialogs.knowledge import (  # noqa: E402,F401
    _km_graph_html,
    render_nebula,
    _km_pick_doc,
    _km_overview,
    _km_versions,
    _km_generate_summary,
    _km_summary_sections,
    _km_inline,
    _km_lines_html,
    _km_summary_body,
    _km_visible_sections,
    _km_keywords,
    _km_keyword_chips,
    _km_summary_meta,
    _km_safe_filename,
    _km_summary_panel,
    _km_summaries,
    _parse_graph_json,
    _graph_source_panel,
    _km_graph,
    _km_permissions,
    knowledge_hub_dialog,
)
from src.ui.dialogs.ops import (  # noqa: E402,F401
    _ops_badge,
    _ops_overview,
    _ops_gaps,
    _ops_conflicts,
    _ops_stale,
    _ops_duplicates,
    _ops_quality,
    _ops_feedback,
    _ops_inbox,
    knowledge_ops_dialog,
)
from src.ui.dialogs.ai_hub import (  # noqa: E402,F401
    _ai_memory_panel,
    _ai_models_panel,
    _ai_tools_panel,
    _ai_workflow_panel,
    _ai_history_panel,
    ai_hub_dialog,
)
from src.ui.dialogs.system import (  # noqa: E402,F401
    _sys_roles_panel,
    _sys_keys_panel,
    _sys_api_stats_panel,
    _sys_usage_panel,
    _sys_logs_panel,
    system_hub_dialog,
)
from src.ui.dialogs.integrations import (  # noqa: E402,F401
    _integ_events,
    _integ_editor,
    _integ_pull_panel,
    _integ_im_panel,
    integrations_hub_dialog,
)
from src.ui.dialogs.decisions import (  # noqa: E402,F401
    _dec_plan_html,
    _dec_run_events,
    _dec_team_panel,
    _dec_crosskb_panel,
    _dec_analysis_panel,
    _dec_advice_panel,
    _dec_approval_panel,
    _dec_runs_panel,
    decision_hub_dialog,
)
from src.ui.dialogs.ecosystem import (  # noqa: E402,F401
    _eco_card_head,
    _eco_grid,
    _eco_plugin_panel,
    _eco_skill_panel,
    _eco_agent_panel,
    _eco_kbtemplate_panel,
    _eco_developer_panel,
    _eco_tenant_panel,
    _eco_billing_panel,
    ecosystem_hub_dialog,
)
from src.ui.dialogs.frontier import (  # noqa: E402,F401
    _front_graph_panel,
    _front_agentic_panel,
    _front_eval_panel,
    _front_media_panel,
    _front_swarm_panel,
    frontier_hub_dialog,
)
from src.ui.dialogs.production import (  # noqa: E402,F401
    _prod_quality_panel,
    _prod_detector_panel,
    _prod_resilience_panel,
    _prod_backup_panel,
    _prod_migration_panel,
    production_hub_dialog,
)


# ====================================================================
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
# 目录、备注这类小节默认折叠：摘要是拿来「看结论」的，细节按需展开，
# 不折叠的话光章节目录就能把正文推出去两屏。
_KM_SUM_FOLD_HEADS = {"章节目录", "文档结构", "目录", "其他说明", "备注"}






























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






# ====================================================================
# 智能运营：缺口 / 冲突 / 过期 / 重复 / 质量 / 反馈 / 自动更新
# ====================================================================






















# ====================================================================
# AI 能力中心：长期记忆 / 多模型路由 / 工具调用 / 工作流可视化 / 对话导出
# ====================================================================














# ====================================================================
# 产品化：用户角色 / API Key / 调用统计 / 用量配额 / 日志监控
# ====================================================================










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




















# ====================================================================
# 平台生态：四类市场 + 开发者平台 + 多租户 + 订阅计费
# ====================================================================




















# ====================================================================
# 前沿 RAG：GraphRAG / Agentic RAG / 自动评估 / 多模态 / 多智能体
# ====================================================================












# ====================================================================
# 生产化中心：质量评估 / 可信度幻觉 / 高可用熔断 / 备份恢复
# ====================================================================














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

