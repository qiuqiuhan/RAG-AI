"""HTML → 纯文本（保留标题层级、列表、表格行的意思）。

为什么自己写不引三方库：Confluence / 内部 Wiki 的页面结构就那几种标签，
标准库 `html.parser` 足够；项目里也不该为一个转换再拉一个依赖进来。

转换规则刻意保守 —— **宁可少一点格式，也不要吐出满屏尖括号**：
标题变 `#`，列表变 `- `，表格单元格用 ` | ` 连，段落换行，其余标签直接剥掉
（Confluence 的 `<ac:...>` 宏标签自然就被忽略了）。
"""

from __future__ import annotations

import re
from html.parser import HTMLParser

_BLOCK_TAGS = {"p", "div", "section", "article", "header", "footer", "blockquote", "tr", "table", "ul", "ol", "pre"}
_SKIP_TAGS = {"script", "style", "noscript", "svg"}
_HEADINGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lines: list[str] = []
        self.buffer: list[str] = []
        self.skip_depth = 0
        self.pre_depth = 0
        self.heading = 0
        self.list_depth = 0
        self.cell: list[str] = []

    # ------------------------------ 工具 ------------------------------

    def _flush(self) -> None:
        text = re.sub(r"[ \t\u00a0]+", " ", "".join(self.buffer)).strip()
        self.buffer = []
        if not text:
            return
        if self.heading:
            self.lines.append("#" * self.heading + " " + text)
            return
        if self.list_depth:
            self.lines.append("  " * (self.list_depth - 1) + "- " + text)
            return
        self.lines.append(text)

    def _flush_row(self) -> None:
        if not self.cell:
            return
        cells = [re.sub(r"\s+", " ", item).strip() for item in self.cell]
        self.cell = []
        if any(cells):
            self.lines.append(" | ".join(cells))

    # ------------------------------ 事件 ------------------------------

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        if tag in _SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return

        if tag in _HEADINGS:
            self._flush()
            self.heading = _HEADINGS[tag]
        elif tag in ("ul", "ol"):
            self._flush()
            self.list_depth += 1
        elif tag == "li":
            self._flush()
        elif tag == "br":
            self._flush()
        elif tag == "pre":
            self._flush()
            self.pre_depth += 1
            self.lines.append("```")
        elif tag in ("td", "th"):
            self._flush()
            self.cell.append("")
        elif tag == "tr":
            self._flush()
        elif tag in _BLOCK_TAGS:
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _SKIP_TAGS:
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if self.skip_depth:
            return

        if tag in _HEADINGS:
            self._flush()
            self.heading = 0
        elif tag in ("ul", "ol"):
            self._flush()
            self.list_depth = max(0, self.list_depth - 1)
        elif tag == "li":
            self._flush()
        elif tag == "pre":
            self._flush()
            self.pre_depth = max(0, self.pre_depth - 1)
            self.lines.append("```")
        elif tag in ("td", "th"):
            text = re.sub(r"[ \t\u00a0]+", " ", "".join(self.buffer)).strip()
            self.buffer = []
            if self.cell:
                self.cell[-1] = text
            else:
                self.cell.append(text)
        elif tag == "tr":
            self._flush_row()
        elif tag == "table":
            self._flush_row()
            self.lines.append("")
        elif tag in _BLOCK_TAGS:
            self._flush()

    def handle_data(self, data: str) -> None:
        if self.skip_depth or not data:
            return
        if self.pre_depth:
            self.buffer.append(data)
        else:
            self.buffer.append(re.sub(r"\s+", " ", data))

    def result(self) -> str:
        self._flush()
        self._flush_row()

        # 收尾整理：压缩连续空行、去掉首尾空白
        text = "\n".join(line.rstrip() for line in self.lines)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()


def html_to_text(html: str) -> str:
    """HTML 片段 → 纯文本。解析失败时退回「粗暴剥标签」，绝不抛。"""
    raw = str(html or "")
    if not raw.strip():
        return ""
    parser = _TextExtractor()
    try:
        parser.feed(raw)
        parser.close()
        text = parser.result()
    except Exception:
        text = ""
    if not text:
        text = re.sub(r"<[^>]+>", " ", raw)
        text = re.sub(r"\s+", " ", text).strip()
    return text