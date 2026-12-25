"""本地 OCR：给扫描版 PDF、图片、文档内嵌图补上文字。

用 rapidocr-onnxruntime：纯 CPU、模型随包安装（约 15MB），
不需要额外装 Tesseract 或 CUDA，中文识别够用。
未安装时整个功能自动降级：扫描件提示安装，普通文本照常工作。

**版面还原**（OCR_LAYOUT=true，默认开）：
rapidocr 返回的是「文本框 + 文字」而不是按行排好的文本，直接按顺序拼接会把
一张两栏排版的说明书读成左右交错的两句话。这里按坐标做两件事：
1. 行内按 x 排序、按间距决定要不要补空格 —— 一句话被切成多块也能拼回去；
2. 列对齐的多行还原成 Markdown 表格 —— 扫描件里的报价单、参数表不再丢结构。
"""

from __future__ import annotations

import io
import re

from src.config import OCR_ENABLED, OCR_LAYOUT, OCR_MIN_SCORE, OCR_DPI
from src.limits import ocr_slot

_engine = None
_load_error = ""

_ASCII_END = re.compile(r"[A-Za-z0-9%\)\]]$")
_ASCII_START = re.compile(r"^[A-Za-z0-9\(\[]")


class OCRError(RuntimeError):
    """OCR 引擎不可用或识别失败。"""


def available() -> bool:
    try:
        import rapidocr_onnxruntime  # noqa: F401
    except Exception:
        return False
    return True


def status() -> dict:
    """给界面用的一句话状态：有没有装、有没有开。"""
    return {
        "available": available(),
        "enabled": bool(OCR_ENABLED),
        "layout": bool(OCR_LAYOUT),
        "error": _load_error,
    }


def dpi() -> int:
    return max(120, min(int(OCR_DPI), 400))


def _get_engine():
    global _engine, _load_error
    if _engine is not None:
        return _engine
    if not OCR_ENABLED:
        raise OCRError("OCR 已在配置中关闭（OCR_ENABLED=false）。")
    if not available():
        _load_error = (
            "未安装 OCR 依赖。执行：\n"
            ".venv\\Scripts\\pip install rapidocr-onnxruntime\n"
            "（或 pip install -r requirements.txt）"
        )
        raise OCRError(_load_error)

    from rapidocr_onnxruntime import RapidOCR

    try:
        _engine = RapidOCR()
    except Exception as exc:
        _load_error = f"OCR 引擎加载失败：{type(exc).__name__}: {exc}"
        raise OCRError(_load_error) from exc
    return _engine


def _open_image(content: bytes):
    from PIL import Image

    try:
        image = Image.open(io.BytesIO(content)).convert("RGB")
    except Exception as exc:
        raise OCRError(f"无法读取图片：{exc}") from exc

    # 超大图先缩一下：再大对识别精度没有帮助，只会拖慢并吃内存
    if max(image.size) > 2600:
        image.thumbnail((2600, 2600))
    return image


def _raw_boxes(content: bytes) -> list[dict]:
    """识别一张图，返回 [{box, text, score}]（已按置信度过滤）。"""
    engine = _get_engine()
    import numpy as np

    image = _open_image(content)
    try:
        # OCR 是纯 CPU 的重活，同一时刻只放进来 N 个（默认 1），
        # 批量入库时其余任务在门外排队，而不是一起把 CPU 抢满。
        with ocr_slot():
            result, _elapsed = engine(np.array(image))
    except Exception as exc:
        raise OCRError(f"OCR 识别失败：{type(exc).__name__}: {exc}") from exc

    items: list[dict] = []
    for entry in result or []:
        if len(entry) < 3:
            continue
        box, text, score = entry[0], entry[1], entry[2]
        try:
            if float(score) < OCR_MIN_SCORE:
                continue
        except (TypeError, ValueError):
            pass
        cleaned = str(text or "").strip()
        bbox = _bbox(box)
        if cleaned and bbox:
            items.append({"text": cleaned, "box": bbox, "score": float(score or 0)})
    return items


def _bbox(box):
    try:
        xs = [float(point[0]) for point in box]
        ys = [float(point[1]) for point in box]
    except (TypeError, ValueError, IndexError):
        return None
    if not xs or not ys:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def image_to_text(content: bytes) -> str:
    """识别一张图片里的文字。失败抛 OCRError。"""
    layout = image_to_layout(content)
    return layout["text"]


def image_to_layout(content: bytes) -> dict:
    """识别 + 版面还原。

    返回：
      text      还原后的整页文本（表格已转成 Markdown，保留在正文里）
      lines     按行还原的纯文本行
      blocks    按版面拆好的块 [{"text", "modality", "score"}]，表格块 modality="table"
      tables    识别出的表格数量
      score_avg / score_min  整页置信度（用于文档级「这份扫描件靠不靠得住」）

    每个块都带 ``score``：片段元数据里的 ocr_score 就是从这儿来的，
    引用时能直接告诉用户「这句是识别出来的，置信度 0.83」。
    """
    items = _raw_boxes(content)
    if not items:
        return {"text": "", "lines": [], "blocks": [], "tables": 0,
                "score_avg": 0.0, "score_min": 0.0}

    if not OCR_LAYOUT:
        lines = [item["text"] for item in items]
        text = "\n".join(lines)
        score = _mean([item["score"] for item in items])
        return {
            "text": text,
            "lines": lines,
            "blocks": [{"text": text, "modality": "ocr", "score": score}] if text else [],
            "tables": 0,
            "score_avg": score,
            "score_min": _min([item["score"] for item in items]),
        }

    rows = _group_rows(items)
    segments = _detect_tables(rows)

    blocks: list[dict] = []
    plain: list[str] = []
    plain_scores: list[float] = []
    table_count = 0

    def flush_plain():
        if plain:
            joined = "\n".join(plain).strip()
            if joined:
                blocks.append({
                    "text": joined,
                    "modality": "ocr",
                    "score": _mean(plain_scores),
                })
            plain.clear()
            plain_scores.clear()

    for segment in segments:
        if segment["kind"] == "table":
            flush_plain()
            markdown = _table_markdown(segment["rows"])
            if markdown:
                table_count += 1
                blocks.append({
                    "text": markdown,
                    "modality": "table",
                    "score": _mean([row["score"] for row in segment["rows"]]),
                })
        else:
            plain.append(segment["text"])
            plain_scores.append(float(segment.get("score") or 0.0))

    flush_plain()

    text = "\n".join(block["text"] for block in blocks).strip()
    return {
        "text": text,
        "lines": [s["text"] for s in segments if s["kind"] == "line"],
        "blocks": blocks,
        "tables": table_count,
        "score_avg": _mean([item["score"] for item in items]),
        "score_min": _min([item["score"] for item in items]),
    }


def _mean(values: list[float]) -> float:
    values = [float(v) for v in values if isinstance(v, (int, float))]
    if not values:
        return 0.0
    return round(sum(values) / len(values), 3)


def _min(values: list[float]) -> float:
    values = [float(v) for v in values if isinstance(v, (int, float))]
    return round(min(values), 3) if values else 0.0


def _group_rows(items: list[dict]) -> list[dict]:
    """按纵向重叠把文本框聚成行，行内按 x 排序后拼接成一句话。"""
    ordered = sorted(items, key=lambda it: (it["box"][1], it["box"][0]))
    rows: list[dict] = []

    for item in ordered:
        x0, y0, x1, y1 = item["box"]
        height = max(y1 - y0, 1.0)
        target = None
        best = 0.0
        for row in rows:
            ry0, ry1 = row["top"], row["bottom"]
            overlap = min(y1, ry1) - max(y0, ry0)
            if overlap <= 0:
                continue
            ratio = overlap / max(min(height, ry1 - ry0), 1.0)
            if ratio > max(0.45, best):
                best, target = ratio, row
        if target is None:
            rows.append({
                "cells": [item],
                "top": y0,
                "bottom": y1,
                "height": height,
            })
        else:
            target["cells"].append(item)
            target["top"] = min(target["top"], y0)
            target["bottom"] = max(target["bottom"], y1)
            target["height"] = max(target["height"], height)

    rows.sort(key=lambda row: row["top"])
    for row in rows:
        row["cells"].sort(key=lambda it: it["box"][0])
        row["text"] = _join_cells(row["cells"], row["height"])
        # 一行拼了多个文本框：取平均分，作为这一行的识别置信度
        row["score"] = _mean([cell["score"] for cell in row["cells"]])
    return rows


def _join_cells(cells: list[dict], height: float) -> str:
    """行内拼接：间距大就用空格，紧邻的中文直接连，两个 ASCII 词之间补空格。"""
    text = ""
    prev = None
    for cell in cells:
        if prev is None:
            text = cell["text"]
        else:
            gap = cell["box"][0] - prev["box"][2]
            if gap > max(4.0, 0.7 * height):
                text += " " + cell["text"]
            elif _ASCII_END.search(prev["text"]) and _ASCII_START.search(cell["text"]):
                text += " " + cell["text"]
            else:
                text += cell["text"]
        prev = cell
    return text.strip()


def _detect_tables(rows: list[dict]) -> list[dict]:
    """把连续、每行多个单元格、且列起点对齐的行识别成表格。"""
    segments: list[dict] = []
    index = 0
    total = len(rows)

    while index < total:
        if len(rows[index]["cells"]) < 2:
            segments.append({
                "kind": "line",
                "text": rows[index]["text"],
                "score": rows[index]["score"],
            })
            index += 1
            continue

        group = [rows[index]]
        cursor = index + 1
        while cursor < total and len(rows[cursor]["cells"]) >= 2:
            group.append(rows[cursor])
            cursor += 1

        columns = _column_axes(group)
        if len(group) >= 2 and len(columns) >= 2:
            segments.append({
                "kind": "table",
                "rows": group,
                "columns": columns,
            })
        else:
            for row in group:
                segments.append({
                    "kind": "line",
                    "text": row["text"],
                    "score": row["score"],
                })
        index = cursor

    return segments


def _column_axes(rows: list[dict]) -> list[float]:
    """把组内所有单元格的起点 x 聚成列轴（容差跟行高走，扫描件有倾斜也能对上）。"""
    starts: list[tuple[float, float]] = []
    for row in rows:
        tol = max(6.0, 0.6 * row["height"])
        for cell in row["cells"]:
            starts.append((cell["box"][0], tol))

    starts.sort(key=lambda item: item[0])
    axes: list[float] = []
    for x, tol in starts:
        if axes and abs(x - axes[-1]) <= tol:
            continue
        axes.append(x)
    return axes


def _table_markdown(rows: list[dict]) -> str:
    """按列轴把每行的单元格落到格子里，输出 Markdown 表格。"""
    axes = _column_axes(rows)
    if len(axes) < 2:
        return ""

    grid: list[list[str]] = []
    for row in rows:
        tol = max(8.0, 0.9 * row["height"])
        cells = [""] * len(axes)
        for cell in row["cells"]:
            index = 0
            for pos, axis in enumerate(axes):
                if abs(cell["box"][0] - axis) <= tol:
                    index = pos
                    break
            else:
                index = min(range(len(axes)), key=lambda p: abs(cell["box"][0] - axes[p]))
            cells[index] = (cells[index] + " " + cell["text"]).strip() if cells[index] else cell["text"]
        if any(cells):
            grid.append(cells)

    if len(grid) < 2:
        return ""

    # 表格拼装与转义统一走 text_utils，避免和解析期表格各写一套 esc
    from src.text_utils import grid_markdown

    return grid_markdown(grid)


def image_to_blocks(content: bytes) -> list[dict]:
    """OCR 一张图，按版面拆成块；表格单独成块，供 chunker 独立处理。"""
    return image_to_layout(content)["blocks"]


def pdf_page_layout(page) -> dict:
    """把 PDF 的某一页渲染成图片再做版面还原。page 是 pymupdf 的 Page。"""
    try:
        pixmap = page.get_pixmap(dpi=dpi())
        png = pixmap.tobytes("png")
    except Exception as exc:
        raise OCRError(f"PDF 页面渲染失败：{exc}") from exc
    return image_to_layout(png)


def pdf_page_to_text(page) -> str:
    """兼容旧接口：只取整页文字。"""
    return pdf_page_layout(page)["text"]
