"""切片：把解析块变成检索单元。八种策略，按文档形态选。

| 策略 | 适用 | 行为 |
|---|---|---|
| paragraph | 通用（默认） | 相邻段落拼到接近 chunk_size，句子边界优先，不跨页 / 章节 / 模态 |
| heading | 手册、规范、SOP | 按标题层级切，每块都带上「2 产品规格 > 2.1 SC-55」的路径 |
| clause | 合同、法规、制度 | 按「第X条 / 3.2.1 / (一) / Article 5」条款编号切，一条一块 |
| sentence | 问答、短条款 | 严格按句聚合，绝不切断一句话 |
| semantic | 长文、会议记录 | 相邻句子向量相似度跌破阈值即为话题切换点 |
| fixed | 表格密集、排版混乱 | 固定字符窗口滑动，行为最可预测 |
| table | 参数表、报价单 | 表格整块保留（超长按行切并重复表头），正文按段落 |
| code | 源码文件 | 按函数 / 类切，保留函数名、类名、文件路径与行号 |

三段式约束（长度不再是「一个数字」）：
- chunk_size   目标长度，尽量不超过；
- overlap      相邻块重叠，从整句尾部取，不会从半句话开始；
- max_size     硬上限，目标长度撑不住的长段落（整页表格、超长条款）
               必须再切，避免单块把模型窗口撑爆。

父子切片（`build_parents`）：子块短而聚焦，负责被检索；父块是同一章节
若干子块的原文，负责被返回给模型。长文档只给模型 300 字的碎片，
它答不了「这一章到底讲了什么」—— 父块就是为这个问题存在的。

所有策略都遵守同一组约束：
- 片段不跨页、不跨章节、不跨模态（正文和表格不混在一块里）；
- 输出 {"text", "page", "section", "section_path", "modality", ...}，
  与向量库 metadata 对齐；OCR 来源的块额外带 ocr_score（置信度）。
"""

import re

from src.config import (
    CHUNK_MAX_SIZE,
    CHUNK_OVERLAP,
    CHUNK_PROFILES,
    CHUNK_SIZE,
    CHUNK_STRATEGY,
    PARENT_MAX_CHARS,
    PARENT_MAX_CHUNKS,
    PARENT_MIN_CHUNKS,
    SEMANTIC_BREAK,
    SEMANTIC_MAX_SENTENCES,
)

# 中文与英文的句子结束符
_SENTENCE_END = re.compile(r"(?<=[。！？；!?;])|(?<=\n)")

STRATEGIES: dict[str, str] = {
    "paragraph": "段落优先（默认）",
    "heading": "按标题层级",
    "clause": "按条款编号",
    "sentence": "按句子聚合",
    "semantic": "按语义断点",
    "fixed": "固定窗口",
    "table": "表格独立成块",
    "code": "按函数/类",
}

# 从解析块原样带到片段元数据的定位字段。少一个都会让引用「说不清出处」：
# 表格位置与表头、工作表与行区间、列表层级、原图 id、代码符号与行号、条款编号。
_LOCATION_KEYS = (
    "page_rect",
    "table_index",
    "table_rows",
    "table_cols",
    "sheet",
    "header_row",
    "row_start",
    "row_end",
    "list_level",
    "image_id",
    "header",
    "symbol",
    "symbol_kind",
    "line_start",
    "line_end",
    "file_path",
    "lang",
    "clause",
)

# 条款边界：中文法规「第X条」、多级编号「3.2.1」、括号编号「（二）」、英文 Article 5
_CLAUSE_START = re.compile(
    r"^(?:"
    r"第[一二三四五六七八九十百千零〇\d]+[条款项章节]"
    r"|[（(][一二三四五六七八九十百零〇\d]+[）)]"
    r"|\d+(?:\.\d+){1,4}[\s、.．]"
    r"|\d+[、.．]\s*[^\d]"
    r"|(?:Article|ARTICLE|Section|SECTION|Clause)\s+\d+"
    r")"
)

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


def explicit_strategy() -> str | None:
    """用户显式选过的策略（数据库设置）；没选过返回 None。

    没选过时不应该拿环境变量里的默认值去压掉「按文档类型分档」——
    表格文档本来就该按表格切、代码文件本来就该按函数切。
    """
    try:
        from src import db

        stored = db.get_setting("chunk_strategy")
        if isinstance(stored, str) and stored.strip():
            return normalize_strategy(stored)
    except Exception:
        pass
    return None


def set_strategy(name: str) -> str:
    """切换策略。改完必须重建索引，否则新旧切片混在一个库里。"""
    global _strategy_cache
    value = normalize_strategy(name)
    from src import db

    db.set_setting("chunk_strategy", value)
    _strategy_cache = value
    return value


def custom_sizes() -> dict:
    """用户在设置页显式指定的「长度 / 重叠 / 上限」，没设过的项为 None。

    存数据库而不是环境变量：这是业务参数，改完要立刻影响入库，
    不该要求重启进程。
    """
    out = {"size": None, "overlap": None, "max_size": None}
    try:
        from src import db

        for key, name in (
            ("size", "chunk_size"),
            ("overlap", "chunk_overlap"),
            ("max_size", "chunk_max_size"),
        ):
            value = db.get_setting(name)
            # 只有正数才算「用户显式指定」：0 与未设置都表示按类型自动分档，
            # 否则用户点了「自动」之后 overlap 会被固定成 0，永远回不到默认值。
            if isinstance(value, (int, float)) and int(value) > 0:
                out[key] = int(value)
    except Exception:
        pass  # 没有数据库（单测 / CLI）就只用配置文件
    return out


def set_sizes(size=None, overlap=None, max_size=None) -> dict:
    """保存三段长度设置。传 None 的项保持不动；传 0 表示「回到按类型分档」。"""
    from src import db

    for name, value in (
        ("chunk_size", size),
        ("chunk_overlap", overlap),
        ("chunk_max_size", max_size),
    ):
        if value is None:
            continue
        if int(value) > 0:
            db.set_setting(name, int(value))
        else:
            # 删掉这一项而不是写 0：写 0 会让指纹里留一个假的「显式配置」，
            # 用户再想回到默认也回不去。
            db.delete("settings", "k = ?", (name,))
    return custom_sizes()


def profile_for(doc_type: str | None) -> dict:
    """按文档类型取切片档位（长度 / 重叠 / 上限 / 策略）。

    用户在设置页显式填了长度/重叠/上限，就以用户的值为准；
    没填的项才用该类型的默认分档。未知类型回落 default。
    """
    key = str(doc_type or "").strip().lower()
    picked = dict(CHUNK_PROFILES.get(key) or CHUNK_PROFILES["default"])
    custom = custom_sizes()
    if custom["size"]:
        picked["size"] = custom["size"]
    if custom["overlap"] is not None:
        picked["overlap"] = custom["overlap"]
    if custom["max_size"]:
        picked["max_size"] = custom["max_size"]
    # 上限必须 >= 目标长度，否则「目标」和「硬上限」自相矛盾
    picked["max_size"] = max(int(picked["max_size"]), int(picked["size"]))
    if picked["overlap"] >= picked["size"]:
        picked["overlap"] = max(int(picked["size"]) // 6, 0)
    return picked


def _meta(block: dict) -> dict:
    meta = {
        "page": int(block.get("page", 0) or 0),
        "section": str(block.get("section", "") or ""),
        "section_path": str(block.get("section_path", "") or ""),
        "modality": str(block.get("modality", "text") or "text"),
        "heading_level": int(block.get("heading_level", 0) or 0),
    }
    # OCR 置信度跟着块走：进了片段元数据，检索结果与引用处才能显示识别质量
    score = block.get("ocr_score")
    if isinstance(score, (int, float)):
        meta["ocr_score"] = round(float(score), 3)
    # 定位类字段原样带过去：页码之外，「第几页第几张表 / 哪个工作表第几行 /
    # 这段字来自哪张原图 / 这个函数叫什么都第几行」都要能回到原文
    for key in _LOCATION_KEYS:
        value = block.get(key)
        if value is None or value == "" or value == [] or value == {}:
            continue
        meta[key] = value
    if block.get("low_confidence"):
        meta["low_confidence"] = True
        reason = str(block.get("confidence_reason") or "").strip()
        if reason:
            meta["confidence_reason"] = reason
    # 表格兜底保留表头原文：解析层已经写过 header，但 OCR / 手工构造的
    # 表格块可能没有，这里从 Markdown 第一行补一份 —— 「这张表的列名」
    # 是独立可检索的信息，不能只存在于正文第一行里。
    if not meta.get("header") and meta["modality"] == "table":
        first = str(block.get("text") or "").lstrip().split("\n", 1)[0].strip()
        if first.startswith("|"):
            meta["header"] = first[:400]
    return meta


def _lower_score(meta: dict, other: dict) -> None:
    """一个片段合并了多个 OCR 块时取最低分：宁可低估质量，也不高估。

    「低置信度」是或运算：合并进来的任何一块不确定，整段就该标不确定。
    """
    score = other.get("ocr_score")
    if isinstance(score, (int, float)):
        current = meta.get("ocr_score")
        if isinstance(current, (int, float)):
            meta["ocr_score"] = round(min(float(current), float(score)), 3)
        else:
            meta["ocr_score"] = round(float(score), 3)

    if other.get("low_confidence"):
        meta["low_confidence"] = True
        reason = str(other.get("confidence_reason") or "").strip()
        if reason and not meta.get("confidence_reason"):
            meta["confidence_reason"] = reason


def _same_context(left: dict, right: dict) -> bool:
    """两个块是否属于同一个语义上下文（同页、同章节、同模态、同来源）。

    sheet / table_index / image_id 也参与判断：同一个页面里两张表的片段
    混进同一块，引用时会指到「另一张表」上去。
    """
    return (
        left["page"] == right["page"]
        and left["section_path"] == right["section_path"]
        and left["section"] == right["section"]
        and left["modality"] == right["modality"]
        and left.get("sheet") == right.get("sheet")
        and left.get("table_index") == right.get("table_index")
        and left.get("image_id") == right.get("image_id")
        and left.get("symbol") == right.get("symbol")
    )


def chunk_blocks(
    blocks: list[dict],
    chunk_size: int | None = None,
    overlap: int | None = None,
    strategy: str | None = None,
    max_size: int | None = None,
    profile: dict | None = None,
) -> list[dict]:
    """把解析出的块合并成检索单元。

    参数优先级：显式传参 > profile > 全局配置。
    `profile` 由 `profile_for(doc_type)` 产出，实现「不同文档用不同参数」。
    """
    tier = dict(profile or {})
    size = int(chunk_size if chunk_size is not None else tier.get("size") or CHUNK_SIZE)
    lap = int(overlap if overlap is not None else tier.get("overlap") or CHUNK_OVERLAP)
    if size <= 0:
        raise ValueError("chunk_size 必须大于 0")
    if lap < 0 or lap >= size:
        raise ValueError("overlap 必须 >= 0 且小于 chunk_size")

    hard_max = int(
        max_size
        if max_size is not None
        else tier.get("max_size") or CHUNK_MAX_SIZE
    )
    hard_max = max(hard_max, size)  # 上限至少等于目标长度

    picked = normalize_strategy(
        strategy or tier.get("strategy") or current_strategy()
    )

    if picked == "fixed":
        chunks = _chunk_fixed(blocks, size, lap)
    elif picked == "sentence":
        chunks = _chunk_sentence(blocks, size, lap)
    elif picked == "clause":
        chunks = _chunk_clause(blocks, size, lap)
    elif picked == "semantic":
        chunks = _chunk_semantic(blocks, size, lap)
    elif picked == "table":
        chunks = _chunk_table_aware(blocks, size, lap)
    elif picked == "code":
        chunks = _chunk_code(blocks, size, lap, hard_max)
    else:
        chunks = _chunk_flow(blocks, size, lap, with_heading=picked == "heading")

    chunks = _enforce_max(chunks, hard_max)
    for chunk in chunks:
        chunk["strategy"] = picked
    return build_parents(chunks)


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
                title = prefix or meta.get("section") or ""
                chunks.append({"text": text, "title": title, **meta})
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
            chunks.append({"text": text, "title": text, **block_meta})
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
            _lower_score(meta, block_meta)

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


# ---------------------------- 条款策略 ----------------------------


def _chunk_clause(blocks: list[dict], chunk_size: int, overlap: int) -> list[dict]:
    """按条款编号切：一条一块，条款内超长再按句子切。

    条款是合同/法规的最小引用单元。「第 4 条 违约责任」和「第 5 条 争议解决」
    拼进同一块，用户问违约赔偿时会连管辖法院一起被引用出来。
    短条款也**不跨条合并** —— 宁可块短一点，也不要引用时张冠李戴。
    """
    chunks: list[dict] = []

    for block in blocks:
        text = str(block.get("text", "")).strip()
        if not text:
            continue
        block_meta = _meta(block)

        pieces = _table_pieces(block, chunk_size)
        if pieces is not None:
            chunks.extend(pieces)
            continue

        buffer: list[str] = []
        clause_id = str(block_meta.get("clause") or "")

        def flush():
            nonlocal buffer, clause_id
            body = "\n".join(buffer).strip()
            buffer = []
            if not body:
                return
            meta = dict(block_meta)
            if clause_id:
                meta["clause"] = clause_id
            title = clause_id or meta.get("section") or ""
            for piece in _split_long(body, chunk_size):
                chunks.append({"text": piece, "title": title, **meta})

        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if _CLAUSE_START.match(stripped):
                # 先结算上一条，再把编号记到新的一条上
                flush()
                clause_id = stripped.split()[0][:40]
            buffer.append(stripped)

        flush()

    return chunks


# ---------------------------- 语义策略 ----------------------------


def _chunk_semantic(blocks: list[dict], chunk_size: int, overlap: int) -> list[dict]:
    """按语义断点切：相邻句子向量相似度低于阈值就是话题切换。

    同一上下文（同页同章节）的句子连成一条流，逐句编码后看相邻余弦；
    断点处强制结算，断点之间再按 chunk_size 聚合。嵌入模型不可用时
    静默降级为句子策略 —— 语义切分是增强，不该让入库失败。

    表格不进这条流：表格是「行 + 列名」的结构化单元，行与行之间没有话题
    可言，语义断点落在两张数据行之间只会把表头甩在前一块里。所以表格块
    在这里直接产出成品片段（短表整块、长表按行切并重复表头），
    grouped 里用 sentences=None 标记，与正文片段的先后顺序保持一致。
    """
    grouped: list[tuple[list[str] | None, dict]] = []
    current_sentences: list[str] = []
    current_meta: dict | None = None

    def flush_sentences() -> None:
        nonlocal current_sentences, current_meta
        if current_sentences and current_meta:
            grouped.append((current_sentences, current_meta))
        current_sentences, current_meta = [], None

    for block in blocks:
        text = str(block.get("text", "")).strip()
        if not text:
            continue
        block_meta = _meta(block)

        # 表格：整块保留，绝不交给句子流（否则 dict 会被当成句子 .strip()）
        if _is_table(block):
            flush_sentences()
            pieces = _table_pieces(block, chunk_size)
            if pieces is None:
                # 没超过切片长度的小表：原样一块，也不和相邻正文合并
                table_meta = dict(block_meta)
                table_meta["modality"] = "table"
                pieces = [{"text": text, "title": _table_title(table_meta), **table_meta}]
            grouped.extend((None, piece) for piece in pieces)
            continue

        if current_meta and not _same_context(block_meta, current_meta):
            flush_sentences()

        if not current_meta:
            current_meta = block_meta
        current_sentences.extend(_sentences(text))

    flush_sentences()

    chunks: list[dict] = []
    for sentences, meta in grouped:
        if sentences is None:  # 表格成品片段，按原文顺序直接入列
            chunks.append(meta)
            continue
        for segment in _semantic_segments(sentences):
            # 段内再按长度聚合；段与段之间不合并（那就是不同话题了）
            buf: list[str] = []
            length = 0
            for sentence in segment:
                if buf and length + len(sentence) > chunk_size:
                    chunks.append(
                        {"text": "".join(buf).strip(),
                         "title": meta.get("section") or "", **meta}
                    )
                    # 重叠只从整句里取，绝不从半句话开始
                    tail = _sentence_tail(buf, overlap)
                    buf = list(tail)
                    length = sum(len(s) for s in buf)
                buf.append(sentence)
                length += len(sentence)
            if buf:
                chunks.append(
                    {"text": "".join(buf).strip(),
                     "title": meta.get("section") or "", **meta}
                )
    return chunks


def _semantic_segments(sentences: list[str]) -> list[list[str]]:
    """按相邻句向量余弦切段；失败时整段返回（外层还会按长度切）。

    入参只该是句子字符串。这里仍逐个做类型兜底：结构化片段（表格 dict）
    被当成句子传进来时取它的正文，而不是抛 AttributeError —— 切片阶段
    一个类型笔误就会让整篇文档进不了库，代价太高。
    """
    cleaned: list[str] = []
    for item in sentences:
        if isinstance(item, str):
            piece = item.strip()
        elif isinstance(item, dict):
            piece = str(item.get("text") or "").strip()
        else:
            piece = str(item or "").strip()
        if piece:
            cleaned.append(piece)
    if len(cleaned) < 3:
        return [cleaned] if cleaned else []

    limited = cleaned[:SEMANTIC_MAX_SENTENCES]
    try:
        from src.vector_store import embed_texts

        vectors = embed_texts(limited)
    except Exception:
        return [limited]

    segments: list[list[str]] = []
    start = 0
    for index in range(1, len(limited)):
        if _cosine(vectors[index - 1], vectors[index]) < SEMANTIC_BREAK:
            segments.append(limited[start:index])
            start = index
    segments.append(limited[start:])
    return [seg for seg in segments if seg]


def _cosine(left: list[float], right: list[float]) -> float:
    if not left or not right or len(left) != len(right):
        return 1.0
    dot = sum(a * b for a, b in zip(left, right))
    norm_left = sum(a * a for a in left) ** 0.5
    norm_right = sum(b * b for b in right) ** 0.5
    if not norm_left or not norm_right:
        return 1.0
    return dot / (norm_left * norm_right)


# ---------------------------- 代码策略 ----------------------------


def _chunk_code(
    blocks: list[dict], chunk_size: int, overlap: int, max_size: int
) -> list[dict]:
    """按函数/类切：解析阶段每个符号已是一个块，这里保证不跨符号合并。

    代码的价值在于「这个函数做了什么」，跨函数拼接会让模型看到半截逻辑；
    超长函数按行切，但每片都保留 `symbol` 与行号，引用时能指回同一个函数。
    """
    chunks: list[dict] = []
    for block in blocks:
        text = str(block.get("text", "")).strip()
        if not text:
            continue

        # 表格不能走代码的按行切：切出来的片段只剩数据行，列名丢了。
        # 长表按行切并重复表头，短表会被下面 len<=max_size 分支整块保留。
        pieces = _table_pieces(block, chunk_size)
        if pieces is not None:
            chunks.extend(pieces)
            continue

        meta = _meta(block)
        symbol = str(meta.get("symbol") or "")
        title = symbol or meta.get("file_path") or meta.get("section") or ""
        if len(text) <= max_size:
            chunks.append({"text": text, "title": title, **meta})
            continue

        # 按行累计，尽量在空行/右括号处断开
        buffer: list[str] = []
        length = 0
        start_line = meta.get("line_start")
        for line in text.splitlines():
            if buffer and length + len(line) + 1 > chunk_size:
                body = "\n".join(buffer).strip()
                if body:
                    piece_meta = dict(meta)
                    if isinstance(start_line, int):
                        piece_meta["line_start"] = start_line
                        piece_meta["line_end"] = start_line + len(buffer) - 1
                        start_line = piece_meta["line_end"] + 1
                    chunks.append({"text": body, "title": title, **piece_meta})
                buffer, length = [], 0
            buffer.append(line)
            length += len(line) + 1
        body = "\n".join(buffer).strip()
        if body:
            piece_meta = dict(meta)
            if isinstance(start_line, int):
                piece_meta["line_start"] = start_line
                piece_meta["line_end"] = start_line + len(buffer) - 1
            chunks.append({"text": body, "title": title, **piece_meta})
    return chunks


# ---------------------------- 硬上限保险 ----------------------------


def _enforce_max(chunks: list[dict], max_size: int) -> list[dict]:
    """任何策略都可能漏出超长片段（无标点的长表格、超长单句），这里兜底再切。

    切出来的后续片段沿用同一份元数据，并标记 `continued=True`，
    便于前端提示「这段是同一处的续片」。
    """
    if max_size <= 0:
        return chunks

    result: list[dict] = []
    for chunk in chunks:
        text = str(chunk.get("text") or "")
        if len(text) <= max_size:
            result.append(chunk)
            continue
        for index, piece in enumerate(_split_long(text, max_size)):
            if not piece:
                continue
            item = dict(chunk)
            item["text"] = piece
            if index:
                item["continued"] = True
            result.append(item)
    return result


# ---------------------------- 父子切片 ----------------------------


def build_parents(
    chunks: list[dict],
    max_chunks: int = PARENT_MAX_CHUNKS,
    max_chars: int = PARENT_MAX_CHARS,
    min_chunks: int = PARENT_MIN_CHUNKS,
) -> list[dict]:
    """给连续子块挂父块编号，并把父块原文写进 `_parents`。

    规则：
    - 同章节路径 + 同模态 + 同工作表才可能进同一个父块（不跨章节拼）；
    - 一个父块最多 `max_chunks` 片子块、`max_chars` 个字符，超了就分段；
    - 章节下只有 1 片子块时不建父块（父块等于子块，白占空间）；
    - 结果写回每个 chunk 的 `parent_index`，父块列表放在第一个 chunk 的
      `_parents` 键上（由 ingest 取出落库后删除该键，不进元数据）。
    """
    parents: list[dict] = []

    def signature(chunk: dict) -> tuple:
        return (
            chunk.get("section_path") or "",
            chunk.get("modality") or "text",
            chunk.get("sheet") or "",
        )

    group: list[dict] = []

    def seal():
        nonlocal group
        if len(group) < max(min_chunks, 1):
            for chunk in group:
                chunk["parent_index"] = None
            group = []
            return
        for part in _split_group(group, max_chunks, max_chars):
            # 按数量/字符数切段后，尾段可能只剩 1 块：这种父块文本和子块
            # 完全一样，检索时白占一跳上下文，直接不建（该块按普通子块用）
            if len(part) < max(min_chunks, 1):
                for chunk in part:
                    chunk["parent_index"] = None
                continue
            index = len(parents)
            text = "\n\n".join(str(c.get("text") or "").strip() for c in part)
            first = part[0]
            parents.append(
                {
                    "index": index,
                    "title": first.get("title") or first.get("section_path") or first.get("section") or "",
                    "section": first.get("section") or "",
                    "section_path": first.get("section_path") or "",
                    "page": int(first.get("page", 0) or 0),
                    "modality": first.get("modality") or "text",
                    "text": text,
                    "chunks": len(part),
                }
            )
            for chunk in part:
                chunk["parent_index"] = index
        group = []

    for chunk in chunks:
        if group and signature(group[0]) != signature(chunk):
            seal()
        group.append(chunk)
    seal()

    if parents and chunks:
        chunks[0]["_parents"] = parents
    return chunks


def _split_group(group: list[dict], max_chunks: int, max_chars: int) -> list[list[dict]]:
    """把一章的子块按数量与字符数切成若干父块。"""
    parts: list[list[dict]] = []
    current: list[dict] = []
    length = 0
    for chunk in group:
        size = len(str(chunk.get("text") or "")) + 2
        if current and (len(current) >= max_chunks or length + size > max_chars):
            parts.append(current)
            current, length = [], 0
        current.append(chunk)
        length += size
    if current:
        parts.append(current)
    return parts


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
                chunks.append({"text": text, "title": meta.get("section") or "", **meta})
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
                        chunks.append(
                            {"text": piece, "title": block_meta.get("section") or "", **block_meta}
                        )
                continue
            buffer.append(sentence)
            buffer_len += len(sentence)
            _lower_score(meta, block_meta)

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
        title = window_meta.get("section") or ""
        for start in range(0, len(joined), step):
            piece = joined[start:start + chunk_size].strip()
            if piece:
                chunks.append({"text": piece, "title": title, **window_meta})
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
    return [{"text": piece, "title": _table_title(meta), **meta} for piece in _split_table(text, chunk_size)]


def _table_title(meta: dict) -> str:
    header = str(meta.get("header") or "")
    if header:
        return header[:60]
    return str(meta.get("section") or "")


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
            {"text": piece, "title": _table_title(meta), **meta}
            for piece in _split_table(text, chunk_size)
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