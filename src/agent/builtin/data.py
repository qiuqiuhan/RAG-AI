"""数据类工具：受限 Python 执行、只读 SQL 查询。

两个都属于高风险，默认关闭，需要用户在「工具与权限」里显式打开并确认风险。

关于「受限」的诚实说明：
- Python 执行靠「静态黑名单 + 隔离子进程 + 超时 + 沙箱工作目录」降低风险，
  但它不是真正的安全沙箱（无法阻止所有逃逸手法）。所以默认关闭，
  且只建议在信任当前使用者的情况下打开。
- SQL 只允许单条 SELECT / WITH 语句，SQLite 用只读模式打开，
  写操作在解析阶段就会被拒绝，不依赖数据库权限。
"""

from __future__ import annotations

import re
import subprocess
import sys
import textwrap
import uuid

from src.agent.registry import register
from src.agent.types import RISK_EXECUTE, ToolContext, ToolResult
from src.config import (
    AGENT_SANDBOX,
    PYTHON_EXEC_ENABLED,
    PYTHON_EXEC_TIMEOUT,
    SQL_DATABASE_URL,
)

_DENY_PATTERNS = [
    r"\bsubprocess\b",
    r"\bos\.(system|popen|exec|execv|spawn\w*|remove|unlink|rmdir|rename|chmod|kill)\b",
    r"\bshutil\.(rmtree|move|copy)\b",
    r"\b(socket|ctypes|multiprocessing|pty|ftplib|telnetlib|smtplib|imaplib)\b",
    r"\bimportlib\b",
    r"\b__import__\b",
    r"\beval\s*\(\s*(open|compile|__import__)",
    r"open\s*\(\s*['\"](?:/|[A-Za-z]:[\\/])",
]


@register(
    name="python_exec",
    description=(
        "在沙箱目录里执行一段 Python 代码做数据处理或计算，返回 stdout。"
        "适合统计、解析、格式转换这类确定性任务。不能访问网络、不能调用系统命令。"
        "只有用户明确要求执行代码时才使用。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "完整的 Python 代码"},
            "timeout": {"type": "number", "description": "超时秒数，默认 20，最大 60"},
        },
        "required": ["code"],
    },
    risk=RISK_EXECUTE,
    category="数据",
    summary="在沙箱目录执行 Python（已装包可用，禁网络与系统调用）",
)
def python_exec(ctx: ToolContext, code: str, timeout: float | None = None) -> ToolResult:
    if not PYTHON_EXEC_ENABLED:
        return ToolResult.fail(
            "Python 执行插件未在服务端开启：请先在 .env 里设置 PYTHON_EXEC_ENABLED=true。"
            "这是双保险，避免误开权限就直接执行任意代码。"
        )

    for pattern in _DENY_PATTERNS:
        if re.search(pattern, code):
            return ToolResult.fail(
                "代码包含被禁止的写法（网络 / 系统命令 / 目录操作 / 动态导入），已拒绝执行。"
            )

    limit = min(float(timeout or PYTHON_EXEC_TIMEOUT), 60.0)
    AGENT_SANDBOX.mkdir(parents=True, exist_ok=True)
    script = AGENT_SANDBOX / f"run_{uuid.uuid4().hex[:8]}.py"
    script.write_text(textwrap.dedent(code), "utf-8")

    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(script)],
            cwd=str(AGENT_SANDBOX),
            capture_output=True,
            text=True,
            timeout=limit,
            env={"PYTHONIOENCODING": "utf-8", "PATH": ""},
        )
    except subprocess.TimeoutExpired:
        return ToolResult.fail(f"代码执行超过 {limit:.0f} 秒，已强制结束。")
    except Exception as exc:
        return ToolResult.fail(f"启动子进程失败：{exc}")
    finally:
        script.unlink(missing_ok=True)

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if proc.returncode != 0:
        return ToolResult.fail(
            f"代码执行失败（退出码 {proc.returncode}）：\n{(stderr or stdout)[:1500]}"
        )

    output = stdout[:6000] or "（代码执行成功，但没有输出）"
    return ToolResult(ok=True, content=f"执行结果：\n{output}", data={"stdout": stdout[:20000]})


# ---------------------------- SQL ----------------------------
_SQL_FORBIDDEN = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|grant|revoke|attach|pragma|vacuum)\b",
    re.IGNORECASE,
)


@register(
    name="sql_query",
    description=(
        "对配置好的数据库执行只读 SQL（仅支持单条 SELECT / WITH），返回结果表格。"
        "需要查业务数据（订单、客户、库存等）时调用；不确定表结构先调用 sql_schema。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "sql": {"type": "string", "description": "单条 SELECT 语句"},
            "limit": {"type": "integer", "description": "最多返回行数，默认 100"},
        },
        "required": ["sql"],
    },
    risk=RISK_EXECUTE,
    category="数据",
    summary="只读 SQL 查询（SQLite / MySQL / PostgreSQL）",
)
def sql_query(ctx: ToolContext, sql: str, limit: int | None = None) -> ToolResult:
    statement = _clean_sql(sql)
    if not statement:
        return ToolResult.fail("SQL 为空。")
    if ";" in statement.rstrip(";"):
        return ToolResult.fail("只允许执行单条 SQL，检测到多条语句。")
    if not re.match(r"^(select|with)\b", statement, re.IGNORECASE):
        return ToolResult.fail("只允许 SELECT / WITH 查询。")
    if _SQL_FORBIDDEN.search(statement):
        return ToolResult.fail("检测到写操作关键字，已拒绝执行（本工具只读）。")

    dsn = SQL_DATABASE_URL
    if not dsn:
        return ToolResult.fail(
            "还没有配置数据库：请在 .env 里设置 SQL_DATABASE_URL，"
            "例如 sqlite:///D:/data/demo.db 或 mysql://user:pass@host/db。"
        )

    rows, columns = _run_sql(dsn, statement, int(limit or 100))
    if not columns:
        return ToolResult(ok=True, content="查询成功，但结果为空。", data={"rows": 0})

    table = _render_table(columns, rows)
    return ToolResult(
        ok=True,
        content=f"查询返回 {len(rows)} 行：\n\n{table}",
        data={"rows": len(rows), "columns": columns},
    )


@register(
    name="sql_schema",
    description="列出数据库里的表与字段，用于在写查询前了解结构。",
    parameters={"type": "object", "properties": {}},
    risk=RISK_EXECUTE,
    category="数据",
    summary="列出数据库表结构",
)
def sql_schema(ctx: ToolContext) -> ToolResult:
    dsn = SQL_DATABASE_URL
    if not dsn:
        return ToolResult.fail("还没有配置数据库：请在 .env 里设置 SQL_DATABASE_URL。")

    if dsn.startswith("sqlite"):
        sql = (
            "SELECT name, sql FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
        rows, columns = _run_sql(dsn, sql, 200)
        if not rows:
            return ToolResult(ok=True, content="数据库里没有表。")
        lines = [f"表 {row[0]}：\n{(row[1] or '').strip()}" for row in rows]
        return ToolResult(ok=True, content="\n\n".join(lines), data={"tables": [r[0] for r in rows]})

    if dsn.startswith(("mysql", "postgres", "postgresql")):
        sql = "SELECT table_name, column_name, data_type FROM information_schema.columns ORDER BY table_name, ordinal_position"
        rows, columns = _run_sql(dsn, sql, 500)
        grouped: dict[str, list[str]] = {}
        for table, column, dtype in rows:
            grouped.setdefault(str(table), []).append(f"{column} {dtype}")
        lines = [f"表 {name}：{', '.join(cols)}" for name, cols in grouped.items()]
        return ToolResult(ok=True, content="\n".join(lines), data={"tables": list(grouped)})

    return ToolResult.fail("无法识别的 SQL_DATABASE_URL，应以 sqlite:///、mysql:// 或 postgresql:// 开头。")


def _clean_sql(sql: str) -> str:
    text = re.sub(r"/\*.*?\*/", " ", sql or "", flags=re.S)
    text = re.sub(r"--[^\n]*", " ", text)
    return text.strip()


def _run_sql(dsn: str, sql: str, limit: int) -> tuple[list[tuple], list[str]]:
    if dsn.startswith("sqlite"):
        import sqlite3

        path = dsn.split("///", 1)[-1] if "///" in dsn else dsn.split("//", 1)[-1]
        uri = f"file:{path}?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=10)
        try:
            cursor = connection.execute(sql)
            columns = [item[0] for item in cursor.description or []]
            return cursor.fetchmany(max(1, limit)), columns
        finally:
            connection.close()

    if dsn.startswith(("mysql", "mysql+pymysql")):
        try:
            import pymysql
        except ImportError as exc:
            raise RuntimeError("需要安装 pymysql：pip install pymysql") from exc
        from urllib.parse import urlparse

        parsed = urlparse(dsn.replace("mysql+pymysql", "mysql", 1))
        connection = pymysql.connect(
            host=parsed.hostname or "127.0.0.1",
            port=parsed.port or 3306,
            user=parsed.username or "",
            password=parsed.password or "",
            database=(parsed.path or "/").lstrip("/"),
            connect_timeout=8,
            read_timeout=20,
        )
        try:
            with connection.cursor() as cursor:
                cursor.execute(sql)
                columns = [item[0] for item in cursor.description or []]
                return list(cursor.fetchmany(max(1, limit))), columns
        finally:
            connection.close()

    if dsn.startswith(("postgres", "postgresql")):
        try:
            import psycopg2
        except ImportError as exc:
            raise RuntimeError("需要安装 psycopg2-binary：pip install psycopg2-binary") from exc

        connection = psycopg2.connect(dsn, connect_timeout=8)
        try:
            with connection.cursor() as cursor:
                cursor.execute(sql)
                columns = [item[0] for item in cursor.description or []]
                return list(cursor.fetchmany(max(1, limit))), columns
        finally:
            connection.close()

    raise RuntimeError("无法识别的 SQL_DATABASE_URL。")


def _render_table(columns: list[str], rows: list[tuple]) -> str:
    header = "| " + " | ".join(str(c) for c in columns) + " |"
    divider = "| " + " | ".join("---" for _ in columns) + " |"
    body = [
        "| " + " | ".join("" if cell is None else str(cell) for cell in row) + " |"
        for row in rows
    ]
    return "\n".join([header, divider, *body])
