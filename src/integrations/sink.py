"""把外部来源的内容写进指定知识库。

为什么要单独一层：`ingest._store()` 支持显式 `kb_id`，而 webhook / 定时同步
跑在服务端，当前库可能是别人正在看的库。这里把绑定库解析出来后**显式传 kb_id**
给 `_store()`，不再临时切全局 active_kb —— 并发写不同库时不会互相串。

写入一律走标准 `_store()`，因此去重、版本快照、缓存失效、摘要排队与手动上传完全一致；
集成只是「搬运工」，不新增第二条入库路径。
"""

from __future__ import annotations

import re
import threading
from datetime import datetime

from src import access, ingest, kb, oplog
from src.config import INTEGRATIONS_RECORD_CHARS
from src.integrations import store

_LOCK = threading.RLock()

# 文件名里不能出现的字符（Windows 更严格，统一按最严的处理）
_BAD_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


def safe_name(text: str, fallback: str = "未命名", limit: int = 80) -> str:
    cleaned = _BAD_NAME.sub("_", str(text or "")).strip(" ._")
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        cleaned = fallback
    return cleaned[:limit]


def target_kb(hint: str = "") -> str:
    """集成写入哪个库：显式指定 > 集成配置 > 当前库。"""
    if hint:
        return hint
    configured = str((store.section("chatops") or {}).get("kb_id") or "").strip()
    return configured or kb.active_kb_id()


def write_document(
    name: str,
    content: bytes | str,
    kb_id: str = "",
    tags: list[str] | None = None,
    dry_run: bool = False,
    source: str = "",
) -> dict:
    """写入一篇文档。返回 {status, name, document_id, chunks, message}。"""
    if isinstance(content, str):
        data = content.encode("utf-8")
    else:
        data = content or b""
    if not data.strip():
        return {"status": "skipped", "name": name, "message": "内容为空，跳过"}

    resolved = target_kb(kb_id)
    filename = safe_name(name)
    if dry_run:
        return {
            "status": "dry_run",
            "name": filename,
            "kb_id": resolved,
            "size": len(data),
            "message": f"将写入《{filename}》（{len(data)} 字节）",
        }

    # 显式传 kb_id，不再切全局 active_kb —— 并发写不同库时不会互相串。
    access.assert_write(resolved)
    with _LOCK:
        result = ingest._store(filename, data, kb_id=resolved)

    entry = result.get("entry") or {}
    if tags and entry.get("id") and result.get("status") in {"added", "updated"}:
        try:
            merged = sorted({*(entry.get("tags") or []), *tags})
            ingest.set_document_tags(entry["id"], merged, kb_id=resolved)
        except Exception:
            # 打标签失败不影响入库，最多是筛选时看不到来源
            pass

    row = {
        "status": result.get("status", "indexed"),
        "name": filename,
        "document_id": entry.get("id", ""),
        "chunks": entry.get("chunks", 0),
        "message": result.get("message", ""),
        "kb_id": resolved,
    }
    if result.get("status") in {"added", "updated"}:
        store.log_event(
            "ingest",
            ok=True,
            detail=f"{filename} · {row['chunks']} 片段",
            source=source,
            kb_id=resolved,
        )
        notify_internal(
            "document_ingested",
            {
                "name": filename,
                "document_id": row["document_id"],
                "chunks": row["chunks"],
                "kb_id": resolved,
                "source": source,
                "status": row["status"],
            },
        )
    return row


def write_record(
    record_id: str,
    title: str,
    fields: dict,
    prefix: str = "",
    kb_id: str = "",
    tags: list[str] | None = None,
    dry_run: bool = False,
    source: str = "",
) -> dict:
    """把一条业务记录（数据库行 / 接口对象）转成 Markdown 文档写入。"""
    lines = [f"# {title}", ""]
    lines.append(f"> 来源：{source or prefix or '集成'} · 记录 {record_id} · 同步于 {datetime.now():%Y-%m-%d %H:%M}")
    lines.append("")
    for key, value in (fields or {}).items():
        if value is None or value == "":
            continue
        text = str(value).replace("\r\n", "\n").strip()
        if len(text) > INTEGRATIONS_RECORD_CHARS:
            text = text[: INTEGRATIONS_RECORD_CHARS] + "\n\n…（内容过长已截断）"
        if "\n" in text:
            lines.extend([f"## {key}", "", text, ""])
        else:
            lines.append(f"- **{key}**：{text}")
    body = "\n".join(lines).strip() + "\n"
    stem = safe_name(record_id, fallback="record", limit=48)
    folder = safe_name(prefix, fallback="", limit=32) if prefix else ""
    name = f"{folder}/{stem}.md" if folder else f"{stem}.md"
    return write_document(name, body, kb_id=kb_id, tags=tags, dry_run=dry_run, source=source)


def notify_internal(event: str, payload: dict) -> None:
    """把事件转给「企业内部系统」回调。失败只记流水，绝不冒泡。"""
    try:
        from src.integrations import rest_source

        rest_source.push_event(event, payload)
    except Exception as exc:
        store.log_event("internal_push", ok=False, detail=f"{type(exc).__name__}: {exc}")


def record_query(question: str, answer: str, sources: list[dict], platform: str = "") -> None:
    """问答事件（供内部系统做使用分析）。默认关闭，配置里显式订阅才推。"""
    try:
        from src.integrations import rest_source

        rest_source.push_event(
            "query_answered",
            {
                "question": question[:300],
                "answer": answer[:800],
                "sources": [s.get("source") for s in (sources or [])][:5],
                "platform": platform,
            },
        )
    except Exception:
        pass


def note_section(name: str, **extra) -> None:
    """记一条操作日志 + 运行态，成功失败的入口都调它，界面才有「上次跑」可看。"""
    try:
        oplog.log("integration", target=name, detail=str(extra)[:200])
    except Exception:
        pass
