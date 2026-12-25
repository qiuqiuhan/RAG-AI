"""平台业务数据的统一存储层：PostgreSQL（生产）/ SQLite（单机）。

为什么要有这一层，而不是继续写 JSON 文件：

* **并发**。JSON 是全文件覆盖写，两个人同时建库就会丢一个；SQLite / PG 有事务。
* **多副本**。`docker-compose` 里 app 可能起多个副本，共享一个 PostgreSQL 才能
  让「在 A 副本建的用户，B 副本立刻能登录」。
* **可查询**。审计、任务、评估批次放到表里才能按时间、按人、按库筛。

方言处理只做三件事（够用且不引入 ORM）：

1. 占位符：内部统一写 `?`，PostgreSQL 时替换成 `%s`；
2. 自增 / upsert：两边都支持 `ON CONFLICT ... DO UPDATE`，语句可以共用；
3. 布尔：统一用 INTEGER 0/1，避免 True/1 两种写法混用。

**对外只暴露函数，不暴露连接**。业务模块调 `query/execute/upsert`，
换数据库时不用改业务代码。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable

from src.config import (
    DATABASE_URL,
    DB_CONNECT_TIMEOUT,
    PLATFORM_DB,
)


class DatabaseError(RuntimeError):
    """连不上库、没装驱动、SQL 写错都抛它。"""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id          TEXT PRIMARY KEY,
    username    TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL DEFAULT '',
    email       TEXT NOT NULL DEFAULT '',
    role        TEXT NOT NULL DEFAULT 'user',
    password    TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT '',
    disabled    INTEGER NOT NULL DEFAULT 0,
    last_login  TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS sessions (
    token       TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    created_at  INTEGER NOT NULL DEFAULT 0,
    expires_at  INTEGER NOT NULL DEFAULT 0,
    ip          TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_exp ON sessions(expires_at);

CREATE TABLE IF NOT EXISTS api_keys (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL DEFAULT '',
    user_id     TEXT NOT NULL DEFAULT '',
    hash        TEXT NOT NULL DEFAULT '',
    preview     TEXT NOT NULL DEFAULT '',
    scopes      TEXT NOT NULL DEFAULT '["*"]',
    rpm         INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL DEFAULT '',
    last_used   TEXT NOT NULL DEFAULT '',
    calls       INTEGER NOT NULL DEFAULT 0,
    revoked     INTEGER NOT NULL DEFAULT 0,
    expires_at  TEXT NOT NULL DEFAULT '',   -- YYYY-MM-DD，空表示永不过期
    rotated_at  TEXT NOT NULL DEFAULT ''    -- 最近一次轮转时间
);
CREATE INDEX IF NOT EXISTS idx_keys_user ON api_keys(user_id);

CREATE TABLE IF NOT EXISTS knowledge_bases (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    owner       TEXT NOT NULL DEFAULT '',
    visibility  TEXT NOT NULL DEFAULT 'private',
    members     TEXT NOT NULL DEFAULT '{}',
    sort        INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS settings (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS jobs (
    id         TEXT PRIMARY KEY,
    kind       TEXT NOT NULL,
    title      TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL,
    kb_id      TEXT NOT NULL DEFAULT '',
    user_id    TEXT NOT NULL DEFAULT '',
    username   TEXT NOT NULL DEFAULT '',
    total      INTEGER NOT NULL DEFAULT 0,
    done       INTEGER NOT NULL DEFAULT 0,
    message    TEXT NOT NULL DEFAULT '',
    detail     TEXT NOT NULL DEFAULT '',
    created    REAL NOT NULL DEFAULT 0,
    started    REAL,
    finished   REAL,
    stage      TEXT NOT NULL DEFAULT '',
    attempts   INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    error_kind TEXT NOT NULL DEFAULT '',
    next_attempt REAL
);
CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created);
CREATE INDEX IF NOT EXISTS idx_jobs_user ON jobs(user_id);

CREATE TABLE IF NOT EXISTS eval_runs (
    id         TEXT PRIMARY KEY,
    kb_id      TEXT NOT NULL DEFAULT '',
    mode       TEXT NOT NULL DEFAULT '',
    dataset    TEXT NOT NULL DEFAULT '',
    created    REAL NOT NULL DEFAULT 0,
    samples    INTEGER NOT NULL DEFAULT 0,
    summary    TEXT NOT NULL DEFAULT '{}',
    detail     TEXT NOT NULL DEFAULT '[]',
    user_id    TEXT NOT NULL DEFAULT '',
    username   TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_eval_created ON eval_runs(created);

CREATE TABLE IF NOT EXISTS login_attempts (
    key    TEXT PRIMARY KEY,
    fails  INTEGER NOT NULL DEFAULT 0,
    until  INTEGER NOT NULL DEFAULT 0
);

-- 知识管理：文档版本 / 自动摘要 / 知识图谱
-- 这三张表都按 kb_id 隔离，所有读写都必须先过 access.assert_read/assert_write。
CREATE TABLE IF NOT EXISTS document_versions (
    id          TEXT PRIMARY KEY,
    kb_id       TEXT NOT NULL DEFAULT '',
    doc_key     TEXT NOT NULL DEFAULT '',   -- 同一份逻辑文档的稳定 id（不随内容哈希变）
    document_id TEXT NOT NULL DEFAULT '',
    name        TEXT NOT NULL DEFAULT '',
    hash        TEXT NOT NULL DEFAULT '',
    chunks      INTEGER NOT NULL DEFAULT 0,
    size_bytes  INTEGER NOT NULL DEFAULT 0,
    size        TEXT NOT NULL DEFAULT '',
    pages       INTEGER NOT NULL DEFAULT 0,
    index_fp    TEXT NOT NULL DEFAULT '',
    strategy    TEXT NOT NULL DEFAULT '',
    modality    TEXT NOT NULL DEFAULT '',
    tags        TEXT NOT NULL DEFAULT '[]',
    parsed      TEXT NOT NULL DEFAULT '{}',
    file_path   TEXT NOT NULL DEFAULT '',   -- 历史文件副本，回滚时直接读它
    note        TEXT NOT NULL DEFAULT '',
    created     REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_docver_key ON document_versions(kb_id, doc_key);
CREATE INDEX IF NOT EXISTS idx_docver_doc ON document_versions(kb_id, document_id);

CREATE TABLE IF NOT EXISTS knowledge_summaries (
    id          TEXT PRIMARY KEY,           -- <kb_id>:<target_type>:<target_id>
    kb_id       TEXT NOT NULL DEFAULT '',
    target_type TEXT NOT NULL DEFAULT '',   -- document / kb
    target_id   TEXT NOT NULL DEFAULT '',
    title       TEXT NOT NULL DEFAULT '',
    content     TEXT NOT NULL DEFAULT '',
    keywords    TEXT NOT NULL DEFAULT '[]',
    model       TEXT NOT NULL DEFAULT '',
    created     REAL NOT NULL DEFAULT 0,
    updated     REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sum_kb ON knowledge_summaries(kb_id, target_type);

CREATE TABLE IF NOT EXISTS kg_entities (
    id          TEXT PRIMARY KEY,           -- <kb_id>:<归一化名称>
    kb_id       TEXT NOT NULL DEFAULT '',
    name        TEXT NOT NULL DEFAULT '',
    type        TEXT NOT NULL DEFAULT '概念',
    description TEXT NOT NULL DEFAULT '',
    mentions    INTEGER NOT NULL DEFAULT 0,
    documents   TEXT NOT NULL DEFAULT '[]',
    created     REAL NOT NULL DEFAULT 0,
    updated     REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_kg_ent_kb ON kg_entities(kb_id);

CREATE TABLE IF NOT EXISTS kg_relations (
    id          TEXT PRIMARY KEY,           -- <kb_id>:<source>|type|<target>
    kb_id       TEXT NOT NULL DEFAULT '',
    source      TEXT NOT NULL DEFAULT '',
    target      TEXT NOT NULL DEFAULT '',
    type        TEXT NOT NULL DEFAULT '相关',
    documents   TEXT NOT NULL DEFAULT '[]',
    created     REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_kg_rel_kb ON kg_relations(kb_id);

-- AI 能力：跨会话长期记忆。user_id 是隔离边界，任何读写都必须带上；
-- kb_id 为空表示跨库通用，否则只在对应知识库里召回。
CREATE TABLE IF NOT EXISTS user_memories (
    id          TEXT PRIMARY KEY,           -- m-<uuid>
    user_id     TEXT NOT NULL DEFAULT '',
    kb_id       TEXT NOT NULL DEFAULT '',
    kind        TEXT NOT NULL DEFAULT 'fact',   -- fact / preference / profile / summary
    content     TEXT NOT NULL DEFAULT '',
    source      TEXT NOT NULL DEFAULT '',   -- 来源会话 id / manual / import
    pinned      INTEGER NOT NULL DEFAULT 0,
    hits        INTEGER NOT NULL DEFAULT 0,
    confidence  REAL NOT NULL DEFAULT 1.0,
    created     REAL NOT NULL DEFAULT 0,
    updated     REAL NOT NULL DEFAULT 0,
    last_used   REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_mem_user ON user_memories(user_id, kb_id);
CREATE INDEX IF NOT EXISTS idx_mem_kind ON user_memories(user_id, kind);

-- 产品化：HTTP API 调用流水。每个 HTTP 请求记一条（含 401/429/404/500），
-- 与 llm_calls.jsonl（只记模型调用）是两回事。按天清理由 api_usage.prune 负责。
CREATE TABLE IF NOT EXISTS api_call_logs (
    id          TEXT PRIMARY KEY,
    ts          TEXT NOT NULL DEFAULT '',
    epoch       REAL NOT NULL DEFAULT 0,
    method      TEXT NOT NULL DEFAULT '',
    path        TEXT NOT NULL DEFAULT '',       -- 原始路径
    endpoint    TEXT NOT NULL DEFAULT '',       -- 归一化模板，如 /documents/{id}
    status      INTEGER NOT NULL DEFAULT 0,
    latency_ms  INTEGER NOT NULL DEFAULT 0,
    ok          INTEGER NOT NULL DEFAULT 1,
    user_id     TEXT NOT NULL DEFAULT '',
    username    TEXT NOT NULL DEFAULT '',
    key_id      TEXT NOT NULL DEFAULT '',
    kb_id       TEXT NOT NULL DEFAULT '',
    ip          TEXT NOT NULL DEFAULT '',
    trace       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_apicall_ts ON api_call_logs(epoch);
CREATE INDEX IF NOT EXISTS idx_apicall_user ON api_call_logs(user_id, epoch);
CREATE INDEX IF NOT EXISTS idx_apicall_key ON api_call_logs(key_id, epoch);
CREATE INDEX IF NOT EXISTS idx_apicall_ep ON api_call_logs(endpoint, epoch);

-- 产品化：按用户的用量配额（0 = 不限）。实际用量从 llm_calls.jsonl +
-- api_call_logs 实时聚合，不另建 counters 表，避免双写不一致。
CREATE TABLE IF NOT EXISTS usage_quotas (
    user_id         TEXT PRIMARY KEY,
    requests_limit  INTEGER NOT NULL DEFAULT 0,
    tokens_limit    INTEGER NOT NULL DEFAULT 0,
    cost_limit      REAL NOT NULL DEFAULT 0,
    enabled         INTEGER NOT NULL DEFAULT 1,
    updated         REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS chunk_parents (
    id           TEXT PRIMARY KEY,          -- <document_id>_p<index>
    kb_id        TEXT NOT NULL DEFAULT '',
    document_id  TEXT NOT NULL DEFAULT '',
    parent_index INTEGER NOT NULL DEFAULT 0,
    title        TEXT NOT NULL DEFAULT '',
    section      TEXT NOT NULL DEFAULT '',
    section_path TEXT NOT NULL DEFAULT '',
    page         INTEGER NOT NULL DEFAULT 0,
    modality     TEXT NOT NULL DEFAULT '',
    chunks       INTEGER NOT NULL DEFAULT 0, -- 这个父块覆盖了几片子块
    chars        INTEGER NOT NULL DEFAULT 0,
    text         TEXT NOT NULL DEFAULT '',
    created      REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_parent_doc ON chunk_parents(kb_id, document_id);
"""

_TABLES = (
    "users",
    "sessions",
    "api_keys",
    "knowledge_bases",
    "settings",
    "jobs",
    "eval_runs",
    "document_versions",
    "chunk_parents",
    "knowledge_summaries",
    "kg_entities",
    "kg_relations",
    "user_memories",
    "api_call_logs",
    "usage_quotas",
)


class Database:
    """薄封装：sqlite3 与 psycopg 各一条路径，其余代码只认 query/execute。"""

    def __init__(self, url: str = "", path: Path | None = None) -> None:
        self._url = (url or "").strip()
        self._path = path or PLATFORM_DB
        self.backend = "postgres" if self._url else "sqlite"
        self._local = threading.local()
        self._write_lock = threading.RLock()
        self._schema_ready = False
        self._migrated = False

    # ---------------- 连接 ----------------

    def _connect(self):
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            if self.backend == "sqlite":
                return conn
            if not getattr(conn, "closed", False):
                return conn

        if self.backend == "postgres":
            try:
                import psycopg
                from psycopg.rows import dict_row
            except ImportError as exc:  # pragma: no cover - 取决于部署环境
                raise DatabaseError(
                    "配置了 DATABASE_URL 但没有安装 PostgreSQL 驱动。\n"
                    "安装：pip install 'psycopg[binary]>=3.1'"
                ) from exc
            try:
                conn = psycopg.connect(
                    self._url,
                    autocommit=True,
                    connect_timeout=max(1, int(DB_CONNECT_TIMEOUT)),
                    row_factory=dict_row,
                )
            except Exception as exc:
                raise DatabaseError(f"连接 PostgreSQL 失败：{exc}") from exc
        else:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self._path), timeout=15, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            # WAL 让「一个进程读、另一个进程写」不再互相阻塞
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA busy_timeout=5000")
            except sqlite3.Error:
                pass

        self._local.conn = conn
        return conn

    def _sql(self, sql: str) -> str:
        if self.backend == "postgres":
            return sql.replace("?", "%s")
        return sql

    def _rows(self, cursor) -> list[dict]:
        if self.backend == "postgres":
            return [dict(row) for row in cursor.fetchall()]
        return [dict(row) for row in cursor.fetchall()]

    # ---------------- 基础操作 ----------------

    def execute(self, sql: str, params: Iterable[Any] = ()) -> int:
        """执行写语句，返回受影响行数。"""
        statement = self._sql(sql)
        with self._write_lock:
            conn = self._connect()
            try:
                cursor = conn.execute(statement, tuple(params))
                if self.backend == "sqlite":
                    conn.commit()
                return int(cursor.rowcount if cursor.rowcount is not None else 0)
            except Exception as exc:
                if self.backend == "sqlite":
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        pass
                raise DatabaseError(f"执行 SQL 失败：{exc}\nSQL: {sql[:200]}") from exc

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        statement = self._sql(sql)
        try:
            conn = self._connect()
            cursor = conn.execute(statement, tuple(params))
            return self._rows(cursor)
        except DatabaseError:
            raise
        except Exception as exc:
            raise DatabaseError(f"查询失败：{exc}\nSQL: {sql[:200]}") from exc

    def one(self, sql: str, params: Iterable[Any] = ()) -> dict | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def scalar(self, sql: str, params: Iterable[Any] = (), default: Any = None) -> Any:
        row = self.one(sql, params)
        if not row:
            return default
        return next(iter(row.values()))

    def upsert(self, table: str, key: str, row: dict) -> None:
        """按主键插入或更新。显式列名，避免表结构变化时静默错位。"""
        if not row:
            return
        columns = list(row.keys())
        placeholders = ", ".join("?" for _ in columns)
        updates = ", ".join(f"{col} = excluded.{col}" for col in columns if col != key)
        if not updates:  # 只有主键一列时也得给出合法的 DO UPDATE
            updates = f"{key} = excluded.{key}"
        sql = (
            f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders})"
            f" ON CONFLICT ({key}) DO UPDATE SET {updates}"
        )
        self.execute(sql, [row[col] for col in columns])

    def delete(self, table: str, where: str, params: Iterable[Any] = ()) -> int:
        return self.execute(f"DELETE FROM {table} WHERE {where}", params)

    def clear(self, table: str) -> None:
        if table not in _TABLES:
            raise DatabaseError(f"不允许清空表 {table}")
        self.execute(f"DELETE FROM {table}")

    # ---------------- 设置（KV） ----------------

    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self.one("SELECT v FROM settings WHERE k = ?", (key,))
        if not row:
            return default
        try:
            return json.loads(row["v"])
        except (TypeError, ValueError):
            return default

    def set_setting(self, key: str, value: Any) -> None:
        self.upsert("settings", "k", {"k": key, "v": json.dumps(value, ensure_ascii=False)})

    # ---------------- 生命周期 ----------------

    def ensure_schema(self) -> None:
        if self._schema_ready:
            return
        with self._write_lock:
            if self._schema_ready:
                return
            conn = self._connect()
            statements = [item.strip() for item in _SCHEMA.split(";") if item.strip()]
            for statement in statements:
                try:
                    conn.execute(self._sql(statement))
                except Exception as exc:
                    raise DatabaseError(f"初始化表结构失败：{exc}\n{statement[:160]}") from exc
            if self.backend == "sqlite":
                conn.commit()
            # 版本化迁移：补列 + legacy 导入都在这里，失败抛 MigrationError（不再静默）。
            # migrate_legacy / _ensure_columns 保留为兼容薄封装，供老脚本直接调用。
            from src import migrations

            migrations.ensure_current(self)
            self._schema_ready = True
            self._migrated = True

    def ping(self) -> bool:
        try:
            self.query("SELECT 1 AS ok")
            return True
        except DatabaseError:
            return False

    def info(self) -> dict:
        if self.backend == "postgres":
            target = _mask_url(self._url)
        else:
            target = str(self._path)
        return {
            "backend": self.backend,
            "target": target,
            "label": "PostgreSQL" if self.backend == "postgres" else "SQLite",
            "ok": self.ping(),
        }

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._local.conn = None


def _mask_url(url: str) -> str:
    """日志 / 接口里不出现明文密码。"""
    if "@" not in url:
        return url
    head, tail = url.split("@", 1)
    if "://" in head:
        scheme, rest = head.split("://", 1)
        if ":" in rest:
            user = rest.split(":", 1)[0]
            head = f"{scheme}://{user}:***"
    return f"{head}@{tail}"


_DB: Database | None = None
_LOCK = threading.RLock()


def database() -> Database:
    global _DB
    if _DB is None:
        with _LOCK:
            if _DB is None:
                _DB = Database(DATABASE_URL, PLATFORM_DB)
                _DB.ensure_schema()
    return _DB


# ---------------------------- 便捷函数 ----------------------------


def query(sql: str, params: Iterable[Any] = ()) -> list[dict]:
    return database().query(sql, params)


def one(sql: str, params: Iterable[Any] = ()) -> dict | None:
    return database().one(sql, params)


def scalar(sql: str, params: Iterable[Any] = (), default: Any = None) -> Any:
    return database().scalar(sql, params, default)


def execute(sql: str, params: Iterable[Any] = ()) -> int:
    return database().execute(sql, params)


def upsert(table: str, key: str, row: dict) -> None:
    database().upsert(table, key, row)


def delete(table: str, where: str, params: Iterable[Any] = ()) -> int:
    return database().delete(table, where, params)


def get_setting(key: str, default: Any = None) -> Any:
    return database().get_setting(key, default)


def set_setting(key: str, value: Any) -> None:
    database().set_setting(key, value)


def info() -> dict:
    return database().info()


def reset(url: str = "", path: Path | None = None) -> Database:
    """测试 / 切换数据目录时重建连接。"""
    global _DB
    with _LOCK:
        if _DB is not None:
            _DB.close()
        _DB = Database(url, path)
        _DB.ensure_schema()
        return _DB


# ---------------------------- 历史数据迁移 ----------------------------


def _read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return default


def _ensure_columns(db: Database) -> dict:
    """兼容薄封装：实际实现已移入 `src.migrations.ensure_columns`（失败会抛错）。"""
    from src import migrations

    return migrations.ensure_columns(db)


def migrate_legacy(db: Database) -> dict:
    """兼容薄封装：legacy 导入已纳入 v1 迁移，实际实现在 `src.migrations`。

    直接调用时只跑 v1（幂等），不会重复导入（仍受 legacy_imported 标记保护）。
    """
    from src import migrations

    return migrations._up_001(db)


def _now_text() -> str:
    from datetime import datetime

    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
