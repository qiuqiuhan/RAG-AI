"""文档解析：统一返回带页码 / 章节 / 层级 / 模态的结构化块。

支持 PDF、DOCX、TXT、Markdown、表格（CSV / XLSX / XLSM / XLS），以及图片（PNG / JPG / WEBP / BMP / TIFF）。

每个块形如：
    {"text", "page", "section", "section_path", "heading_level", "modality"}

- page          PDF 保留页码，其他格式为 0（没有页码概念）
- section       最近的标题文本（回答里说「出自哪一节」用）
- section_path  完整标题路径，如「2 产品规格 > 2.1 SC-55」
- heading_level 1~6 表示标题层级，0 表示正文
- modality      text / ocr / table / vision，用于标注内容来源

四件事在这里完成：
1. **表格**：PDF 用 pymupdf 的表格识别、DOCX 读 rows、扫描件靠 OCR 版面还原，
   统一转成 Markdown —— 表格压成一行文字后，「第 3 行第 2 列」就再也找不回来了；
2. **结构**：PDF 按字号推断标题层级，DOCX 读 Heading 样式，Markdown 读 #，
   切片时才能按章节切、引用时才能说清出处；
3. **OCR**：扫描页、图片、DOCX 内嵌图走本地 OCR，块标记 modality="ocr"；
4. **图片理解**：配置了视觉模型时，额外生成一段内容描述（modality="vision"）。
"""

import csv
import io
import re
import zipfile
from datetime import date, datetime
from pathlib import Path

import pymupdf
from docx import Document

from src import ocr, structure, vision
from src.config import PDF_FIGURE_OCR, PDF_TABLE_ENABLED

# 页面文字少于此值、又有插图时，认为文字层不可靠，整页走 OCR
_SPARSE_TEXT = 80
# 与表格区域重叠超过该比例的文本行会被丢弃（表格内容已单独提取）
_TABLE_OVERLAP = 0.5


class DocumentParseError(ValueError):
    """文件无法解析（类型不支持、加密、无文字等）。"""


IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
SHEET_SUFFIXES = {".csv", ".xlsx", ".xlsm", ".xls"}

# 单个工作表最多读多少行（含表头）：几十万行的导出表整份进索引既慢又没意义
_SHEET_MAX_ROWS = 2000
# 每个表格片段带多少数据行：大表按行切并重复表头，否则一个片段几万字，
# 向量被平均掉、检索等于没命中
_SHEET_ROWS_PER_BLOCK = 80


def _block(
    text: str,
    page: int,
    tracker: structure.SectionTracker,
    modality: str = "text",
    heading_level: int = 0,
) -> dict:
    return {
        "text": text,
        "page": page,
        "section": tracker.section,
        "section_path": tracker.path,
        "heading_level": heading_level,
        "modality": modality,
    }


def load_blocks(filename: str, content: bytes) -> list[dict]:
    """把文件解析成块列表。"""
    suffix = Path(filename).suffix.lower()

    if suffix == ".pdf":
        return _load_pdf(content)
    if suffix in {".txt", ".md", ".markdown"}:
        return _load_text(content, suffix)
    if suffix == ".docx":
        return _load_docx(content)
    if suffix in SHEET_SUFFIXES:
        return _load_sheet(content, suffix, filename)
    if suffix in IMAGE_SUFFIXES:
        return _load_image(content, suffix)

    raise DocumentParseError(f"暂不支持该文件类型：{suffix}")


def summarize(blocks: list[dict]) -> dict:
    """导入后给界面看的识别摘要：多少段落、表格、图片、章节。"""
    counts = {"text": 0, "ocr": 0, "table": 0, "vision": 0}
    for block in blocks:
        key = str(block.get("modality") or "text")
        counts[key] = counts.get(key, 0) + 1
    return {
        "blocks": len(blocks),
        "tables": counts.get("table", 0),
        "ocr": counts.get("ocr", 0),
        "vision": counts.get("vision", 0),
        "headings": sum(1 for b in blocks if int(b.get("heading_level") or 0) > 0),
    }


# ------------------------------- PDF -------------------------------


def _load_pdf(content: bytes) -> list[dict]:
    blocks: list[dict] = []
    try:
        with pymupdf.open(stream=content, filetype="pdf") as pdf:
            if pdf.needs_pass:
                raise DocumentParseError("该 PDF 已加密，无法提取文字。")

            tracker = structure.SectionTracker()
            levels = structure.pdf_size_levels(pdf)

            for index, page in enumerate(pdf, start=1):
                blocks.extend(_pdf_page(page, index, tracker, levels))
    except DocumentParseError:
        raise
    except Exception as exc:
        raise DocumentParseError(f"PDF 解析失败：{exc}") from exc

    if not blocks:
        if not ocr.available():
            raise DocumentParseError(
                "这份 PDF 没有可提取的文字，可能是扫描件。\n"
                "安装 OCR 依赖后可自动识别：pip install rapidocr-onnxruntime"
            )
        raise DocumentParseError(
            "这份 PDF 没有识别到文字。可能是纯图片页且图像过于模糊。"
        )
    return blocks


def _pdf_page(page, number: int, tracker, levels) -> list[dict]:
    """解析一页：先定表格，再按坐标顺序把标题 / 段落 / 表格排好。"""
    data = page.get_text("dict")
    text_blocks = [b for b in data.get("blocks", []) if b.get("type") == 0]
    image_blocks = [b for b in data.get("blocks", []) if b.get("type") == 1]

    plain_len = sum(
        len(str(s.get("text") or "")) for b in text_blocks for line in b.get("lines", [])
        for s in line.get("spans", [])
    )

    # 扫描页 / 图表页：文字层不可靠，整页渲染后按版面 OCR（表格也能一起还原）
    if PDF_FIGURE_OCR and plain_len < _SPARSE_TEXT and ocr.available():
        if plain_len == 0 or image_blocks:
            try:
                layout = ocr.pdf_page_layout(page)
            except ocr.OCRError:
                layout = None
            if layout and len(layout["text"].strip()) > plain_len:
                return [
                    _block(item["text"], number, tracker, item["modality"])
                    for item in layout["blocks"]
                ]

    tables = _pdf_tables(page) if PDF_TABLE_ENABLED else []
    elements: list[dict] = []

    for table in tables:
        elements.append({
            "y": table["rect"].y0,
            "kind": "table",
            "text": table["markdown"],
        })

    for block in text_blocks:
        buffer: list[str] = []
        buffer_y = 0.0

        def flush_paragraph():
            nonlocal buffer
            if buffer:
                text = _join_lines(buffer)
                if text:
                    elements.append({"y": buffer_y, "kind": "para", "text": text})
                buffer = []

        for line in block.get("lines", []):
            rect = pymupdf.Rect(line.get("bbox"))
            if any(_overlaps(rect, table["rect"]) for table in tables):
                continue

            level, title = structure.pdf_line_level(line, levels)
            if level:
                flush_paragraph()
                elements.append({
                    "y": rect.y0,
                    "kind": "heading",
                    "text": title,
                    "level": level,
                })
                continue

            text = "".join(str(s.get("text") or "") for s in line.get("spans", []))
            if text.strip():
                if not buffer:
                    buffer_y = rect.y0
                buffer.append(text.strip())
        flush_paragraph()

    elements.sort(key=lambda item: item["y"])

    page_blocks: list[dict] = []
    for element in elements:
        if element["kind"] == "heading":
            tracker.push(int(element["level"]), element["text"])
            page_blocks.append(
                _block(element["text"], number, tracker, "text",
                       heading_level=int(element["level"]))
            )
        elif element["kind"] == "table":
            page_blocks.append(_block(element["text"], number, tracker, "table"))
        else:
            page_blocks.append(_block(element["text"], number, tracker, "text"))

    if vision.available() and image_blocks and len(page_blocks) <= 2:
        # 整页几乎只有一张图：补一段内容描述，图和图的说明都留在索引里
        try:
            described = vision.describe_pdf_page(page, number)
        except vision.VisionError:
            described = ""
        if described:
            page_blocks.append(
                _block(f"[图片描述] {described}", number, tracker, "vision")
            )

    return page_blocks


def _pdf_tables(page) -> list[dict]:
    """用 pymupdf 的表格识别把表格转成 Markdown。"""
    try:
        finder = page.find_tables()
    except Exception:
        return []

    found: list[dict] = []
    for table in getattr(finder, "tables", []) or []:
        try:
            rows = table.extract()
        except Exception:
            continue
        grid = [[str(cell or "").strip() for cell in row] for row in rows if row]
        markdown = grid_markdown(grid)
        if not markdown:
            continue
        found.append({"rect": pymupdf.Rect(table.bbox), "markdown": markdown})
    return found


def _overlaps(line_rect, table_rect) -> bool:
    """文本行是否落在表格区域里（按面积占比判断，避免误杀紧贴表格的行）。"""
    try:
        inter = pymupdf.Rect(line_rect) & pymupdf.Rect(table_rect)
    except Exception:
        return False
    if inter.is_empty:
        return False
    area = max(line_rect.get_area(), 1.0)
    return inter.get_area() / area > _TABLE_OVERLAP


def _join_lines(lines: list[str]) -> str:
    """同一段落内的折行拼回去：中文直接连，英文词之间补空格。"""
    text = ""
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if not text:
            text = line
        elif re.search(r"[A-Za-z0-9,;:\-]$", text) and re.match(r"[A-Za-z0-9]", line):
            text += " " + line
        else:
            text += line
    return text


def grid_markdown(rows: list[list[str]]) -> str:
    """二维表 → Markdown 表格。转义与拼装统一走 text_utils。"""
    from src.text_utils import grid_markdown as _grid

    return _grid(rows)


# ------------------------------- 文本 / Markdown -------------------------------


def _load_text(content: bytes, suffix: str) -> list[dict]:
    text = None
    for encoding in ("utf-8", "utf-8-sig", "gb18030"):
        try:
            text = content.decode(encoding)
            break
        except UnicodeDecodeError:
            continue

    if text is None:
        raise DocumentParseError("无法识别文本文件编码，请转存为 UTF-8 后重试。")

    if suffix in {".md", ".markdown"}:
        return _split_markdown(text)

    if not text.strip():
        return []
    return [_block(text, 0, structure.SectionTracker(), "text")]


def _split_markdown(text: str) -> list[dict]:
    """按标题切段：标题单独成块并记录层级，Markdown 表格单独成块。"""
    tracker = structure.SectionTracker()
    blocks: list[dict] = []
    buffer: list[str] = []
    table: list[str] = []

    def flush():
        chunk = "\n".join(buffer).strip()
        if chunk:
            blocks.append(_block(chunk, 0, tracker, "text"))
        buffer.clear()

    def flush_table():
        if table:
            blocks.append(_block("\n".join(table), 0, tracker, "table"))
            table.clear()

    for line in text.splitlines():
        heading = structure.markdown_heading(line)
        if heading:
            flush()
            flush_table()
            level, title = heading
            tracker.push(level, title)
            blocks.append(_block(title, 0, tracker, "text", heading_level=level))
            continue

        if line.strip().startswith("|"):
            flush()
            table.append(line.strip())
            continue

        flush_table()
        buffer.append(line)

    flush()
    flush_table()
    return blocks


# ------------------------------- DOCX -------------------------------


def _iter_docx_blocks(document):
    """按文档中的原始顺序遍历段落与表格。"""
    if hasattr(document, "iter_inner_content"):
        yield from document.iter_inner_content()
    else:
        yield from document.paragraphs


def _load_docx(content: bytes) -> list[dict]:
    blocks: list[dict] = []
    tracker = structure.SectionTracker()
    try:
        document = Document(io.BytesIO(content))
    except Exception as exc:
        raise DocumentParseError(f"DOCX 解析失败：{exc}") from exc

    for block in _iter_docx_blocks(document):
        # 表格没有 text 属性，单独处理：否则企业文档里最关键的信息会整块丢失
        if hasattr(block, "rows"):
            rows = []
            for row in block.rows:
                cells = [cell.text.strip() for cell in row.cells]
                if any(cells):
                    rows.append(cells)
            markdown = grid_markdown(rows)
            if markdown:
                blocks.append(_block(markdown, 0, tracker, "table"))
            continue

        text = block.text.strip()
        if not text:
            continue

        style = ""
        if getattr(block, "style", None) is not None:
            style = str(block.style.name or "")

        level = structure.docx_level(style)
        if level:
            tracker.push(level, text)
            blocks.append(_block(text, 0, tracker, "text", heading_level=level))
            continue

        blocks.append(_block(text, 0, tracker, "text"))

    blocks.extend(_docx_images(content, tracker))
    return blocks


def _docx_images(content: bytes, tracker) -> list[dict]:
    """把 DOCX 内嵌图片逐张 OCR；配了视觉模型再补一段描述。"""
    want_ocr = ocr.available()
    want_vision = vision.available()
    if not want_ocr and not want_vision:
        return []

    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            media = [
                name
                for name in archive.namelist()
                if name.startswith("word/media/")
                and name.lower().endswith(
                    (".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp")
                )
            ]
            blocks: list[dict] = []
            # 单份文档最多处理 30 张，避免超大文件卡住
            for name in media[:30]:
                try:
                    data = archive.read(name)
                except KeyError:
                    continue
                label = Path(name).name

                if want_ocr:
                    try:
                        layout = ocr.image_to_layout(data)
                    except ocr.OCRError:
                        layout = None
                    if layout:
                        for item in layout["blocks"]:
                            blocks.append(_block(
                                f"[图片 {label}]\n{item['text']}",
                                0, tracker, item["modality"],
                            ))

                if want_vision and len(blocks) < 30:
                    try:
                        described = vision.describe_image(data, hint=f"来自文档 {label}")
                    except vision.VisionError:
                        described = ""
                    if described:
                        blocks.append(_block(
                            f"[图片描述 {label}] {described}", 0, tracker, "vision"
                        ))
    except zipfile.BadZipFile:
        return []

    return blocks


# ------------------------------- 表格文件 -------------------------------


def _cell_text(value) -> str:
    """单元格 → 短字符串。日期去掉 00:00:00，整数浮点去掉 .0，其余截断。"""
    if value is None:
        return ""
    if isinstance(value, datetime):
        if (value.hour, value.minute, value.second) == (0, 0, 0):
            return value.strftime("%Y-%m-%d")
        return value.strftime("%Y-%m-%d %H:%M")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, float):
        # Excel 里 3 会存成 3.0，原样进索引会让「3」搜不到「3.0」
        return str(int(value)) if value.is_integer() else f"{value:g}"
    if isinstance(value, bool):
        return "是" if value else "否"
    from src.text_utils import squash_ws

    return squash_ws(value, 200)


def _sheet_rows_to_blocks(
    rows: list[list], tracker: structure.SectionTracker
) -> list[dict]:
    """二维表 → 若干 Markdown 表格块：首行当表头，超长按行切并重复表头。"""
    clean = [[_cell_text(cell) for cell in row] for row in rows or []]
    clean = [row for row in clean if any(cell for cell in row)]
    if not clean:
        return []

    # 补齐宽度：Excel 常用「合并单元格」，右侧会缺格
    width = max(len(row) for row in clean)
    clean = [row + [""] * (width - len(row)) for row in clean]

    header, body = clean[0], clean[1:]
    if not any(header):
        # 首行全空（表头上方有空行）：退化成无表头，用序号占位
        header = [f"列{i + 1}" for i in range(width)]
        body = clean

    if not body:
        # 只有一行：不值得做表格，当普通文本
        return [_block(" | ".join(header), 0, tracker, "text")]

    blocks: list[dict] = []
    total = len(body)
    for start in range(0, total, _SHEET_ROWS_PER_BLOCK):
        group = body[start:start + _SHEET_ROWS_PER_BLOCK]
        markdown = grid_markdown([header] + group)
        if not markdown:
            continue
        blocks.append(_block(markdown, 0, tracker, "table"))
    return blocks


def _load_sheet(content: bytes, suffix: str, filename: str) -> list[dict]:
    """CSV / Excel → 「表名 + Markdown 表格」块。每个工作表当一节。"""
    tracker = structure.SectionTracker()
    blocks: list[dict] = []

    if suffix == ".csv":
        rows = _read_csv(content)
        sheets = [(Path(filename).stem or "表格数据", rows, len(rows))]
    elif suffix in {".xlsx", ".xlsm"}:
        sheets = _read_xlsx(content)
    else:
        sheets = _read_xls(content)

    if not sheets:
        raise DocumentParseError("表格里没有读到任何内容，请确认文件不是空的。")

    truncated: list[str] = []
    for name, rows, total in sheets:
        if total > _SHEET_MAX_ROWS:
            rows = rows[:_SHEET_MAX_ROWS]
        # 先压入章节，表格块的 section_path 才能挂上工作表名
        tracker.push(1, name)
        body = _sheet_rows_to_blocks(rows, tracker)
        if not body:
            tracker.reset()  # 空工作表（只有空行）不占索引，也别留下章节状态
            continue
        if total > _SHEET_MAX_ROWS:
            truncated.append(f"{name}（共 {total} 行）")
        blocks.append(_block(name, 0, tracker, "text", heading_level=1))
        blocks.extend(body)

    if truncated:
        # 说清楚截断，避免用户以为整份表都进去了
        blocks.append(_block(
            "（以下工作表超过 "
            f"{_SHEET_MAX_ROWS} 行，只索引了前 {_SHEET_MAX_ROWS} 行："
            + "、".join(truncated) + "）",
            0, tracker, "text",
        ))

    if not blocks:
        raise DocumentParseError("表格里没有读到任何内容，请确认文件不是空的。")
    return blocks


def _read_csv(content: bytes) -> list[list]:
    """CSV：先解决编码（Excel 导出常见 GBK / 带 BOM），再嗅探分隔符。"""
    text = None
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            text = content.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise DocumentParseError("无法识别 CSV 编码，请另存为 UTF-8 后重试。")

    sample = text[:8192]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel  # 单列 CSV 嗅探会失败，按逗号处理

    return [row for row in csv.reader(io.StringIO(text), dialect)]


def _read_xlsx(content: bytes) -> list[tuple[str, list[list], int]]:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover - 依赖已随 requirements 安装
        raise DocumentParseError("解析 Excel 需要 openpyxl：pip install openpyxl") from exc

    try:
        workbook = load_workbook(
            io.BytesIO(content), read_only=True, data_only=True
        )
    except Exception as exc:
        raise DocumentParseError(f"Excel 解析失败：{exc}") from exc

    sheets: list[tuple[str, list[list], int]] = []
    try:
        for sheet in workbook.worksheets:
            rows = []
            total = 0
            for row in sheet.iter_rows(values_only=True):
                total += 1
                # 超出上限仍继续数行（只计数不留数据），截断提示里的「共 N 行」才准
                if len(rows) <= _SHEET_MAX_ROWS:
                    rows.append(list(row))
            sheets.append((sheet.title or "Sheet", rows, total))
    finally:
        workbook.close()
    return sheets


def _read_xls(content: bytes) -> list[tuple[str, list[list], int]]:
    try:
        import xlrd
    except ImportError as exc:
        raise DocumentParseError(
            "旧版 .xls 需要先安装 xlrd（pip install xlrd），"
            "或在 Excel 里另存为 .xlsx 后重新上传。"
        ) from exc

    try:
        book = xlrd.open_workbook(file_contents=content, on_demand=True)
    except Exception as exc:
        raise DocumentParseError(f"Excel(.xls) 解析失败：{exc}") from exc

    sheets: list[tuple[str, list[list], int]] = []
    try:
        for sheet in book.sheets():
            rows = []
            for index in range(min(sheet.nrows, _SHEET_MAX_ROWS)):
                rows.append([_xls_cell(xlrd, sheet, index, col) for col in range(sheet.ncols)])
            sheets.append((sheet.name or "Sheet", rows, sheet.nrows))
    finally:
        book.release_resources()
    return sheets


def _xls_cell(xlrd, sheet, row: int, col: int):
    """xlrd 把日期存成浮点，靠 cell_type 才能还原成 YYYY-MM-DD。"""
    cell = sheet.cell(row, col)
    if cell.ctype == xlrd.XL_CELL_DATE:
        try:
            return xlrd.xldate.xldate_as_datetime(cell.value, sheet.book.datemode)
        except Exception:
            return cell.value
    if cell.ctype == xlrd.XL_CELL_BOOLEAN:
        return bool(cell.value)
    if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
        return ""
    return cell.value


# ------------------------------- 图片 -------------------------------


def _load_image(content: bytes, suffix: str) -> list[dict]:
    tracker = structure.SectionTracker()
    tracker.push(1, "图片内容")

    blocks: list[dict] = []
    ocr_failed = ""

    if ocr.available():
        try:
            layout = ocr.image_to_layout(content)
        except ocr.OCRError as exc:
            layout = None
            ocr_failed = str(exc)
        if layout:
            for item in layout["blocks"]:
                blocks.append(_block(item["text"], 1, tracker, item["modality"]))

    if vision.available():
        try:
            described = vision.describe_image(content)
        except vision.VisionError:
            described = ""
        if described:
            blocks.insert(0, _block(f"[图片描述] {described}", 1, tracker, "vision"))

    if not blocks:
        if not ocr.available() and not vision.available():
            raise DocumentParseError(
                f"{suffix} 是图片，需要 OCR 或视觉模型才能提取内容。\n"
                "安装 OCR：pip install rapidocr-onnxruntime"
            )
        if ocr_failed:
            raise DocumentParseError(f"图片识别失败：{ocr_failed}")
        raise DocumentParseError("这张图片里没有识别到文字（或文字过于模糊）。")

    return blocks
