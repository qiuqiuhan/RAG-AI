"""前沿 RAG 运行的落盘层：一次运行一个 JSON，事件单独追加。

为什么不用数据库：这五类能力的产出都是「给人看的一次实验」——图谱子图、
检索决策轨迹、评估报告、多模态解析结果、Agent 辩论记录。它们是变长嵌套结构，
塞进 SQLite 只会到处 JSON 编码；按文件存则可以直接下载、可以直接 diff，
也方便测试时用临时目录整体隔离。

写入一律 tmp + os.replace：Agent 并行跑时多个进程可能同时落盘，
原子替换保证不会出现半个 JSON。id 做白名单校验，防止从 API 传 ../ 穿越目录。
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from datetime import datetime
from pathlib import Path

from src.config import FRONTIER_EVENTS, FRONTIER_RUNS

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_MAX_EVENT_BYTES = 2 * 1024 * 1024


def new_id(prefix: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"{prefix}-{stamp}-{uuid.uuid4().hex[:4]}"


def _path(run_id: str) -> Path:
    if not _ID_RE.match(str(run_id or "")):
        raise ValueError("运行编号不合法。")
    return FRONTIER_RUNS / f"{run_id}.json"


def _atomic_write(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    os.replace(tmp, path)


def save_run(kind: str, payload: dict) -> dict:
    """保存一次运行，补齐 id / 时间 / 类型，落盘后返回完整记录。"""
    row = dict(payload or {})
    row.setdefault("id", new_id(kind))
    row["kind"] = kind
    row.setdefault("created", time.time())
    row.setdefault("created_at", datetime.fromtimestamp(row["created"]).strftime("%Y-%m-%d %H:%M:%S"))
    _atomic_write(_path(row["id"]), row)
    log_event(kind, "run", {"id": row["id"]})
    return row


def get_run(run_id: str) -> dict | None:
    path = _path(run_id)
    if not path.exists():
        return None
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return result if isinstance(result, dict) else None


def delete_run(run_id: str) -> bool:
    path = _path(run_id)
    if not path.exists():
        return False
    path.unlink()
    log_event("run", "delete", {"id": run_id})
    return True


def list_runs(limit: int = 20, kind: str = "") -> list[dict]:
    if not FRONTIER_RUNS.exists():
        return []
    rows: list[dict] = []
    for path in FRONTIER_RUNS.glob("*.json"):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(row, dict):
            continue
        if kind and row.get("kind") != kind:
            continue
        rows.append(row)
    rows.sort(key=lambda item: item.get("created") or 0, reverse=True)
    return rows[: max(1, int(limit))]


def log_event(kind: str, action: str, detail=None) -> None:
    """事件流水只追加，写失败不能影响主流程。"""
    try:
        FRONTIER_EVENTS.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(
            {
                "ts": time.time(),
                "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "kind": kind,
                "action": action,
                "detail": detail or {},
            },
            ensure_ascii=False,
            default=str,
        )
        if FRONTIER_EVENTS.exists() and FRONTIER_EVENTS.stat().st_size > _MAX_EVENT_BYTES:
            # 轮转而不是删除：出问题前几分钟的轨迹往往正是要排查的证据
            FRONTIER_EVENTS.rename(FRONTIER_EVENTS.with_suffix(".jsonl.1"))
        with FRONTIER_EVENTS.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def events(limit: int = 50) -> list[dict]:
    if not FRONTIER_EVENTS.exists():
        return []
    try:
        # 尾部读，避免流水变大后每次都整文件解析
        with FRONTIER_EVENTS.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 128 * 1024))
            tail = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    rows: list[dict] = []
    for line in tail.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows[-max(1, int(limit)):]


def stats() -> dict:
    by_kind: dict[str, int] = {}
    for row in list_runs(limit=10000):
        key = str(row.get("kind") or "unknown")
        by_kind[key] = by_kind.get(key, 0) + 1
    return {"runs": sum(by_kind.values()), "by_kind": by_kind, "events": len(events(1000))}
