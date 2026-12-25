"""文档解析：统一返回带页码 / 章节 / 层级 / 位置 / 模态 / 置信度的结构化块。

支持 PDF、DOCX（含 DOCM）、PPTX（含 PPTM）、TXT、Markdown、
表格（CSV / XLSX / XLSM / XLS）、图片（PNG / JPG / WEBP / BMP / TIFF），
以及旧版二进制 Office（DOC / PPT，装了 LibreOffice 时走转换，否则内置提取）。

每个块形如：
    {"text", "page", "section", "section_path", "heading_level", "modality",
     "ocr_score"?, "confidence"?, "low_confidence"?, "confidence_reason"?}

定位类字段（有才写，没有就不写，避免空值污染 metadata）：
    page / page_rect / table_index / table_rows / table_cols   PDF 的页码与表格位置
    sheet / header_row / row_start / row_end                   Excel 的工作表与行号区间
    list_level                                                 Word 列表的缩进层级
    image_id                                                   这块文字来自哪张原图

- page          PDF / PPTX 保留页码（PPTX 是第几页幻灯片），其他格式为 0
- page_rect     表格在页面上的坐标 [x0, y0, x1, y1]（PDF 点单位），用于回看版面
- table_index   第几页里的第几张表（从 1 起），回答「这个数在哪个表」时用
- section       最近的标题文本（回答里说「出自哪一节」用）
- section_path  完整标题路径，如「2 产品规格 > 2.1 SC-55」
- heading_level 1~6 表示标题层级，0 表示正文
- modality      text / ocr / table / vision，用于标注内容来源
- ocr_score     OCR 置信度（0~1 的均值），只有 OCR 出来的块才有这个键
- confidence    统一的置信度（0~1）：OCR 取识别分，表格取结构完整度
- low_confidence 无法确定的内容：识别模糊、表格串列、表头缺失等，界面上要显式标出来
- confidence_reason 为什么标低置信度（被标记时才写，直接展示给用户）

五件事在这里完成：
1. **表格**：PDF 用 pymupdf 的表格识别（并记下每张表的页码与页内位置）、
   DOCX / PPTX 读表格对象、扫描件靠 OCR 版面还原，统一转成 Markdown ——
   表格压成一行文字后，「第 3 行第 2 列」就再也找不回来了；
2. **结构**：PDF 按字号推断标题层级，DOCX 读 Heading 样式与项目符号 / 编号
   （还原成 - / 1. 的层次），PPTX 按幻灯片分节，Markdown 读 #，
   Excel 每个工作表一节并保留真实行号，切片时才能按章节切、引用时才能说清出处；
3. **OCR**：扫描页、图片、DOCX / PPTX 内嵌图走本地 OCR，块标记 modality="ocr"，
   并把逐块置信度写进 ocr_score；原图另存一份（image_id 关联），文字和原图都不丢；
4. **图片理解**：配置了视觉模型时，额外生成一段内容描述（modality="vision"）；
5. **旧版格式**：DOC / PPT 先尝试 LibreOffice 转换，没有再走内置的二进制提取。
"""

import csv
import io
import re
import zipfile
from datetime import date, datetime
from pathlib import Path

import pymupdf
from docx import Document

from src import assets_store, ocr, structure, vision
from src.config import CODE_SUFFIXES, OCR_LOW_SCORE, PDF_FIGURE_OCR, PDF_TABLE_ENABLED

# 页面文字少于此值、又有插图时，认为文字层不可靠，整页走 OCR
_SPARSE_TEXT = 80
# 与表格区域重叠超过该比例的文本行会被丢弃（表格内容已单独提取）
_TABLE_OVERLAP = 0.5
# 块上这些键为空时不写进 metadata：「没有」比「空字符串」更好判断
_EMPTY_VALUES = (None, "", [], {})


class DocumentParseError(ValueError):
    """文件无法解析（类型不支持、加密、无文字等）。"""


IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
SHEET_SUFFIXES = {".csv", ".xlsx", ".xlsm", ".xls"}
SLIDE_SUFFIXES = {".pptx", ".pptm"}
LEGACY_SUFFIXES = {".doc", ".ppt"}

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
    score: float | None = None,
    reason: str = "",
    **extra,
) -> dict:
    """构造一个解析块。

    score    OCR 置信度：写进 ocr_score，同时折算成统一的 confidence；
             低于 OCR_LOW_SCORE 时自动打 low_confidence —— 「不确定」这件事
             必须在数据里就标好，不能指望下游每处都记得判断阈值。
    reason   低置信度的原因；extra 里显式给的 low_confidence / confidence_reason 优先。
    extra    定位类字段（page_rect / table_index / sheet / row_start / image_id ...）
    """
    block = {
        "text": text,
        "page": page,
        "section": tracker.section,
        "section_path": tracker.path,
        "heading_level": heading_level,
        "modality": modality,
    }
    # 只有 OCR 出来的内容才有识别分：不写 0，避免下游把「没识别」当成「识别得很差」
    if score is not None:
        try:
            value = round(float(score), 3)
        except (TypeError, ValueError):
            value = None
        if value is not None:
            block["ocr_score"] = value
            block["confidence"] = value
            if value < OCR_LOW_SCORE:
                block["low_confidence"] = True
                block["confidence_reason"] = reason or "OCR 识别置信度偏低"

    # 表格块自动留一份表头原文：大表按行切之后，每块都重复表头，
    # 但「这张表的列名到底叫什么」要能独立回答，不能靠从正文里再猜。
    if modality == "table":
        first = text.lstrip().split("\n", 1)[0].strip()
        if first.startswith("|"):
            block["header"] = first[:400]

    for key, value in extra.items():
        if value in _EMPTY_VALUES:
            continue
        block[key] = value
    return block


def load_blocks(
    filename: str, content: bytes, kb_id: str | None = None
) -> list[dict]:
    """把文件解析成块列表。

    kb_id 给了才把图片（图片文件本身、Office 内嵌图）另存进该库的
    assets/images：预览与单测通常不需要落盘，只算 image_id 就够关联。
    """
    suffix = Path(filename).suffix.lower()

    if suffix == ".pdf":
        return _load_pdf(content)
    if suffix in {".txt", ".md", ".markdown"}:
        return _load_text(content, suffix)
    if suffix in {".docx", ".docm"}:
        return _load_docx(content, kb_id=kb_id)
    if suffix in SLIDE_SUFFIXES:
        return _load_pptx(content, kb_id=kb_id)
    if suffix in SHEET_SUFFIXES:
        return _load_sheet(content, suffix, filename)
    if suffix in IMAGE_SUFFIXES:
        return _load_image(content, suffix, kb_id=kb_id)
    if suffix in LEGACY_SUFFIXES:
        return _load_legacy(content, suffix, kb_id=kb_id)
    if suffix in CODE_SUFFIXES:
        return _load_code(content, suffix, filename)

    raise DocumentParseError(f"暂不支持该文件类型：{suffix}")


def summarize(blocks: list[dict]) -> dict:
    """导入后给界面看的识别摘要：多少段落、表格、图片、章节，OCR 质量如何。"""
    counts = {"text": 0, "ocr": 0, "table": 0, "vision": 0}
    scores: list[float] = []
    low = 0
    images: set[str] = set()

    for block in blocks:
        key = str(block.get("modality") or "text")
        counts[key] = counts.get(key, 0) + 1
        score = block.get("ocr_score")
        if isinstance(score, (int, float)):
            scores.append(float(score))
        if block.get("low_confidence"):
            low += 1
        image_id = str(block.get("image_id") or "")
        if image_id:
            images.add(image_id)

    summary = {
        "blocks": len(blocks),
        "tables": counts.get("table", 0),
        "ocr": counts.get("ocr", 0),
        "vision": counts.get("vision", 0),
        "headings": sum(1 for b in blocks if int(b.get("heading_level") or 0) > 0),
        # 「无法确定的内容」有多少块：界面据此提示「这份文件建议人工核对」
        "low_confidence": low,
        "images": len(images),
    }
    if images:
        # 文档删除时按这份清单清图，避免 assets 里留下没人引用的文件
        summary["image_ids"] = sorted(images)
    if scores:
        # 均值看整体质量，低于阈值的块数用来提示「这份扫描件建议人工复核」
        summary["ocr_score"] = round(sum(scores) / len(scores), 3)
        summary["ocr_scored"] = len(scores)
        summary["ocr_low"] = sum(1 for s in scores if s < OCR_LOW_SCORE)
    return summary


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
                    _block(
                        item["text"], number, tracker, item["modality"],
                        score=item.get("score"),
                    )
                    for item in layout["blocks"]
                ]

    tables = _pdf_tables(page) if PDF_TABLE_ENABLED else []
    elements: list[dict] = []

    # 表格按页内纵向顺序编号：引用里能说清「第 3 页 表 2」，而不用把整页图贴出来
    for index, table in enumerate(tables, start=1):
        elements.append({
            "y": table["rect"].y0,
            "kind": "table",
            "text": table["markdown"],
            "table_index": index,
            "rect": table["rect"],
            "rows": table["rows"],
            "cols": table["cols"],
            "ragged": table["ragged"],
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
            rect = element["rect"]
            page_blocks.append(_block(
                element["text"], number, tracker, "table",
                table_index=int(element["table_index"]),
                table_rows=int(element["rows"]),
                table_cols=int(element["cols"]),
                # 页内位置（点单位，左上右下）：需要回到版面核对「这表在哪」时用
                page_rect=[round(rect.x0, 1), round(rect.y0, 1),
                           round(rect.x1, 1), round(rect.y1, 1)],
                low_confidence=True if element["ragged"] else None,
                confidence_reason=(
                    "表格各行单元格数不一致，可能有串列" if element["ragged"] else ""
                ),
            ))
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
    """用 pymupdf 的表格识别把表格转成 Markdown，并记下行列数与页内坐标。"""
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
        widths = {len(row) for row in grid}
        found.append({
            "rect": pymupdf.Rect(table.bbox),
            "markdown": markdown,
            "rows": len(grid),
            "cols": max(widths) if widths else 0,
            # 列数不齐 = 识别把某一格拆成两格或多行合并没还原，属于「不确定」
            "ragged": len(widths) > 1,
        })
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
            # 行列数一并记下：Markdown 表格没有页码，但「几行几列」也是位置信息
            body = [line for line in table if not re.fullmatch(r"\|[\s:|\-]+\|", line.strip())]
            cols = max((line.strip().count("|") - 1 for line in table), default=0)
            blocks.append(_block(
                "\n".join(table), 0, tracker, "table",
                table_rows=len(body), table_cols=max(cols, 0),
            ))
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


def _load_docx(content: bytes, kb_id: str | None = None) -> list[dict]:
    blocks: list[dict] = []
    tracker = structure.SectionTracker()
    try:
        document = Document(io.BytesIO(content))
    except Exception as exc:
        raise DocumentParseError(f"DOCX 解析失败：{exc}") from exc

    numbering = _docx_numbering(document)
    # 每个列表各自的序号：key=(numId, 层级)，同一列表跨段落连续编号
    counters: dict[tuple[int, int], int] = {}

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
                widths = {len(row) for row in rows if any(row)}
                blocks.append(_block(
                    markdown, 0, tracker, "table",
                    table_rows=len(rows),
                    table_cols=max(widths) if widths else 0,
                    low_confidence=True if len(widths) > 1 else None,
                    confidence_reason=(
                        "表格各行单元格数不一致，可能有合并单元格或串列"
                        if len(widths) > 1 else ""
                    ),
                ))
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

        # 列表：项目符号与编号必须保留层次，否则「第一步/第二步」压成平段后
        # 检索出来就是一串没有顺序的句子
        prefix, list_level = _docx_list_prefix(block, numbering, counters)
        if prefix:
            blocks.append(_block(
                f"{prefix}{text}", 0, tracker, "text", list_level=list_level,
            ))
            continue

        blocks.append(_block(text, 0, tracker, "text"))

    blocks.extend(_docx_images(content, tracker, kb_id))
    return blocks


def _docx_numbering(document) -> dict[int, dict[int, str]]:
    """读 numbering.xml，返回 {numId: {层级: 编号格式}}。

    没有这条路就只能靠样式名猜「这是不是列表」，猜不出项目符号还是数字编号，
    更拿不到缩进层级 —— Word 里最常见的一、二、三级列表就全变成平段了。
    """
    try:
        numbering = document.part.numbering_part.element
    except Exception:
        return {}

    from docx.oxml.ns import qn

    abstracts: dict[str, dict[int, str]] = {}
    for abstract in numbering.findall(qn("w:abstractNum")):
        key = abstract.get(qn("w:abstractNumId"))
        if key is None:
            continue
        levels: dict[int, str] = {}
        for lvl in abstract.findall(qn("w:lvl")):
            index = lvl.get(qn("w:ilvl"))
            fmt = lvl.find(qn("w:numFmt"))
            if index is not None:
                levels[int(index)] = str(fmt.get(qn("w:val")) if fmt is not None else "")
        abstracts[key] = levels

    mapping: dict[int, dict[int, str]] = {}
    for num in numbering.findall(qn("w:num")):
        num_id = num.get(qn("w:numId"))
        ref = num.find(qn("w:abstractNumId"))
        if num_id is None or ref is None:
            continue
        try:
            mapping[int(num_id)] = abstracts.get(ref.get(qn("w:val")), {})
        except (TypeError, ValueError):
            continue
    return mapping


# 这些格式是「有编号」，其余（bullet / none / 空）按项目符号处理
_ORDERED_FORMATS = {
    "decimal", "decimalZero", "upperRoman", "lowerRoman", "upperLetter",
    "lowerLetter", "chineseCounting", "chineseCountingThousand",
    "ideographDigital", "japaneseCounting", "decimalEnclosedCircle",
}


def _docx_list_prefix(
    paragraph, numbering: dict[int, dict[int, str]], counters: dict[tuple[int, int], int]
) -> tuple[str, int]:
    """返回 (前缀, 层级)；不是列表段落返回 ("", 0)。

    编号格式决定符号：有序列表累加 "1. "，无序列表统一 "- "；
    层级用两空格缩进，和 Markdown 的嵌套列表一致，切片后顺序与层次都还在。
    """
    num_id = None
    ilvl = 0
    try:
        pPr = paragraph._p.pPr
    except Exception:
        pPr = None
    if pPr is not None and pPr.numPr is not None:
        try:
            if pPr.numPr.numId is not None:
                num_id = int(pPr.numPr.numId.val)
            if pPr.numPr.ilvl is not None:
                ilvl = int(pPr.numPr.ilvl.val)
        except (TypeError, ValueError):
            num_id, ilvl = None, 0

    style = ""
    try:
        if paragraph.style is not None:
            style = str(paragraph.style.name or "")
    except Exception:
        style = ""
    lowered = style.lower()
    # 样式名兜底：有些文档的项目符号直接写在样式里，没有 pPr/numPr
    style_list = (
        "list bullet" in lowered
        or "list number" in lowered
        or "list paragraph" in lowered
        or "列表" in style
    )
    if num_id is None and not style_list:
        return "", 0

    level = max(0, min(ilvl, 8))
    fmt = ""
    if num_id is not None:
        fmt = str((numbering.get(num_id) or {}).get(level, ""))

    if fmt in _ORDERED_FORMATS or (not fmt and "number" in lowered):
        key = (num_id if num_id is not None else -1, level)
        counters[key] = counters.get(key, 0) + 1
        marker = f"{counters[key]}. "
    else:
        marker = "- "
    return "  " * level + marker, level + 1


def _docx_images(content: bytes, tracker, kb_id: str | None = None) -> list[dict]:
    """把 DOCX 内嵌图片逐张 OCR；配了视觉模型再补一段描述。

    原图同时存进库（image_id 关联）：OCR 只留文字，印章、图表、签名这些
    只能靠原图看，缺了它「这句识别得对不对」就无从核对。
    """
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
                stored = assets_store.save_image(kb_id, data, Path(name).suffix) if kb_id else None
                image_key = stored["image_id"] if stored else assets_store.image_id(data)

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
                                score=item.get("score"), image_id=image_key,
                            ))

                if want_vision and len(blocks) < 30:
                    try:
                        described = vision.describe_image(data, hint=f"来自文档 {label}")
                    except vision.VisionError:
                        described = ""
                    if described:
                        blocks.append(_block(
                            f"[图片描述 {label}] {described}", 0, tracker, "vision",
                            image_id=image_key,
                        ))
    except zipfile.BadZipFile:
        return []

    return blocks


# ------------------------------- PPTX -------------------------------

# 单个演示文稿最多解析多少页：几百页的投标文件整份进索引又慢又没意义
_PPTX_MAX_SLIDES = 300
# 一套幻灯片最多 OCR / 理解多少张图，避免大图册把导入卡死
_PPTX_MAX_IMAGES = 20


def _load_pptx(content: bytes, kb_id: str | None = None) -> list[dict]:
    """PPTX：一页一节，标题当 heading，正文 / 表格 / 图片 / 备注都进索引。"""
    try:
        from pptx import Presentation
    except ImportError as exc:  # pragma: no cover - 依赖随 requirements 安装
        raise DocumentParseError(
            "解析 PPTX 需要 python-pptx：pip install python-pptx"
        ) from exc

    try:
        presentation = Presentation(io.BytesIO(content))
    except Exception as exc:
        raise DocumentParseError(f"PPTX 解析失败：{exc}") from exc

    tracker = structure.SectionTracker()
    blocks: list[dict] = []
    images = 0

    for index, slide in enumerate(presentation.slides, start=1):
        if index > _PPTX_MAX_SLIDES:
            blocks.append(_block(
                f"（本演示文稿超过 {_PPTX_MAX_SLIDES} 页，只索引了前 "
                f"{_PPTX_MAX_SLIDES} 页）",
                0, tracker, "text",
            ))
            break

        title = _slide_title(slide)
        # 一节 = 一页：章节名带页码，引用时能直接说「第 3 页 · 预算」
        tracker.push(1, f"第 {index} 页" + (f" · {title}" if title else ""))
        if title:
            blocks.append(_block(title, index, tracker, "text", heading_level=1))

        for text, modality, extra in _slide_parts(slide):
            if modality == "image":
                if images >= _PPTX_MAX_IMAGES:
                    continue
                images += 1
                blocks.extend(_image_blocks(extra, index, tracker, text, kb_id))
                continue
            if text.strip():
                blocks.append(_block(text, index, tracker, modality))

        notes = _slide_notes(slide)
        if notes:
            # 备注常是讲稿，检索价值很高（问「这一页怎么讲」能命中）
            blocks.append(_block(f"[备注] {notes}", index, tracker, "text"))

    if not any(block["text"].strip() for block in blocks):
        raise DocumentParseError("这份幻灯片里没有读到文字，可能全是图片。")
    return blocks


def _slide_title(slide) -> str:
    try:
        shape = slide.shapes.title
    except Exception:
        return ""
    if shape is None:
        return ""
    try:
        return str(shape.text_frame.text or "").strip()
    except Exception:
        return ""


def _slide_notes(slide) -> str:
    try:
        frame = slide.notes_slide.notes_text_frame
    except Exception:
        return ""
    if frame is None:
        return ""
    try:
        return "\n".join(
            p.text.strip() for p in frame.paragraphs if p.text and p.text.strip()
        )
    except Exception:
        return ""


def _iter_shapes(shapes):
    """递归展开组合形状：组合里的文本框如果不展开，整段内容会消失。"""
    for shape in shapes:
        if hasattr(shape, "shapes"):
            yield from _iter_shapes(shape.shapes)
        else:
            yield shape


def _slide_parts(slide) -> list[tuple[str, str, object]]:
    """把一页拆成 (文本, 模态, 附加数据) —— 附加数据目前只给图片用（原始字节）。"""
    parts: list[tuple[str, str, object]] = []
    title_id = None
    try:
        title_shape = slide.shapes.title
        title_id = getattr(title_shape, "shape_id", None)
    except Exception:
        title_id = None

    for shape in _iter_shapes(slide.shapes):
        if title_id is not None and getattr(shape, "shape_id", None) == title_id:
            continue  # 标题已经作为 heading 输出，别重复

        # 表格：转 Markdown，保留「第几行第几列」的位置关系
        if getattr(shape, "has_table", False):
            try:
                grid = [
                    [cell.text.strip() for cell in row.cells]
                    for row in shape.table.rows
                ]
            except Exception:
                grid = []
            markdown = grid_markdown(grid)
            if markdown:
                parts.append((markdown, "table", None))
            continue

        # 图表：python-pptx 读不到图形，但标题、分类、系列值都在，足够检索
        if getattr(shape, "has_chart", False):
            text = _chart_text(shape)
            if text:
                parts.append((text, "text", None))
            continue

        # 图片：交给 OCR / 视觉模型
        if getattr(shape, "has_text_frame", False) is False and hasattr(shape, "image"):
            try:
                blob = shape.image.blob
            except Exception:
                blob = b""
            if blob:
                parts.append((getattr(shape, "name", "") or "图片", "image", blob))
            continue

        # 文本框：段落层级用缩进表达，项目符号的层次不至于全丢
        if getattr(shape, "has_text_frame", False):
            lines: list[str] = []
            try:
                for paragraph in shape.text_frame.paragraphs:
                    text = "".join(run.text for run in paragraph.runs).strip()
                    if not text:
                        text = str(paragraph.text or "").strip()
                    if text:
                        lines.append("  " * min(int(paragraph.level or 0), 3) + text)
            except Exception:
                lines = []
            joined = "\n".join(lines).strip()
            if joined:
                parts.append((joined, "text", None))
    return parts


def _chart_text(shape) -> str:
    """图表 → 一段可检索的文字：标题 + 分类 + 各系列取值。"""
    try:
        chart = shape.chart
    except Exception:
        return ""
    lines: list[str] = []
    try:
        title = chart.chart_title.text_frame.text
        if title and title.strip():
            lines.append(f"图表：{title.strip()}")
    except Exception:
        pass

    try:
        plot = (chart.plots or [])[0]
        categories = [str(item) for item in (list(plot.categories) or [])]
        for series in chart.series:
            name = str(series.name or "").strip() or "系列"
            try:
                values = [value for value in list(series.values)]
            except Exception:
                values = []
            pairs = [
                f"{categories[i] if i < len(categories) else i + 1}={values[i]}"
                for i in range(min(len(values), 20))
            ]
            if pairs:
                lines.append(f"{name}：" + "、".join(pairs))
    except Exception:
        pass
    return "\n".join(lines)


def _image_blocks(
    data: bytes, page: int, tracker, label: str, kb_id: str | None = None
) -> list[dict]:
    """一张内嵌图 → OCR 块（带置信度与原图 id）+ 可选的视觉描述块。"""
    blocks: list[dict] = []
    stored = assets_store.save_image(kb_id, data, ".png") if kb_id else None
    image_key = stored["image_id"] if stored else assets_store.image_id(data)
    if ocr.available():
        try:
            layout = ocr.image_to_layout(data)
        except ocr.OCRError:
            layout = None
        for item in (layout or {}).get("blocks", []):
            text = str(item.get("text") or "").strip()
            if text:
                blocks.append(_block(
                    f"[图片 {label}]\n{text}" if label else text,
                    page, tracker, item.get("modality", "ocr"),
                    score=item.get("score"), image_id=image_key,
                ))
    if vision.available():
        try:
            described = vision.describe_image(data, hint=f"来自幻灯片 {label}")
        except vision.VisionError:
            described = ""
        if described:
            blocks.append(_block(
                f"[图片描述 {label}] {described}", page, tracker, "vision",
                image_id=image_key,
            ))
    return blocks


# ------------------------------- 旧版二进制 Office -------------------------------


def _load_legacy(content: bytes, suffix: str, kb_id: str | None = None) -> list[dict]:
    """DOC / PPT：能借 LibreOffice 就转换（保真最高），否则内置提取纯文字。"""
    from src import legacy_office

    converted = legacy_office.convert(content, suffix)
    if converted:
        kind = legacy_office.looks_like_ooxml(converted)
        try:
            if kind == "docx":
                return _load_docx(converted, kb_id=kb_id)
            if kind == "pptx":
                return _load_pptx(converted, kb_id=kb_id)
        except DocumentParseError:
            pass  # 转换产物读不动就走内置提取，别直接判死

    try:
        blocks = legacy_office.legacy_to_blocks(content, suffix)
    except (RuntimeError, ValueError) as exc:
        raise DocumentParseError(
            f"{suffix} 解析失败：{exc}。\n"
            "安装 LibreOffice 可获得更好的还原效果（文档、表格、图片都会保留）。"
        ) from exc

    if not blocks:
        raise DocumentParseError(
            f"没有从这份 {suffix} 里读到文字。可能是扫描件或已损坏；\n"
            "装 LibreOffice 后重新导入通常能读出内容。"
        )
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


# 纯数字 / 金额 / 日期的单元格（用来判断「首行到底是不是列名」）
_NUMERICISH = re.compile(r"^[-+]?[\d,.\s/%:%年月日]+$")


def _looks_like_data_row(cells: list[str]) -> bool:
    """首行是不是数据行：多数单元格是数字 / 金额 / 日期，就当成没有表头。

    只有在「看起来确实不像列名」时才这么判，宁可保留原样也不乱猜 ——
    把真表头换掉比没表头更糟。
    """
    values = [str(cell).strip() for cell in cells if str(cell).strip()]
    if len(values) < 2:
        return False
    numeric = sum(1 for value in values if _NUMERICISH.match(value))
    return numeric >= max(2, int(len(values) * 0.7))


def _sheet_rows_to_blocks(
    numbered: list[tuple[int, list]],
    tracker: structure.SectionTracker,
    sheet_name: str = "",
) -> list[dict]:
    """带真实行号的二维表 → 若干 Markdown 表格块。

    第一列固定是「行号」，值是它在 Excel / CSV 里的真实行号：
    用户看到「第 137 行那个数字对不上」，能立刻回到原表翻到第 137 行核对 ——
    只给数据不给行号，出了问题根本没法定位。
    首行当表头，超长按行切且每块重复表头与行号列。
    """
    clean: list[tuple[int, list[str]]] = [
        (int(no), [_cell_text(cell) for cell in cells]) for no, cells in numbered or []
    ]
    clean = [(no, cells) for no, cells in clean if any(cells)]
    if not clean:
        return []

    # 补齐宽度：Excel 常用「合并单元格」与尾部空列，右侧会缺格
    width = max(len(cells) for _no, cells in clean)
    clean = [(no, cells + [""] * (width - len(cells))) for no, cells in clean]

    header_no, header = clean[0]
    body = clean[1:]
    degraded: list[str] = []
    if not any(header) or _looks_like_data_row(header):
        # 首行不是列名：空行（已过滤，防御性保留）或整行都是数字 / 日期 / 金额。
        # 导出的报表常常没有表头，直接当列名会让「2026-01-01」变成列名，
        # 检索时永远命中不到正确的列 —— 生成列名并如实标记「没识别到表头」。
        if _looks_like_data_row(header):
            degraded.append("首行看起来是数据而非列名，已按无表头处理")
        header = [f"列{i + 1}" for i in range(width)]
        body = clean
        header_no = clean[0][0]

    if not body:
        # 只有一行：不值得做表格，当普通文本，但行号与「不确定」都留下
        return [_block(
            f"[{sheet_name}] 第 {header_no} 行：{' | '.join(header)}" if sheet_name
            else f"第 {header_no} 行：{' | '.join(header)}",
            0, tracker, "text",
            sheet=sheet_name, header_row=header_no,
            row_start=header_no, row_end=header_no,
            low_confidence=True,
            confidence_reason="；".join(degraded + ["只有表头没数据行，未按表格处理"]),
        )]

    blocks: list[dict] = []
    total = len(body)
    for start in range(0, total, _SHEET_ROWS_PER_BLOCK):
        group = body[start:start + _SHEET_ROWS_PER_BLOCK]
        markdown = grid_markdown([["行号"] + header] + [[str(no)] + cells for no, cells in group])
        if not markdown:
            continue
        blocks.append(_block(
            markdown, 0, tracker, "table",
            sheet=sheet_name,
            header_row=header_no,
            row_start=group[0][0],
            row_end=group[-1][0],
            table_rows=len(group) + 1,
            table_cols=width + 1,
            low_confidence=True if degraded else None,
            confidence_reason="；".join(degraded),
        ))
    return blocks


def _load_sheet(content: bytes, suffix: str, filename: str) -> list[dict]:
    """CSV / Excel → 「表名 + 带行号的 Markdown 表格」块。每个工作表当一节。"""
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
        body = _sheet_rows_to_blocks(rows, tracker, sheet_name=name)
        if not body:
            tracker.reset()  # 空工作表（只有空行）不占索引，也别留下章节状态
            continue
        if total > _SHEET_MAX_ROWS:
            truncated.append(f"{name}（共 {total} 行）")
        blocks.append(_block(name, 0, tracker, "text", heading_level=1, sheet=name))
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


def _read_csv(content: bytes) -> list[tuple[int, list]]:
    """CSV：先解决编码（Excel 导出常见 GBK / 带 BOM），再嗅探分隔符。

    行号按记录序号从 1 起（CSV 没有版式行号，序号就是用户看到的行）。
    """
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

    rows = [row for row in csv.reader(io.StringIO(text), dialect)]
    return [(index, row) for index, row in enumerate(rows, start=1)]


def _read_xlsx(content: bytes) -> list[tuple[str, list[tuple[int, list]], int]]:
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

    sheets: list[tuple[str, list[tuple[int, list]], int]] = []
    try:
        for sheet in workbook.worksheets:
            rows: list[tuple[int, list]] = []
            total = 0
            for index, row in enumerate(sheet.iter_rows(values_only=True), start=1):
                total += 1
                # 超出上限仍继续数行（只计数不留数据），截断提示里的「共 N 行」才准
                if len(rows) <= _SHEET_MAX_ROWS:
                    # 行号用 Excel 里的真实行号，用户回原表能直接定位
                    rows.append((index, list(row)))
            sheets.append((sheet.title or "Sheet", rows, total))
    finally:
        workbook.close()
    return sheets


def _read_xls(content: bytes) -> list[tuple[str, list[tuple[int, list]], int]]:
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

    sheets: list[tuple[str, list[tuple[int, list]], int]] = []
    try:
        for sheet in book.sheets():
            rows: list[tuple[int, list]] = []
            for index in range(min(sheet.nrows, _SHEET_MAX_ROWS)):
                rows.append((
                    index + 1,
                    [_xls_cell(xlrd, sheet, index, col) for col in range(sheet.ncols)],
                ))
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


def _load_image(content: bytes, suffix: str, kb_id: str | None = None) -> list[dict]:
    tracker = structure.SectionTracker()
    tracker.push(1, "图片内容")

    blocks: list[dict] = []
    ocr_failed = ""

    # 原图必须留一份：OCR 只给文字，图上还有版式、印章、照片，
    # 「这句识别得对不对」只有回看原图才能确认。
    stored = assets_store.save_image(kb_id, content, suffix) if kb_id else None
    image_key = stored["image_id"] if stored else assets_store.image_id(content)

    if ocr.available():
        try:
            layout = ocr.image_to_layout(content)
        except ocr.OCRError as exc:
            layout = None
            ocr_failed = str(exc)
        if layout:
            for item in layout["blocks"]:
                blocks.append(_block(
                    item["text"], 1, tracker, item["modality"],
                    score=item.get("score"), image_id=image_key,
                ))

    if vision.available():
        try:
            described = vision.describe_image(content)
        except vision.VisionError:
            described = ""
        if described:
            blocks.insert(0, _block(
                f"[图片描述] {described}", 1, tracker, "vision", image_id=image_key
            ))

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


# ------------------------------- 代码 -------------------------------

# 通用定义行：class / function / def / func / fn / interface / struct ...
# 前缀修饰符吃掉 export/public/async 等，否则 Java 的 `public static void` 会漏检。
_GENERIC_DEF = re.compile(
    r"^[ \t]*(?:export\s+|default\s+|public\s+|private\s+|protected\s+|internal\s+|"
    r"static\s+|final\s+|abstract\s+|open\s+|override\s+|async\s+|suspend\s+|"
    r"pub(?:\([^)]*\))?\s+|unsafe\s+)*"
    r"(?P<kind>class|interface|struct|enum|trait|impl|protocol|record|function|func|fn|def|sub|module)\s+"
    r"(?P<name>[A-Za-z_$@][\w$]*)",
    re.M,
)

# 定义关键字 → 统一符号类型（检索与展示只认 function / class / module 三档）
_KIND_MAP = {
    "class": "class", "interface": "class", "struct": "class", "enum": "class",
    "trait": "class", "impl": "class", "protocol": "class", "record": "class",
    "function": "function", "func": "function", "fn": "function",
    "def": "function", "sub": "function",
    "module": "module",
}


def _decode_source(content: bytes) -> str:
    for encoding in ("utf-8", "utf-8-sig", "gb18030", "latin-1"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise DocumentParseError("无法识别代码文件编码，请转存为 UTF-8 后重试。")


def _load_code(content: bytes, suffix: str, filename: str) -> list[dict]:
    """代码文件按「文件 → 类 → 函数」切块，每块都带路径、符号名与行号。

    为什么要专门解析而不是当纯文本塞进去：
    用户问「这个函数怎么实现的」，命中片段如果从函数中间开始，
    模型只能看到半截逻辑；而「哪些文件引用了这个方法」更需要文件路径
    和符号名这样的结构化字段才检索得准。
    """
    text = _decode_source(content)
    if not text.strip():
        return []

    lang = CODE_SUFFIXES.get(suffix, suffix.lstrip("."))
    tracker = structure.SectionTracker()
    tracker.push(1, filename)

    if lang == "python":
        blocks = _python_blocks(text, filename, tracker)
        if blocks:
            return blocks
    blocks = _generic_code_blocks(text, filename, lang, tracker)
    if blocks:
        return blocks
    # 认不出任何定义（配置文件、SQL、纯脚本）：退回整文件一段，但保留路径
    return [_block(text, 0, tracker, "text", file_path=filename, lang=lang,
                   symbol_kind="file", line_start=1,
                   line_end=text.count("\n") + 1)]


def _python_blocks(text: str, filename: str, tracker) -> list[dict]:
    """Python 走 AST：类块给「签名 + 属性 + 方法清单」，每个方法再单独一块。

    类块不整段复制方法体 —— 那会和下面的方法块重复占两倍索引；
    但类块必须能回答「这个类有哪些方法、继承自谁」。
    """
    import ast

    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return []  # 语法不完整（片段文件）就交给通用正则

    lines = text.splitlines()
    blocks: list[dict] = []

    def segment(node) -> str:
        return ast.get_source_segment(text, node) or ""

    def start_line(node) -> int:
        decorators = getattr(node, "decorator_list", None) or []
        first = min([node.lineno] + [d.lineno for d in decorators])
        return max(first, 1)

    def end_line(node) -> int:
        return int(getattr(node, "end_lineno", node.lineno) or node.lineno)

    # 模块头：第一个顶层定义之前的 import / 常量 / docstring
    top_nodes = [
        n for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    ]
    head_end = (start_line(top_nodes[0]) - 1) if top_nodes else len(lines)
    head = "\n".join(lines[:head_end]).strip()
    if head:
        blocks.append(_block(
            f"# 文件 {filename}（共 {len(lines)} 行）\n{head}",
            0, tracker, "code",
            symbol_kind="module", file_path=filename, lang="python",
            line_start=1, line_end=max(head_end, 1),
        ))

    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            blocks.extend(_python_class_blocks(node, filename, tracker, segment, start_line, end_line, ast))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            blocks.append(_python_func_block(node, "", filename, tracker, segment, start_line, end_line))
    return blocks


def _python_class_blocks(node, filename, tracker, segment, start_line, end_line, ast) -> list[dict]:
    """类：一个「类概览」块 + 每个方法一个块（方法块是检索主力）。"""
    import inspect

    header = f"# {filename}:{start_line(node)} class {node.name}"
    doc = ast.get_docstring(node) or ""
    attrs: list[str] = []
    methods: list[str] = []
    for child in node.body:
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            methods.append(f"    {child.name}  # 第 {child.lineno} 行")
        elif isinstance(child, ast.AnnAssign) and isinstance(child.target, ast.Name):
            attrs.append(f"    {child.target.id}")
        elif isinstance(child, ast.Assign):
            for target in child.targets:
                if isinstance(target, ast.Name):
                    attrs.append(f"    {target.id}")

    bases = ", ".join(
        segment(b) or getattr(b, "id", "") for b in getattr(node, "bases", []) or []
    )
    overview = [header]
    if bases:
        overview.append(f"继承自：{bases}")
    if doc:
        overview.append(f'"""\n{doc}\n"""')
    if attrs:
        overview.append("类属性：\n" + "\n".join(attrs[:30]))
    if methods:
        overview.append("方法：\n" + "\n".join(methods[:60]))

    blocks = [_block(
        "\n".join(overview), 0, tracker, "code",
        symbol=node.name, symbol_kind="class", file_path=filename, lang="python",
        line_start=start_line(node), line_end=end_line(node),
    )]

    for child in node.body:
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            blocks.append(_python_func_block(
                child, f"{node.name}.", filename, tracker, segment, start_line, end_line
            ))
    return blocks


def _python_func_block(node, prefix, filename, tracker, segment, start_line, end_line) -> dict:
    name = f"{prefix}{node.name}"
    body = segment(node)
    header = f"# {filename}:{start_line(node)} def {name}"
    return _block(
        f"{header}\n{body}", 0, tracker, "code",
        symbol=name,
        symbol_kind="method" if prefix else "function",
        file_path=filename, lang="python",
        line_start=start_line(node), line_end=end_line(node),
    )


def _generic_code_blocks(text: str, filename: str, lang: str, tracker) -> list[dict]:
    """非 Python：按定义行切段，段尾到下一个定义行之前。

    没有 AST 就只能靠缩进与关键字，会误判（比如字符串里的 'class X'），
    但对「保留函数/类/文件路径」这个目标足够：误判最多多切一段，
    不会丢内容。
    """
    matches = list(_GENERIC_DEF.finditer(text))
    if not matches:
        return []

    lines = text.splitlines()
    line_starts = [0]
    for line in lines:
        line_starts.append(line_starts[-1] + len(line) + 1)

    def line_of(offset: int) -> int:
        lo, hi = 0, len(lines)
        while lo < hi:
            mid = (lo + hi) // 2
            if line_starts[mid] <= offset:
                lo = mid + 1
            else:
                hi = mid
        return max(lo, 1)

    blocks: list[dict] = []
    first_line = line_of(matches[0].start())
    head = "\n".join(lines[:first_line - 1]).strip()
    if head:
        blocks.append(_block(
            f"# 文件 {filename}（共 {len(lines)} 行）\n{head}",
            0, tracker, "code",
            symbol_kind="module", file_path=filename, lang=lang,
            line_start=1, line_end=first_line - 1,
        ))

    for index, match in enumerate(matches):
        start = match.start()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        if not body:
            continue
        start_no = line_of(start)
        end_no = line_of(max(end - 1, start))
        name = match.group("name")
        kind = _KIND_MAP.get(match.group("kind"), "function")
        blocks.append(_block(
            f"# {filename}:{start_no} {kind} {name}\n{body}",
            0, tracker, "code",
            symbol=name, symbol_kind=kind, file_path=filename, lang=lang,
            line_start=start_no, line_end=end_no,
        ))
    return blocks
