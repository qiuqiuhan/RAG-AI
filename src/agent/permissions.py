"""工具权限与审计。

权限文件：data/agent/permissions.json
    {
      "version": 1,
      "tools": {"excel_write": true, "python_exec": false},
      "confirmed": {"python_exec": true}   # 高危工具的「我了解风险」勾选
    }

规则：
- 缺省值按风险等级决定（只读/写文件默认开，外网/执行/对外发送默认关）。
- 高危工具必须同时 tools[name]=true 且 confirmed[name]=true 才放行，
  避免用户随手打开开关就把发邮件能力交给模型。
- 每次调用（成功或失败）都写审计日志，带时间、参数摘要、耗时、结果。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from src.config import AGENT_AUDIT, AGENT_DIR, AGENT_PERMISSIONS
from src.agent.types import (
    CONFIRM_RISKS,
    DEFAULT_ENABLED,
    ToolPermissionError,
    ToolSpec,
)

_AUDIT_LIMIT = 4000  # 超过就截断，避免日志无限增长


def _read() -> dict:
    if not AGENT_PERMISSIONS.exists():
        return {"version": 1, "tools": {}, "confirmed": {}}
    try:
        payload = json.loads(AGENT_PERMISSIONS.read_text("utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"version": 1, "tools": {}, "confirmed": {}}
    if not isinstance(payload, dict):
        return {"version": 1, "tools": {}, "confirmed": {}}
    payload.setdefault("version", 1)
    payload.setdefault("tools", {})
    payload.setdefault("confirmed", {})
    return payload


def _write(payload: dict) -> None:
    AGENT_DIR.mkdir(parents=True, exist_ok=True)
    AGENT_PERMISSIONS.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), "utf-8"
    )


def load() -> dict:
    return _read()


def is_enabled(spec: ToolSpec) -> bool:
    payload = _read()
    override = payload["tools"].get(spec.name)
    if override is None:
        return DEFAULT_ENABLED.get(spec.risk, False)
    return bool(override)


def is_confirmed(spec: ToolSpec) -> bool:
    """高危工具是否拿到过「我了解风险」的确认。"""
    if spec.risk not in CONFIRM_RISKS:
        return True
    return bool(_read()["confirmed"].get(spec.name, False))


def set_enabled(spec: ToolSpec, value: bool, confirm: bool = False) -> None:
    payload = _read()
    payload["tools"][spec.name] = bool(value)
    if spec.risk in CONFIRM_RISKS:
        # 关掉时同时撤销确认，下次打开必须重新勾
        payload["confirmed"][spec.name] = bool(value and confirm)
    _write(payload)


def ensure_allowed(spec: ToolSpec) -> None:
    if not is_enabled(spec):
        raise ToolPermissionError(
            f"工具「{spec.name}」当前未启用，需要在「工具与权限」里打开后才能调用。"
        )
    if not is_confirmed(spec):
        raise ToolPermissionError(
            f"工具「{spec.name}」属于高风险操作，需要先在「工具与权限」里确认风险说明。"
        )


def reset() -> None:
    _write({"version": 1, "tools": {}, "confirmed": {}})


# ---------------------------- 审计 ----------------------------
def log_event(
    tool: str,
    args: dict,
    ok: bool,
    detail: str = "",
    duration_ms: int = 0,
    risk: str = "",
) -> None:
    """追加一行 JSONL。任何异常都吞掉——审计失败不能影响主流程。"""
    try:
        AGENT_DIR.mkdir(parents=True, exist_ok=True)
        line = json.dumps(
            {
                "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "tool": tool,
                "risk": risk,
                "ok": bool(ok),
                "duration_ms": int(duration_ms),
                "args": _summarize(args),
                "detail": _clip(detail, 300),
            },
            ensure_ascii=False,
        )
        with AGENT_AUDIT.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        _rotate()
    except Exception:
        return


def _rotate() -> None:
    try:
        if not AGENT_AUDIT.exists():
            return
        with AGENT_AUDIT.open("rb") as handle:
            handle.seek(0, 2)
            if handle.tell() < 2_000_000:  # 约 2MB
                return
        lines = AGENT_AUDIT.read_text("utf-8").splitlines()[-_AUDIT_LIMIT:]
        AGENT_AUDIT.write_text("\n".join(lines) + "\n", "utf-8")
    except Exception:
        return


def recent_events(limit: int = 30) -> list[dict]:
    if not AGENT_AUDIT.exists():
        return []
    try:
        lines = AGENT_AUDIT.read_text("utf-8").splitlines()[-limit:]
    except OSError:
        return []
    events = []
    for line in reversed(lines):
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events


def _summarize(args: dict) -> dict:
    """参数可能很长（比如整段文本），日志里只留摘要。"""
    out = {}
    for key, value in (args or {}).items():
        if isinstance(value, str) and len(value) > 120:
            out[key] = value[:120] + f"…({len(value)}字)"
        elif isinstance(value, (list, dict)):
            text = json.dumps(value, ensure_ascii=False)
            out[key] = text if len(text) <= 120 else text[:120] + "…"
        else:
            out[key] = value
    return out


def _clip(text: str, limit: int) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[:limit] + "…"


def audit_path() -> Path:
    return AGENT_AUDIT
