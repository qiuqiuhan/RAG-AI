"""终端输出小工具：UTF-8、ANSI 颜色，供 cli.py 与 app_window.py 共用。"""

from __future__ import annotations

import os
import sys

_USE_COLOR = True


def set_color(enabled: bool) -> None:
    global _USE_COLOR
    _USE_COLOR = enabled


def setup_console() -> None:
    """让中文在 Windows 终端里正确显示，并启用 ANSI 颜色。

    注意：不能无脑把 stdout 改成 UTF-8。中文 Windows 的控制台是 GBK，
    强行输出 UTF-8 会让用户看到一屏乱码。只有当前编码根本表示不了中文时
    （ascii / latin-1），才退回 UTF-8。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            encoding = getattr(stream, "encoding", "") or ""
            normalized = encoding.lower().replace("-", "").replace("_", "")
            if normalized in ("", "ascii", "latin1", "cp1252"):
                stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
            else:
                # 保持原编码（GBK / UTF-8 都能正确显示中文），只补上容错和行缓冲
                stream.reconfigure(errors="replace", line_buffering=True)
        except Exception:
            pass

    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            # 打开 ANSI 转义序列支持（Windows 10+）
            kernel32.SetConsoleMode(kernel32.GetStdHandle(-11), 7)
        except Exception:
            pass

    if not sys.stdout.isatty():
        set_color(False)


def paint(text: str, code: str) -> str:
    if not _USE_COLOR:
        return text
    return f"\033[{code}m{text}\033[0m"


def dim(text: str) -> str:
    return paint(text, "2")


def bold(text: str) -> str:
    return paint(text, "1")


def green(text: str) -> str:
    return paint(text, "32")


def yellow(text: str) -> str:
    return paint(text, "33")


def red(text: str) -> str:
    return paint(text, "31")


def cyan(text: str) -> str:
    return paint(text, "36")


def hr(width: int = 68) -> str:
    return dim("─" * width)
