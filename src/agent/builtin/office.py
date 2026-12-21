"""文档产出类工具：Excel / Word / PDF。

三者都写到 data/exports 下，文件名经过清洗（去掉路径分隔符与控制字符），
返回值里的 artifact 会被界面渲染成下载按钮。

Markdown 解析是共享的：标题、列表、表格、段落够用了，
不引入额外的 markdown 渲染库，避免又多一个依赖。
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from src.agent.registry import register
from src.agent.types import RISK_WRITE, ToolContext, ToolResult
from src.config import EXPORT_DIR

_BAD_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def safe_filename(name: str, suffix: str) -> str:
    stem = _BAD_CHARS.sub("_", (name or "").strip()) or "导出"
    for tail in (suffix, suffix.lstrip(".")):
        if stem.lower().endswith(tail.lower()):
            stem = stem[: -len(tail)]
    stem = stem.strip(" ._") or "导出"
    return f"{stem[:60]}{suffix}"


def _unique(path: Path) -> Path:
    """同名文件不覆盖，追加时间后缀。"""
    if not path.exists():
        return path
    stamp = datetime.now().strftime("%H%M%S")
    return path.with_name(f"{path.stem}_{stamp}{path.suffix}")


def _artifact(path: Path) -> dict:
    return {
        "name": path.name,
        "path": str(path),
        "kind": path.suffix.lstrip(".").lower(),
        "size": path.stat().st_size if path.exists() else 0,
    }


# ---------------------------- Markdown ----------------------------
def parse_markdown(text: str) -> list[dict]:
    blocks: list[dict] = []
    lines = (text or "").replace("\r\n", "\n").split("\n")
    i = 0
    while i < len(lines):
        raw = lines[i]
        line = raw.strip()
        if not line:
            i += 1
            continue

        if line.startswith("|") and line.count("|") >= 2:
            rows, i = _read_table(lines, i)
            if rows:
                blocks.append({"type": "table", "rows": rows})
            continue

        heading = re.match(r"^(#{1,4})\s+(.*)$", line)
        if heading:
            blocks.append(
                {"type": "heading", "level": len(heading.group(1)), "text": heading.group(2).strip()}
            )
            i += 1
            continue

        bullet = re.match(r"^[-*+]\s+(.*)$", line)
        if bullet:
            blocks.append({"type": "bullet", "text": bullet.group(1).strip()})
            i += 1
            continue

        ordered = re.match(r"^\d+[.)]\s+(.*)$", line)
        if ordered:
            blocks.append({"type": "ordered", "text": ordered.group(1).strip()})
            i += 1
            continue

        if line.startswith(">"):
            blocks.append({"type": "quote", "text": line.lstrip("> ").strip()})
            i += 1
            continue

        blocks.append({"type": "paragraph", "text": line})
        i += 1
    return blocks


def _read_table(lines: list[str], start: int) -> tuple[list[list[str]], int]:
    rows: list[list[str]] = []
    i = start
    while i < len(lines) and lines[i].strip().startswith("|"):
        cells = [cell.strip() for cell in lines[i].strip().strip("|").split("|")]
        if not all(re.fullmatch(r":?-{2,}:?", cell or "") for cell in cells):
            rows.append(cells)
        i += 1
    return rows, i


def _strip_markup(text: str) -> str:
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"\*([^*]+)\*", r"\1", text)
    return text.strip()


def _first_table(markdown: str) -> tuple[list[str], list[list[str]]]:
    for block in parse_markdown(markdown):
        if block["type"] == "table" and block["rows"]:
            rows = [[_strip_markup(cell) for cell in row] for row in block["rows"]]
            width = max(len(row) for row in rows)
            rows = [row + [""] * (width - len(row)) for row in rows]
            return rows[0], rows[1:]
    return [], []


# ---------------------------- Excel ----------------------------
@register(
    name="excel_write",
    description=(
        "把结构化数据写成 .xlsx 文件并返回下载链接。"
        "需要输出表格（清单、对比、抽取结果）时调用。"
        "可以直接给 headers + rows，也可以给一段 Markdown 表格由工具自动识别。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "filename": {"type": "string", "description": "文件名，不含扩展名，例如「报销制度对比」"},
            "sheet_name": {"type": "string", "description": "工作表名，默认 Sheet1"},
            "headers": {"type": "array", "items": {"type": "string"}, "description": "表头"},
            "rows": {
                "type": "array",
                "items": {"type": "array"},
                "description": "数据行，每行是字符串/数字数组，长度与表头一致",
            },
            "markdown": {
                "type": "string",
                "description": "可选：Markdown 内容，工具会自动取第一个表格。给了它就可以不给 rows",
            },
        },
        "required": ["filename"],
    },
    risk=RISK_WRITE,
    category="文档产出",
    summary="生成 Excel 文件（表头 + 数据行，或 Markdown 表格）",
    produces_artifact=True,
)
def excel_write(
    ctx: ToolContext,
    filename: str,
    sheet_name: str | None = None,
    headers: list[str] | None = None,
    rows: list[list] | None = None,
    markdown: str | None = None,
) -> ToolResult:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    headers = list(headers or [])
    rows = [list(row) for row in (rows or [])]
    if markdown and (not headers or not rows):
        md_headers, md_rows = _first_table(markdown)
        headers = headers or md_headers
        rows = rows or md_rows
    if not headers:
        return ToolResult.fail("没有可写入的表格数据：请提供 headers + rows，或给一段 Markdown 表格。")

    width = len(headers)
    normalized = []
    for row in rows:
        row = ["" if cell is None else cell for cell in row]
        normalized.append(row[:width] + [""] * max(0, width - len(row)))

    book = Workbook()
    sheet = book.active
    sheet.title = (sheet_name or "Sheet1")[:31]
    sheet.append(headers)

    head_fill = PatternFill("solid", fgColor="EEF2F8")
    for col in range(1, width + 1):
        cell = sheet.cell(row=1, column=col)
        cell.font = Font(bold=True, color="1D2025")
        cell.fill = head_fill
        cell.alignment = Alignment(vertical="center")

    for row in normalized:
        sheet.append(row)

    for index in range(1, width + 1):
        longest = len(str(headers[index - 1]))
        for row in normalized:
            longest = max(longest, min(len(str(row[index - 1])), 60))
        sheet.column_dimensions[get_column_letter(index)].width = min(48, max(10, longest * 1.6))

    sheet.freeze_panes = "A2"
    path = _unique(EXPORT_DIR / safe_filename(filename, ".xlsx"))
    book.save(path)

    artifact = _artifact(path)
    return ToolResult(
        ok=True,
        content=(
            f"已生成 Excel：{artifact['name']}（{len(normalized) + 1} 行 × {width} 列），"
            "文件已保存在导出目录，界面提供下载。"
        ),
        data={"rows": len(normalized), "columns": width},
        artifact=artifact,
        summary=f"已生成 {artifact['name']}（{len(normalized) + 1} 行 × {width} 列）",
    )


# ---------------------------- Word ----------------------------
@register(
    name="docx_write",
    description=(
        "把 Markdown 内容写成 .docx 文档并返回下载链接。"
        "适合生成调研报告、工作总结、会议纪要、制度草案等成篇材料。"
        "支持 # 标题、- 列表、1. 编号、| 表格 |、普通段落。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "filename": {"type": "string", "description": "文件名，不含扩展名"},
            "title": {"type": "string", "description": "文档标题，会作为一级标题放在开头"},
            "markdown": {"type": "string", "description": "正文 Markdown"},
        },
        "required": ["filename", "markdown"],
    },
    risk=RISK_WRITE,
    category="文档产出",
    summary="生成 Word 文档（标题 + Markdown 正文）",
    produces_artifact=True,
)
def docx_write(
    ctx: ToolContext, filename: str, markdown: str, title: str | None = None
) -> ToolResult:
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt

    document = Document()
    style = document.styles["Normal"]
    style.font.name = "微软雅黑"
    style.font.size = Pt(10.5)

    if title:
        heading = document.add_heading(title, level=0)
        heading.alignment = WD_ALIGN_PARAGRAPH.CENTER

    for block in parse_markdown(markdown):
        kind = block["type"]
        if kind == "heading":
            document.add_heading(_strip_markup(block["text"]), level=block["level"])
        elif kind == "bullet":
            document.add_paragraph(_strip_markup(block["text"]), style="List Bullet")
        elif kind == "ordered":
            document.add_paragraph(_strip_markup(block["text"]), style="List Number")
        elif kind == "quote":
            paragraph = document.add_paragraph(_strip_markup(block["text"]))
            paragraph.paragraph_format.left_indent = Pt(18)
        elif kind == "table":
            rows = block["rows"]
            width = max(len(row) for row in rows)
            table = document.add_table(rows=0, cols=width)
            table.style = "Table Grid"
            for row in rows:
                cells = table.add_row().cells
                for i, value in enumerate(row[:width]):
                    cells[i].text = _strip_markup(str(value))
        else:
            document.add_paragraph(_strip_markup(block["text"]))

    path = _unique(EXPORT_DIR / safe_filename(filename, ".docx"))
    document.save(path)

    artifact = _artifact(path)
    return ToolResult(
        ok=True,
        content=f"已生成 Word 文档：{artifact['name']}，界面提供下载。",
        artifact=artifact,
        summary=f"已生成 {artifact['name']}",
    )


# ---------------------------- PDF ----------------------------
@register(
    name="pdf_write",
    description="把 Markdown 内容渲染成 .pdf 并返回下载链接。正文较长时会自动分页。",
    parameters={
        "type": "object",
        "properties": {
            "filename": {"type": "string", "description": "文件名，不含扩展名"},
            "title": {"type": "string", "description": "文档标题"},
            "markdown": {"type": "string", "description": "正文 Markdown"},
        },
        "required": ["filename", "markdown"],
    },
    risk=RISK_WRITE,
    category="文档产出",
    summary="生成 PDF（自动分页，支持中文）",
    produces_artifact=True,
)
def pdf_write(
    ctx: ToolContext, filename: str, markdown: str, title: str | None = None
) -> ToolResult:
    import pymupdf

    # china-s 是 PyMuPDF 内置的简体中文字体，不依赖系统字体文件
    font = "china-s"
    page_size = pymupdf.paper_rect("a4")
    margin = 56
    line_height = 22
    font_size = 11

    document = pymupdf.open()
    page = document.new_page(width=page_size.width, height=page_size.height)
    cursor = margin

    def new_page():
        nonlocal page, cursor
        page = document.new_page(width=page_size.width, height=page_size.height)
        cursor = margin

    def write(text: str, size: int = font_size, gap: int = 6):
        nonlocal cursor
        box = pymupdf.Rect(
            margin, cursor, page_size.width - margin, page_size.height - margin
        )
        needed = pymupdf.get_text_length(text, fontname=font, fontsize=size) / (
            page_size.width - margin * 2
        )
        height = max(1, int(needed) + 1) * (size + 8)
        if cursor + height > page_size.height - margin:
            new_page()
            box = pymupdf.Rect(
                margin, cursor, page_size.width - margin, page_size.height - margin
            )
        page.insert_textbox(
            box,
            text,
            fontname=font,
            fontsize=size,
            lineheight=1.45,
            color=(0.13, 0.14, 0.16),
        )
        cursor += height + gap

    if title:
        write(title, size=18, gap=14)

    for block in parse_markdown(markdown):
        kind = block["type"]
        if kind == "heading":
            size = {1: 16, 2: 14, 3: 12.5, 4: 11.5}.get(block["level"], 11.5)
            cursor += 6
            write(_strip_markup(block["text"]), size=size, gap=6)
        elif kind in {"bullet", "ordered"}:
            prefix = "· " if kind == "bullet" else "- "
            write(f"    {prefix}{_strip_markup(block['text'])}")
        elif kind == "table":
            for row in block["rows"]:
                write("  |  ".join(_strip_markup(str(cell)) for cell in row), size=10)
        elif kind == "quote":
            write(f"    {_strip_markup(block['text'])}", size=10.5)
        else:
            write(_strip_markup(block["text"]))

    path = _unique(EXPORT_DIR / safe_filename(filename, ".pdf"))
    document.save(str(path))
    document.close()

    artifact = _artifact(path)
    return ToolResult(
        ok=True,
        content=f"已生成 PDF：{artifact['name']}，界面提供下载。",
        artifact=artifact,
        summary=f"已生成 {artifact['name']}",
    )
