"""高可用：模型熔断 + 故障转移 + 健康检查驱动的摘除。

解决的问题：一个模型端点挂了（超时 / 429 / 5xx），整个问答就停在报错上。
本模块在 `langchain_llm.chat_text()`（LangChain ChatOpenAI）之上加一层状态机：

* **熔断**：某档案连续失败 N 次 → 打开 circuit，冷却期内不再调用它；
  冷却结束放一个探测请求，成功则闭合，失败则继续冷却。
* **故障转移**：调用时按档案链依次尝试，跳过处于 open 的档案；
  调用方只需传一个 `invoke(profile_id) -> result` 回调，拿到第一个成功结果。
* **状态可视化**：`status()` 给管理界面/API 看每个档案的状态、失败数、冷却剩余秒。

设计取舍：
* 默认**关闭**（`CIRCUIT_BREAKER_ENABLED=false`）。多模型没配好时贸然熔断
  只会把「报错」变成「静默换模型」，排查更困难。
* 状态写 `data/circuit_state.json`，进程重启后仍记得哪些档案是坏的；
  多副本部署要挂共享卷，否则各副本状态独立（这是限制，不是 bug）。
* 只用标准库，不引入 pybreaker 之类的依赖。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

from src.config import (
    CIRCUIT_BREAKER_ENABLED,
    CIRCUIT_FAILURE_THRESHOLD,
    CIRCUIT_RECOVERY_SECONDS,
    CIRCUIT_STATE,
    FAILOVER_CHAIN,
)

CLOSED = "closed"
OPEN = "open"
HALF_OPEN = "half-open"

_LOCK = threading.RLock()
_STATES: dict[str, dict] = {}
_LOADED = False


class CircuitOpen(RuntimeError):
    """熔断打开时的快速失败异常，不打到真实端点。"""


class AllProfilesFailed(RuntimeError):
    """故障转移链上所有档案都失败了。"""


def _load() -> None:
    global _LOADED
    if _LOADED:
        return
    _LOADED = True
    try:
        payload = __import__("json").loads(CIRCUIT_STATE.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            for key, value in payload.items():
                if isinstance(value, dict):
                    _STATES[str(key)] = {
                        "state": str(value.get("state") or CLOSED),
                        "fails": int(value.get("fails") or 0),
                        "opened_at": float(value.get("opened_at") or 0),
                        "last_error": str(value.get("last_error") or "")[:200],
                        "last_fail": float(value.get("last_fail") or 0),
                    }
    except (OSError, ValueError):
        pass


def _save() -> None:
    try:
        CIRCUIT_STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CIRCUIT_STATE.with_suffix(".tmp")
        tmp.write_text(
            __import__("json").dumps(_STATES, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp.replace(CIRCUIT_STATE)
    except OSError:
        pass


def _entry(profile_id: str) -> dict:
    _load()
    state = _STATES.get(profile_id)
    if state is None:
        state = {
            "state": CLOSED,
            "fails": 0,
            "opened_at": 0.0,
            "last_error": "",
            "last_fail": 0.0,
        }
        _STATES[profile_id] = state
    return state


def allow(profile_id: str) -> bool:
    """该档案此刻是否允许发起调用（含冷却结束的半开探测）。"""
    if not CIRCUIT_BREAKER_ENABLED:
        return True
    with _LOCK:
        state = _entry(profile_id)
        if state["state"] == CLOSED:
            return True
        if state["state"] == OPEN:
            if time.time() - float(state["opened_at"]) >= CIRCUIT_RECOVERY_SECONDS:
                state["state"] = HALF_OPEN
                _save()
                return True  # 放一个探测请求
            return False
        return True  # HALF_OPEN：允许一次探测


def record_success(profile_id: str) -> None:
    """调用成功：闭合熔断并清零失败计数。"""
    with _LOCK:
        state = _entry(profile_id)
        if state["state"] != CLOSED or state["fails"]:
            state.update({"state": CLOSED, "fails": 0, "opened_at": 0.0, "last_error": ""})
            _save()


def record_failure(profile_id: str, error: Exception | str | None = None) -> None:
    """调用失败：累计失败数，到阈值就打开熔断。"""
    if not CIRCUIT_BREAKER_ENABLED:
        return
    with _LOCK:
        state = _entry(profile_id)
        state["fails"] = int(state["fails"]) + 1
        state["last_fail"] = time.time()
        state["last_error"] = (f"{type(error).__name__}: {error}" if isinstance(error, Exception) else str(error or ""))[:200]
        if state["state"] == HALF_OPEN or state["fails"] >= CIRCUIT_FAILURE_THRESHOLD:
            state["state"] = OPEN
            state["opened_at"] = time.time()
        _save()


def guard(profile_id: str, invoke, *args, **kwargs):
    """包一层熔断后调用 `invoke(*args, **kwargs)`。

    熔断关闭时快速抛 `CircuitOpen`，不打到端点；否则执行调用，
    成功调 `record_success`，失败记 `record_failure` 后原样抛出。
    """
    if not allow(profile_id):
        raise CircuitOpen(f"模型档案 {profile_id} 处于熔断冷却期")
    try:
        result = invoke(*args, **kwargs)
    except Exception as exc:
        record_failure(profile_id, exc)
        raise
    record_success(profile_id)
    return result


def chain(explicit: list[str] | None = None) -> list[str]:
    """返回故障转移顺序：显式列表 → FAILOVER_CHAIN → models.profiles() 顺序。"""
    from src import models

    # 显式传入的档案链由调用方负责（可能是刚创建、还没进配置文件的档案），
    # 只做去重保序，不再用 profiles() 过滤，否则测试与临时档案会被静默丢掉。
    if explicit:
        ordered = []
        for item in explicit:
            if item and item not in ordered:
                ordered.append(item)
        return ordered

    candidates = [item for item in FAILOVER_CHAIN if item]
    if not candidates:
        candidates = [item["id"] for item in models.profiles()]
    known = {item["id"] for item in models.profiles()}
    ordered = [item for item in candidates if item in known]
    active = models.active_id()
    if active in ordered and ordered[0] != active:
        # 当前选中的档案优先，避免「界面显示 A、实际先用 B」
        ordered.remove(active)
        ordered.insert(0, active)
    return ordered or [active]


def failover(invoke, profile_ids: list[str] | None = None, **kwargs):
    """按档案链依次尝试 `invoke(profile_id, **kwargs)`，返回第一个成功结果。

    `invoke` 是调用方提供的函数，签名 `invoke(profile_id, **kwargs) -> result`，
    内部自己创建 client 和请求参数。所有档案都失败时抛 `AllProfilesFailed`，
    并把每个档案的失败原因写进异常消息，便于排查。
    """
    errors = []
    for profile_id in chain(profile_ids):
        if not allow(profile_id):
            errors.append(f"{profile_id}: 熔断冷却中")
            continue
        try:
            result = invoke(profile_id, **kwargs)
        except Exception as exc:
            record_failure(profile_id, exc)
            errors.append(f"{profile_id}: {type(exc).__name__}: {str(exc)[:120]}")
            continue
        record_success(profile_id)
        return result
    raise AllProfilesFailed(" | ".join(errors) or "没有可用的模型档案")


def chat(messages: list[dict], task: str = "qa", **request):
    """带熔断与故障转移的非流式模型调用（底层为 LangChain ChatOpenAI）。

    这是给 `rag.answer_question()` 用的高层入口：内部按档案链逐个尝试，
    每次调用都经过熔断状态机。失败全部记录，全部失败抛 `AllProfilesFailed`。

    每次尝试经由 `langchain_llm.chat_text`（内部统一 telemetry.track_chat 计量），
    成功时返回模型回答的纯文本。
    """
    from src import langchain_llm, models

    def invoke(profile_id: str, **kwargs):
        timeout = float(kwargs.pop("_timeout", 60.0))
        return langchain_llm.chat_text(
            messages,
            kind=task,
            profile_id=profile_id,
            timeout=timeout,
            **kwargs,
        )

    try:
        return failover(invoke, **request)
    except AllProfilesFailed as exc:
        raise RuntimeError(f"所有模型档案均不可用：{exc}") from exc


def status() -> dict:
    """给管理界面/API 看的熔断状态快照。"""
    with _LOCK:
        _load()
        now = time.time()
        items = []
        for profile_id, state in sorted(_STATES.items()):
            remaining = 0.0
            if state["state"] == OPEN:
                remaining = max(
                    0.0, CIRCUIT_RECOVERY_SECONDS - (now - float(state["opened_at"]))
                )
            items.append(
                {
                    "id": profile_id,
                    "state": state["state"],
                    "fails": int(state["fails"]),
                    "cooldown_s": round(remaining, 1),
                    "last_error": state["last_error"],
                }
            )
        return {
            "enabled": CIRCUIT_BREAKER_ENABLED,
            "threshold": CIRCUIT_FAILURE_THRESHOLD,
            "recovery_s": CIRCUIT_RECOVERY_SECONDS,
            "chain": chain(),
            "profiles": items,
        }


def reset(profile_id: str | None = None) -> int:
    """手动复位（界面「恢复」按钮）。返回清除的档案数。"""
    with _LOCK:
        _load()
        keys = [profile_id] if profile_id else list(_STATES.keys())
        count = 0
        for key in keys:
            if key in _STATES:
                _STATES[key] = {
                    "state": CLOSED,
                    "fails": 0,
                    "opened_at": 0.0,
                    "last_error": "",
                    "last_fail": 0.0,
                }
                count += 1
        if count:
            _save()
        return count
