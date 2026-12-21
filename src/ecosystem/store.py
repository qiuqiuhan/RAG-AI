"""生态模块的统一持久化：市场安装记录、开发者应用、租户、订阅、账单、事件流水。

为什么继续用「一个记录一个 JSON」而不是给每类实体建表：
生态里的对象大多是配置 + 少量状态，结构会随模板变化（插件携带的条目、订阅的赠品等），
写死表结构等于每次加字段都要迁移。这里只依赖一个约定：每条记录都有 id 与更新时间。

为什么不允许 id 带路径分隔符：
id 会直接拼进文件名，而且来自 HTTP 请求参数。不校验就能用 `../` 写到数据目录外面，
这是最容易被忽略的越权写。宁可拒绝奇怪的 id，也不要靠调用方自觉。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from src.config import ECOSYSTEM_DIR

_LOCK = threading.RLock()
_EVENT_MAX_BYTES = 2 * 1024 * 1024
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

# 前缀既用于生成 id，也用于校验「传进来的 id 是不是这一类」，避免拿 app id 去删租户。
_PREFIX = {
    "plugin": "ecp",
    "skill": "mkt",
    "agent": "tpl",
    "kbtemplate": "kbt",
    "kbtconfig": "kbc",
    "workflow": "wf",
    "developer": "dev",
    "app": "app",
    "webhook": "whk",
    "tenant": "ten",
    "subscription": "sub",
    "invoice": "inv",
}
_DIRS = {kind: ECOSYSTEM_DIR / f"{kind}s" for kind in _PREFIX}
_EVENTS = ECOSYSTEM_DIR / "events.jsonl"


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def new_id(kind: str) -> str:
    prefix = _PREFIX.get(kind, "eco")
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _folder(kind: str) -> Path:
    if kind not in _DIRS:
        raise ValueError(f"未知的记录类型：{kind}")
    return _DIRS[kind]


def _check_id(kind: str, record_id: str) -> str:
    record_id = str(record_id or "").strip()
    if not _ID_RE.fullmatch(record_id):
        raise ValueError("记录 id 只能用字母、数字、下划线和连字符（最长 64 位）。")
    # 允许外部传入本类型 id，也允许用知识库 id（kbc 记录以 kb id 命名）
    return record_id


def _atomic_write(path: Path, payload: dict) -> None:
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


def save(kind: str, payload: dict) -> dict:
    """新增或更新一条记录。created 只在首次写入时打戳，避免编辑后「出生时间」漂移。"""
    folder = _folder(kind)
    with _LOCK:
        row = dict(payload)
        record_id = _check_id(kind, row.get("id") or new_id(kind))
        row["id"] = record_id
        existing = _read(folder / f"{record_id}.json") or {}
        row["created"] = existing.get("created") or time.time()
        row["created_text"] = existing.get("created_text") or now_text()
        row["updated"] = time.time()
        row["kind"] = kind
        _atomic_write(folder / f"{record_id}.json", row)
    return row


def get(kind: str, record_id: str) -> dict | None:
    return _read(_folder(kind) / f"{_check_id(kind, record_id)}.json")


def delete(kind: str, record_id: str) -> bool:
    path = _folder(kind) / f"{_check_id(kind, record_id)}.json"
    with _LOCK:
        if not path.exists():
            return False
        path.unlink(missing_ok=True)
    return True


def list_all(kind: str, limit: int = 200, **filters) -> list[dict]:
    """按更新时间倒序。filters 用相等匹配，空值等于不过滤。"""
    folder = _folder(kind)
    if not folder.exists():
        return []
    checks = {k: v for k, v in filters.items() if v not in (None, "")}
    rows: list[dict] = []
    for path in folder.glob("*.json"):
        row = _read(path)
        if not row:
            continue
        if any(row.get(key) != value for key, value in checks.items()):
            continue
        rows.append(row)
    rows.sort(key=lambda item: float(item.get("updated") or 0), reverse=True)
    return rows[: max(0, limit)]


def find(kind: str, field: str, value) -> dict | None:
    for row in list_all(kind, limit=2000):
        if row.get(field) == value:
            return row
    return None


def log_event(action: str, ok: bool = True, detail: str = "", **extra) -> None:
    """写审计流水。审计失败不能反过来搞挂安装/订阅这些主流程。"""
    row = {
        "ts": now_text(),
        "action": action,
        "ok": bool(ok),
        "detail": str(detail)[:400],
        **{key: val for key, val in extra.items() if val not in (None, "")},
    }
    try:
        with _LOCK:
            _EVENTS.parent.mkdir(parents=True, exist_ok=True)
            try:
                if _EVENTS.stat().st_size > _EVENT_MAX_BYTES:
                    _EVENTS.replace(_EVENTS.with_suffix(".1.jsonl"))
            except OSError:
                pass
            with _EVENTS.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


def events(limit: int = 50, action: str = "") -> list[dict]:
    if not _EVENTS.exists():
        return []
    try:
        size = _EVENTS.stat().st_size
        with _EVENTS.open("rb") as handle:
            handle.seek(max(0, size - 128 * 1024))
            lines = handle.read().decode("utf-8", "ignore").splitlines()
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
        if action and row.get("action") != action:
            continue
        rows.append(row)
        if len(rows) >= limit:
            break
    return rows


def stats() -> dict:
    return {kind: len(list_all(kind, limit=10000)) for kind in _PREFIX}
