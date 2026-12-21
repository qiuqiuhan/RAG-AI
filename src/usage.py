"""用户使用量统计与配额。

数据源（不新增埋点，避免双写不一致）：
- LLM 调用：data/logs/llm_calls.jsonl（每行带 user_id / username / cost / tokens）
- HTTP 请求：db 表 api_call_logs（api_usage 模块写）

提供两件事：
1. by_user() —— 按用户聚合请求数 / Token / 费用 / 模型调用数，给「用户使用量」面板。
2. 配额 —— usage_quotas 表按用户设 requests/tokens/cost 上限；
   QUOTA_ENFORCE=true 时超限拦截（返回明确错误），关闭时只记录告警不拦截。

隔离：所有查询都能按 user_id 过滤；普通用户只能看自己，admin 看全部。
"""

from __future__ import annotations

import time

from src import db
from src.config import QUOTA_ENFORCE
from src.telemetry import _iter_records


def _period(period: str = "month") -> str:
    from datetime import datetime

    now = datetime.now()
    if period == "today":
        return now.strftime("%Y-%m-%d")
    if period == "week":
        return now.strftime("%Y-W%W")
    return now.strftime("%Y-%m")


def _cutoff(period: str = "month") -> float:
    import datetime as _dt

    now = _dt.datetime.now()
    if period == "today":
        start = _dt.datetime(now.year, now.month, now.day)
    elif period == "week":
        start = now - _dt.timedelta(days=now.weekday())
        start = _dt.datetime(start.year, start.month, start.day)
    elif period == "quarter":
        month = ((now.month - 1) // 3) * 3 + 1
        start = _dt.datetime(now.year, month, 1)
    else:
        start = _dt.datetime(now.year, now.month, 1)
    return start.timestamp()


def by_user(period: str = "month", *, user_id: str = "") -> list[dict]:
    """按用户聚合使用量。period: today / week / month / quarter / all。"""
    cutoff = 0 if period == "all" else _cutoff(period)
    # LLM 侧
    llm: dict[str, dict] = {}
    for item in _iter_records():
        if float(item.get("epoch") or 0) < cutoff:
            continue
        uid = str(item.get("user_id") or "")
        entry = llm.setdefault(
            uid,
            {
                "user_id": uid,
                "username": str(item.get("username") or "?"),
                "llm_calls": 0,
                "tokens": 0,
                "cost": 0.0,
            },
        )
        entry["llm_calls"] += 1
        entry["tokens"] += int(item.get("total_tokens") or 0)
        entry["cost"] += float(item.get("cost") or 0)

    # HTTP 请求侧
    rows = db.query("SELECT user_id, username FROM api_call_logs WHERE epoch >= ?", (cutoff,))
    http: dict[str, int] = {}
    names: dict[str, str] = {}
    for row in rows:
        uid = str(row.get("user_id") or "")
        http[uid] = http.get(uid, 0) + 1
        if row.get("username"):
            names[uid] = str(row["username"])

    # 合并用户清单（两侧取并集）
    ids = set(llm) | set(http)
    if user_id:
        ids = {uid for uid in ids if uid == user_id}

    users = db.query("SELECT id, name, username, role FROM users")
    profiles = {str(u["id"]): u for u in users}

    result = []
    for uid in ids:
        entry = llm.get(
            uid,
            {
                "user_id": uid,
                "username": names.get(uid) or "?",
                "llm_calls": 0,
                "tokens": 0,
                "cost": 0.0,
            },
        )
        profile = profiles.get(uid, {})
        entry["username"] = (
            str(profile.get("name") or profile.get("username") or entry["username"])
        )
        entry["role"] = str(profile.get("role") or "")
        entry["api_requests"] = http.get(uid, 0)
        entry["cost"] = round(entry["cost"], 4)
        result.append(entry)
    return sorted(result, key=lambda e: -(e["cost"] + e["tokens"] / 10000))


def user_total(user_id: str, period: str = "month") -> dict:
    """单个用户当前周期用量（配额检查用）。"""
    for item in by_user(period, user_id=user_id):
        return item
    return {
        "user_id": user_id,
        "llm_calls": 0,
        "tokens": 0,
        "cost": 0.0,
        "api_requests": 0,
    }


# ---------------------------- 配额 ----------------------------

_QUOTA_COLS = {
    "requests_limit": int,
    "tokens_limit": int,
    "cost_limit": float,
    "enabled": bool,
}


def get_quota(user_id: str) -> dict:
    row = db.one("SELECT * FROM usage_quotas WHERE user_id = ?", (user_id,))
    if not row:
        return {
            "user_id": user_id,
            "requests_limit": 0,
            "tokens_limit": 0,
            "cost_limit": 0.0,
            "enabled": True,
        }
    item = dict(row)
    item["enabled"] = bool(item.get("enabled", 1))
    item["cost_limit"] = float(item.get("cost_limit") or 0)
    return item


def set_quota(
    user_id: str,
    *,
    requests_limit: int = 0,
    tokens_limit: int = 0,
    cost_limit: float = 0.0,
    enabled: bool = True,
) -> dict:
    db.upsert(
        "usage_quotas",
        "user_id",
        {
            "user_id": user_id,
            "requests_limit": max(0, int(requests_limit)),
            "tokens_limit": max(0, int(tokens_limit)),
            "cost_limit": max(0.0, float(cost_limit)),
            "enabled": 1 if enabled else 0,
            "updated": time.time(),
        },
    )
    return get_quota(user_id)


def delete_quota(user_id: str) -> None:
    db.delete("usage_quotas", "user_id = ?", (user_id,))


def list_quotas() -> list[dict]:
    rows = db.query("SELECT * FROM usage_quotas ORDER BY updated DESC")
    result = []
    for row in rows:
        item = dict(row)
        item["enabled"] = bool(item.get("enabled", 1))
        item["cost_limit"] = float(item.get("cost_limit") or 0)
        result.append(item)
    return result


def quota_status(user_id: str, period: str = "month") -> dict:
    """配额使用情况：每个维度的 用量/上限/百分比/是否超限。"""
    quota = get_quota(user_id)
    used = user_total(user_id, period)
    dimensions = (
        ("requests", used.get("api_requests", 0), quota["requests_limit"]),
        ("tokens", used.get("tokens", 0), quota["tokens_limit"]),
        ("cost", used.get("cost", 0.0), quota["cost_limit"]),
    )
    checks = []
    exceeded = []
    for name, value, limit in dimensions:
        pct = round(float(value) / limit, 4) if limit else 0.0
        over = bool(quota["enabled"] and limit and float(value) >= limit)
        checks.append(
            {"name": name, "used": value, "limit": limit, "pct": pct, "exceeded": over}
        )
        if over:
            exceeded.append(name)
    return {
        "user_id": user_id,
        "period": _period(period),
        "quota": quota,
        "usage": used,
        "checks": checks,
        "exceeded": exceeded,
        "enforced": bool(QUOTA_ENFORCE),
    }


def check_quota(user_id: str, period: str = "month") -> str:
    """返回空串表示放行，否则返回给用户的错误说明。

    仅在 QUOTA_ENFORCE=true 时真正拦截；否则超限也放行（只做统计与面板告警）。
    admin / system 账号不受配额限制，避免把自己锁在外面。
    """
    from src import auth

    user = auth.get_user(user_id)
    if user and user.is_admin:
        return ""
    status = quota_status(user_id, period)
    if not status["exceeded"]:
        return ""
    names = {"requests": "API 请求数", "tokens": "Token", "cost": "费用"}
    detail = "、".join(names.get(name, name) for name in status["exceeded"])
    if not QUOTA_ENFORCE:
        return ""  # 软限制：面板可见，但不拦截
    return (
        f"已达到当前周期（{status['period']}）的用量上限：{detail}。"
        "如需继续使用，请联系管理员调整配额。"
    )


def overview(period: str = "month") -> dict:
    """面板总览：各维度合计 + 用户数 + 配额告警。"""
    items = by_user(period)
    warnings = []
    for item in items:
        status = quota_status(item["user_id"], period)
        if status["exceeded"]:
            warnings.append(
                {
                    "user_id": item["user_id"],
                    "username": item["username"],
                    "exceeded": status["exceeded"],
                }
            )
    return {
        "period": _period(period),
        "users": len(items),
        "api_requests": sum(i.get("api_requests", 0) for i in items),
        "llm_calls": sum(i.get("llm_calls", 0) for i in items),
        "tokens": sum(i.get("tokens", 0) for i in items),
        "cost": round(sum(i.get("cost", 0) for i in items), 4),
        "warnings": warnings,
        "enforced": bool(QUOTA_ENFORCE),
    }
