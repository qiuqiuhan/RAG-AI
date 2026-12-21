"""本地个人资料：显示名称与自定义头像，存在 data/ 下，不上传任何服务器。"""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
PROFILE_FILE = DATA_DIR / "profile.json"
AVATAR_FILE = DATA_DIR / "avatar.png"

DEFAULT_NAME = "MyRAG AI"
AVATAR_SIZE = 128


def load_profile() -> dict:
    """返回 {"name": str, "avatar": Path | None}；文件损坏时回落到默认值。"""
    data: dict = {}
    if PROFILE_FILE.exists():
        try:
            data = json.loads(PROFILE_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
    name = str(data.get("name") or "").strip() or DEFAULT_NAME
    avatar = AVATAR_FILE if AVATAR_FILE.exists() else None
    return {"name": name, "avatar": avatar}


def save_name(name: str) -> str:
    name = (name or "").strip()[:24] or DEFAULT_NAME
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    PROFILE_FILE.write_text(
        json.dumps({"name": name}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return name


def save_avatar(raw: bytes) -> None:
    """居中裁成正方形、缩到 128px 存 PNG，避免把几 MB 原图塞进 CSS。"""
    try:
        from PIL import Image
    except ImportError as exc:  # pragma: no cover - pillow 一般随 chromadb 安装
        raise ValueError("缺少 Pillow，无法处理头像图片。") from exc

    try:
        image = Image.open(io.BytesIO(raw))
        image = image.convert("RGBA")
    except Exception as exc:  # noqa: BLE001 - PIL 抛的异常类型很多
        raise ValueError("这个文件不是有效的图片。") from exc

    width, height = image.size
    side = min(width, height)
    if side <= 0:
        raise ValueError("图片尺寸异常，无法使用。")
    box = ((width - side) // 2, (height - side) // 2)
    image = image.crop((box[0], box[1], box[0] + side, box[1] + side))
    image = image.resize((AVATAR_SIZE, AVATAR_SIZE), Image.LANCZOS)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    buffer = io.BytesIO()
    image.save(buffer, "PNG", optimize=True)
    AVATAR_FILE.write_bytes(buffer.getvalue())


def clear_avatar() -> None:
    AVATAR_FILE.unlink(missing_ok=True)


def reset_profile() -> None:
    PROFILE_FILE.unlink(missing_ok=True)
    AVATAR_FILE.unlink(missing_ok=True)


def avatar_data_uri(path: Path) -> str:
    payload = base64.b64encode(Path(path).read_bytes()).decode("ascii")
    return f"data:image/png;base64,{payload}"
