"""数据库实时接入：只读 SQL 增量拉取，一行一篇文档。

**为什么是「拉」而不是「订阅 CDC」**：CDC 要改数据库配置、要开账号、要处理
binlog 权限，落地成本极高；而业务库通常已经有 `updated_at` 这类字段，
按水位增量轮询就够用，且对源库零侵入。

**安全边界（写死在代码里，不靠配置）**：

* 只允许 `SELECT` / `WITH` 开头的语句，出现任何写关键字直接拒绝；
* SQLite 强制用 `mode=ro` 只读 URI 打开，即使语句被绕过也改不了库；
* 单次最多拉 `INTEGRATIONS_SYNC_MAX` 行，防止第一次同步把知识库灌爆。

SQL 里可用两个占位符：`{watermark}`（上次水位）与 `{limit}`（本次条数）。
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from src.config import BASE_DIR, INTEGRATIONS_RECORD_CHARS, INTEGRATIONS_SYNC_MAX
from src.integrations import sink, store

_WRITE_WORDS = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|grant|revoke|attach|detach|pragma|vacuum|replace\s+into)\b",
    re.IGNORECASE,
)
_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)


class ReadOnlyViolation(Exception):
    pass


def _assert_readonly(sql: str) -> str:
    """确认是只读查询。宁可误拒，也不能让集成把生产库改了。"""
    text = _COMMENT.sub(" ", str(sql or "")).strip().rstrip(";").strip()
    if not text:
        raise ReadOnlyViolation("SQL 为空")
    head = text.lstrip("( \n\t").lower()
    if not (head.startswith("select") or head.startswith("with")):
        raise ReadOnlyViolation("只允许 SELECT / WITH 查询")
    if _WRITE_WORDS.search(text):
        raise ReadOnlyViolation("SQL 里出现了写操作关键字，已拒绝执行")
    return text


def _sqlite_path(dsn: str) -> Path:
    text = str(dsn or "").strip()
    if text.startswith("sqlite://"):
        text = text[len("sqlite://") :]
    path = Path(text)
    if not path.is_absolute():
        path = BASE_DIR / path
    if not path.exists():
        raise FileNotFoundError(f"找不到数据库文件：{path}")
    return path


def _connect(cfg: dict):
    driver = str(cfg.get("driver") or "sqlite").lower()
    dsn = store.secret("database", "dsn") or str(cfg.get("dsn") or "")
    if not dsn:
        raise ValueError("未配置数据库连接串（建议放环境变量 INTEGRATIONS_DB_DSN）")
    if driver == "sqlite":
        path = _sqlite_path(dsn)
        # mode=ro：连接层面就只读，不依赖 SQL 校验
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        return conn
    if driver in {"postgres", "postgresql"}:
        try:
            import psycopg2  # type: ignore
        except ImportError as exc:
            raise RuntimeError("PostgreSQL 需要 psycopg2：pip install psycopg2-binary") from exc
        conn = psycopg2.connect(dsn)
        conn.set_session(readonly=True, autocommit=True)
        return conn
    if driver in {"mysql", "mariadb"}:
        try:
            import pymysql  # type: ignore
        except ImportError as exc:
            raise RuntimeError("MySQL 需要 pymysql：pip install pymysql") from exc
        conn = pymysql.connect(dsn)
        return conn
    raise ValueError(f"不支持的驱动：{driver}（可选 sqlite / postgres / mysql）")


def _render(sql: str, cfg: dict, state: dict) -> str:
    watermark = ""
    column = str(cfg.get("watermark_column") or "").strip()
    if column:
        watermark = str((state.get("watermarks") or {}).get(column) or "")
    limit = max(1, int(cfg.get("limit") or INTEGRATIONS_SYNC_MAX))
    text = sql.replace("{watermark}", watermark or "1900-01-01")
    text = text.replace("{limit}", str(limit))
    return text


def _rows(conn, sql: str, driver: str) -> list[dict]:
    cursor = conn.cursor()
    try:
        cursor.execute(sql)
    except Exception as exc:
        raise RuntimeError(f"SQL 执行失败：{exc}") from exc
    columns = [col[0] for col in (cursor.description or [])]
    out: list[dict] = []
    for row in cursor.fetchall():
        if isinstance(row, dict):
            out.append(row)
        elif hasattr(row, "keys"):
            out.append({k: row[k] for k in row.keys()})
        else:
            out.append(dict(zip(columns, row)))
    try:
        cursor.close()
    except Exception:
        pass
    return out


def preview(limit: int = 5) -> dict:
    """只跑一次查询看看结构，不入库。界面「预览」按钮用。"""
    cfg = store.section("database")
    if not store.configured("database"):
        return {"ok": False, "error": "数据库未配置（需要 dsn 与 query）"}
    try:
        sql = _assert_readonly(_render(str(cfg.get("query") or ""), cfg, store.read_state()))
        conn = _connect(cfg)
        try:
            rows = _rows(conn, sql, str(cfg.get("driver") or "sqlite"))
        finally:
            conn.close()
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return {
        "ok": True,
        "sql": sql,
        "count": len(rows),
        "columns": list(rows[0].keys()) if rows else [],
        "rows": rows[: max(1, int(limit))],
    }


def sync(dry_run: bool = True, limit: int | None = None) -> dict:
    cfg = store.section("database")
    if not store.configured("database"):
        return {"ok": False, "error": "数据库未配置（需要 dsn 与 query）"}

    if limit:
        cfg = {**cfg, "limit": limit}
    state = store.read_state()
    try:
        sql = _assert_readonly(_render(str(cfg.get("query") or ""), cfg, state))
        conn = _connect(cfg)
        try:
            rows = _rows(conn, sql, str(cfg.get("driver") or "sqlite"))
        finally:
            conn.close()
    except Exception as exc:
        store.mark_run("database", ok=False, detail=str(exc))
        store.log_event("db_sync", ok=False, detail=f"{type(exc).__name__}: {exc}")
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    key_column = str(cfg.get("key_column") or "id")
    watermark_column = str(cfg.get("watermark_column") or "")
    prefix = str(cfg.get("name_prefix") or "数据库")
    kb_id = str(cfg.get("kb_id") or "")
    tags = [str(t) for t in (cfg.get("tags") or []) if str(t).strip()]

    applied: list[dict] = []
    failed: list[dict] = []
    latest: str = ""
    for row in rows[: max(1, int(INTEGRATIONS_SYNC_MAX))]:
        key = str(row.get(key_column) or "").strip()
        if not key:
            failed.append({"row": str(row)[:120], "error": f"缺少主键列 {key_column}"})
            continue
        title = f"{prefix} · {key}"
        try:
            result = sink.write_record(
                key,
                title,
                row,
                prefix=prefix,
                kb_id=kb_id,
                tags=tags,
                dry_run=dry_run,
                source="database",
            )
            applied.append({"key": key, **result})
            if watermark_column and row.get(watermark_column) is not None:
                value = str(row[watermark_column])
                if value > latest:
                    latest = value
        except Exception as exc:
            failed.append({"key": key, "error": f"{type(exc).__name__}: {exc}"})

    if not dry_run and latest and watermark_column:
        watermarks = dict(state.get("watermarks") or {})
        watermarks[watermark_column] = latest
        store.patch_state({"watermarks": watermarks})
        store.mark_run("database", ok=not failed, detail=f"入库 {len(applied)} 行，水位 {latest}")
        store.log_event("db_sync", ok=not failed, detail=f"{len(applied)} 行，水位 {latest}")
    return {
        "ok": True,
        "dry_run": dry_run,
        "sql": sql,
        "rows": len(rows),
        "applied": applied,
        "failed": failed,
        "watermark": latest,
    }


def status() -> dict:
    cfg = store.section("database")
    state = store.state_of("database")
    return {
        "name": store.CATALOG["database"]["name"],
        "configured": store.configured("database"),
        "driver": str(cfg.get("driver") or "sqlite"),
        "dsn_hint": store.mask(store.secret("database", "dsn")),
        "records": INTEGRATIONS_RECORD_CHARS,
        "state": state,
        "recent": store.events(limit=3, kind="db_sync"),
    }
