"""文档预览与答案反馈弹窗。"""

from __future__ import annotations

from src import auth
import html
import re
import streamlit as st

from ..deps import (
    feedbackstore,
    set_document_tags,
)
from ..components import (
    flash,
    parse_note,
)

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
            user=auth.current_user().username,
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
                            user=auth.current_user().username,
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
