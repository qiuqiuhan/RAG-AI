"""切片：把解析块变成检索单元。五种策略，各有适用场景。

| 策略 | 适用 | 行为 |
|---|---|---|
| paragraph | 通用（默认） | 相邻段落拼到接近 chunk_size，句子边界优先，不跨页 / 章节 / 模态 |
| heading | 手册、规范、SOP | 按标题层级切，每块都带上「2 产品规格 > 2.1 SC-55」的路径 |
| sentence | 问答、条款、法规 | 严格按句聚合，绝不切断一句话 |
| fixed | 表格密集、排版混乱 | 固定字符窗口滑动，行为最可预测 |
| table | 参数表、报价单 | 表格整块保留（超长按行切并重复表头），正文按段落 |

超长文本的二次切分交给 LangChain 的 `RecursiveCharacterTextSplitter`
（分隔符按中文标点优先级降级，见 `_text_splitter`）。

所有策略都遵守同一组约束：
- 片段不跨页、不跨章节、不跨模态（正文和表格不混在一块里）；
- overlap 只从块尾部取整句，不会从半句话开始；
- 输出 {"text", "page", "section", "section_path", "modality"}，与向量库 metadata 对齐。
"""

import re

from src.config import CHUNK_OVERLAP, CHUNK_SIZE, CHUNK_STRATEGY

# 中文与英文的句子结束符
_SENTENCE_END = re.compile(r"(?<=[。！？；!?;])|(?<=\n)")

STRATEGIES: dict[str, str] = {
    "paragraph": "段落优先（默认）",
    "heading": "按标题层级",
    "sentence": "按句子聚合",
    "fixed": "固定窗口",
    "table": "表格独立成块",
}

_strategy_cache: str | None = None


def normalize_strategy(name: str | None) -> str:
    value = str(name or "").strip().lower()
    return value if value in STRATEGIES else "paragraph"


def current_strategy() -> str:
    """当前切片策略：数据库设置优先（界面可改），否则读环境变量。"""
    global _strategy_cache
    if _strategy_cache:
        return _strategy_cache

    value = CHUNK_STRATEGY
    try:
        from src import db

        stored = db.get_setting("chunk_strategy")
        if isinstance(stored, str) and stored:
            value = stored
    except Exception:
        pass  # 没有数据库（单测 / CLI 首次运行）就按环境变量走

    _strategy_cache = normalize_strategy(value)
    return _strategy_cache


def set_strategy(name: str) -> str:
    """切换策略。改完必须重建索引，否则新旧切片混在一个库里。"""
    global _strategy_cache
    value = normalize_strategy(name)
    from src import db

    db.set_setting("chunk_strategy", value)
    _strategy_cache = value
    return value


def _meta(block: dict) -> dict:
    return {
        "page": int(block.get("page", 0) or 0),
        "section": str(block.get("section", "") or ""),
        "section_path": str(block.get("section_path", "") or ""),
        "modality": str(block.get("modality", "text") or "text"),
        "heading_level": int(block.get("heading_level", 0) or 0),
    }


def _same_context(left: dict, right: dict) -> bool:
    """两个块是否属于同一个语义上下文（同页、同章节、同模态）。"""
    return (
        left["page"] == right["page"]
        and left["section_path"] == right["section_path"]
        and left["section"] == right["section"]
        and left["modality"] == right["modality"]
    )


def chunk_blocks(
    blocks: list[dict],
    chunk_size: int = CHUNK_SIZE,
    overlap: int = CHUNK_OVERLAP,
    strategy: str | None = None,
) -> list[dict]:
    """把解析出的块合并成检索单元。"""
    if chunk_size <= 0:
        raise ValueError("chunk_size 必须大于 0")
    if overlap < 0 or overlap >= chunk_size:
        raise ValueError("overlap 必须 >= 0 且小于 chunk_size")

    picked = normalize_strategy(strategy) if strategy else current_strategy()

    if picked == "fixed":
        return _chunk_fixed(blocks, chunk_size, overlap)
    if picked == "sentence":
        return _chunk_sentence(blocks, chunk_size, overlap)
    if picked == "table":
        return _chunk_table_aware(blocks, chunk_size, overlap)
    return _chunk_flow(blocks, chunk_size, overlap, with_heading=picked == "heading")


# ---------------------------- 段落 / 标题策略 ----------------------------


def _chunk_flow(
    blocks: list[dict],
    chunk_size: int,
    overlap: int,
    with_heading: bool = False,
) -> list[dict]:
    """段落优先的合并；with_heading=True 时按标题切并给每块加标题路径。

    相邻块会被拼到接近 chunk_size，段落边界优先保留；
    超长段落再按句子切，避免硬切汉字。
    """
    chunks: list[dict] = []
    buffer: list[str] = []
    buffer_len = 0
    meta = _meta({"page": 0, "section": "", "section_path": "", "modality": "text"})
    prefix = ""

    def flush():
        nonlocal buffer, buffer_len
        if buffer:
            body = "\n".join(buffer).strip()
            if body:
                # 表格不加标题前缀：加了 Markdown 表头就不是第一行了，渲染会坏
                use_prefix = prefix and meta["modality"] != "table"
                text = f"【{prefix}】\n{body}" if use_prefix else body
                chunks.append({"text": text, **meta})
            buffer = []
            buffer_len = 0

    for block in blocks:
        text = str(block.get("text", "")).strip()
        if not text:
            continue

        block_meta = _meta(block)
        level = block_meta["heading_level"]

        # 表格不能进按句子打包的流程：切出来的片段只剩数据行、没有列名
        pieces = _table_pieces(block, chunk_size)
        if pieces is not None:
            flush()
            chunks.extend(pieces)
            continue

        if with_heading and level > 0:
            # 标题单独成块：标题本身也是可检索的内容（用户常直接问章节名）
            flush()
            path = block_meta["section_path"] or block_meta["section"] or text
            chunks.append({"text": text, **block_meta})
            prefix = path
            continue

        # 页码、章节、模态变化时先结算：否则一个片段会横跨两页/图和正文，
        # 引用位置就会指错，重叠也没有跨语义边界的必要。
        if buffer and not _same_context(block_meta, meta):
            flush()
            if with_heading:
                prefix = block_meta["section_path"] or block_meta["section"]

        budget = chunk_size - (len(prefix) + 2 if prefix else 0)
        budget = max(budget, max(60, chunk_size // 2))

        for piece in _split_long(text, budget):
            if not buffer:
                meta = block_meta
                if with_heading:
                    prefix = block_meta["section_path"] or block_meta["section"]

            # 放不下就结算当前块，并把尾部若干句作为重叠带进下一块
            if buffer and buffer_len + len(piece) + 1 > budget:
                tail, tail_len = _overlap_tail(buffer, overlap)
                flush()
                buffer = tail
                buffer_len = tail_len
                meta = block_meta

            buffer.append(piece)
            buffer_len += len(piece) + 1

    flush()
    return chunks


def _overlap_tail(buffer: list[str], overlap: int) -> tuple[list[str], int]:
    """从当前块尾部取不超过 overlap 个字符的若干片段。"""
    if overlap <= 0:
        return [], 0

    tail: list[str] = []
    length = 0
    for item in reversed(buffer):
        if length + len(item) + 1 > overlap:
            break
        tail.insert(0, item)
        length += len(item) + 1
    return tail, length


def _text_splitter(chunk_size: int, overlap: int = 0):
    """LangChain 递归字符切分器（中文标点优先作为分隔符）。

    分隔符从段落 → 换行 → 句末标点 → 分句标点 → 空格 → 单字逐级降级；
    `keep_separator="end"` 让句号等标点留在前一片段末尾，保证片段不丢标点。
    """
    from langchain_text_splitters import RecursiveCharacterTextSplitter

    return RecursiveCharacterTextSplitter(
        chunk_size=chunk_size,
        chunk_overlap=overlap,
        length_function=len,
        separators=[
            "\n\n", "\n", "。", "！", "？", "；", "!", "?", ";", ".", "，", ",", " ", "",
        ],
        keep_separator="end",
        strip_whitespace=True,
    )


def _split_long(text: str, chunk_size: int) -> list[str]:
    """把超长文本按 LangChain RecursiveCharacterTextSplitter 打包成不超过 chunk_size 的片段。"""
    if len(text) <= chunk_size:
        return [text]

    pieces = _text_splitter(chunk_size).split_text(text)
    return [piece.strip() for piece in pieces if piece and piece.strip()]


# ---------------------------- 句子策略 ----------------------------


def _chunk_sentence(blocks: list[dict], chunk_size: int, overlap: int) -> list[dict]:
    """严格按句聚合：每块都是完整句子，适合条款、问答、法规。"""
    chunks: list[dict] = []
    meta = _meta({"page": 0, "section": "", "section_path": "", "modality": "text"})
    buffer: list[str] = []
    buffer_len = 0

    def flush():
        nonlocal buffer, buffer_len
        if buffer:
            text = "".join(buffer).strip()
            if text:
                chunks.append({"text": text, **meta})
            buffer = []
            buffer_len = 0

    for block in blocks:
        text = str(block.get("text", "")).strip()
        if not text:
            continue
        block_meta = _meta(block)

        pieces = _table_pieces(block, chunk_size)
        if pieces is not None:
            flush()
            chunks.extend(pieces)
            continue

        if buffer and not _same_context(block_meta, meta):
            flush()

        for sentence in _sentences(text):
            if not buffer:
                meta = block_meta
            if buffer and buffer_len + len(sentence) > chunk_size:
                tail = _sentence_tail(buffer, overlap)
                flush()
                buffer = tail
                buffer_len = sum(len(s) for s in tail)
                meta = block_meta
            if len(sentence) > chunk_size:
                # 超长单句只能硬切，但至少每块仍以句子起头
                for start in range(0, len(sentence), chunk_size):
                    piece = sentence[start:start + chunk_size].strip()
                    if piece:
                        chunks.append({"text": piece, **block_meta})
                continue
            buffer.append(sentence)
            buffer_len += len(sentence)

    flush()
    return chunks


def _sentences(text: str) -> list[str]:
    parts = [p for p in _SENTENCE_END.split(text) if p and p.strip()]
    return parts or [text]


def _sentence_tail(buffer: list[str], overlap: int) -> list[str]:
    if overlap <= 0:
        return []
    tail: list[str] = []
    length = 0
    for item in reversed(buffer):
        if length + len(item) > overlap and tail:
            break
        tail.insert(0, item)
        length += len(item)
    return tail


# ---------------------------- 固定窗口策略 ----------------------------


def _chunk_fixed(blocks: list[dict], chunk_size: int, overlap: int) -> list[dict]:
    """固定字符窗口滑动。行为最可预测，适合排版混乱、超长无标点的文本。"""
    step = max(chunk_size - overlap, 1)
    chunks: list[dict] = []
    meta = _meta({"page": 0, "section": "", "section_path": "", "modality": "text"})

    buffer: list[dict] = []  # [(text, meta)]
    total = 0

    def emit():
        nonlocal buffer, total
        if not buffer:
            return
        window: list[str] = []
        window_meta = buffer[0][1]
        for text, item_meta in buffer:
            if window and not _same_context(item_meta, window_meta):
                break
            window.append(text)
        joined = " ".join(window)
        for start in range(0, len(joined), step):
            piece = joined[start:start + chunk_size].strip()
            if piece:
                chunks.append({"text": piece, **window_meta})
        buffer = []
        total = 0

    for block in blocks:
        text = str(block.get("text", "")).strip()
        if not text:
            continue
        block_meta = _meta(block)

        pieces = _table_pieces(block, chunk_size)
        if pieces is not None:
            emit()
            chunks.extend(pieces)
            continue

        if buffer and not _same_context(block_meta, meta):
            emit()
        if not buffer:
            meta = block_meta

        buffer.append((text, block_meta))
        total += len(text) + 1
        if total >= chunk_size * 2:
            emit()

    emit()
    return chunks


# ---------------------------- 表格感知策略 ----------------------------


def _table_pieces(block: dict, chunk_size: int) -> list[dict] | None:
    """表格块超长时按行切并重复表头，返回片段列表；不适用时返回 None。

    三种策略（段落 / 句子 / 固定窗口）都靠它绕开按句子或按字符的切法，
    否则切出来的片段只剩数据行，没有列名。
    """
    if not _is_table(block):
        return None
    text = str(block.get("text", "")).strip()
    if not text or len(text) <= chunk_size:
        return None
    meta = _meta(block)
    meta["modality"] = "table"
    return [{"text": piece, **meta} for piece in _split_table(text, chunk_size)]


def _is_table(block: dict) -> bool:
    if str(block.get("modality") or "") == "table":
        return True
    text = str(block.get("text") or "").lstrip()
    return text.startswith("|") and "\n|" in text


def _chunk_table_aware(blocks: list[dict], chunk_size: int, overlap: int) -> list[dict]:
    """表格整块保留，超长按行切并重复表头；正文仍按段落策略处理。"""
    chunks: list[dict] = []
    plain: list[dict] = []

    def flush_plain():
        if plain:
            chunks.extend(_chunk_flow(plain, chunk_size, overlap, with_heading=False))
            plain.clear()

    for block in blocks:
        if not _is_table(block):
            plain.append(block)
            continue

        flush_plain()
        text = str(block.get("text", "")).strip()
        if not text:
            continue
        meta = _meta(block)
        meta["modality"] = "table"
        chunks.extend(
            {"text": piece, **meta} for piece in _split_table(text, chunk_size)
        )

    flush_plain()
    return chunks


def _split_table(text: str, chunk_size: int) -> list[str]:
    """小于 chunk_size 的表格整张保留；大表按行切，每块都重复表头。

    实现统一放在 text_utils.split_markdown_table —— 扫描件 OCR 表格与解析期
    表格走的是同一套切分规则，不在这里各写一份。
    """
    from src.text_utils import split_markdown_table

    return split_markdown_table(text, chunk_size)


# ---------------------------- 兼容入口 ----------------------------


def chunk_text(text: str, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP):
    """纯文本入口，方便单独测试切片行为。"""
    return chunk_blocks(
        [{"text": text, "page": 0, "section": ""}],
        chunk_size=chunk_size,
        overlap=overlap,
        strategy="paragraph",
    )
