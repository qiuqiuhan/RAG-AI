"""HTTP API 调用统计：每个 HTTP 请求落一条流水，与 LLM 调用流水分开。

和 telemetry.py 的分工：
- telemetry 记「调用一次大模型」——token / 延迟 / 费用 / 首字延迟。
- 本模块记「收到一次 HTTP 请求」——method / endpoint / status / 延迟 / 谁 / 用哪个 Key。

一次 /query 会同时产生两条：1 条 api_call_logs + N 条 llm_calls（ rewrite / 检索后生成等）。

设计要点：
- 写在 api.py 的 _send() 统一出口，所有分支（含 401/403/429/404/500）都覆盖，
  且能拿到准确状态码与延迟；写失败绝不影响响应本身。
- endpoint 做归一化（/documents/abc → /documents/{id}），避免把流水表按 id 撑爆。
- 按天 prune，默认留 30 天；用 UUID 主键，进程内无状态，多 worker 也安全。
"""

from __future__ import annotations

import re
import time
import uuid
from datetime import datetime

from src import db
from src.config import (
    API_USAGE_ENABLED,
    API_USAGE_KEEP_DAYS,
    API_USAGE_SKIP_PATHS,
)

# 路径归一化：把动态段换成占位符，统计时才有意义
_PATTERNS = (
    (re.compile(r"^/documents/[^/]+/versions$"), "/documents/{id}/versions"),
    (re.compile(r"^/documents/[^/]+$"), "/documents/{id}"),
    (re.compile(r"^/chats/[^/]+/export$"), "/chats/{id}/export"),
    (re.compile(r"^/chats/[^/]+$"), "/chats/{id}"),
    (re.compile(r"^/knowledge_bases/[^/]+/activate$"), "/knowledge_bases/{id}/activate"),
    (re.compile(r"^/knowledge_bases/[^/]+$"), "/knowledge_bases/{id}"),
    (re.compile(r"^/versions/[^/]+/restore$"), "/versions/{id}/restore"),
    (re.compile(r"^/summaries/document/[^/]+/generate$"), "/summaries/document/{id}/generate"),
    (re.compile(r"^/permissions/members/[^/]+$"), "/permissions/members/{id}"),
    (re.compile(r"^/api_keys/[^/]+/rotate$"), "/api_keys/{id}/rotate"),
    (re.compile(r"^/api_keys/[^/]+/usage$"), "/api_keys/{id}/usage"),
    (re.compile(r"^/api_keys/[^/]+$"), "/api_keys/{id}"),
    (re.compile(r"^/users/[^/]+$"), "/users/{id}"),
    (re.compile(r"^/eval/[^/]+$"), "/eval/{id}"),
    (re.compile(r"^/ecosystem/[^/]+/[^/]+/[^/]+/[^/]+$"), "/ecosystem/{kind}/{id}/{sub}/{action}"),
    (re.compile(r"^/ecosystem/[^/]+/[^/]+/[^/]+$"), "/ecosystem/{kind}/{id}/{action}"),
    (re.compile(r"^/ecosystem/[^/]+/[^/]+$"), "/ecosystem/{kind}/{id}"),
    (re.compile(r"^/ecosystem/[^/]+$"), "/ecosystem/{kind}"),
    (re.compile(r"^/frontier/runs/[^/]+$"), "/frontier/runs/{id}"),
)


def normalize(path: str) -> str:
    """把具体路径归一成统计用的模板。"""
    clean = (path or "").split("?", 1)[0].rstrip("/") or "/"
    for pattern, template in _PATTERNS:
        if pattern.match(clean):
            return template
    return clean


def skipped(path: str) -> bool:
    clean = (path or "").split("?", 1)[0]
    return clean in API_USAGE_SKIP_PATHS


def record(
    method: str,
    path: str,
    status: int,
    latency_ms: int,
    *,
    user=None,
    key: dict | None = None,
    kb_id: str = "",
    ip: str = "",
    trace: str = "",
) -> None:
    """记一条请求流水。写失败静默跳过——统计不能拖垮接口。"""
    if not API_USAGE_ENABLED or skipped(path):
        return
    try:
        now = time.time()
        uid = getattr(user, "id", "") if user else ""
        uname = getattr(user, "name", "") if user else ""
        db.execute(
            "INSERT INTO api_call_logs"
            " (id, ts, epoch, method, path, endpoint, status, latency_ms, ok,"
            "  user_id, username, key_id, kb_id, ip, trace)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                f"r-{uuid.uuid4().hex[:12]}",
                datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S"),
                now,
                (method or "").upper(),
                (path or "").split("?", 1)[0][:300],
                normalize(path),
                int(status),
                int(latency_ms),
                1 if int(status) < 400 else 0,
                uid,
                uname,
                str((key or {}).get("id") or ""),
                kb_id or "",
                ip or "",
                trace or "",
            ),
        )
    except Exception:
        pass


def recent(
    limit: int = 100, *, user_id: str = "", endpoint: str = "", trace: str = ""
) -> list[dict]:
    clauses, params = [], []
    if user_id:
        clauses.append("user_id=?")
        params.append(user_id)
    if endpoint:
        clauses.append("endpoint=?")
        params.append(endpoint)
    if trace:
        clauses.append("trace=?")
        params.append(trace)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = db.query(
        f"SELECT * FROM api_call_logs{where} ORDER BY epoch DESC LIMIT ?",
        (*params, max(1, min(int(limit), 1000))),
    )
    return [_decode(row) for row in rows]


def _decode(row: dict) -> dict:
    item = dict(row)
    item["ok"] = bool(item.get("ok"))
    item["status"] = int(item.get("status") or 0)
    item["latency_ms"] = int(item.get("latency_ms") or 0)
    return item


def stats(hours: int = 24) -> dict:
    """按 endpoint / status / 用户 / Key 聚合，给监控面板和 /metrics 用。"""
    cutoff = time.time() - max(1, min(int(hours), 24 * 90)) * 3600
    rows = db.query("SELECT * FROM api_call_logs WHERE epoch >= ?", (cutoff,))
    total = len(rows)
    errors = sum(1 for r in rows if int(r.get("status") or 0) >= 400)
    latencies = sorted(int(r.get("latency_ms") or 0) for r in rows)

    def pct(p: float) -> int:
        if not latencies:
            return 0
        return latencies[min(len(latencies) - 1, int(len(latencies) * p))]

    def bucket(field: str) -> dict:
        grouped: dict[str, dict] = {}
        for row in rows:
            name = str(row.get(field) or "?")
            entry = grouped.setdefault(
                name, {"calls": 0, "errors": 0, "total_ms": 0, "max_ms": 0}
            )
            entry["calls"] += 1
            if int(row.get("status") or 0) >= 400:
                entry["errors"] += 1
            ms = int(row.get("latency_ms") or 0)
            entry["total_ms"] += ms
            entry["max_ms"] = max(entry["max_ms"], ms)
        return {
            name: {
                "calls": v["calls"],
                "errors": v["errors"],
                "avg_ms": round(v["total_ms"] / max(1, v["calls"])),
                "max_ms": v["max_ms"],
            }
            for name, v in sorted(grouped.items(), key=lambda kv: -kv[1]["calls"])
        }

    # 按小时的请求量
    hourly: dict[str, int] = {}
    for row in rows:
        hour = datetime.fromtimestamp(float(row.get("epoch") or 0)).strftime("%m-%d %H:00")
        hourly[hour] = hourly.get(hour, 0) + 1

    status_dist: dict[str, int] = {}
    for row in rows:
        code = str(int(row.get("status") or 0) // 100 * 100)
        status_dist[code] = status_dist.get(code, 0) + 1

    return {
        "total": total,
        "errors": errors,
        "error_rate": round(errors / total, 4) if total else 0.0,
        "p50_ms": pct(0.5),
        "p95_ms": pct(0.95),
        "by_endpoint": bucket("endpoint"),
        "by_user": bucket("username"),
        "by_key": bucket("key_id"),
        "by_status": dict(sorted(status_dist.items())),
        "hourly": dict(sorted(hourly.items())),
    }


def prune(days: int | None = None) -> int:
    """清掉 N 天前的流水，返回删除条数。days<=0 时不清理。"""
    keep = API_USAGE_KEEP_DAYS if days is None else int(days)
    if keep <= 0:
        return 0
    try:
        return db.execute(
            "DELETE FROM api_call_logs WHERE epoch < ?", (time.time() - keep * 86400,)
        )
    except Exception:
        return 0


def clear() -> int:
    try:
        return db.execute("DELETE FROM api_call_logs")
    except Exception:
        return 0
