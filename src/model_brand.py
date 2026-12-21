"""模型身份：当前接的是哪个大模型，界面上的 AI 头像就用它自己的 logo。

logo 以 base64 内联到一小段 CSS 里，只注入一次；没有对应 logo 时退化成星号占位。
"""

from __future__ import annotations

import base64
import functools
import pathlib

from src.config import LLM_MODEL

ASSET_DIR = pathlib.Path(__file__).resolve().parent.parent / "assets" / "model"

# 关键词 -> (展示名, logo 文件名)
_BRANDS: tuple[tuple[str, str, str], ...] = (
    ("deepseek", "DeepSeek", "deepseek_128.png"),
)


@functools.lru_cache(maxsize=1)
def _resolve() -> tuple[str, pathlib.Path | None]:
    model = (LLM_MODEL or "").strip()
    low = model.lower()
    for keyword, name, filename in _BRANDS:
        if keyword in low:
            path = ASSET_DIR / filename
            if path.exists():
                return name, path
    return (model or "AI", None)


def label() -> str:
    """模型的展示名，例如 DeepSeek。"""
    return _resolve()[0]


def has_logo() -> bool:
    return _resolve()[1] is not None


def avatar_class() -> str:
    """头像元素要附加的类名，有 logo 时返回 " logo"，否则空串。"""
    return " logo" if has_logo() else ""


@functools.lru_cache(maxsize=1)
def data_uri() -> str:
    path = _resolve()[1]
    if path is None:
        return ""
    return "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def style() -> str:
    """把模型 logo 接到 AI 头像上（圆内居中，白底）。"""
    uri = data_uri()
    if not uri:
        return ""
    return (
        "<style>"
        f":root{{--model-logo:url('{uri}');}}"
        ".ava.bot.logo{"
        "background-color:#FFFFFF;border-color:#E7EAEE;color:transparent;"
        "background-image:var(--model-logo);"
        "background-size:19px 19px;background-position:center;background-repeat:no-repeat;"
        "}"
        ".chat-ava.logo{"
        "border:1px solid #E7EAEE;color:transparent;"
        "background-color:#FFFFFF;background-image:var(--model-logo);"
        "background-size:20px 20px;background-position:center;background-repeat:no-repeat;"
        "}"
        "</style>"
    )
