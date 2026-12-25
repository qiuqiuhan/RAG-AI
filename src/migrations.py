"""版本化数据库迁移：等价 Alembic 的轻量实现，SQLite / PostgreSQL 同一套。

为什么不用真 Alembic：本项目只有一张自建薄封装层（db.py），没有 ORM，表结构变更
就是几条幂等 DDL。引入 Alembic 要带 alembic.ini / env.py / 脚本目录 / 版本链，
对一个单机优先、可选 PG 的项目属于过度工程。这里提供等价的四件事：

1. **有序版本**：`MIGRATIONS` 是一组带 version 的迁移，靠 `settings.schema_version`
   记录当前版本（KV 表比 `PRAGMA user_version` 在 PG 上通用）。
2. **审计 + 失败可见**：每次 up/down 写 `schema_migrations` 审计表；失败抛
   `MigrationError` 并把错误写进审计表，不再像旧 `_ensure_columns` 那样静默吞。
3. **可升级**：`migrate()` 从当前版本顺序跑到目标版本，每步幂等、单步失败即停。
4. **可回滚**：每个迁移提供 `down()`；`downgrade()` 逆序执行。结构性回滚的兜底
   仍是 `backup.restore()`（整目录一致性），这里做的是「可安全逆向」的那部分。

安全性：DDL 里全部 `IF NOT EXISTS` / 先探测再改，重复执行安全；事务内执行，
SQLite 支持 DDL 事务回滚。新迁移请追加到 `MIGRATIONS` 末尾并递增版本，不要改历史项。
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime
from typing import Callable

from src.config import (
    AUTH_KEYS,
    AUTH_SESSIONS,
    AUTH_USERS,
    KB_REGISTRY,
    KB_STATE,
    MODELS_STATE,
)

log = logging.getLogger("myrag.migrations")

# 当前代码期望的 schema 版本。新增迁移时 +1 并在 MIGRATIONS 末尾追加对应项。
LATEST_VERSION = 2
_VERSION_KEY = "schema_version"
_AUDIT_TABLE = "schema_migrations"
_LOCK = threading.RLock()


class MigrationError(RuntimeError):
    """迁移失败：版本不一致、DDL 报错或回滚无路可走。"""


def _now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _read_json(path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return default


# ---------------------------------------------------------------------------
# 迁移步骤：每个 up/down 都接收 Database，返回简短报告；全部幂等。
# ---------------------------------------------------------------------------

def ensure_columns(db) -> dict:
    """给已有表补上后加的列（CREATE TABLE IF NOT EXISTS 不会改已存在的表）。

    与旧 `_ensure_columns` 的关键区别：**失败抛 MigrationError，不再静默吞**。
    吞掉异常曾在旧库上留下「登记字段缺失但服务照常启动」的隐患，后续所有按新列
    名的写入都会报错却找不到根因。
    """
    wanted = {
        "api_keys": {
            "expires_at": "TEXT NOT NULL DEFAULT ''",
            "rotated_at": "TEXT NOT NULL DEFAULT ''",
        },
        # 入库任务调度：阶段、已尝试次数、上限、错误分类、下次重试时间
        "jobs": {
            "stage": "TEXT NOT NULL DEFAULT ''",
            "attempts": "INTEGER NOT NULL DEFAULT 0",
            "max_attempts": "INTEGER NOT NULL DEFAULT 3",
            "error_kind": "TEXT NOT NULL DEFAULT ''",
            "next_attempt": "REAL",
        },
    }
    added: list[str] = []
    for table, columns in wanted.items():
        try:
            if db.backend == "sqlite":
                existing = {
                    str(row.get("name") or "")
                    for row in db.query(f"PRAGMA table_info({table})")
                }
            else:
                existing = {
                    str(row.get("column_name") or "")
                    for row in db.query(
                        "SELECT column_name FROM information_schema.columns"
                        " WHERE table_name = ?",
                        (table,),
                    )
                }
        except Exception as exc:
            raise MigrationError(f"探测表 {table} 列结构失败：{exc}") from exc
        for column, ddl in columns.items():
            if column in existing:
                continue
            try:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
                added.append(f"{table}.{column}")
            except Exception as exc:
                raise MigrationError(
                    f"给 {table} 补列 {column} 失败：{exc}；"
                    "请检查库是否被占用或表结构是否被手工改动"
                ) from exc
    return {"columns_added": added}


def _up_001(db) -> dict:
    """v1 基线：补列 + 把旧版遗留的 JSON 数据导入数据库。

    历史上这段逻辑拆成 `_ensure_columns()` 与 `migrate_legacy()`，其中补列失败
    被静默吞掉。纳入版本体系后两步合并为一个可审计事务，任一步失败即抛错并记录。
    legacy 导入仍保留 `legacy_imported` 标记，避免同一份 JSON 被再次灌入。
    """
    report = ensure_columns(db)
    report.update({"users": 0, "sessions": 0, "api_keys": 0, "knowledge_bases": 0, "settings": 0})
    if db.get_setting("legacy_imported"):
        report["legacy"] = "skipped"
        return report

    if int(db.scalar("SELECT COUNT(*) AS n FROM users", (), 0) or 0) == 0:
        for item in _read_json(AUTH_USERS, []) or []:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            db.upsert("users", "id", {
                "id": item.get("id"),
                "username": item.get("username", ""),
                "name": item.get("name", ""),
                "email": item.get("email", ""),
                "role": item.get("role", "user"),
                "password": item.get("password", ""),
                "created_at": item.get("created_at", ""),
                "disabled": 1 if item.get("disabled") else 0,
                "last_login": item.get("last_login", ""),
            })
            report["users"] += 1

    if int(db.scalar("SELECT COUNT(*) AS n FROM sessions", (), 0) or 0) == 0:
        sessions = _read_json(AUTH_SESSIONS, {})
        if isinstance(sessions, dict):
            for token, item in sessions.items():
                if not isinstance(item, dict):
                    continue
                db.upsert("sessions", "token", {
                    "token": token,
                    "user_id": item.get("user_id", ""),
                    "created_at": int(item.get("created_at", 0) or 0),
                    "expires_at": int(item.get("expires_at", 0) or 0),
                    "ip": item.get("ip", ""),
                })
                report["sessions"] += 1

    if int(db.scalar("SELECT COUNT(*) AS n FROM api_keys", (), 0) or 0) == 0:
        for item in _read_json(AUTH_KEYS, []) or []:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            db.upsert("api_keys", "id", {
                "id": item["id"],
                "name": item.get("name", ""),
                "user_id": item.get("user_id", ""),
                "hash": item.get("hash", ""),
                "preview": item.get("preview", ""),
                "scopes": json.dumps(item.get("scopes") or ["*"], ensure_ascii=False),
                "rpm": int(item.get("rpm", 0) or 0),
                "created_at": item.get("created_at", ""),
                "last_used": item.get("last_used", ""),
                "calls": int(item.get("calls", 0) or 0),
                "revoked": 1 if item.get("revoked") else 0,
            })
            report["api_keys"] += 1

    if int(db.scalar("SELECT COUNT(*) AS n FROM knowledge_bases", (), 0) or 0) == 0:
        for index, item in enumerate(_read_json(KB_REGISTRY, []) or []):
            if not isinstance(item, dict) or not item.get("id"):
                continue
            db.upsert("knowledge_bases", "id", {
                "id": item["id"],
                "name": item.get("name", item["id"]),
                "created_at": item.get("created_at", ""),
                "description": item.get("description", ""),
                # 老库没有 owner：access 会按「管理员私有」处理
                "owner": item.get("owner") or "",
                "visibility": item.get("visibility", "private"),
                "members": json.dumps(item.get("members") or {}, ensure_ascii=False),
                "sort": index,
            })
            report["knowledge_bases"] += 1

    state = _read_json(KB_STATE, None)
    if isinstance(state, dict) and not db.get_setting("kb_state"):
        db.set_setting("kb_state", state)
        report["settings"] += 1
    model_state = _read_json(MODELS_STATE, None)
    if isinstance(model_state, dict) and not db.get_setting("models_state"):
        db.set_setting("models_state", model_state)
        report["settings"] += 1

    db.set_setting("legacy_imported", {"at": _now_text(), "report": report})
    return report


def _down_001(db) -> dict:
    """基线迁移不可安全撤销：JSON 原始数据仍在，删库表不在本层职责内。"""
    return {"note": "v1 为数据导入基线，不提供结构回滚；请用 backup.restore() 恢复快照"}


def _up_002(db) -> dict:
    """v2：给 jobs 表补上「阶段 / 重试 / 死信」所需字段。

    老库的 jobs 表只有 status/message，没有 attempts 之类；不补列就会在
    「任务失败后自动重试」这条路径上直接报 SQL 错误。补列全部带默认值，
    历史任务按 attempts=0 处理，重试上限沿用默认 3。
    """
    report = ensure_columns(db)
    return {"columns_added": report.get("columns_added", [])}


def _down_002(db) -> dict:
    return {"note": "补列迁移不提供回滚：SQLite 删列要重建表，风险大于收益"}


def _migration(version: int, name: str, up: Callable, down: Callable, note: str = "") -> dict:
    return {"version": version, "name": name, "up": up, "down": down, "note": note}


# 按版本升序；不要在中间插入，只能追加。
MIGRATIONS = (
    _migration(
        1, "legacy_json_import", _up_001, _down_001,
        "把 JSON 时代的用户/会话/Key/知识库导入数据库（保留 JSON 原件）",
    ),
    _migration(
        2, "ingest_job_scheduling", _up_002, _down_002,
        "jobs 表补 stage / attempts / max_attempts / error_kind / next_attempt",
    ),
)


# ---------------------------------------------------------------------------
# 版本读写 + 审计
# ---------------------------------------------------------------------------

def _audit_ddl(db) -> str:
    if db.backend == "sqlite":
        return (
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " id TEXT PRIMARY KEY, version INTEGER NOT NULL, name TEXT NOT NULL DEFAULT '',"
            " direction TEXT NOT NULL DEFAULT 'up', ok INTEGER NOT NULL DEFAULT 1,"
            " detail TEXT NOT NULL DEFAULT '', applied TEXT NOT NULL DEFAULT '')"
        )
    return (
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " id TEXT PRIMARY KEY, version INTEGER NOT NULL, name TEXT NOT NULL DEFAULT '',"
        " direction TEXT NOT NULL DEFAULT 'up', ok INTEGER NOT NULL DEFAULT 1,"
        " detail TEXT NOT NULL DEFAULT '', applied TEXT NOT NULL DEFAULT '')"
    )


def ensure_audit_table(db) -> None:
    """审计表本身也要在事务里幂等创建；失败同样抛错，不静默。"""
    try:
        db.execute(_audit_ddl(db))
    except Exception as exc:
        raise MigrationError(f"创建迁移审计表失败：{exc}") from exc


def _record(db, version: int, name: str, direction: str, ok: bool, detail: str) -> None:
    import uuid

    row = {
        "id": f"mig-{uuid.uuid4().hex[:12]}",
        "version": int(version),
        "name": str(name)[:120],
        "direction": direction,
        "ok": 1 if ok else 0,
        "detail": str(detail)[:2000],
        "applied": _now_text(),
    }
    try:
        db.upsert(_AUDIT_TABLE, "id", row)
    except Exception as exc:  # 审计写失败不能吞：否则等于没有审计
        raise MigrationError(f"写入迁移审计失败：{exc}") from exc


def current_version(db) -> int:
    raw = db.get_setting(_VERSION_KEY, 0)
    try:
        return int(raw or 0)
    except (TypeError, ValueError):
        return 0


def set_version(db, version: int) -> None:
    db.set_setting(_VERSION_KEY, int(version))


def _by_version(items) -> dict[int, dict]:
    return {int(item["version"]): item for item in items if item.get("version") is not None}


def status(db) -> dict:
    """给 API / UI / 测试的迁移总览。"""
    registry = _by_version(MIGRATIONS)
    current = current_version(db)
    try:
        audit = db.query(
            f"SELECT * FROM {_AUDIT_TABLE} ORDER BY applied DESC, version DESC LIMIT 200"
        )
    except Exception:
        audit = []
    failures = [item for item in audit if not item.get("ok")]
    applied = []
    for version in sorted(registry):
        hit = next((item for item in audit if int(item.get("version", -1)) == version
                    and item.get("direction") == "up" and item.get("ok")), None)
        applied.append({
            "version": version,
            "name": registry[version]["name"],
            "note": registry[version]["note"],
            "applied": hit.get("applied") if hit else (None if version > current else "unknown"),
        })
    pending = [v for v in sorted(registry) if v > current]
    return {
        "current": current,
        "latest": LATEST_VERSION,
        "pending": pending,
        "healthy": current >= LATEST_VERSION and not failures,
        "applied": applied,
        "failures": [
            {
                "version": item.get("version"),
                "name": item.get("name"),
                "direction": item.get("direction"),
                "detail": item.get("detail"),
                "applied": item.get("applied"),
            }
            for item in failures[:20]
        ],
        "backend": getattr(db, "backend", "sqlite"),
        "target": getattr(db, "_path", None) and str(db._path) or getattr(db, "_url", ""),
    }


def plan(db, target: int | None = None) -> list[dict]:
    """预览将要执行的迁移，不改任何数据。"""
    target = LATEST_VERSION if target is None else int(target)
    current = current_version(db)
    return [
        {"version": item["version"], "name": item["name"], "note": item["note"]}
        for item in MIGRATIONS
        if current < item["version"] <= target
    ]


def _step(db, item: dict, direction: str) -> dict:
    version = int(item["version"])
    fn = item["up"] if direction == "up" else item["down"]
    label = item["name"]
    log.info("迁移开始：v%d %s (%s)", version, label, direction)
    try:
        report = fn(db) or {}
        _record(db, version, label, direction, True, json.dumps(
            report, ensure_ascii=False, default=str
        ))
        log.info("迁移完成：v%d %s (%s)", version, label, direction)
        return {"version": version, "name": label, "direction": direction,
                "ok": True, "report": report}
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
        # 审计失败也要让上层知道 —— 用 MigrationError 覆盖原始异常类型，
        # 但把原文保留在 detail 里，避免"静默吞异常"。
        try:
            _record(db, version, label, direction, False, detail)
        except MigrationError:
            detail += "（审计写入同样失败）"
        log.exception("迁移失败：v%d %s (%s)", version, label, direction)
        raise MigrationError(f"迁移 v{version} {label} ({direction}) 失败：{detail}") from exc


def migrate(db, target: int | None = None) -> dict:
    """升级到目标版本（默认最新）。单步失败即停，错误写审计并抛出。"""
    target = LATEST_VERSION if target is None else int(target)
    with _LOCK:
        ensure_audit_table(db)
        current = current_version(db)
        if target > LATEST_VERSION:
            raise MigrationError(
                f"目标版本 {target} 高于代码支持的最新版本 {LATEST_VERSION}，请升级程序"
            )
        if current > LATEST_VERSION:
            raise MigrationError(
                f"数据库版本 {current} 高于代码支持的最新版本 {LATEST_VERSION}；"
                "不要把新库接到旧代码上，请先升级程序或从备份恢复"
            )
        steps = []
        for item in MIGRATIONS:
            if current < item["version"] <= target:
                steps.append(_step(db, item, "up"))
                set_version(db, item["version"])
        return {
            "ok": True,
            "from": current,
            "to": current_version(db),
            "target": target,
            "steps": steps,
        }


def downgrade(db, target: int) -> dict:
    """回滚到目标版本（按 version 降序执行 down）。

    注意：结构回滚的可靠性依赖每个 down 的实现；对数据导入这类不可逆步骤，
    down 只返回说明，真正的完整回滚请用 backup.restore()。
    """
    target = int(target)
    if target < 0:
        raise MigrationError("目标版本不能为负")
    with _LOCK:
        ensure_audit_table(db)
        current = current_version(db)
        if target > current:
            raise MigrationError(
                f"目标版本 {target} 高于当前版本 {current}，回滚请用 migrate()"
            )
        steps = []
        for item in reversed(MIGRATIONS):
            if target <= item["version"] <= current:
                steps.append(_step(db, item, "down"))
                set_version(db, item["version"] - 1)
        return {
            "ok": True,
            "from": current,
            "to": current_version(db),
            "target": target,
            "steps": steps,
            "warning": "数据导入类迁移不可结构回滚；完整回滚请用 backup.restore()",
        }


def ensure_current(db) -> dict:
    """启动时的兼容入口：确保库升到最新。失败抛 MigrationError（不再静默）。"""
    return migrate(db, LATEST_VERSION)
