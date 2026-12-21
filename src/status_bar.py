"""底部状态栏：一行字说清「你在哪个库、有多少东西、用的什么模型」。

参考 Obsidian 底部那条：不占地方、不打断视线，但随时能确认当前上下文。
Streamlit 没有原生的 status bar，这里用一条 fixed 的 div 贴在窗口底部，
并给主内容补一个下边距，避免最后一行被压住。

所有参数都由调用方传入 —— 这里不查库、不读配置，纯粹是展示层。
"""

from __future__ import annotations

import html as _html

import streamlit as st


def _dot(color: str) -> str:
    return (
        f'<span style="display:inline-block;width:6px;height:6px;'
        f'border-radius:50%;background:{color};margin-right:5px;'
        f'transform:translateY(-.5px)"></span>'
    )


def _sep() -> str:
    return '<span style="color:#D8DBE0">·</span>'


def render(
    kb_name: str,
    doc_count: int,
    chunk_count: int,
    model_name: str,
    pending_count: int = 0,
) -> None:
    """画一条状态栏。

    pending_count > 0 时显示黄色「待重建」，否则绿点「索引正常」。
    索引状态是用户最想知道的那个 —— 传了文档但没建索引，问答一定是空的。
    """
    if pending_count > 0:
        status = _dot("#E8A33D") + f"{pending_count} 篇待重建"
    else:
        status = _dot("#3FB950") + "索引正常"

    items = [
        f'<b style="color:#3C4043;font-weight:600">{_html.escape(kb_name or "未选择知识库")}</b>',
        f"{doc_count} 篇文档",
        f"{chunk_count} 个切片",
        _html.escape(model_name or "未配置模型"),
        status,
    ]
    body = f" {_sep()} ".join(f"<span>{x}</span>" for x in items)

    st.html(
        """
<style>
/* 主内容底部留白：状态栏高 26px，多留 10px 呼吸位 */
section.main div[data-testid="stMainBlockContainer"],
div[data-testid="stMainBlockContainer"] {padding-bottom: 38px !important;}

/* 聊天输入框是 fixed 在窗口底部的，状态栏占了 26px，
   不把它整体抬起就会被压住下沿。 */
div[data-testid="stBottom"] {bottom: 26px !important;}

.myrag-statusbar {
    position: fixed; left: 0; right: 0; bottom: 0; height: 26px;
    z-index: 999990;
    display: flex; align-items: center; gap: 8px;
    padding: 0 16px;
    background: rgba(255, 255, 255, .82);
    -webkit-backdrop-filter: saturate(180%) blur(14px);
    backdrop-filter: saturate(180%) blur(14px);
    border-top: 1px solid rgba(0, 0, 0, .055);
    font-size: 11.5px; line-height: 1; color: #6B7280;
    font-variant-numeric: tabular-nums;
    letter-spacing: .01em;
    pointer-events: none;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
</style>
<div class="myrag-statusbar">"""
        + body
        + "</div>"
    )
