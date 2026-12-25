"""LangChain 模型运行时：全项目唯一的对话模型调用入口。

所有需要调用大模型的地方（RAG 问答、流式输出、追问改写、记忆抽取、忠实度判分、
评测打分、Vision 图片理解、连通性体检、界面模型对比……）都经由这里：

* 用 `langchain_openai.ChatOpenAI` 构造聊天模型，模型档案 / 任务路由
  （`models.use_task`）/ `extra_body` 等配置全部来自 `src.models`，行为与迁移前一致；
* 消息统一转成 LangChain 的 `SystemMessage / HumanMessage / AIMessage / ToolMessage`；
* 非流式走 `Runnable.invoke`，流式走 `Runnable.stream`，计时 / Token / 失败流水
  统一由 `telemetry.track_chat` / `telemetry.track_stream` 落盘。

只负责「构造与调用」，不处理业务降级：调用失败时把原始异常（openai 的
AuthenticationError / RateLimitError / APIConnectionError 等）原样抛给调用方，
由上层按既有逻辑包装成可展示的错误文案。
"""

from __future__ import annotations

import json
from typing import Any, Iterable, Iterator

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_openai import ChatOpenAI

from src import models, telemetry

__all__ = [
    "build_chat_model",
    "vision_chat_model",
    "to_lc_messages",
    "message_text",
    "chat_message",
    "chat_text",
    "stream_text",
]


# ---------------------------------------------------------------------------
# 模型构造
# ---------------------------------------------------------------------------


def _endpoint_from_profile(profile_id: str | None) -> tuple[dict, str]:
    """解析档案 + 校验密钥，返回 (档案, 可用的 api_key)。"""
    item = models.profile(models._resolve_profile_id(profile_id))
    if not item.get("id"):
        # 一个档案都没有时 profile() 返回空占位，直接给出可操作的提示
        raise models.ModelError(
            "还没有配置任何模型，请先在「系统设置 → AI 模型配置」里添加一个模型档案。"
        )
    key = str(item.get("api_key") or "").strip()
    if not key:
        # 本地模型（Ollama / vLLM）通常不校验 Key，给个占位让 SDK 不报错；
        # 公网端点没填 Key 就明确报错，别等 SDK 抛 401
        base = str(item.get("base_url") or "").lower()
        local = any(host in base for host in ("localhost", "127.0.0.1", "0.0.0.0", "::1"))
        if local:
            key = "not-needed"
        else:
            raise models.ModelError(
                f"模型档案「{item.get('label') or item.get('id')}」还没有填写 API Key。"
            )
    if not item.get("base_url"):
        raise models.ModelError(f"模型档案「{item.get('label')}」缺少 base_url。")
    return item, key


def _make_chat_openai(
    *,
    model: str,
    api_key: str,
    base_url: str,
    timeout: float,
    retries: int,
    streaming: bool,
    stream_usage: bool,
    temperature: float | None,
    max_tokens: int | None,
    extra_body: dict | None,
) -> ChatOpenAI:
    kwargs: dict[str, Any] = {
        "model": model,
        "api_key": api_key or "not-needed",
        "base_url": base_url,
        "timeout": timeout,
        "max_retries": retries,
        "streaming": streaming,
    }
    if streaming:
        kwargs["stream_usage"] = bool(stream_usage)
    if temperature is not None:
        kwargs["temperature"] = float(temperature)
    if max_tokens:
        kwargs["max_tokens"] = int(max_tokens)
    if extra_body:
        kwargs["extra_body"] = extra_body
    return ChatOpenAI(**kwargs)


def build_chat_model(
    profile_id: str | None = None,
    *,
    streaming: bool = False,
    timeout: float = 60.0,
    retries: int = 2,
    temperature: float | None = None,
    max_tokens: int | None = None,
    stream_usage: bool = True,
    extra_body: dict | None = None,
) -> ChatOpenAI:
    """按模型档案构造 `ChatOpenAI`。profile_id 留空时遵循 use_task() 任务路由。"""
    item, key = _endpoint_from_profile(profile_id)
    body = item.get("extra_body") if isinstance(item.get("extra_body"), dict) else {}
    if extra_body:
        body = {**body, **extra_body}
    temp = item.get("temperature", 0.2) if temperature is None else temperature
    return _make_chat_openai(
        model=str(item.get("model") or ""),
        api_key=key,
        base_url=str(item["base_url"]),
        timeout=timeout,
        retries=retries,
        streaming=streaming,
        stream_usage=stream_usage,
        temperature=float(temp) if temp is not None else 0.2,
        max_tokens=max_tokens,
        extra_body=body or None,
    )


def vision_chat_model(
    *,
    timeout: float = 60.0,
    retries: int = 0,
    temperature: float | None = 0.2,
    max_tokens: int | None = None,
) -> tuple[ChatOpenAI, str]:
    """构造视觉模型（任务路由优先，回落 VISION_* 环境变量），返回 (模型, 模型名)。"""
    item = models.vision_profile()
    if not item.get("model"):
        raise models.ModelError("未配置视觉模型（VISION_MODEL 或 vision 任务路由）。")
    model = _make_chat_openai(
        model=str(item["model"]),
        api_key=str(item.get("api_key") or ""),
        base_url=str(item.get("base_url") or ""),
        timeout=timeout,
        retries=retries,
        streaming=False,
        stream_usage=False,
        temperature=temperature,
        max_tokens=max_tokens,
        extra_body=None,
    )
    return model, str(item["model"])


# ---------------------------------------------------------------------------
# 消息转换
# ---------------------------------------------------------------------------


def _to_lc_tool_calls(raw: Any) -> list[dict]:
    """OpenAI 风格 tool_calls → LangChain ToolCall 字典列表。"""
    calls: list[dict] = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        function = item.get("function") if isinstance(item.get("function"), dict) else {}
        arguments = function.get("arguments", item.get("args"))
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments) if arguments.strip() else {}
            except ValueError:
                arguments = {}
        calls.append(
            {
                "name": str(function.get("name") or item.get("name") or ""),
                "args": arguments if isinstance(arguments, dict) else {},
                "id": str(item.get("id") or ""),
            }
        )
    return calls


def to_lc_messages(messages: Iterable[dict] | None) -> list[BaseMessage]:
    """把项目里通用的 messages 字典列表转成 LangChain 消息对象。"""
    converted: list[BaseMessage] = []
    for item in messages or []:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "user")
        content = item.get("content")
        if role == "system":
            converted.append(SystemMessage(content=content if content is not None else ""))
        elif role == "assistant":
            tool_calls = _to_lc_tool_calls(item.get("tool_calls"))
            text = content if content is not None else ""
            if tool_calls:
                converted.append(AIMessage(content=text, tool_calls=tool_calls))
            else:
                converted.append(AIMessage(content=text))
        elif role == "tool":
            converted.append(
                ToolMessage(
                    content=content if isinstance(content, str) else str(content or ""),
                    tool_call_id=str(item.get("tool_call_id") or ""),
                )
            )
        else:
            converted.append(HumanMessage(content=content if content is not None else ""))
    return converted


def message_text(message: Any) -> str:
    """取出 AIMessage / AIMessageChunk 的纯文本（兼容 str 与 content blocks 两种形态）。"""
    if message is None:
        return ""
    if isinstance(message, str):
        return message
    content = getattr(message, "content", None)
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                if block.get("type") in {"text", "text_delta", "output_text"} or "text" in block:
                    parts.append(str(block.get("text") or ""))
        return "".join(parts)
    return str(content)


# ---------------------------------------------------------------------------
# 调用入口
# ---------------------------------------------------------------------------


def chat_message(
    messages: list[dict],
    *,
    kind: str = "qa",
    profile_id: str | None = None,
    timeout: float = 60.0,
    retries: int = 2,
    temperature: float | None = None,
    max_tokens: int | None = None,
    record: bool = True,
    **model_kwargs: Any,
) -> AIMessage:
    """非流式调用，返回 LangChain 的 AIMessage（含 content / usage_metadata）。"""
    model = build_chat_model(
        profile_id,
        streaming=False,
        timeout=timeout,
        retries=retries,
        temperature=temperature,
        max_tokens=max_tokens,
        **model_kwargs,
    )
    lc_messages = to_lc_messages(messages)
    if not record:
        return model.invoke(lc_messages)
    return telemetry.track_chat(
        kind, model, messages=messages, model_name=_model_name(model)
    )


def chat_text(
    messages: list[dict],
    *,
    kind: str = "qa",
    profile_id: str | None = None,
    timeout: float = 60.0,
    retries: int = 2,
    temperature: float | None = None,
    max_tokens: int | None = None,
    record: bool = True,
    **model_kwargs: Any,
) -> str:
    """非流式调用，直接返回文本内容。"""
    message = chat_message(
        messages,
        kind=kind,
        profile_id=profile_id,
        timeout=timeout,
        retries=retries,
        temperature=temperature,
        max_tokens=max_tokens,
        record=record,
        **model_kwargs,
    )
    return message_text(message)


def stream_text(
    messages: list[dict],
    *,
    kind: str = "qa",
    profile_id: str | None = None,
    timeout: float = 60.0,
    retries: int = 2,
    temperature: float | None = None,
    max_tokens: int | None = None,
) -> Iterator[str]:
    """流式调用：逐段产出文本，同时由 telemetry 记录 TTFT / 耗时 / Token。

    `stream_usage=True` 会让请求带上 `stream_options={"include_usage": true}`，
    个别兼容端点（本地 Ollama、部分代理）不认这个字段会直接报错；此时
    telemetry 会用 fallback_factory 换一个不带 usage 的模型重试，业务无感。
    """

    def _fallback_factory() -> ChatOpenAI:
        return build_chat_model(
            profile_id,
            streaming=True,
            stream_usage=False,
            timeout=timeout,
            retries=retries,
            temperature=temperature,
            max_tokens=max_tokens,
        )

    primary = build_chat_model(
        profile_id,
        streaming=True,
        stream_usage=True,
        timeout=timeout,
        retries=retries,
        temperature=temperature,
        max_tokens=max_tokens,
    )
    yield from telemetry.track_stream(
        kind,
        primary,
        messages=messages,
        model_name=_model_name(primary),
        fallback_factory=_fallback_factory,
    )


def _model_name(model: Any) -> str:
    name = getattr(model, "model_name", "") or getattr(model, "model", "")
    if isinstance(name, str) and ":" in name and name.startswith("openai:"):
        name = name.split(":", 1)[1]
    return str(name or "")