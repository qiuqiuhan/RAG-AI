"""系统日志查看：读取 logging_setup 写的 4 类日志文件，支持轮转历史、级别筛选与关键字搜索。

日志写入在 src/logging_setup.py，本模块只负责「读回来给人看」，两者解耦：
- 4 类文件：app / error / query / llm
- 每类含当前文件 + 轮转历史（app.log.1 / .2 ...），按时间从新到旧
- 单行格式：`%(asctime)s %(levelname)-7s [%(name)s] %(message)s`
"""

from __future__ import annotations

import re

from src import logging_setup
from src.config import LOG_VIEW_MAX_LINES

_LINE_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+"
    r"(?P<level>DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+"
    r"\[(?P<logger>[^\]]+)\]\s*(?P<message>.*)$"
)
_LEVEL_RANK = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}
_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def files() -> dict:
    """每类日志的当前文件与轮转历史，含大小与行数信息（给界面下拉用）。"""
    result = {}
    for name in ("app", "error", "query", "llm"):
        current = logging_setup.paths().get(name, "")
        members = logging_setup.rotate_files(name)
        result[name] = {
            "current": current,
            "members": [str(path) for path, _ in members],
            "count": len(members),
            "bytes": sum(size for _, size in members),
        }
    return result


def read(
    log: str = "app",
    *,
    level: str = "",
    keyword: str = "",
    limit: int = 0,
    include_rotated: bool = True,
) -> list[dict]:
    """读取日志行，新的在前。

    log: app/error/query/llm；level: 最低级别；keyword: 大小写不敏感子串；
    limit: 最多返回行数（0 用配置默认值）；include_rotated: 是否含轮转历史。
    """
    if log not in ("app", "error", "query", "llm"):
        raise ValueError(f"未知日志文件 {log}")
    max_lines = int(limit or LOG_VIEW_MAX_LINES)
    min_rank = _LEVEL_RANK.get(str(level).upper(), 0)
    needle = (keyword or "").lower()
    members = logging_setup.rotate_files(log) if include_rotated else [
        (logging_setup.paths()[log], 0)
    ]

    # 从最新文件往旧文件读，每个文件内部从末尾往前，凑够 limit 就停
    out: list[dict] = []
    for path, _ in members:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except (OSError, UnicodeError):
            continue
        entries = _group(lines)
        matched = []
        for parsed in reversed(entries):
            if min_rank and parsed["rank"] < min_rank:
                continue
            if needle and needle not in parsed["message"].lower():
                continue
            matched.append(parsed)
            if len(matched) >= max_lines:
                break
        out.extend(matched)
        if len(out) >= max_lines:
            break
    return out[:max_lines]


def _group(lines: list[str]) -> list[dict]:
    """把多行异常栈归到它前面那条日志里，筛选级别时不会只剩一行报错。"""
    entries: list[dict] = []
    for line in lines:
        parsed = _parse(line)
        if parsed["ts"]:
            entries.append(parsed)
        elif entries:
            entries[-1]["raw"] += "\n" + line
            entries[-1]["message"] += "\n" + line
        else:
            entries.append(parsed)
    return entries


def _parse(line: str) -> dict:
    match = _LINE_RE.match(line)
    if match:
        level = match.group("level")
        return {
            "ts": match.group("ts"),
            "level": level,
            "rank": _LEVEL_RANK.get(level, 20),
            "logger": match.group("logger"),
            "message": match.group("message"),
            "raw": line,
        }
    # 续行（多行异常栈）归到 UNKNOWN，仍可搜关键字
    return {
        "ts": "",
        "level": "",
        "rank": 0,
        "logger": "",
        "message": line,
        "raw": line,
    }


def search(keyword: str, *, limit: int = 0, logs: tuple[str, ...] = ("app", "error")) -> list[dict]:
    """跨多个日志文件搜关键字，结果按时间倒序（近似：按文件顺序）。"""
    out = []
    for name in logs:
        out.extend(read(name, keyword=keyword, limit=limit or LOG_VIEW_MAX_LINES))
    out.sort(key=lambda item: item.get("ts", ""), reverse=True)
    return out[: int(limit or LOG_VIEW_MAX_LINES)]


def level_summary(log: str = "app") -> dict:
    """各类别按级别的计数（当前 + 轮转全量），给监控面板的红点提示。"""
    counts = {level: 0 for level in _LEVELS}
    for path, _ in logging_setup.rotate_files(log):
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except (OSError, UnicodeError):
            continue
        for line in lines:
            match = _LINE_RE.match(line)
            if match:
                counts[match.group("level")] = counts.get(match.group("level"), 0) + 1
    return counts
