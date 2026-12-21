"""文档结构识别：把「一堆文字」还原成「第几章第几节」。

三种来源各有一个入口，产出统一的标题层级（1=一级标题，0=正文）：
- PDF：没有大纲信息，只能从字号推断 —— 全文出现字符数最多的字号是正文，
  比它大的字号按大小降序排成一、二、三级标题；
- DOCX：读段落样式（Heading 1 / 标题 1）；
- Markdown：读 # 的个数。

识别到层级后，块的 section 记「最近一级标题」，section_path 记完整路径
（如「2 产品规格 > 2.1 SC-55」），切片时标题路径还能拼回片段开头，
避免「支持壁挂」这种脱离上下文的碎片被检索出来却不知道在讲什么。
"""

from __future__ import annotations

import re

_MD_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_NUMBERED = re.compile(r"^\s*(第[一二三四五六七八九十百]+[章节]|\d+(\.\d+)*[、.\s])")
_DOCX_LEVEL = re.compile(r"^(?:heading|标题)\s*([1-9])$", re.IGNORECASE)
_MAX_LEVEL = 3


def markdown_heading(line: str) -> tuple[int, str] | None:
    match = _MD_HEADING.match(line.strip())
    if not match:
        return None
    title = match.group(2).strip().rstrip("#").strip()
    if not title:
        return None
    return min(len(match.group(1)), 6), title


def docx_level(style_name: str) -> int:
    """Heading 1 / 标题 2 → 层级；正文样式返回 0。"""
    name = (style_name or "").strip()
    if not name:
        return 0
    match = _DOCX_LEVEL.match(name)
    if match:
        return int(match.group(1))
    lowered = name.lower()
    if lowered in {"title", "标题"}:
        return 1
    if lowered in {"subtitle", "副标题"}:
        return 2
    return 0


class SectionTracker:
    """维护「当前在哪个章节」。标题栈按层级压栈，正文块据此打路径。"""

    def __init__(self) -> None:
        self._stack: list[tuple[int, str]] = []

    def reset(self) -> None:
        self._stack.clear()

    def push(self, level: int, title: str) -> None:
        title = _clean(title)
        if not title:
            return
        if level <= 0:
            return
        # 同级或更深的旧标题全部出栈：新的一级标题意味着一章重新开始
        while self._stack and self._stack[-1][0] >= level:
            self._stack.pop()
        self._stack.append((level, title))

    @property
    def section(self) -> str:
        """最近一级标题（沿用旧字段语义，引用里显示「出自哪一节」）。"""
        return self._stack[-1][1] if self._stack else ""

    @property
    def path(self) -> str:
        """完整标题路径，最多三级，避免 metadata 过长。"""
        return " > ".join(title for _level, title in self._stack[-_MAX_LEVEL:])


def _clean(text: str) -> str:
    from src.text_utils import squash_ws

    return squash_ws(text, 60)


# ---------------------------- PDF 字号 → 标题层级 ----------------------------


def pdf_size_levels(doc) -> dict[float, int]:
    """统计全文 span 字号，返回 {字号: 标题层级}。

    正文判定：占字符数最多的字号（正文总是绝大多数文字）。
    标题判定：比正文明显大（+8% 以上），且自身字符数不超过全文的 40%
    —— 表格单元格、注释常常也用固定字号，但它们字符量大，不会被误判成标题。
    """
    counts: dict[float, int] = {}

    for page in doc:
        try:
            data = page.get_text("dict")
        except Exception:
            continue
        for block in data.get("blocks", []):
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    text = str(span.get("text") or "").strip()
                    if not text:
                        continue
                    size = round(float(span.get("size") or 0) * 2) / 2
                    if size <= 0:
                        continue
                    counts[size] = counts.get(size, 0) + len(text)

    if not counts:
        return {}

    total = sum(counts.values())

    # 正文按「长行」判定：表格单元格、页码这类短 span 不参与，
    # 否则一张参数表能把 10pt 顶成正文、把真正的正文挤成标题。
    long_counts: dict[float, int] = {}
    for page in doc:
        try:
            data = page.get_text("dict")
        except Exception:
            continue
        for block in data.get("blocks", []):
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    text = str(span.get("text") or "").strip()
                    if len(text) < 15:
                        continue
                    size = round(float(span.get("size") or 0) * 2) / 2
                    if size > 0:
                        long_counts[size] = long_counts.get(size, 0) + len(text)

    body_counts = long_counts if sum(long_counts.values()) >= total * 0.15 else counts
    body_total = sum(body_counts.values())
    body = max(body_counts.items(), key=lambda kv: kv[1])[0]
    floor = max(body * 1.08, body + 0.5)

    candidates = sorted(
        (
            size
            for size, chars in counts.items()
            if size >= floor and chars <= body_total * 0.45
        ),
        reverse=True,
    )
    return {size: index for index, size in enumerate(candidates[:_MAX_LEVEL], start=1)}


def pdf_line_level(line: dict, levels: dict[float, int]) -> tuple[int, str]:
    """判断 PDF 的一行是不是标题，返回 (层级, 文本)。"""
    spans = [s for s in line.get("spans", []) if str(s.get("text") or "").strip()]
    if not spans or not levels:
        return 0, ""

    text = _clean("".join(str(s.get("text") or "") for s in spans))
    if not text or len(text) > 60:
        return 0, ""
    # 目录行、页码行、纯数字行不是标题
    if re.fullmatch(r"[\d\s.、·\-—]+", text):
        return 0, ""

    sizes = [round(float(s.get("size") or 0) * 2) / 2 for s in spans]
    level = min((levels.get(size, 99) for size in sizes), default=99)
    if level == 99:
        return 0, ""
    # 带编号的行更可能是真标题（「2.1 产品参数」）；无编号但字号够大也认。
    # 长文本混排字号说明是正文里插了个大字，不算标题。
    if len(text) > 30 and len(set(sizes)) > 1 and not _NUMBERED.match(text):
        return 0, ""
    return level, text
