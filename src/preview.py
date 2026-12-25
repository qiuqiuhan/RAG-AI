"""文档在线预览与引用定位。

点开引用时做三件事：
1. 找到引用对应的文档登记条目（来源文件名 → 登记表 → 原始文件路径）；
2. 按类型渲染预览：PDF 画成图片、文本 / Markdown 直接展示、图片直接显示；
3. 在解析块里定位引用原文，带上前后文，并把引用片段高亮出来。

为什么不在向量库里找原文：向量库只存切片文本，不知道文件在哪一页之外
的任何版式信息；原始文件都在 uploads 目录里登记过路径，重新解析一遍
（很快，只有这一份文档）才能拿到「第 N 页长什么样」。
"""

from __future__ import annotations

from pathlib import Path
import base64

from src import kb
from src.document_loader import load_blocks

# 预览时单页渲染的缩放：1.5 ≈ 108 DPI，够看清又不至于生成几 MB 的图
_PDF_ZOOM = 1.5
# 文本预览窗口：命中的块前后各展示几个块
_CONTEXT_BLOCKS = 1
# 纯文本窗口最多展示的字符数，防止超长文档把对话框撑爆
_MAX_TEXT_CHARS = 6000


class PreviewError(RuntimeError):
    """预览失败的可展示错误。"""


def _registry_items(kb_id: str | None = None) -> list[dict]:
    path = kb.kb_paths(kb_id)["registry"]
    if not path.exists():
        return []
    import json

    try:
        items = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return items if isinstance(items, list) else []


def find_document(source_name: str, kb_id: str | None = None) -> dict | None:
    """按来源文件名在登记表里找文档（引用里的 source 就是上传时的文件名）。"""
    for item in _registry_items(kb_id):
        if item.get("name") == source_name:
            return item
    return None


def _norm(text: str) -> str:
    return "".join(str(text).split())


def render_pdf_page(path: Path, page: int) -> bytes | None:
    """把 PDF 某一页画成 PNG。page 为 0（无页码概念）时取第 1 页。"""
    import pymupdf

    try:
        with pymupdf.open(str(path)) as pdf:
            index = max(0, min(int(page or 1) - 1, max(len(pdf) - 1, 0)))
            pix = pdf[index].get_pixmap(matrix=pymupdf.Matrix(_PDF_ZOOM, _PDF_ZOOM))
            return pix.tobytes("png")
    except Exception:
        return None


def pdf_page_count(path: Path) -> int:
    import pymupdf

    try:
        with pymupdf.open(str(path)) as pdf:
            return len(pdf)
    except Exception:
        return 0


def locate_blocks(blocks: list[dict], chunk_text: str) -> int:
    """在解析块里找到引用片段所在的位置。

    切片时会把相邻块拼在一起，所以不是精确等于，而是「规范化后包含」。
    返回命中块的序号，找不到返回 -1。
    """
    needle = _norm(chunk_text)
    if not needle:
        return -1

    # 先试整段匹配（引用切片通常完整落在一个块里）
    for index, block in enumerate(blocks):
        if needle in _norm(block.get("text", "")):
            return index

    # 拼接后的切片可能横跨块：用滑动窗口在块序列上找
    joined_norm = ""
    positions: list[tuple[int, int]] = []  # (块序号, 该块规范化后的长度)
    for index, block in enumerate(blocks):
        norm = _norm(block.get("text", ""))
        positions.append((index, len(norm)))
        joined_norm += norm

    start = joined_norm.find(needle[: min(len(needle), 60)])
    if start < 0:
        # 引用可能是重叠切片，截掉头部再试一次
        start = joined_norm.find(needle[-min(len(needle), 60):])
    if start < 0:
        return -1

    cursor = 0
    for index, length in positions:
        if cursor <= start < cursor + length:
            return index
        cursor += length
    return -1


def build_preview(
    source_name: str,
    page: int = 0,
    chunk_text: str = "",
    kb_id: str | None = None,
) -> dict:
    """组装预览需要的全部信息，UI 只负责展示。

    返回：
      document   登记表条目（可能为 None：文档已被删除）
      kind       pdf / word / text / image
      image      需要直接展示的图片（PDF 页渲染 / 原图）
      page       定位到的页码（PDF）
      blocks     定位前后的解析块，引用命中的块带 matched=True
      highlight  引用原文
      error      预览失败原因（文件丢失等）
    """
    resolved_kb = kb_id or kb.active_kb_id()
    doc = find_document(source_name, resolved_kb)

    result = {
        "document": doc,
        "kind": "text",
        "image": None,
        "page": int(page or 0),
        "blocks": [],
        "highlight": (chunk_text or "").strip(),
        "error": "",
    }

    if doc is None:
        result["error"] = "登记表里找不到这份文档，可能已被删除或名称已修改。"
        return result

    path = Path(doc.get("path") or "")
    if not path.exists():
        result["error"] = "原始文件已丢失（上传目录里没有这份文件）。"
        return result

    result["kind"] = str(doc.get("type") or "text")
    suffix = path.suffix.lower()

    # PDF：渲染定位页；文本类：直接展示原文窗口
    try:
        if suffix == ".pdf":
            blocks = load_blocks(path.name, path.read_bytes())
            result["blocks"] = _context_blocks(blocks, chunk_text, result["page"])
            result["image"] = render_pdf_page(
                path, result["blocks"][0]["page"] if result["blocks"] else result["page"]
            )
            result["page"] = (
                result["blocks"][0]["page"] if result["blocks"] else max(int(page or 1), 1)
            )
        elif suffix in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}:
            result["image"] = path.read_bytes()
            try:
                blocks = load_blocks(path.name, result["image"])
                result["blocks"] = _context_blocks(blocks, chunk_text, 1)
            except Exception:
                result["blocks"] = []
        else:
            blocks = load_blocks(path.name, path.read_bytes())
            result["blocks"] = _context_blocks(blocks, chunk_text, 0)
    except Exception as exc:
        result["error"] = f"解析文档失败：{exc}"
        return result

    return result


def _context_blocks(blocks: list[dict], chunk_text: str, page_hint: int) -> list[dict]:
    """取命中块前后各 _CONTEXT_BLOCKS 个块，并标记 matched。"""
    hit = locate_blocks(blocks, chunk_text or "")
    if hit < 0 and page_hint:
        # 找不到精确位置时按页码兜底（重叠切片改写过文本时会出现）
        for index, block in enumerate(blocks):
            if int(block.get("page", 0) or 0) == int(page_hint):
                hit = index
                break
    if hit < 0:
        # 实在找不到：只展示引用文本本身
        return []

    start = max(0, hit - _CONTEXT_BLOCKS)
    end = min(len(blocks), hit + _CONTEXT_BLOCKS + 1)
    window = []
    for index in range(start, end):
        item = dict(blocks[index])
        item["matched"] = index == hit
        window.append(item)
    return window


def _registry_item_by_id(doc_id: str, kb_id: str | None = None) -> dict | None:
    for item in _registry_items(kb_id):
        if str(item.get("id") or "") == str(doc_id or ""):
            return item
    return None


# 整篇预览最多返回的字符数，避免超大文档把前端和响应撑爆
_MAX_FULL_CHARS = 400_000
_MAX_IMAGE_BYTES = 8 * 1024 * 1024
_IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
}


def build_content_payload(
    doc: dict,
    name: str,
    raw: bytes,
    kb_id: str | None = None,
) -> dict:
    """把原始字节解析成前端查看器需要的整篇内容（本地与远程共用）。

    doc 至少包含 id / type / size_bytes 等展示字段；远程文档把 id 设为
    `remote:<host>:<path>` 即可复用同一套渲染逻辑。
    kb_id 给了才把 OCR 用到的原图落盘（查看图片类文档时会顺带存下来，
    下次直接能取，不用再跑一遍 OCR 才有图）。
    """
    suffix = Path(name).suffix.lower()
    payload: dict = {
        "document": {
            "id": doc.get("id"),
            "name": doc.get("name") or name,
            "type": doc.get("type") or "text",
            "size": doc.get("size"),
            "size_bytes": doc.get("size_bytes") or len(raw),
            "chunks": doc.get("chunks") or 0,
            "pages": doc.get("pages") or 0,
            "indexed_at": doc.get("indexed_at") or "",
            "parsed": doc.get("parsed") or {},
        },
        "kind": "text",
        "blocks": [],
        "text": "",
        "truncated": False,
        "image": None,
    }
    if doc.get("remote"):
        payload["document"]["remote"] = doc["remote"]

    image_only = False
    if suffix in _IMAGE_MIME:
        if len(raw) > _MAX_IMAGE_BYTES:
            raise PreviewError("图片超过 8MB，暂不支持在线预览。")
        payload["kind"] = "image"
        payload["image"] = f"data:{_IMAGE_MIME[suffix]};base64,{base64.b64encode(raw).decode('ascii')}"
        # 图片不再「只有图」：下面继续走解析，把 OCR 文本与置信度一起给出来 ——
        # 原图和识别结果并排看，才知道机器读得对不对
        image_only = True

    if suffix == ".pdf":
        payload["kind"] = "pdf"
    elif suffix == ".docx":
        payload["kind"] = "word"
    elif suffix in {".csv", ".xlsx", ".xlsm", ".xls"}:
        payload["kind"] = "sheet"
    elif not image_only:
        payload["kind"] = "text"

    try:
        raw_blocks = load_blocks(name, raw, kb_id=kb_id)
    except Exception as exc:
        if image_only:
            # 图已经能看了，OCR 失败不该让整篇打不开
            return payload
        raise PreviewError(f"解析文档失败：{exc}") from exc

    blocks: list[dict] = []
    parts: list[str] = []
    used = 0
    truncated = False
    for block in raw_blocks:
        text = str(block.get("text") or "").strip()
        if not text:
            continue
        if used + len(text) > _MAX_FULL_CHARS:
            remain = max(_MAX_FULL_CHARS - used, 0)
            if remain > 0:
                text = text[:remain]
            else:
                truncated = True
                break
            truncated = True
        block_payload = {
            "text": text,
            "page": int(block.get("page") or 0),
            "heading_level": int(block.get("heading_level") or 0),
            "modality": str(block.get("modality") or "text"),
            "section_path": str(block.get("section_path") or ""),
        }
        # OCR 置信度带到预览里：阅读时能看出哪段是识别出来的、可信度多少
        score = block.get("ocr_score")
        if isinstance(score, (int, float)):
            block_payload["ocr_score"] = round(float(score), 3)
        # 定位与不确定性：表格在第几页第几张、Excel 哪个表第几行、
        # 这段字来自哪张原图、以及「机器也不确定」的标记
        for key in (
            "table_index", "table_rows", "table_cols", "page_rect",
            "sheet", "header_row", "row_start", "row_end",
            "list_level", "image_id", "confidence_reason",
        ):
            value = block.get(key)
            if value is None or value == "" or value == [] or value == {}:
                continue
            block_payload[key] = value
        if block.get("low_confidence"):
            block_payload["low_confidence"] = True
        blocks.append(block_payload)
        parts.append(text)
        used += len(text)
        if truncated:
            break

    payload["blocks"] = blocks
    payload["text"] = "\n\n".join(parts)
    payload["truncated"] = truncated
    return payload


def document_content(doc_id: str, kb_id: str | None = None) -> dict:
    """按文档 id 取整篇原文，供前端「查看文档」分栏阅读与复制。

    文本 / Markdown / Word / Excel / PDF 都走 document_loader 解析成块，
    每块保留页码与标题层级，前端按块渲染即可整段选中复制；图片直接给 data URL。
    """
    resolved_kb = kb_id or kb.active_kb_id()
    doc = _registry_item_by_id(doc_id, resolved_kb)
    if doc is None:
        raise PreviewError(f"找不到文档「{doc_id}」，可能已被删除。")

    path = Path(doc.get("path") or "")
    if not path.exists():
        raise PreviewError("原始文件已丢失（上传目录里没有这份文件）。")

    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise PreviewError(f"读取原始文件失败：{exc}") from exc
    return build_content_payload(doc, doc.get("name") or path.name, raw, kb_id=resolved_kb)


def window_text(blocks: list[dict], limit: int = _MAX_TEXT_CHARS) -> str:
    """把定位窗口拼成一段可读文本（超长截断）。"""
    parts = []
    used = 0
    for block in blocks:
        text = str(block.get("text", "")).strip()
        if not text:
            continue
        prefix = ">>> " if block.get("matched") else ""
        parts.append(prefix + text)
        used += len(text)
        if used > limit:
            break
    return "\n\n".join(parts)[:limit]
