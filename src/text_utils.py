"""文本清洗与 Markdown 表格构造的唯一实现。

为什么单独成文件：竖线转义、空白压缩、Markdown 表格拼装这些逻辑原先散落在
document_loader（解析期表格）、ocr（扫描件版面还原）、chunker（切片期大表切分）、
decisions/analytics 与 decisions/crosskb（报告渲染）五处，各自的转义规则不一样 ——
有的漏转义竖线导致表格结构被撑坏，有的截断宽度不一致导致同一张表两种长相。
凡是「把文字塞进 Markdown 表格」或「把空白压成一行」的地方，都调用这里。

约定：
  * `md_cell` 只做无损清洗（转义 + 换行归一），不截断 —— 截断是显示层的事；
  * `grid_markdown` 保证转义、列宽补齐、分隔线三件事只在一处实现；
  * `split_markdown_table` 处理「大表按行切 + 每块重复表头」，是检索质量的硬要求。
"""

from __future__ import annotations

import re

_WS_RE = re.compile(r"\s+")


def squash_ws(value, limit: int | None = None) -> str:
    """把任意值压成单行的紧凑文本（空白归一 + 去首尾）。

    limit 由调用方按用途给：结构标题 60、表格单元格 200、报告单元格 40 ——
    截断长度是策略不是机制，所以留成参数而不是写死在这里。
    """
    text = _WS_RE.sub(" ", str(value if value is not None else "")).strip()
    return text[:limit] if limit else text


def md_cell(value, limit: int | None = None) -> str:
    """Markdown 表格单元格：转义竖线、换行归一，可选截断。

    竖线不转义会把一格拆成两列，是整个表格链路最常见的渲染 bug。
    """
    text = squash_ws(value).replace("|", "\\|")
    return text[:limit] if limit else text


def grid_markdown(rows: list[list], cell_limit: int | None = None) -> str:
    """二维数组 → Markdown 表格。至少两列两行才认为有结构，否则返回空串。

    列宽不齐时按最长行补齐（Excel 合并单元格右侧常缺格）。
    """
    clean = [[md_cell(cell, cell_limit) for cell in row] for row in rows if row]
    clean = [row for row in clean if any(row)]
    if len(clean) < 2 or max(len(row) for row in clean) < 2:
        return ""

    width = max(len(row) for row in clean)
    clean = [row + [""] * (width - len(row)) for row in clean]
    lines = ["| " + " | ".join(clean[0]) + " |"]
    lines.append("| " + " | ".join("---" for _ in range(width)) + " |")
    lines.extend("| " + " | ".join(row) + " |" for row in clean[1:])
    return "\n".join(lines)


def split_markdown_table(text: str, chunk_size: int) -> list[str]:
    """大表按行切，每块重复表头（表头 = 前两行：列名 + 分隔行）。

    表格压成一行文字后「第 3 行第 2 列」就再也找不回来了，所以超长表必须
    按行切且每块带表头；少于四行（只有表头没数据或结构不明）时退化为定长切分。
    """
    if len(text) <= chunk_size:
        return [text]

    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) < 4:
        return [text[i:i + chunk_size] for i in range(0, len(text), chunk_size)]

    header = lines[:2]
    body = lines[2:]
    header_len = sum(len(line) + 1 for line in header)

    pieces: list[str] = []
    current: list[str] = []
    current_len = header_len
    for line in body:
        if current and current_len + len(line) + 1 > chunk_size:
            pieces.append("\n".join(header + current))
            current, current_len = [], header_len
        current.append(line)
        current_len += len(line) + 1
    if current:
        pieces.append("\n".join(header + current))
    return [piece for piece in pieces if piece.strip()]
