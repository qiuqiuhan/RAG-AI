"""命令面板：一个输入框，同时搜页面、文档、对话和操作。

为什么单独成模块：app.py 已经一万两千多行，而面板本身是纯 UI（只依赖
streamlit），不该再往主文件里堆。命令表由 `app.py` 定义后传进来，
面板不认识业务，业务也不用认识面板 —— 以后加功能只要往表里加一行。

交互约定（Streamlit 没有原生快捷键，只能这么接力）：
1. 上层把 ``st.session_state["cmd_open"] = True`` 后 rerun；
2. 本模块渲染模态框，用户点某一项 → 写入 ``cmd_pick``、关掉 ``cmd_open``；
3. 上层在下一次运行里 ``pop("cmd_pick")`` 并真正执行。

这样面板只管「选中了什么」，不负责「选中之后干什么」。
"""

from __future__ import annotations

import streamlit as st
import streamlit.components.v1 as components

# 分组顺序：先给「要跳的地方」，再给「要做的事」。
# 文档和对话数量不定，排在中间，免得把操作挤到看不见的地方。
GROUP_ORDER = ("页面", "文档", "对话", "操作")

MAX_ROWS = 18

_CSS = """
<style>
div[data-testid="stDialog"] div[data-testid="stVerticalBlock"] {gap: .28rem;}
.myrag-cmd-group {
    font-size: 11px; font-weight: 600; color: #9AA0A6;
    letter-spacing: .08em; margin: 13px 0 3px 2px;
}
.myrag-cmd-foot {font-size: 11.5px; color: #9AA0A6; margin-top: 14px; line-height: 1.6;}

/* 按钮默认是「内容居中 + 大圆角」的卡片感，命令面板要的是清单感：
   左对齐、压扁、去掉多余留白。新版本 Streamlit 的按钮 testid 是
   stBaseButton-*，用前缀匹配能同时覆盖 primary / secondary / tertiary。 */
div[data-testid="stDialog"] [data-testid^="stBaseButton"] {
    justify-content: flex-start !important;
    text-align: left !important;
    padding: .22rem .6rem !important;
    min-height: 1.9rem !important;
    border-radius: 7px !important;
    border-color: transparent !important;
    background: transparent !important;
}
div[data-testid="stDialog"] [data-testid^="stBaseButton"]:hover {
    background: rgba(0, 0, 0, .045) !important;
}
div[data-testid="stDialog"] [data-testid^="stBaseButton"] > div {
    justify-content: flex-start !important;
    width: 100% !important;
}
div[data-testid="stDialog"] [data-testid^="stBaseButton"] p {
    text-align: left !important;
    font-size: 13.5px !important;
    margin: 0 !important;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
</style>
"""

# 自动把光标放进输入框：Streamlit 原生的 text_input 不会 autofocus，
# 打开面板还要再点一下才能打字，很别扭。iframe 与主文档同源，可以操作 parent。
# 拿不到元素时脚本静默退出，不影响功能。
_FOCUS_JS = """
<script>
setTimeout(function () {
  try {
    var d = window.parent.document;
    var el = d.querySelector('div[data-testid="stDialog"] input[type="text"]');
    if (el) { el.focus(); el.select(); }
  } catch (e) {}
}, 150);
</script>
"""


def _haystack(item: dict) -> str:
    """拼出用于匹配的文本：名称 + 说明 + 别名关键词。"""
    parts = [str(item.get("label", "")), str(item.get("hint", ""))]
    parts.extend(str(k) for k in (item.get("keywords") or []))
    return " ".join(parts).lower()


def _match(items: list[dict], query: str) -> list[dict]:
    """空格分词后要求全部命中，效果类似「与」搜索，比单个子串更准。"""
    q = (query or "").strip().lower()
    if not q:
        return list(items)
    tokens = q.split()
    return [it for it in items if all(t in _haystack(it) for t in tokens)]


def _pick(cmd_id: str) -> None:
    st.session_state["cmd_pick"] = cmd_id
    st.session_state["cmd_open"] = False
    # 这里不能清 cmd_q：text_input 在本次运行里已经实例化，
    # Streamlit 不允许事后改它的值（会抛 cannot be modified after instantiated）。
    # 查询词的清空放在打开面板之前做，见 app.py 的两个搜索按钮。


@st.dialog("命令面板", width="large")
def render(commands: list[dict], empty_hint: str = "") -> None:
    """渲染面板。commands 每项：id / label / hint / group / keywords。"""
    st.html(_CSS)
    components.html(_FOCUS_JS, height=0)

    st.text_input(
        "命令",
        key="cmd_q",
        # Streamlit 的输入框要按回车才提交（不是边打字边过滤），
        # 提示写在 placeholder 里，免得用户以为搜索坏了。
        placeholder="输入后按 Enter 搜索：页面 / 文档 / 对话 / 操作",
        label_visibility="collapsed",
    )

    query = st.session_state.get("cmd_q", "")
    matched = _match(commands, query)

    # 空查询时不铺满整屏。面板先回答「我能做什么」，文档和对话是搜索的延伸，
    # 不该在打开的第一秒就把二十多条塞到人脸上。
    if not query.strip():
        shown = [
            it for it in matched
            if (it.get("group") or "操作") in ("页面", "操作")
        ]
        n_docs = sum(1 for it in matched if it.get("group") == "文档")
        n_convs = sum(1 for it in matched if it.get("group") == "对话")
    else:
        shown = matched[:MAX_ROWS]
        n_docs = n_convs = 0

    if not shown:
        st.caption(empty_hint or "没有匹配项。换个关键词，或者清空输入看全部。")
        return

    for group in GROUP_ORDER:
        rows = [it for it in shown if (it.get("group") or "操作") == group]
        if not rows:
            continue
        st.html(f'<div class="myrag-cmd-group">{group}</div>')
        for item in rows:
            if st.button(
                item["label"],
                key=f"cmd_btn_{item['id']}",
                help=item.get("hint") or None,
                use_container_width=True,
            ):
                _pick(item["id"])
                st.rerun()

    if not query.strip() and (n_docs or n_convs):
        st.html(
            '<div class="myrag-cmd-foot">还可以直接搜文档'
            f"（{n_docs} 篇）和对话（{n_convs} 段）—— 输入名称即可。</div>"
        )
    elif len(matched) > MAX_ROWS:
        st.html(
            f'<div class="myrag-cmd-foot">共 {len(matched)} 项，'
            f"只显示前 {MAX_ROWS} 项，继续输入可缩小范围。</div>"
        )
