"""LLM 调用观测：延迟、Token、费用。

只做一件事，但要做得准：**每调用一次模型就落一条流水**。

为什么值得单独一层：

* 「这个月 API 花了多少钱」——没有流水就只能靠估算；
* 「为什么用户说卡」——首字延迟（TTFT）和总耗时是两回事，
  流式回答下用户感知的是 TTFT；
* 「换了模型效果变差了吗」——按模型分组看失败率和耗时才有依据。

流式调用拿 usage 的坑：OpenAI 兼容接口默认不返回 usage，LangChain 侧通过
`ChatOpenAI(stream_usage=True)` 让请求带上 `stream_options={"include_usage": True}`；
但不是所有服务端都认这个字段（本地 Ollama、部分代理会直接 400）。
所以 `track_stream` 在首个分片就失败时会用 `fallback_factory` 换一个不带 usage 的
模型重试；两条路都拿不到 usage 时用字符数估算 token，并标记 `estimated=True`，
不把估算值混进真实计量里。

调用方传入的是 LangChain ChatModel（Runnable）：非流式 `invoke` → AIMessage，
流式 `stream` → AIMessageChunk 序列，usage 从 `usage_metadata` 读取。
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from datetime import datetime
from pathlib import Path

from src import tracing
from src.config import (
    LLM_LOG,
    LLM_LOG_MAX_BYTES,
    MODEL_PRICING,
    TELEMETRY_ENABLED,
)

_LOCK = threading.RLock()

# 单位：元 / 百万 token（输入, 输出）。
# 价格会变，这里只是「默认口径」，生产请用 MODEL_PRICING 覆盖。
_DEFAULT_PRICING: dict[str, tuple[float, float]] = {
    "deepseek-chat": (2.0, 8.0),
    "deepseek-reasoner": (4.0, 16.0),
    # 项目 .env 默认用的名字；DeepSeek 官方按 chat 档位计费
    "deepseek-flash": (2.0, 8.0),
    "gpt-4o-mini": (1.1, 4.4),
    "gpt-4o": (18.0, 72.0),
    "gpt-4.1-mini": (3.0, 12.0),
    "qwen-plus": (0.8, 2.0),
    "qwen-turbo": (0.3, 0.6),
    "qwen-max": (2.4, 9.6),
    "glm-4-flash": (0.0, 0.0),
    "glm-4-plus": (5.0, 5.0),
    "text-embedding-3-small": (0.15, 0.0),
    "text-embedding-3-large": (1.0, 0.0),
}

_PRICING_CACHE: dict | None = None


def _parse_pricing(raw: str) -> dict[str, tuple[float, float]]:
    table: dict[str, tuple[float, float]] = {}
    for chunk in (raw or "").split(";"):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk:
            continue
        name, value = chunk.split("=", 1)
        try:
            price_in, price_out = value.split(",", 1)
            table[name.strip().lower()] = (float(price_in), float(price_out))
        except (ValueError, TypeError):
            continue
    return table


def pricing_table() -> dict[str, tuple[float, float]]:
    global _PRICING_CACHE
    if _PRICING_CACHE is None:
        table = dict(_DEFAULT_PRICING)
        table.update(_parse_pricing(MODEL_PRICING))
        _PRICING_CACHE = table
    return _PRICING_CACHE


def price_for(model: str) -> tuple[float, float] | None:
    """返回 (输入价, 输出价)，未收录返回 None（只统计 token 不计费）。"""
    name = (model or "").strip().lower()
    table = pricing_table()
    if name in table:
        return table[name]
    # gpt-4o-mini-2024-07-18 这类带日期的型号：取最长前缀匹配
    candidates = [key for key in table if name.startswith(key)]
    if candidates:
        return table[max(candidates, key=len)]
    return None


def estimate_tokens(text: str) -> int:
    """中文按 1 字 ≈ 1 token、其它按 4 字符 ≈ 1 token 估。

    只用于「服务端没给 usage」的兜底，记录里会标 estimated。
    """
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    others = len(text) - cjk
    return max(1, cjk + int(math.ceil(others / 4)))


def _field(item, key: str, default=None):
    """同时支持字典消息与 LangChain BaseMessage 对象。"""
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


def _messages_tokens(messages) -> int:
    total = 0
    for item in messages or []:
        content = _field(item, "content", "")
        if isinstance(content, list):
            content = " ".join(
                str(part.get("text", "")) if isinstance(part, dict) else str(part)
                for part in content
            )
        total += estimate_tokens(str(content or ""))
    return total


def _usage_of(obj) -> tuple[int, int]:
    """从 LangChain 的 AIMessage / AIMessageChunk 里取 (输入, 输出) token 数。

    langchain-core 统一在 `usage_metadata` 里放 `input_tokens / output_tokens`；
    有些端点只回 OpenAI 原始的 `response_metadata.token_usage`，这里都兜一下。
    """
    prompt = completion = 0
    usage = getattr(obj, "usage_metadata", None)
    if isinstance(usage, dict):
        prompt = int(usage.get("input_tokens") or 0)
        completion = int(usage.get("output_tokens") or 0)
    if not prompt or not completion:
        meta = getattr(obj, "response_metadata", None)
        if isinstance(meta, dict):
            raw = meta.get("token_usage") or meta.get("usage") or {}
            if isinstance(raw, dict):
                prompt = prompt or int(raw.get("prompt_tokens") or 0)
                completion = completion or int(raw.get("completion_tokens") or 0)
    return prompt, completion


def _rotate(path: Path) -> None:
    try:
        if path.exists() and path.stat().st_size >= LLM_LOG_MAX_BYTES:
            backup = path.with_name(f"{path.stem}-{int(time.time())}{path.suffix}")
            path.rename(backup)
    except OSError:
        pass


def record(
    kind: str,
    model: str = "",
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    latency_ms: float = 0.0,
    ttft_ms: float | None = None,
    ok: bool = True,
    error: str = "",
    stream: bool = False,
    estimated: bool = False,
    user_id: str = "",
    username: str = "",
    kb_id: str = "",
) -> dict:
    """写一条调用流水。任何异常都不能影响主流程，所以整体兜住。"""
    price = price_for(model)
    cost = 0.0
    if price:
        cost = (
            prompt_tokens / 1_000_000 * price[0]
            + completion_tokens / 1_000_000 * price[1]
        )

    row = {
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "epoch": time.time(),
        "kind": kind,
        "model": model,
        "prompt_tokens": int(prompt_tokens or 0),
        "completion_tokens": int(completion_tokens or 0),
        "total_tokens": int(prompt_tokens or 0) + int(completion_tokens or 0),
        "latency_ms": round(float(latency_ms or 0), 1),
        "ttft_ms": round(float(ttft_ms), 1) if ttft_ms is not None else None,
        "ok": bool(ok),
        "error": str(error)[:300],
        "stream": bool(stream),
        "estimated": bool(estimated),
        "cost": round(cost, 6),
        "priced": price is not None,
        "user_id": user_id,
        "username": username,
        "kb_id": kb_id,
        "trace": tracing.current(),
    }

    if not TELEMETRY_ENABLED:
        return row

    try:
        # 走 logging 是为了让 llm.log 里也有一份可读的调用记录（JSONL 用于统计）
        logging.getLogger("myrag.llm").info(
            "%s model=%s tok=%d+%d ms=%.0f ttft=%s cost=%.6f ok=%s%s",
            kind,
            model or "-",
            row["prompt_tokens"],
            row["completion_tokens"],
            row["latency_ms"],
            f"{row['ttft_ms']:.0f}" if row["ttft_ms"] is not None else "-",
            row["cost"],
            row["ok"],
            "" if row["ok"] else f" err={row['error'][:120]}",
        )
    except Exception:
        pass

    try:
        with _LOCK:
            LLM_LOG.parent.mkdir(parents=True, exist_ok=True)
            _rotate(LLM_LOG)
            with LLM_LOG.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass
    return row


def _who() -> tuple[str, str, str]:
    """取当前用户与知识库；失败就留空，绝不因为观测影响业务。"""
    try:
        from src import auth, kb

        user = auth.peek_user()
        return (
            getattr(user, "id", "") or "",
            getattr(user, "username", "") or "",
            kb.active_kb_id(),
        )
    except Exception:
        return "", "", ""


def _model_label(model, model_name: str = "") -> str:
    return str(
        model_name
        or getattr(model, "model_name", "")
        or getattr(model, "model", "")
        or ""
    )


def track_chat(kind: str, model, messages: list | None = None, *, model_name: str = ""):
    """非流式调用：计时 → 调用 LangChain ChatModel.invoke → 记流水 → 返回 AIMessage。"""
    from src.langchain_llm import message_text, to_lc_messages

    started = time.perf_counter()
    name = _model_label(model, model_name)
    user_id, username, kb_id = _who()
    lc_messages = to_lc_messages(messages or [])
    try:
        response = model.invoke(lc_messages)
    except Exception as exc:
        record(
            kind=kind,
            model=name,
            latency_ms=(time.perf_counter() - started) * 1000,
            ok=False,
            error=f"{type(exc).__name__}: {exc}",
            prompt_tokens=_messages_tokens(messages or lc_messages),
            user_id=user_id,
            username=username,
            kb_id=kb_id,
        )
        raise

    prompt_tokens, completion_tokens = _usage_of(response)
    estimated = False
    if not prompt_tokens:
        prompt_tokens = _messages_tokens(messages or lc_messages)
        estimated = True
    if not completion_tokens:
        completion_tokens = estimate_tokens(message_text(response))
        estimated = True

    record(
        kind=kind,
        model=name,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        latency_ms=(time.perf_counter() - started) * 1000,
        ok=True,
        estimated=estimated,
        user_id=user_id,
        username=username,
        kb_id=kb_id,
    )
    return response


_STREAM_END = object()


def track_stream(
    kind: str,
    model,
    messages: list | None = None,
    *,
    model_name: str = "",
    fallback_factory=None,
):
    """流式调用：逐块 yield 文本，同时记录 TTFT、总耗时与 token。

    model 是 LangChain ChatModel（streaming=True）。若端点不认
    `stream_options.include_usage` 导致首个分片就报错，且给了 fallback_factory，
    会自动换一个不带 usage 的模型重试，业务层无感。
    """
    from src.langchain_llm import message_text, to_lc_messages

    started = time.perf_counter()
    name = _model_label(model, model_name)
    user_id, username, kb_id = _who()
    lc_messages = to_lc_messages(messages or [])

    first_at: float | None = None
    pieces: list[str] = []
    usage_obj = None
    ok = True
    error = ""
    finished = False
    current = model

    try:
        try:
            iterator = iter(current.stream(lc_messages))
            chunk = next(iterator, _STREAM_END)
        except Exception:
            if fallback_factory is None:
                raise
            current = fallback_factory()
            iterator = iter(current.stream(lc_messages))
            chunk = next(iterator, _STREAM_END)
        while chunk is not _STREAM_END:
            if getattr(chunk, "usage_metadata", None) or getattr(chunk, "response_metadata", None):
                usage_obj = chunk
            text = message_text(chunk)
            if text:
                if first_at is None:
                    first_at = time.perf_counter()
                pieces.append(text)
                yield text
            chunk = next(iterator, _STREAM_END)
        finished = True
    except Exception as exc:
        ok = False
        error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        prompt_tokens, completion_tokens = _usage_of(usage_obj)
        estimated = False
        if not prompt_tokens:
            prompt_tokens = _messages_tokens(messages or lc_messages)
            estimated = True
        if not completion_tokens:
            completion_tokens = estimate_tokens("".join(pieces))
            estimated = True

        record(
            kind=kind,
            model=name,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_ms=(time.perf_counter() - started) * 1000,
            ttft_ms=(first_at - started) * 1000 if first_at else None,
            ok=ok,
            error=error,
            stream=True,
            estimated=estimated,
            user_id=user_id,
            username=username,
            kb_id=kb_id,
        )
        # 消费方提前 break 时 finished=False，流水里仍然记录，便于发现「半截回答」
        _ = finished


class Span:
    """给「自己管理流式循环」的调用方用（例如 Agent 要同时收集 tool_calls）。

    用法::

        with telemetry.Span("agent", model_name, messages) as span:
            ai_message = runnable.invoke(messages)   # LangChain ChatModel / Runnable
            span.use_usage(ai_message)               # AIMessage.usage_metadata
            span.add_text(message_text(ai_message))

    退出时自动记一条流水，异常也会记（ok=False）。
    """

    def __init__(self, kind: str, model: str, messages: list | None = None) -> None:
        self.kind = kind
        self.model = model
        self.messages = messages or []
        self.started = time.perf_counter()
        self.pieces: list[str] = []
        self._usage = None
        self._ok = True
        self._error = ""

    def add_text(self, text: str) -> None:
        if text:
            self.pieces.append(text)

    def use_usage(self, usage) -> None:
        if usage is not None:
            self._usage = usage

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, tb):
        if exc_type is not None:
            self._ok = False
            self._error = f"{exc_type.__name__}: {exc_value}"
            # 不吞异常
            return False
        prompt = completion = 0
        if isinstance(self._usage, dict) or hasattr(self._usage, "usage_metadata"):
            prompt, completion = _usage_of(self._usage)
        else:
            prompt = int(getattr(self._usage, "prompt_tokens", 0) or 0)
            completion = int(getattr(self._usage, "completion_tokens", 0) or 0)
        estimated = False
        if not prompt:
            prompt = _messages_tokens(self.messages)
            estimated = True
        if not completion:
            completion = estimate_tokens("".join(self.pieces))
            estimated = True
        user_id, username, kb_id = _who()
        record(
            kind=self.kind,
            model=self.model,
            prompt_tokens=prompt,
            completion_tokens=completion,
            latency_ms=(time.perf_counter() - self.started) * 1000,
            ok=self._ok,
            error=self._error,
            stream=True,
            estimated=estimated,
            user_id=user_id,
            username=username,
            kb_id=kb_id,
        )
        return False


# ---------------------------- 统计 ----------------------------

def _log_files(limit: int = 6) -> list[Path]:
    try:
        files = sorted(
            LLM_LOG.parent.glob(f"{LLM_LOG.stem}*{LLM_LOG.suffix}"),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
        return files[:limit]
    except OSError:
        return []


def _iter_records(limit_files: int = 6):
    for path in reversed(_log_files(limit_files)):
        try:
            with path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        yield json.loads(line)
                    except json.JSONDecodeError:
                        continue
        except OSError:
            continue


def _percentile(values: list[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(ratio * (len(ordered) - 1)))))
    return round(ordered[index], 1)


def recent(limit: int = 100, trace: str = "") -> list[dict]:
    """最近 N 条，新的在前。传 trace 时返回该链路的全部调用（不受 limit 截断影响）。"""
    rows = list(_iter_records())
    if trace:
        rows = [item for item in rows if str(item.get("trace") or "") == str(trace)]
    return list(reversed(rows[-limit:]))


def stats(hours: int = 24) -> dict:
    """最近 N 小时的调用量、延迟分布、Token 与费用。"""
    cutoff = time.time() - hours * 3600
    rows = [
        item
        for item in _iter_records()
        if float(item.get("epoch") or 0) >= cutoff
    ]

    calls = len(rows)
    errors = sum(1 for item in rows if not item.get("ok"))
    latencies = [float(item.get("latency_ms") or 0) for item in rows if item.get("ok")]
    ttfts = [
        float(item["ttft_ms"])
        for item in rows
        if item.get("ttft_ms") is not None and item.get("ok")
    ]
    prompt = sum(int(item.get("prompt_tokens") or 0) for item in rows)
    completion = sum(int(item.get("completion_tokens") or 0) for item in rows)
    cost = sum(float(item.get("cost") or 0) for item in rows)

    def bucket(key: str) -> dict:
        grouped: dict[str, dict] = {}
        for item in rows:
            name = str(item.get(key) or "?")
            entry = grouped.setdefault(
                name, {"calls": 0, "errors": 0, "tokens": 0, "cost": 0.0, "ms": []}
            )
            entry["calls"] += 1
            if not item.get("ok"):
                entry["errors"] += 1
            entry["tokens"] += int(item.get("total_tokens") or 0)
            entry["cost"] += float(item.get("cost") or 0)
            if item.get("ok"):
                entry["ms"].append(float(item.get("latency_ms") or 0))
        return {
            name: {
                "calls": value["calls"],
                "errors": value["errors"],
                "tokens": value["tokens"],
                "cost": round(value["cost"], 4),
                "avg_ms": round(sum(value["ms"]) / len(value["ms"]), 1) if value["ms"] else 0.0,
            }
            for name, value in sorted(grouped.items(), key=lambda kv: -kv[1]["calls"])
        }

    hourly: dict[str, dict] = {}
    for item in rows:
        stamp = str(item.get("ts") or "")
        hour = stamp[11:13] or "--"
        entry = hourly.setdefault(hour, {"calls": 0, "cost": 0.0, "tokens": 0})
        entry["calls"] += 1
        entry["cost"] += float(item.get("cost") or 0)
        entry["tokens"] += int(item.get("total_tokens") or 0)

    return {
        "enabled": TELEMETRY_ENABLED,
        "window_hours": hours,
        "calls": calls,
        "errors": errors,
        "error_rate": round(errors / calls * 100, 1) if calls else 0.0,
        "latency_ms": {
            "avg": round(sum(latencies) / len(latencies), 1) if latencies else 0.0,
            "p50": _percentile(latencies, 0.50),
            "p95": _percentile(latencies, 0.95),
            "max": round(max(latencies), 1) if latencies else 0.0,
        },
        "ttft_ms": {
            "avg": round(sum(ttfts) / len(ttfts), 1) if ttfts else 0.0,
            "p95": _percentile(ttfts, 0.95),
        },
        "tokens": {"prompt": prompt, "completion": completion, "total": prompt + completion},
        "cost": round(cost, 4),
        "priced_calls": sum(1 for item in rows if item.get("priced")),
        "estimated_calls": sum(1 for item in rows if item.get("estimated")),
        "by_kind": bucket("kind"),
        "by_model": bucket("model"),
        "hourly": dict(sorted(hourly.items())),
        "log_mb": round(LLM_LOG.stat().st_size / 1024 / 1024, 2) if LLM_LOG.exists() else 0.0,
    }


def clear() -> None:
    """清空流水（仅用于测试与手动重置）。"""
    for path in _log_files(limit=99):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
