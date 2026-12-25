"""数据库实时接入：只读 SQL 增量拉取，一行一篇文档。

**为什么是「拉」而不是「订阅 CDC」**：CDC 要改数据库配置、要开账号、要处理
binlog 权限，落地成本极高；而业务库通常已经有 `updated_at` 这类字段，
按水位增量轮询就够用，且对源库零侵入。

**安全边界（写死在代码里，不靠配置）**：

* 只允许 `SELECT` / `WITH` 开头的语句，出现任何写关键字（含 `SELECT ... INTO`、
  `EXEC`、`MERGE`、`BULK`）直接拒绝；
* 每种数据库都再加一层「引擎级」只读，不只靠正则：
  - SQLite：`mode=ro` 只读 URI，写都写不进去；
  - PostgreSQL：`set_session(readonly=True)`；
  - MySQL / MariaDB：`SET SESSION TRANSACTION READ ONLY`，写语句由服务端报错；
  - SQL Server：没有会话级只读，改成**永不提交** —— 所有语句跑在自动回滚的
    事务里，关连接时 rollback，即使绕过校验也留不下痕迹；
* 单次最多拉 `INTEGRATIONS_SYNC_MAX` 行，防止第一次同步把知识库灌爆。

支持驱动：`sqlite` / `postgres` / `mysql`（`mariadb`）/ `mssql`（SQL Server）。
连接串可以是 URL（`mysql://user:pass@host:3306/db`、
`mssql://user:pass@host:1433/db`），也可以是 ODBC 风格的分号串。

SQL 里可用两个占位符：`{watermark}`（上次水位）与 `{limit}`（本次条数）。
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from src.config import BASE_DIR, INTEGRATIONS_RECORD_CHARS, INTEGRATIONS_SYNC_MAX
from src.integrations import sink, store

# 写操作关键字。加 into 是为了挡住 SELECT ... INTO（MySQL 写文件、SQL Server 建表）；
# exec/merge/bulk/dbcc 是 SQL Server 的「看起来像查询其实能改库」的入口。
_WRITE_WORDS = re.compile(
    r"\b("
    r"insert|update|delete|drop|alter|create|truncate|grant|revoke|attach|detach"
    r"|pragma|vacuum|into|exec|execute|merge|bulk|dbcc|backup|restore|shutdown|kill"
    r"|openrowset|opendatasource|xp_cmdshell|waitfor|reconfigure|sp_configure"
    r"|replace\s+into"
    r")\b",
    re.IGNORECASE,
)
_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)

# 驱动别名 → 归一化名称
_DRIVER_ALIASES = {
    "sqlite": "sqlite",
    "sqlite3": "sqlite",
    "postgres": "postgres",
    "postgresql": "postgres",
    "psql": "postgres",
    "mysql": "mysql",
    "mariadb": "mysql",
    "mssql": "mssql",
    "sqlserver": "mssql",
    "sql_server": "mssql",
    "microsoftsqlserver": "mssql",
}
DRIVERS = ("sqlite", "postgres", "mysql", "mssql")

# MSSQL 默认用微软官方 ODBC 驱动 18；没装就退回 17 / 13 / SQL Server 原生驱动
_MSSQL_DRIVERS = (
    "ODBC Driver 18 for SQL Server",
    "ODBC Driver 17 for SQL Server",
    "ODBC Driver 13 for SQL Server",
    "SQL Server Native Client 11.0",
)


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


# ------------------------------- 连接串解析 -------------------------------


def _driver(cfg: dict) -> str:
    """归一化驱动名；不认识的原样返回，由 _connect 给出「可选哪些」的提示。"""
    raw = str(cfg.get("driver") or "sqlite").strip().lower()
    return _DRIVER_ALIASES.get(raw, raw)


def _dsn(cfg: dict) -> str:
    return store.secret("database", "dsn") or str(cfg.get("dsn") or "")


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


def parse_dsn(dsn: str) -> dict:
    """连接串 → 参数字典，三种写法都认：

    * URL：`mysql://user:pass@host:3306/db?charset=utf8mb4`
    * 分号串：`host=10.0.0.5;port=3306;user=ro;password=***;database=crm`
    * 裸主机名：`10.0.0.5`（端口/账号走默认值）
    """
    text = str(dsn or "").strip()
    if not text:
        raise ValueError("未配置数据库连接串（建议放环境变量 INTEGRATIONS_DB_DSN）")

    if "://" in text:
        parsed = urlparse(text)
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        parts = {
            "host": parsed.hostname or "",
            "port": parsed.port,
            "user": unquote(parsed.username or ""),
            "password": unquote(parsed.password or ""),
            "database": (parsed.path or "").lstrip("/"),
            "driver": query.get("driver") or query.get("odbc_driver") or "",
            "options": {k: v for k, v in query.items()
                        if k not in {"driver", "odbc_driver"}},
        }
        return parts

    if "=" in text:
        parts = {"options": {}}
        for chunk in text.split(";"):
            if "=" not in chunk:
                continue
            key, _, value = chunk.partition("=")
            key = key.strip().lower()
            value = value.strip().strip("{}")
            if key in {"server", "host", "hostname", "address", "data source"}:
                # SQL Server 允许 SERVER=host,port 的写法
                host, _, port = value.partition(",")
                parts["host"] = host.strip()
                if port.strip().isdigit():
                    parts["port"] = int(port.strip())
            elif key in {"port"}:
                parts["port"] = int(value) if value.isdigit() else None
            elif key in {"user", "uid", "username", "user id"}:
                parts["user"] = value
            elif key in {"password", "pwd"}:
                parts["password"] = value
            elif key in {"database", "db", "dbname", "initial catalog"}:
                parts["database"] = value
            elif key == "driver":
                parts["driver"] = value
            else:
                parts["options"][key] = value
        return parts

    return {"host": text, "options": {}}


# ------------------------------- 连接 -------------------------------


def _connect(cfg: dict):
    driver = _driver(cfg)
    dsn = _dsn(cfg)
    if not dsn:
        raise ValueError("未配置数据库连接串（建议放环境变量 INTEGRATIONS_DB_DSN）")

    if driver == "sqlite":
        path = _sqlite_path(dsn)
        # mode=ro：连接层面就只读，不依赖 SQL 校验
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        return conn

    if driver == "postgres":
        try:
            import psycopg2  # type: ignore
        except ImportError as exc:
            raise RuntimeError("PostgreSQL 需要 psycopg2：pip install psycopg2-binary") from exc
        conn = psycopg2.connect(dsn)
        conn.set_session(readonly=True, autocommit=True)
        return conn

    if driver == "mysql":
        try:
            import pymysql  # type: ignore
        except ImportError as exc:
            raise RuntimeError("MySQL 需要 pymysql：pip install pymysql") from exc
        parts = parse_dsn(dsn)
        options = dict(parts.get("options") or {})
        options.setdefault("charset", "utf8mb4")
        # 连不上时别把同步任务吊死：10 秒内拿不到连接就报错
        options.setdefault("connect_timeout", 10)
        # autocommit 打开：read only 是「后续事务」的属性，逐条自动提交才能真正生效
        conn = pymysql.connect(
            host=parts.get("host") or "127.0.0.1",
            port=int(parts.get("port") or 3306),
            user=parts.get("user") or "",
            password=parts.get("password") or "",
            database=parts.get("database") or None,
            autocommit=True,
            **options,
        )
        _mysql_readonly(conn)
        return conn

    if driver == "mssql":
        return _connect_mssql(dsn)

    raise ValueError(
        f"不支持的驱动：{driver}（可选 {' / '.join(DRIVERS)}）"
    )


def _mysql_readonly(conn) -> None:
    """MySQL / MariaDB：会话级只读。服务端会直接拒绝写语句，不靠正则。

    极老的版本（5.6 及以前）没有这个属性，此时退回「只靠 SQL 关键字校验」，
    并把结果记在连接上，状态接口能看出来当前不是硬只读。
    """
    cursor = None
    try:
        cursor = conn.cursor()
        cursor.execute("SET SESSION TRANSACTION READ ONLY")
        setattr(conn, "myrag_readonly", True)
    except Exception:
        setattr(conn, "myrag_readonly", False)
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                pass


def _connect_mssql(dsn: str):
    """SQL Server：优先 pyodbc（要装 ODBC 驱动），没装退回 pymssql。

    只读策略不是「设置只读」——SQL Server 没这个开关——而是**永不提交**：
    autocommit=False，查询跑在隐式事务里，关连接前 rollback，写操作不会落地。
    """
    text = str(dsn or "").strip()
    if not text:
        raise ValueError("未配置 SQL Server 连接串")

    try:
        import pyodbc  # type: ignore
    except ImportError:
        pyodbc = None

    if pyodbc is not None:
        conn = pyodbc.connect(_mssql_odbc_string(text), autocommit=False, timeout=10)
        setattr(conn, "myrag_readonly", True)  # 靠 rollback 兜底
        return conn

    try:
        import pymssql  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "SQL Server 需要 pyodbc（推荐，另需安装 Microsoft ODBC Driver 18）"
            "或 pymssql：pip install pyodbc / pip install pymssql"
        ) from exc

    parts = parse_dsn(text)
    conn = pymssql.connect(
        server=parts.get("host") or "127.0.0.1",
        port=str(parts.get("port") or 1433),
        user=parts.get("user") or "",
        password=parts.get("password") or "",
        database=parts.get("database") or None,
        autocommit=False,
        login_timeout=10,
    )
    setattr(conn, "myrag_readonly", True)
    return conn


def _mssql_odbc_string(dsn: str) -> str:
    """把各种写法补齐成 pyodbc 能吃的 ODBC 连接串。"""
    upper = dsn.upper()
    if "DRIVER=" in upper:
        return dsn  # 用户已经给了完整串，原样用

    parts = parse_dsn(dsn)
    driver_name = str(parts.get("driver") or "").strip() or _MSSQL_DRIVERS[0]
    server = str(parts.get("host") or "").strip()
    if not server:
        raise ValueError("SQL Server 连接串里缺少 SERVER / host")

    segments = [f"DRIVER={{{driver_name}}}", f"SERVER={server}"]
    if parts.get("port"):
        segments[-1] = f"SERVER={server},{parts['port']}"
        if str(parts.get("port")) == "1433":
            segments[-1] = f"SERVER={server}"  # 默认端口不必显式写
    if parts.get("database"):
        segments.append(f"DATABASE={parts['database']}")
    if parts.get("user"):
        segments.append(f"UID={parts['user']}")
    if parts.get("password"):
        segments.append(f"PWD={parts['password']}")
    options = dict(parts.get("options") or {})
    # 自签证书的默认行为因驱动版本而异，显式打开避免「连上了但报证书错」
    options.setdefault("trustservercertificate", "yes")
    options.setdefault("encrypt", "no")
    for key, value in options.items():
        segments.append(f"{key.replace('_', ' ')}={value}")
    return ";".join(segments) + ";"


def _close(conn, driver: str) -> None:
    """关连接。SQL Server 在这里显式 rollback：任何写操作都不会落地。"""
    if conn is None:
        return
    if driver == "mssql":
        try:
            conn.rollback()
        except Exception:
            pass
    try:
        conn.close()
    except Exception:
        pass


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
    driver = _driver(cfg)
    conn = None
    try:
        sql = _assert_readonly(_render(str(cfg.get("query") or ""), cfg, store.read_state()))
        conn = _connect(cfg)
        rows = _rows(conn, sql, driver)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        _close(conn, driver)
    return {
        "ok": True,
        "driver": driver,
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
    driver = _driver(cfg)
    state = store.read_state()
    conn = None
    try:
        sql = _assert_readonly(_render(str(cfg.get("query") or ""), cfg, state))
        conn = _connect(cfg)
        rows = _rows(conn, sql, driver)
    except Exception as exc:
        store.mark_run("database", ok=False, detail=str(exc))
        store.log_event("db_sync", ok=False, detail=f"{type(exc).__name__}: {exc}")
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        _close(conn, driver)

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
        "driver": driver,
        "sql": sql,
        "rows": len(rows),
        "applied": applied,
        "failed": failed,
        "watermark": latest,
    }


def status() -> dict:
    cfg = store.section("database")
    state = store.state_of("database")
    driver = _driver(cfg)
    return {
        "name": store.CATALOG["database"]["name"],
        "configured": store.configured("database"),
        "driver": driver,
        "drivers": list(DRIVERS),
        "dsn_hint": store.mask(store.secret("database", "dsn")),
        "records": INTEGRATIONS_RECORD_CHARS,
        "state": state,
        "recent": store.events(limit=3, kind="db_sync"),
    }