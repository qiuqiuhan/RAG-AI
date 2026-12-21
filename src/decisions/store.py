"""决策运行的持久化：计划快照、Agent 产出、审批工单、事件流水。

为什么用文件而不是库表：
一次决策 = 一份带嵌套结构的报告（计划 → 任务 → 证据 → 产出），
用 JSON 存能原样回看，不需要为每种形态加表；量级也不大（一次一个文件）。
工单是唯一会被并发改写的对象，所以单文件 + 进程内锁 + 原子替换。

命名：
    data/decisions/runs/run-<8位>.json
    data/decisions/tickets/ap-<8位>.json
    data/decisions/events.jsonl
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from src.config import DECISIONS_EVENTS, DECISIONS_RUNS, DECISIONS_TICKETS

_LOCK = threading.RLock()
_EVENT_MAX_BYTES = 2 * 1024 * 1024


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _atomic_write(path: Path, payload) -> None:
    """先写临时文件再替换：断电/崩溃时不会留下半个 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os.replace(tmp, path)


def _read(path: Path) -> dict | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


# ---------------------------- 决策运行 ----------------------------


def save_run(run: dict) -> dict:
    """落盘一次决策运行。run_id 缺失时补上；created 只在首次写入时打戳。"""
    with _LOCK:
        run = dict(run)
        run.setdefault("run_id", new_id("run"))
        run.setdefault("created", time.time())
        run["created_text"] = datetime.fromtimestamp(run["created"]).strftime(
            "%Y-%m-%d %H:%M"
        )
        _atomic_write(DECISIONS_RUNS / f"{run['run_id']}.json", run)
    return run


def get_run(run_id: str) -> dict | None:
    return _read(DECISIONS_RUNS / f"{run_id}.json")


def delete_run(run_id: str) -> bool:
    path = DECISIONS_RUNS / f"{run_id}.json"
    with _LOCK:
        if not path.exists():
            return False
        path.unlink(missing_ok=True)
    return True


def list_runs(limit: int = 20, kind: str = "") -> list[dict]:
    """最近 N 次运行（摘要，不含完整产出，列表页够用）。"""
    rows: list[dict] = []
    if not DECISIONS_RUNS.exists():
        return rows
    paths = sorted(
        DECISIONS_RUNS.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True
    )
    for path in paths[: limit * 3]:
        payload = _read(path)
        if not payload:
            continue
        if kind and payload.get("kind") != kind:
            continue
        plan = payload.get("plan") or {}
        rows.append(
            {
                "run_id": payload.get("run_id") or path.stem,
                "kind": payload.get("kind") or "",
                "goal": payload.get("goal") or plan.get("goal") or "",
                "created": payload.get("created") or 0.0,
                "created_text": payload.get("created_text") or "",
                "tasks": len(plan.get("tasks") or []),
                "agents": len(payload.get("agent_outputs") or {}),
                "ok": bool(payload.get("ok", True)),
                "ms": payload.get("ms") or 0,
                "kb_ids": payload.get("kb_ids") or [],
            }
        )
        if len(rows) >= limit:
            break
    return rows


# ---------------------------- 审批工单 ----------------------------


def save_ticket(ticket: dict) -> dict:
    with _LOCK:
        ticket = dict(ticket)
        ticket.setdefault("id", new_id("ap"))
        _atomic_write(DECISIONS_TICKETS / f"{ticket['id']}.json", ticket)
    return ticket


def get_ticket(ticket_id: str) -> dict | None:
    return _read(DECISIONS_TICKETS / f"{ticket_id}.json")


def list_tickets(
    status: str = "", limit: int = 50, requester: str = "", approver: str = ""
) -> list[dict]:
    rows: list[dict] = []
    if not DECISIONS_TICKETS.exists():
        return rows
    for path in DECISIONS_TICKETS.glob("*.json"):
        payload = _read(path)
        if not payload:
            continue
        if status and payload.get("status") != status:
            continue
        if requester and payload.get("requester") != requester:
            continue
        if approver and payload.get("approver_role") != approver:
            continue
        rows.append(payload)
    rows.sort(key=lambda row: float(row.get("created") or 0), reverse=True)
    return rows[:limit]


# ---------------------------- 事件流水 ----------------------------


def log_event(kind: str, ok: bool = True, detail: str = "", **extra) -> None:
    """写一条决策流水。失败不抛：审计不能反过来搞挂业务。"""
    row = {
        "ts": now_text(),
        "kind": kind,
        "ok": bool(ok),
        "detail": str(detail)[:400],
        **{k: v for k, v in extra.items() if v not in (None, "")},
    }
    try:
        with _LOCK:
            DECISIONS_EVENTS.parent.mkdir(parents=True, exist_ok=True)
            try:
                if DECISIONS_EVENTS.stat().st_size > _EVENT_MAX_BYTES:
                    DECISIONS_EVENTS.replace(DECISIONS_EVENTS.with_suffix(".1.jsonl"))
            except OSError:
                pass
            with DECISIONS_EVENTS.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


def events(limit: int = 40, kind: str = "") -> list[dict]:
    """最近 N 条（倒序）。只读文件尾部，不把整份流水读进内存。"""
    if not DECISIONS_EVENTS.exists():
        return []
    try:
        size = DECISIONS_EVENTS.stat().st_size
        with DECISIONS_EVENTS.open("rb") as fh:
            fh.seek(max(0, size - 128 * 1024))
            lines = fh.read().decode("utf-8", "ignore").splitlines()
    except OSError:
        return []
    rows: list[dict] = []
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if kind and row.get("kind") != kind:
            continue
        rows.append(row)
        if len(rows) >= limit:
            break
    return rows


def stats() -> dict:
    """给看板用的粗粒度统计。"""
    runs = list_runs(limit=200)
    tickets = list_tickets(limit=500)
    pending = [row for row in tickets if row.get("status") == "pending"]
    return {
        "runs": len(runs),
        "tickets": len(tickets),
        "pending": len(pending),
        "last_run": runs[0] if runs else None,
        "kinds": {},
    }
