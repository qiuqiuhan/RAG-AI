"""追问改写：把「那入职不到一年呢」变成可以独立检索的问句。

两种方式：
- LLM 改写（默认）：结合最近几轮对话，输出一句自包含的检索问题；
- 规则兜底：模型不可用 / 超时 / 关闭开关时，直接把上一问拼在前面。

只改「检索用的 query」，送给模型回答的仍然是用户原话 + 历史对话，
所以即使改写失败也不会影响回答内容。
"""

from __future__ import annotations

import re

from src import telemetry
from src.config import (
    ENABLE_QUERY_REWRITE,
    HISTORY_TURNS,
    LLM_MODEL,
    LLM_PROVIDER,
    QUERY_REWRITE_MAX_CHARS,
)

# 出现这些词时，问题通常是追问，需要结合上一轮
_ANAPHORA = (
    "它", "他", "她", "这", "那", "该", "此", "其",
    "上述", "上面", "前面", "这个", "那个", "还有", "呢",
)

# 极短问题（≤5 字）几乎不可能自带检索线索，按追问处理
_SHORT_QUESTION = 5

_SYSTEM = (
    "你是检索查询改写器。根据对话历史，把用户最新的一句话改写成一句"
    "可以独立检索的完整问题。要求：\n"
    "1. 只输出改写后的问句，不要解释、不要编号、不要引号；\n"
    "2. 保留原问句里的关键信息（名称、编号、时间、限定条件）；\n"
    "3. 如果原问句本身已经完整，原样输出；\n"
    "4. 不要回答问题，不要补充资料里没有的内容。"
)


def is_followup(question: str, history: list[dict] | None) -> bool:
    if not history:
        return False
    text = (question or "").strip()
    if not text:
        return False
    # 不能只按长度判断：「如何做红烧肉」只有 6 个字，但是完整问题
    return any(word in text for word in _ANAPHORA) or len(text) <= _SHORT_QUESTION


def _last_question(history: list[dict] | None) -> str:
    return next(
        (
            item.get("content", "")
            for item in reversed(history or [])
            if item.get("role") == "user"
        ),
        "",
    )


def rule_merge(question: str, history: list[dict] | None) -> str:
    """把上一问拼在前面。粗糙，但永远可用、零延迟。"""
    last = _last_question(history)
    if not last:
        return question
    return f"{last}\n{question}"


def _clean(text: str) -> str:
    value = (text or "").strip()
    if not value:
        return ""

    # 只取第一行，去掉模型偶尔加的「改写：」「1.」和引号
    value = value.splitlines()[0].strip()
    for prefix in ("改写：", "改写:", "问题：", "问题:", "检索式："):
        if value.startswith(prefix):
            value = value[len(prefix):].strip()
    value = value.strip("“”\"'「」「」` ")
    # 只去掉「1. 」「2、」这类编号，不能动「2025 年…」开头的年份
    value = re.sub(r"^\s*\d{1,2}\s*[.、)）]\s*", "", value)
    value = value.strip()

    if not value or len(value) < 2:
        return ""
    return value[:QUERY_REWRITE_MAX_CHARS]


def llm_rewrite(question: str, history: list[dict] | None) -> str:
    """调用模型改写；任何异常都返回空串，由调用方兜底。

    单独建一个短超时客户端：改写只是锦上添花，不能因为网络慢
    让用户在提问后干等一分钟。
    """
    from src import models

    turns = (history or [])[-(HISTORY_TURNS * 2):]
    dialogue = "\n".join(
        f"{'用户' if item.get('role') == 'user' else '助手'}：{item.get('content', '')[:300]}"
        for item in turns
        if item.get("content")
    )
    user = (
        f"对话历史：\n{dialogue}\n\n"
        f"用户最新一句话：{question}\n\n"
        "请输出改写后的检索问句。"
    )

    try:
        # 改写是独立任务：显式激活 query_rewrite 路由，避免继承外层的
        # qa/agent 路由（那样模型面板里给「追问改写」选的档案永远不生效）。
        token = models.use_task("query_rewrite")
        try:
            from src import langchain_llm

            text = langchain_llm.chat_text(
                [
                    {"role": "system", "content": _SYSTEM},
                    {"role": "user", "content": user},
                ],
                kind="query_rewrite",
                timeout=8.0,
                retries=0,
                temperature=0.0,
                max_tokens=80,
            )
        finally:
            models.reset_task(token)
        return _clean(text or "")
    except models.ModelError:
        return ""
    except Exception:
        return ""


def build_query(question: str, history: list[dict] | None) -> tuple[str, str]:
    """返回 (检索 query, 改写方式)。

    改写方式：none（不需要）/ llm（模型改写）/ rule（规则拼接）。
    """
    if not is_followup(question, history):
        return question, "none"

    if ENABLE_QUERY_REWRITE:
        rewritten = llm_rewrite(question, history)
        if rewritten:
            return rewritten, "llm"

    return rule_merge(question, history), "rule"
