"""图片资产：OCR 过的原图留在库里，识别文本与图一一对应。

为什么需要它：OCR 出来的是「文字」，原图里有版式、印章、签名、图表，
这些信息一旦文字化就没了。检索命中一段识别文本时，用户往往要回看一眼
「这行字在图里长什么样」，所以原图必须留档，并且和文本块用同一个 id 关联。

落盘规则：
    data/kb/<kb_id>/assets/images/<image_id>.<ext>

image_id 取内容哈希前 16 位：同一张图重复导入（同一份文档重建、同图进两个
库）不会产生第二份文件；内容变了 id 自然变，不会拿错图。

目录不在 uploads 下：uploads 是「用户上传的原始文件」，这里是从文档里
拆出来的碎片，混在一起会让文档列表与清理逻辑分不清主文件。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from src import kb

# 单张图上限：超过就不留档（留了也没法在界面上看，白白吃磁盘）
MAX_IMAGE_BYTES = 12 * 1024 * 1024

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".gif"}

_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".gif": "image/gif",
}


def image_id(data: bytes) -> str:
    """内容哈希 → 图片 id（与文档 id 用同一套取法，方便互相验证）。"""
    return hashlib.sha256(data).hexdigest()[:16]


def images_dir(kb_id: str | None = None) -> Path:
    root = kb.kb_paths(kb_id)["root"]
    path = root / "assets" / "images"
    path.mkdir(parents=True, exist_ok=True)
    return path


def save_image(kb_id: str | None, data: bytes, suffix: str = ".png") -> dict | None:
    """把一张图存进当前库，返回 {"image_id", "path"}；不满足条件返回 None。

    存图失败不允许影响入库：图没留下只是少了佐证，文档没进去是事故。
    """
    if not data or len(data) > MAX_IMAGE_BYTES:
        return None
    ext = suffix.lower() if suffix.lower() in _IMAGE_EXTS else ".png"
    try:
        target = images_dir(kb_id) / f"{image_id(data)}{ext}"
        if not target.exists():
            target.write_bytes(data)
    except OSError:
        return None
    return {"image_id": image_id(data), "path": str(target)}


def find_image(kb_id: str | None, wanted: str) -> Path | None:
    """按 id 找文件（扩展名不确定，按前缀匹配一次目录）。"""
    if not wanted:
        return None
    try:
        folder = images_dir(kb_id)
    except OSError:
        return None
    for candidate in folder.glob(f"{wanted}.*"):
        if candidate.suffix.lower() in _IMAGE_EXTS:
            return candidate
    return None


def read_image(kb_id: str | None, wanted: str) -> tuple[bytes, str] | None:
    """返回 (字节, mime)；找不到返回 None。"""
    path = find_image(kb_id, wanted)
    if path is None:
        return None
    try:
        return path.read_bytes(), _MIME.get(path.suffix.lower(), "application/octet-stream")
    except OSError:
        return None


def purge_document(kb_id: str | None, image_ids: list[str]) -> int:
    """删掉这些图（文档被删除时调用），返回实际删除数量。"""
    removed = 0
    for wanted in image_ids or []:
        path = find_image(kb_id, wanted)
        if path is None:
            continue
        try:
            path.unlink()
            removed += 1
        except OSError:
            pass
    return removed