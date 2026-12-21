"""统一工具注册中心（Tool Registry）。

所有插件在 import 时通过 `@register(...)` 自注册，Agent 与界面都从这里取：

- `all_tools()`        界面列出所有工具及其风险、开关状态
- `llm_tools()`        生成 API 的 tools 数组（只含已启用的）
- `call()`             统一入口：权限 → 参数校验 → 超时执行 → 审计

为什么要有 registry：工具散落在 if/else 里，模型看不到能力清单，
也无法做统一的权限与日志。注册中心让「加一个插件」= 加一个函数 + 一个装饰器。
"""

from __future__ import annotations

import contextvars
import json
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout

from src.config import AGENT_TOOL_TIMEOUT
from src.agent import permissions
from src.agent.types import (
    RISK_EXTERNAL,
    RISK_READ,
    ToolArgumentError,
    ToolContext,
    ToolError,
    ToolResult,
    ToolSpec,
)

_TOOLS: dict[str, ToolSpec] = {}
_loaded = False
_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="tool")


def register(
    name: str,
    description: str,
    parameters: dict,
    risk: str = "read",
    category: str = "通用",
    summary: str = "",
    produces_artifact: bool = False,
):
    """装饰器：把函数注册成工具。函数签名必须是 (ctx: ToolContext, **kwargs)。"""

    def decorator(func):
        if name in _TOOLS:
            raise RuntimeError(f"工具名重复：{name}")
        _TOOLS[name] = ToolSpec(
            name=name,
            description=" ".join(description.split()),
            parameters=parameters,
            handler=func,
            risk=risk,
            category=category,
            summary=summary or description.split("。")[0],
            produces_artifact=produces_artifact,
        )
        return func

    return decorator


def load_builtin() -> None:
    """导入内置工具模块，触发自注册。重复调用无副作用。"""
    global _loaded
    if _loaded:
        return
    from src.agent.builtin import knowledge, office, data, web, notify, mcp  # noqa: F401

    _loaded = True


def all_tools() -> list[ToolSpec]:
    load_builtin()
    order = {"read": 0, "write": 1, "external": 2, "execute": 3, "danger": 4}
    return sorted(_TOOLS.values(), key=lambda spec: (order.get(spec.risk, 9), spec.name))


def get(name: str) -> ToolSpec | None:
    load_builtin()
    return _TOOLS.get(name)


def enabled_tools() -> list[ToolSpec]:
    return [spec for spec in all_tools() if permissions.is_enabled(spec)]


def llm_tools(names: list[str] | None = None) -> list[dict]:
    """给模型看的工具清单。只包含已启用（且高危已确认）的工具。"""
    specs = enabled_tools()
    if names is not None:
        wanted = set(names)
        specs = [spec for spec in specs if spec.name in wanted]
    specs = [spec for spec in specs if permissions.is_confirmed(spec)]
    return [spec.schema() for spec in specs]


def call(
    name: str,
    ctx: ToolContext,
    args: dict | None = None,
    timeout: float | None = None,
) -> ToolResult:
    """执行一次工具调用。任何失败都转成 ToolResult.fail，不向 Agent 抛异常。"""
    spec = get(name)
    if spec is None:
        return ToolResult.fail(f"不存在名为「{name}」的工具。")

    args = dict(args or {})
    started = time.perf_counter()
    try:
        permissions.ensure_allowed(spec)
        _validate(spec, args)
    except ToolError as exc:
        permissions.log_event(
            name, args, False, str(exc), _ms(started), spec.risk
        )
        return ToolResult.fail(str(exc))

    try:
        # 工具跑在线程池里，contextvar 不会自动带过去。
        # 不显式拷贝上下文，线程里的 current_user() 会回落成 system（= 管理员），
        # 多租户隔离在这条路径上就被绕过了 —— 这是实测踩到的坑。
        run_ctx = contextvars.copy_context()
        future = _pool.submit(run_ctx.run, spec.handler, ctx, **args)
        result = future.result(timeout=timeout or AGENT_TOOL_TIMEOUT)
        if isinstance(result, ToolResult):
            normalized = result
        elif isinstance(result, str):
            normalized = ToolResult(ok=True, content=result)
        elif isinstance(result, dict):
            normalized = ToolResult(
                ok=bool(result.get("ok", True)),
                content=str(result.get("content", "")),
                data=result.get("data"),
                error=str(result.get("error", "")),
                artifact=result.get("artifact"),
            )
        else:
            normalized = ToolResult(ok=True, content=str(result))
    except FutureTimeout:
        normalized = ToolResult.fail(
            f"工具执行超时（>{timeout or AGENT_TOOL_TIMEOUT:.0f}s），已放弃本次调用。"
        )
    except ToolError as exc:
        normalized = ToolResult.fail(str(exc))
    except Exception as exc:  # 工具内部未捕获的异常也不能炸掉整轮对话
        normalized = ToolResult.fail(f"{type(exc).__name__}: {exc}")

    # 统一用 normalized：handler 允许返回 str / dict，原始 result 可能没有 .ok
    result = normalized

    elapsed = _ms(started)
    permissions.log_event(
        name,
        args,
        result.ok,
        result.error or result.content[:200],
        elapsed,
        spec.risk,
    )
    if result.artifact:
        ctx.artifacts.append(result.artifact)

    ctx.trace.append(
        {
            "tool": name,
            "risk": spec.risk,
            "ok": result.ok,
            "duration_ms": elapsed,
            "args": _brief_args(args),
            "error": result.error,
            "content": result.content[:400],
        }
    )
    return result


def call_json(name: str, ctx: ToolContext, arguments: str) -> ToolResult:
    """模型返回的是 JSON 字符串，解析失败要明确告诉模型参数格式错了。"""
    try:
        parsed = json.loads(arguments or "{}")
    except json.JSONDecodeError as exc:
        return ToolResult.fail(f"工具参数不是合法 JSON：{exc}")
    if not isinstance(parsed, dict):
        return ToolResult.fail("工具参数必须是 JSON 对象。")
    return call(name, ctx, parsed)


def call_batch(
    items: list[tuple[str, ToolContext, str]],
    parallel: bool = True,
    retries: int = 0,
) -> list[tuple[ToolResult, int]]:
    """一次执行多个工具调用，返回与输入同序的 (结果, 尝试次数)。

    并行时每个任务都在**主线程捕获的 context** 里跑 —— 线程池不会自动带
    contextvar，不显式带上 current_user 会回落 system，多租户隔离被绕过。
    只有只读 / 外网类工具会重试：写文件、发邮件这类有副作用的重试会重复产出。
    """
    if not items:
        return []

    def _one(name: str, ctx: ToolContext, arguments: str) -> tuple[ToolResult, int]:
        spec = get(name)
        retryable = bool(spec and spec.risk in (RISK_READ, RISK_EXTERNAL))
        tries = max(0, retries) if retryable else 0
        last: ToolResult | None = None
        for attempt in range(tries + 1):
            last = call_json(name, ctx, arguments)
            if last.ok:
                return last, attempt + 1
        return last or ToolResult.fail("工具执行失败。"), tries + 1

    if not parallel or len(items) == 1:
        return [_one(name, ctx, arguments) for name, ctx, arguments in items]

    # 每个任务都要一份独立的 Context 副本：同一个 Context 不能同时被多个线程 enter。
    # 在主线程逐个 copy_context() 才能捕获到正确的 current_user 等 contextvar。
    futures = [
        _pool.submit(
            contextvars.copy_context().run, _one, name, ctx, arguments
        )
        for name, ctx, arguments in items
    ]
    return [future.result() for future in futures]


# ---------------------------- 参数校验 ----------------------------
_TYPE_MAP = {
    "string": str,
    "number": (int, float),
    "integer": int,
    "boolean": bool,
    "array": list,
    "object": dict,
}


def _validate(spec: ToolSpec, args: dict) -> None:
    schema = spec.parameters or {}
    props = schema.get("properties", {}) or {}
    required = schema.get("required", []) or []

    for key in required:
        if key not in args or args[key] in (None, "", []):
            raise ToolArgumentError(f"缺少必填参数「{key}」。")

    for key, value in args.items():
        rule = props.get(key)
        if not rule or value is None:
            continue
        expected = rule.get("type")
        python_type = _TYPE_MAP.get(expected)
        if python_type and not isinstance(value, python_type):
            raise ToolArgumentError(
                f"参数「{key}」应为 {expected}，实际是 {type(value).__name__}。"
            )
        if expected == "array" and rule.get("items", {}).get("type") == "string":
            if any(not isinstance(item, str) for item in value):
                raise ToolArgumentError(f"参数「{key}」必须是字符串数组。")
        if "enum" in rule and value not in rule["enum"]:
            raise ToolArgumentError(
                f"参数「{key}」只能是 {rule['enum']} 之一。"
            )


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def _brief_args(args: dict) -> str:
    parts = []
    for key, value in args.items():
        if isinstance(value, str):
            text = value if len(value) <= 24 else value[:24] + "…"
        else:
            text = json.dumps(value, ensure_ascii=False)
            if len(text) > 32:
                text = text[:32] + "…"
        parts.append(f"{key}={text}")
    return ", ".join(parts)


def status() -> dict:
    """给自检脚本 / API 用的概览。"""
    load_builtin()
    specs = all_tools()
    return {
        "total": len(specs),
        "enabled": sum(1 for s in specs if permissions.is_enabled(s)),
        "tools": [
            {
                "name": s.name,
                "risk": s.risk,
                "category": s.category,
                "enabled": permissions.is_enabled(s),
                "confirmed": permissions.is_confirmed(s),
                "summary": s.summary,
            }
            for s in specs
        ],
    }
