"""对话历史：按「用户 / 知识库」分目录，每个会话一个 JSON 文件。

会话结构与 st.session_state.messages 完全同构（role / content / sources /
ts / note），加载时直接赋回去就能继续聊，不需要任何转换。

标题策略：第一条提问自动成为标题（截断 24 字），重命名随时可改。
"""

from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path

from src.config import CHATS_DIR


def _user_dir(user_id: str) -> Path:
    path = CHATS_DIR / re.sub(r"[^a-zA-Z0-9_\-]", "_", user_id or "anon")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _kb_dir(user_id: str, kb_id: str) -> Path:
    path = _user_dir(user_id) / re.sub(r"[^a-zA-Z0-9_\-]", "_", kb_id or "default")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _conv_path(user_id: str, kb_id: str, conv_id: str) -> Path:
    return _kb_dir(user_id, kb_id) / f"{conv_id}.json"


def _read(path: Path) -> dict | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _write(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    tmp.replace(path)


def _meta(conv: dict) -> dict:
    """列表需要的元信息（不搬消息体，会话多了列表也不臃肿）。"""
    return {
        "id": conv["id"],
        "title": conv.get("title") or "未命名对话",
        "kb_id": conv.get("kb_id", ""),
        "starred": bool(conv.get("starred")),
        "created": conv.get("created", 0),
        "updated": conv.get("updated", 0),
        "messages": len(conv.get("messages") or []),
    }


def list_conversations(user_id: str, kb_id: str) -> list[dict]:
    """按更新时间倒序。"""
    items = []
    for path in _kb_dir(user_id, kb_id).glob("*.json"):
        conv = _read(path)
        if conv:
            items.append(_meta(conv))
    return sorted(items, key=lambda item: (-item["starred"], -(item["updated"] or 0)))


def search_conversations(user_id: str, kb_id: str, keyword: str) -> list[dict]:
    """在标题与消息内容里找关键词。"""
    keyword = (keyword or "").strip().lower()
    if not keyword:
        return list_conversations(user_id, kb_id)

    hits = []
    for meta in list_conversations(user_id, kb_id):
        conv = _read(_conv_path(user_id, kb_id, meta["id"]))
        if not conv:
            continue
        haystack = (conv.get("title") or "").lower() + "\n" + "\n".join(
            str(m.get("content", "")) for m in conv.get("messages") or []
        ).lower()
        if keyword in haystack:
            hits.append(meta)
    return hits


def create_conversation(user_id: str, kb_id: str, title: str = "") -> dict:
    now = time.time()
    conv = {
        "id": f"c-{uuid.uuid4().hex[:8]}",
        # 留空：首次保存时自动取第一条提问当标题；显式传入的除外
        "title": (title or "").strip()[:40],
        "kb_id": kb_id,
        "starred": False,
        "created": now,
        "updated": now,
        "messages": [],
    }
    _write(_conv_path(user_id, kb_id, conv["id"]), conv)
    return conv


def get_conversation(user_id: str, kb_id: str, conv_id: str) -> dict | None:
    return _read(_conv_path(user_id, kb_id, conv_id))


def save_conversation(
    user_id: str,
    kb_id: str,
    conv_id: str,
    messages: list[dict],
    title: str | None = None,
) -> dict | None:
    conv = get_conversation(user_id, kb_id, conv_id)
    if conv is None:
        conv = {
            "id": conv_id,
            "kb_id": kb_id,
            "starred": False,
            "created": time.time(),
            "title": "",
        }
    conv["messages"] = messages or []
    conv["updated"] = time.time()
    if title:
        conv["title"] = title.strip()[:40]
    elif not conv.get("title"):
        # 首条用户消息作为默认标题
        first = next(
            (m for m in messages or [] if m.get("role") == "user"), None
        )
        conv["title"] = ((first or {}).get("content") or "新对话").strip()[:24]
    _write(_conv_path(user_id, kb_id, conv_id), conv)
    return conv


def rename_conversation(user_id: str, kb_id: str, conv_id: str, title: str) -> None:
    conv = get_conversation(user_id, kb_id, conv_id)
    if conv is None:
        raise KeyError("对话不存在。")
    conv["title"] = title.strip()[:40] or "未命名对话"
    conv["updated"] = time.time()
    _write(_conv_path(user_id, kb_id, conv_id), conv)


def toggle_star(user_id: str, kb_id: str, conv_id: str) -> bool:
    conv = get_conversation(user_id, kb_id, conv_id)
    if conv is None:
        raise KeyError("对话不存在。")
    conv["starred"] = not conv.get("starred")
    _write(_conv_path(user_id, kb_id, conv_id), conv)
    return conv["starred"]


def delete_conversation(user_id: str, kb_id: str, conv_id: str) -> None:
    _conv_path(user_id, kb_id, conv_id).unlink(missing_ok=True)


def stats(user_id: str) -> dict:
    """全部知识库加起来的会话统计（给个人资料页 / 统计页用）。"""
    root = CHATS_DIR / re.sub(r"[^a-zA-Z0-9_\-]", "_", user_id or "anon")
    total, messages = 0, 0
    if root.exists():
        for path in root.rglob("*.json"):
            conv = _read(path)
            if conv:
                total += 1
                messages += len(conv.get("messages") or [])
    return {"conversations": total, "messages": messages}


# ---------------------------- 导出 ----------------------------


def export_markdown(user_id: str, kb_id: str, conv_id: str) -> str:
    """导出为 Markdown：标题 + 元数据 + 逐条问答，引用附在答案后面。"""
    conv = get_conversation(user_id, kb_id, conv_id)
    if conv is None:
        raise KeyError("对话不存在。")
    lines = [
        f"# {conv.get('title') or '未命名对话'}",
        "",
        f"- 知识库：{conv.get('kb_id', '')}",
        f"- 创建：{_fmt_time(conv.get('created'))}",
        f"- 更新：{_fmt_time(conv.get('updated'))}",
        "",
    ]
    for message in conv.get("messages") or []:
        role = message.get("role")
        if role not in {"user", "assistant"}:
            continue
        who = "我" if role == "user" else "AI 助手"
        lines.append(f"## {who}")
        lines.append("")
        lines.append(str(message.get("content") or ""))
        lines.append("")
        if role == "assistant":
            sources = message.get("sources") or []
            if sources:
                lines.append("<details><summary>引用来源</summary>")
                lines.append("")
                for index, source in enumerate(sources, start=1):
                    metadata = source.get("metadata", {}) or {}
                    name = metadata.get("source", source.get("source", "未知文件"))
                    text = " ".join(str(source.get("text", "")).split())[:200]
                    lines.append(f"{index}. **{name}**：{text}")
                lines.append("")
                lines.append("</details>")
                lines.append("")
        if message.get("mode"):
            lines.append(f"*模式：{message['mode']}*")
            lines.append("")
    return "\n".join(lines)


def export_json(user_id: str, kb_id: str, conv_id: str) -> str:
    """导出原始 JSON（含来源与模式字段），便于备份或离线分析。"""
    conv = get_conversation(user_id, kb_id, conv_id)
    if conv is None:
        raise KeyError("对话不存在。")
    return json.dumps(conv, ensure_ascii=False, indent=2)


def _fmt_time(ts) -> str:
    try:
        from datetime import datetime

        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")
    except (ValueError, TypeError, OSError):
        return "—"
