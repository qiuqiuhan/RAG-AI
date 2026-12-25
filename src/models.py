"""多模型配置：DeepSeek / 任意 OpenAI 兼容端点 / 本地 Ollama。

为什么要有「档案」这一层：实际使用中经常要在「便宜快的云端模型」和
「内网本地模型」之间切换（涉密文档只能走本地）。
档案**只**存在 `data/models.json`（不再从 `.env` 拼一个内置档案），
当前选择存在 `data/models_state.json`，切换后下一次提问就生效，不用重启服务。

所有调用方（RAG / 追问改写 / Agent 循环）统一走 `chat_model()`（LangChain
`ChatOpenAI`，由 src.langchain_llm 构造）或 `request_kwargs()` 取当前档案，
避免出现「界面显示 A 模型、实际用 B 模型」的错位。
"""

from __future__ import annotations

import json
import threading
import time
import contextvars

from src import db
from src.config import (
    ASR_BACKEND,
    ASR_LANGUAGE,
    ASR_MODEL,
    DEFAULT_MODEL_PROFILE,
    EMBEDDING_MODEL,
    LLM_API_KEY,
    LLM_BASE_URL,
    LLM_PROVIDER,
    MODELS_CONFIG,
    MODELS_STATE,
    RERANK_MODEL,
    USE_RERANKER,
    VISION_API_KEY,
    VISION_BASE_URL,
    VISION_ENABLED,
    VISION_MODEL,
)

_LOCK = threading.RLock()


class ModelError(RuntimeError):
    pass


def _read(path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return default


def _write(path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


# 一个档案都没有时的占位对象：字段与真实档案一致，取值全空。
# 用它兜底而不是拿 .env 里的 LLM_* 临时拼一个假档案，
# 这样「一个模型都没配」会在构造客户端时明确报错，
# 而不是界面显示 A、实际却偷偷用了环境变量里的模型。
EMPTY_PROFILE = {
    "id": "",
    "label": "未配置模型",
    "kind": "openai",
    "base_url": "",
    "model": "",
    "temperature": 0.2,
    "extra_body": {},
    "api_key": "",
}


def profiles() -> list[dict]:
    """全部模型档案：只来自 data/models.json，不再有任何内置/env 档案。"""
    return [item for item in _read(MODELS_CONFIG, []) if isinstance(item, dict)]


def profile(profile_id: str | None = None) -> dict:
    items = profiles()
    pid = profile_id or active_id()
    for item in items:
        if item.get("id") == pid:
            return item
    # 指定的档案不存在（比如刚被删掉）：退到列表里的第一个；
    # 一个档案都没有就返回空占位，由调用方给出「请先添加模型」的提示。
    return items[0] if items else dict(EMPTY_PROFILE)


def active_id() -> str:
    # 优先读数据库（多副本共享），老部署继续读 data/models_state.json
    state = db.get_setting("models_state", None)
    if not isinstance(state, dict) or not state.get("active"):
        state = _read(MODELS_STATE, {})
    pid = state.get("active") if isinstance(state, dict) else None
    items = profiles()
    known = {item["id"] for item in items}
    if pid and pid in known:
        return pid
    if DEFAULT_MODEL_PROFILE and DEFAULT_MODEL_PROFILE in known:
        return DEFAULT_MODEL_PROFILE
    return items[0]["id"] if items else ""


def _store_active(profile_id: str) -> None:
    """数据库 + 文件各写一份当前选择（文件那份给老版本回滚用）。"""
    db.set_setting("models_state", {"active": profile_id})
    file_state = _read(MODELS_STATE, {})
    file_state["active"] = profile_id
    _write(MODELS_STATE, file_state)


def set_active(profile_id: str) -> None:
    if profile_id not in {item["id"] for item in profiles()}:
        raise ModelError(f"没有这个模型档案：{profile_id}")
    _store_active(profile_id)


def save_profile(payload: dict) -> dict:
    """新增或更新一个档案。api_key 为空时保留原值，避免编辑时误清空。"""
    pid = str(payload.get("id") or "").strip()
    if not pid:
        raise ModelError("档案 id 不能为空。")

    with _LOCK:
        items = [item for item in _read(MODELS_CONFIG, []) if isinstance(item, dict)]
        existing = next((item for item in items if item.get("id") == pid), None)
        extra_body = payload.get("extra_body")
        if extra_body is None:
            # 编辑时未传就沿用原值，避免把 DeepSeek 的 thinking 关闭等参数清掉
            extra_body = (existing or {}).get("extra_body") or {}
        if not extra_body and "deepseek" in (
            str(payload.get("base_url") or "") + str(payload.get("model") or "")
        ).lower():
            extra_body = {"thinking": {"type": "disabled"}}
        entry = {
            "id": pid,
            "label": str(payload.get("label") or pid).strip(),
            "kind": str(payload.get("kind") or "openai").strip(),
            "base_url": str(payload.get("base_url") or "").strip(),
            "model": str(payload.get("model") or "").strip(),
            "temperature": float(payload.get("temperature") or 0.2),
            "extra_body": extra_body,
        }
        key = str(payload.get("api_key") or "").strip()
        if key:
            entry["api_key"] = key
        elif existing and existing.get("api_key"):
            entry["api_key"] = existing["api_key"]
        else:
            # 本地模型（Ollama / vLLM）通常不校验 Key，给个占位让 SDK 不报错
            entry["api_key"] = "not-needed"

        if not entry["base_url"]:
            raise ModelError("base_url 不能为空。")
        if not entry["model"]:
            raise ModelError("model 不能为空。")

        items = [item for item in items if item.get("id") != pid] + [entry]
        _write(MODELS_CONFIG, items)
    return entry


def delete_profile(profile_id: str) -> None:
    with _LOCK:
        items = [item for item in _read(MODELS_CONFIG, []) if isinstance(item, dict)]
        kept = [item for item in items if item.get("id") != profile_id]
        if len(kept) == len(items):
            raise ModelError("档案不存在。")
        _write(MODELS_CONFIG, kept)
        # 删掉的正好是当前在用的那个：切到剩下的第一个；一个不剩就清空选择，
        # 免得留下一个指向「已经不存在的档案」的脏状态。
        state = db.get_setting("models_state", None)
        if not isinstance(state, dict) or not state.get("active"):
            state = _read(MODELS_STATE, {})
        stored = state.get("active") if isinstance(state, dict) else ""
        if stored == profile_id:
            _store_active(kept[0]["id"] if kept else "")


def _resolve_profile_id(profile_id: str | None) -> str:
    """显式指定 > 当前任务的路由 > 全局 active。"""
    if profile_id:
        return profile_id
    task = current_task()
    if task and task in ROUTABLE_TASKS:
        routed = routes().get(task, "")
        if routed:
            return routed
    return active_id()


def chat_model(
    profile_id: str | None = None,
    *,
    timeout: float = 60.0,
    retries: int = 2,
    **kwargs,
):
    """取 LangChain `ChatOpenAI` 聊天模型。

    本地模型不校验 Key，SDK 需要占位值；profile_id 留空时自动遵循
    use_task() 设置的任务路由，因此各调用方不需要改动就支持「按任务选模型」。
    实际构造委托给 `src.langchain_llm.build_chat_model`（全项目唯一实现）。
    """
    from src import langchain_llm

    return langchain_llm.build_chat_model(
        profile_id, timeout=timeout, retries=retries, **kwargs
    )


def request_kwargs(stream: bool = False, profile_id: str | None = None) -> dict:
    item = profile(_resolve_profile_id(profile_id))
    kwargs = {
        "model": str(item.get("model") or ""),
        "temperature": float(item.get("temperature", 0.2) or 0.2),
        "stream": stream,
    }
    extra = item.get("extra_body") or {}
    if isinstance(extra, dict) and extra:
        kwargs["extra_body"] = extra
    return kwargs


def describe(profile_id: str | None = None) -> str:
    item = profile(profile_id)
    return str(item.get("label") or item.get("model") or "未命名模型")


def current_model_name() -> str:
    return str(profile().get("model") or "")


def stats() -> dict:
    items = profiles()
    return {
        "total": len(items),
        "custom": len(items),
        "active": active_id(),
        "active_label": describe(),
        "active_model": current_model_name(),
        "routes": routes(),
    }


# ---------------------------- 任务级模型路由 ----------------------------
# 一个全局 active 模型不够用：总结长文档用便宜快的，Agent 工具调用要选带
# function calling 的，联网检索可能需要另一个有联网能力的端点。
# 路由只影响「用哪个档案」，档案本身还是统一在 profiles() 里维护。

ROUTABLE_TASKS = (
    "qa", "agent", "skill", "workflow",
    "memory_extract", "query_rewrite", "vision",
)
TASK_LABEL = {
    "qa": "知识库问答",
    "agent": "Agent 工具调用",
    "skill": "技能执行",
    "workflow": "工作流步骤",
    "memory_extract": "长期记忆抽取",
    "query_rewrite": "追问改写",
    "vision": "图片内容理解",
}


def routes() -> dict:
    """任务 → 档案 id。没有配置的任务返回空串，表示跟随全局 active。"""
    with _LOCK:
        state = db.get_setting("models_routes", None)
        if not isinstance(state, dict):
            state = _read(MODELS_STATE, {}).get("routes", {})
        result = {}
        known = {item["id"] for item in profiles()}
        for task in ROUTABLE_TASKS:
            pid = state.get(task, "") if isinstance(state, dict) else ""
            result[task] = pid if pid in known else ""
    return result


def set_route(task: str, profile_id: str) -> None:
    if task not in ROUTABLE_TASKS:
        raise ModelError(f"不支持的任务类型：{task}")
    if profile_id and profile_id not in {item["id"] for item in profiles()}:
        raise ModelError(f"没有这个模型档案：{profile_id}")
    with _LOCK:
        state = db.get_setting("models_routes", None)
        if not isinstance(state, dict):
            state = {}
        if profile_id:
            state[task] = profile_id
        else:
            state.pop(task, None)
        db.set_setting("models_routes", state)
        # 文件同步一份，老版本回滚仍可读
        file_state = _read(MODELS_STATE, {})
        file_state["routes"] = state
        _write(MODELS_STATE, file_state)


def profile_for(task: str) -> dict:
    """解析某任务实际使用的档案：任务路由优先，回落到全局 active。"""
    pid = routes().get(task, "") or active_id()
    return profile(pid)


# 当前调用所属的任务类型。由界面在各模式入口用 use_task() 设置；
# 用 contextvars 而不是全局变量，是因为 API 多线程/异步下每个请求要有自己的路由。
_current_task: contextvars.ContextVar[str] = contextvars.ContextVar(
    "models_current_task", default=""
)


def use_task(task: str):
    """返回上下文管理器，在 with 块内让 client()/request_kwargs() 走该任务的路由。"""
    return _current_task.set(task)


def reset_task(token) -> None:
    _current_task.reset(token)


def current_task() -> str:
    return _current_task.get("")


def check_profile(profile_id: str, timeout: float = 12.0) -> dict:
    """给单个档案发一条最小请求，测连通性 + 延迟。不抛异常，结果里带 ok。"""
    started = time.perf_counter()
    result = {
        "id": profile_id,
        "label": describe(profile_id),
        "model": str(profile(profile_id).get("model") or ""),
        "ok": False,
        "ms": 0,
        "error": "",
    }
    try:
        from src import langchain_llm

        langchain_llm.chat_text(
            [{"role": "user", "content": "回复 ok"}],
            kind="probe",
            profile_id=profile_id,
            timeout=timeout,
            retries=0,
            max_tokens=4,
            record=False,
        )
        result["ok"] = True
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"[:200]
    result["ms"] = round((time.perf_counter() - started) * 1000)
    return result


def check_all(timeout: float = 12.0) -> list[dict]:
    """并发检查所有档案，界面「一键体检」用。"""
    from concurrent.futures import ThreadPoolExecutor

    ids = [item["id"] for item in profiles()]
    with ThreadPoolExecutor(max_workers=min(6, max(1, len(ids)))) as pool:
        return list(pool.map(lambda pid: check_profile(pid, timeout), ids))


# ------------------------ 统一模型能力配置 ------------------------
# 五类模型（LLM / Embedding / Reranker / Vision / ASR）在一个地方可读、可切换、
# 可监控、可追踪。本地模型（Embedding/Reranker/ASR）不占档案路由位，但在这里
# 暴露模型名与开关；远端 OpenAI 兼容端点（LLM/Vision）统一走 profiles/routes。

CAPABILITIES = ("llm", "embedding", "reranker", "vision", "asr")
CAPABILITY_LABEL = {
    "llm": "对话生成（LLM）",
    "embedding": "向量化（Embedding）",
    "reranker": "重排（Reranker）",
    "vision": "图片理解（Vision）",
    "asr": "语音识别（ASR）",
}
# 每类能力对应的遥测 kind，监控看板按此聚合
CAPABILITY_TELEMETRY_KIND = {
    "llm": "qa",
    "embedding": "embedding",
    "reranker": "rerank",
    "vision": "vision",
    "asr": "asr",
}


def vision_profile() -> dict:
    """视觉模型解析结果：任务路由（档案）优先，回落 VISION_* 环境变量。

    这样 Vision 与 LLM 共用同一套档案/路由/切换机制，
    又保留「没配档案时用 VISION_* 单独指定多模态端点」的老部署习惯。
    """
    pid = routes().get("vision", "")
    if pid:
        item = profile(pid)
        return {
            "profile_id": pid,
            "model": str(item.get("model") or VISION_MODEL),
            "base_url": str(item.get("base_url") or VISION_BASE_URL or LLM_BASE_URL),
            "api_key": str(item.get("api_key") or VISION_API_KEY or LLM_API_KEY),
            "source": f"route:{pid}",
        }
    return {
        "profile_id": "",
        "model": VISION_MODEL,
        "base_url": VISION_BASE_URL or LLM_BASE_URL,
        "api_key": VISION_API_KEY or LLM_API_KEY,
        "source": "env:VISION_*",
    }


def capability_client(capability: str, *, timeout: float = 60.0, retries: int = 2):
    """统一的远端模型客户端入口（llm / vision），返回 LangChain ChatOpenAI。

    llm 走任务路由后的档案；vision 走 vision_profile()；两者最终都由
    `langchain_llm` 构造 ChatOpenAI，切换档案后下一次调用立即生效。
    """
    if capability == "llm":
        return chat_model(timeout=timeout, retries=retries)
    if capability == "vision":
        from src import langchain_llm

        model, _ = langchain_llm.vision_chat_model(timeout=timeout, retries=retries)
        return model
    raise ModelError(f"能力「{capability}」不走对话模型客户端。")


def capability_config(capability: str | None = None) -> dict:
    """返回一类（或全部）模型的统一配置视图。

    字段固定：kind / label / model / source / enabled / switchable /
    provider / telemetry_kind，便于 UI 与 API 用同一套渲染逻辑。
    """
    vision = vision_profile()
    llm_item = profile(_resolve_profile_id(None))
    llm_enabled = bool(str(llm_item.get("api_key") or "").strip())
    view = {
        "llm": {
            "kind": "llm",
            "label": CAPABILITY_LABEL["llm"],
            "model": str(llm_item.get("model") or ""),
            "source": f"profile:{llm_item.get('id')}" if llm_item.get("id") else "",
            "enabled": llm_enabled,
            "switchable": True,
            "provider": str(llm_item.get("kind") or LLM_PROVIDER or "openai"),
            "telemetry_kind": CAPABILITY_TELEMETRY_KIND["llm"],
        },
        "embedding": {
            "kind": "embedding",
            "label": CAPABILITY_LABEL["embedding"],
            "model": EMBEDDING_MODEL,
            "source": "env:EMBEDDING_MODEL",
            "enabled": bool(EMBEDDING_MODEL),
            "switchable": False,
            "provider": "sentence-transformers",
            "telemetry_kind": CAPABILITY_TELEMETRY_KIND["embedding"],
        },
        "reranker": {
            "kind": "reranker",
            "label": CAPABILITY_LABEL["reranker"],
            "model": RERANK_MODEL,
            "source": "env:RERANK_MODEL",
            "enabled": bool(USE_RERANKER and RERANK_MODEL),
            "switchable": False,
            "provider": "cross-encoder",
            "telemetry_kind": CAPABILITY_TELEMETRY_KIND["reranker"],
        },
        "vision": {
            "kind": "vision",
            "label": CAPABILITY_LABEL["vision"],
            "model": vision["model"],
            "source": vision["source"],
            "enabled": bool(VISION_ENABLED and vision["model"] and vision["api_key"]),
            "switchable": True,
            "provider": "openai-compatible",
            "telemetry_kind": CAPABILITY_TELEMETRY_KIND["vision"],
        },
        "asr": {
            "kind": "asr",
            "label": CAPABILITY_LABEL["asr"],
            "model": ASR_MODEL,
            "source": "env:ASR_MODEL",
            "enabled": bool(ASR_MODEL),
            "switchable": False,
            "provider": ASR_BACKEND or "auto",
            "telemetry_kind": CAPABILITY_TELEMETRY_KIND["asr"],
            "language": ASR_LANGUAGE,
        },
    }
    if capability is None:
        return view
    if capability not in view:
        raise ModelError(f"未知的模型能力：{capability}")
    return view[capability]


def capabilities() -> dict:
    """五类模型的完整配置视图（API / UI 的统一数据源）。"""
    return capability_config()


# 各类能力在 telemetry 里可能出现的 kind（一个能力可有多条调用链）
CAPABILITY_KINDS = {
    "llm": ("qa", "query", "rewrite", "agent", "skill", "workflow", "decision",
            "decision_plan", "decision_advice", "decision_crosskb",
            "decision_analysis", "decision_task", "faithfulness", "judge",
            "eval_bootstrap", "query_rewrite", "memory_extract"),
    "embedding": ("embedding",),
    "reranker": ("rerank",),
    "vision": ("vision",),
    "asr": ("asr",),
}


def capability_telemetry(hours: int = 24) -> dict:
    """按能力聚合遥测：把分散的 kind 归并到五类，统一监控口径。

    本地模型（Embedding / Reranker）目前只在加载/异常时埋点，
    没有调用流水时返回零值，不影响看板渲染。
    """
    from src import telemetry

    stats = telemetry.stats(hours)
    grouped: dict[str, dict] = {}
    for cap in CAPABILITIES:
        kinds = set(CAPABILITY_KINDS.get(cap, ()))
        grouped[cap] = {"calls": 0, "errors": 0, "tokens": 0, "cost": 0.0, "weighted_ms": 0.0}
        for kind, entry in (stats.get("by_kind") or {}).items():
            if kind not in kinds:
                continue
            target = grouped[cap]
            calls = int(entry.get("calls", 0))
            target["calls"] += calls
            target["errors"] += int(entry.get("errors", 0))
            target["tokens"] += int(entry.get("tokens", 0))
            target["cost"] += float(entry.get("cost", 0.0))
            # by_kind 只暴露 avg_ms，用调用数还原加权总和
            target["weighted_ms"] += float(entry.get("avg_ms", 0.0)) * calls
    for target in grouped.values():
        calls = target["calls"]
        weighted = target.pop("weighted_ms")
        target["avg_ms"] = round(weighted / calls, 1) if calls else 0.0
        target["cost"] = round(target["cost"], 6)
    return grouped

