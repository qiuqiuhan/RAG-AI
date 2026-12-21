"""决策模块的模型调用封装：统一走任务路由 + 遥测，并保证「没有 Key 也能用」。

决策链的设计前提是**可降级**：规划、分析、建议都有纯规则实现，
模型只是让输出更顺、更有洞察。所以这里的可用性检查放在最外层，
任何 LLM 异常都被吃掉并返回 None，调用方据此走规则路径，
而不是让整个决策因为没配 Key 就崩掉。
"""

from __future__ import annotations

import json
import re

from src import models, telemetry

# 决策链统一记在 workflow 任务路由下：它们是「编排类」调用，
# 用户往往希望比 qa 用更强的模型，但不想单独占一个路由位。
TASK = "workflow"

# 从「模型爱写的 markdown 代码块」里把 JSON 抠出来
_FENCE_RE = re.compile(r"```(?:json)?\s*(.+?)```", re.S)


class LLMUnavailable(RuntimeError):
    """没有可用模型（未配置 Key / 档案不完整）。调用方应走规则路径。"""


def available() -> bool:
    try:
        models.chat_model(timeout=6.0, retries=0)
    except Exception:
        return False
    return True


def chat(
    messages: list[dict],
    timeout: float = 60.0,
    temperature: float | None = None,
    kind: str = "decision",
) -> str:
    from src import langchain_llm

    token = models.use_task(TASK)
    try:
        text = langchain_llm.chat_text(
            messages,
            kind=kind,
            timeout=timeout,
            temperature=temperature,
        )
    finally:
        models.reset_task(token)
    return str(text or "").strip()


def try_chat(messages: list[dict], **kwargs) -> str:
    """不抛版本的 chat：模型不可用时返回空串，让调用方降级。"""
    try:
        return chat(messages, **kwargs)
    except Exception:
        return ""


def parse_json(text: str) -> dict | list | None:
    """容错解析：代码块 / 前后废话 / 尾逗号都能吃下来。

    模型返回的 JSON 从来不会百分之百干净，这里不做严格校验，
    只保证「能拿到结构」，字段合法性交给各调用方的 normalize 处理。
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    match = _FENCE_RE.search(raw)
    if match:
        raw = match.group(1).strip()
    for candidate in (raw, _slice_brackets(raw)):
        if not candidate:
            continue
        try:
            return json.loads(candidate)
        except ValueError:
            repaired = re.sub(r",\s*([}\]])", r"\1", candidate)
            try:
                return json.loads(repaired)
            except ValueError:
                continue
    return None


def try_json(messages: list[dict], **kwargs) -> dict | list | None:
    return parse_json(try_chat(messages, **kwargs))


def _slice_brackets(text: str) -> str:
    """去掉 JSON 前后的解释性文字。取第一个 { 或 [ 到最后一个配对括号。"""
    starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
    if not starts:
        return ""
    start = min(starts)
    end = max(text.rfind("}"), text.rfind("]"))
    if end <= start:
        return ""
    return text[start : end + 1]
