"""Apple 风格动效层：唯一入口 ``inject()``。

动效本体在 ``assets/motion/apple-motion.css``，这里只负责把它注入页面。
这样做的好处：

* 曲线/时长/位移/模糊桥只有一处定义，改 token 就全站生效；
* CSS 文件可以直接拷到 React / Vue / 静态页里复用（文件末尾附了
  View Transitions 的成对进出场写法）；
* Streamlit 每次 rerun 都会重跑脚本，``st.html`` 只吐一个 ``<style>``，
  开销可以忽略；读文件走 lru_cache，不会反复落盘。

用法（在 app.py 注入完 CUSTOM_CSS 之后调用一次）::

    from src import ui_motion
    ui_motion.inject()

新增视图想挂动效时，最省事的做法是沿用项目既有约定：
给 ``st.container(key="workspace_view_xxx")``，选择器
``div[class*="st-key-workspace_view_"]`` 会自动带上进入动画。
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

import streamlit as st

_CSS_PATH = Path(__file__).resolve().parent.parent / "assets" / "motion" / "apple-motion.css"

# st.html 把内容当 HTML 解析：CSS 注释里出现「尖括号 + 标签名」时，
# 整段 <style> 会被丢弃，页面静默退回无动效（踩过一次，排查了很久）。
# 这里只在注释内做替换，不去碰选择器里的 > 组合符。
_COMMENT = re.compile(r"/\*.*?\*/", re.S)


def _escape_comment_tags(css: str) -> str:
    def repl(m: re.Match) -> str:
        return m.group(0).replace("<", "\uff1c").replace(">", "\uff1e")

    return _COMMENT.sub(repl, css)


@lru_cache(maxsize=8)
def _read_css(path: str, mtime: float) -> str:
    """按 mtime 缓存：改完 CSS 刷新页面就能看到，不用重启 Streamlit。"""
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError:
        return ""
    return _escape_comment_tags(raw)


def motion_css() -> str:
    """读取动效层 CSS；文件缺失时返回空串，界面降级为无动画而不是报错。"""
    try:
        stat = _CSS_PATH.stat()
    except OSError:
        return ""
    return _read_css(str(_CSS_PATH), stat.st_mtime)


def inject() -> None:
    """把动效层注入当前页面（幂等，可每轮调用）。"""
    css = motion_css()
    if css:
        st.html(f"<style>\n{css}\n</style>")


def enter_class(kind: str = "up", blur: bool = True) -> str:
    """给自写 HTML 片段用的类名拼装，避免各处手写类名写错。

    kind: up / right / left / fade
    blur: 是否叠模糊桥（大块视图 True，小徽标/密集列表 False）
    """
    kind = (kind or "up").strip().lower()
    if kind == "fade":
        return "am-crossfade-in"
    classes = f"am-enter-{kind}" if kind in ("up", "right", "left") else "am-enter-up"
    return classes if blur else f"{classes} am-no-blur"
