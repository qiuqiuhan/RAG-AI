"""自动生成知识摘要：单文档摘要 + 整个知识库的总览摘要。

摘要走已有的 ``doc_summary`` / ``kb_summary`` 技能，因此提示词可以在
「技能中心」里改；生成结果落 ``knowledge_summaries`` 表，同一目标只存一份，
不重复花钱。导入完成后的自动排队在 ``ingest._after_store()``。

一致性约定：只有当前激活的知识库才能生成（技能里的检索走的就是激活库），
跨库调用会直接报错，避免把 A 库的摘要写进 B 库。
"""

from __future__ import annotations

import re
import time

from src import access, db, kb

_TABLE = "knowledge_summaries"
_KEYWORDS_RE = re.compile(r"^\s*[#*>_\-]*\s*(?:关键词|关键字)\s*[:：]\s*(.+)$", re.M)
_KEYWORDS_HEAD_RE = re.compile(
    r"^[ \t]*#{1,6}[ \t]*(?:关键词|关键字)[ \t]*$[ \t]*\n+[ \t]*([^\n]+)", re.M
)


def _id(kb_id: str, target_type: str, target_id: str) -> str:
    return f"{kb_id}:{target_type}:{target_id}"


def _require_active(kb_id: str) -> None:
    if kb.active_kb_id() != kb_id:
        raise ValueError("请先切换到这个知识库，再生成摘要。")


def _keywords(content: str) -> list[str]:
    text = content or ""
    match = _KEYWORDS_RE.search(text)
    if not match:
        # 模型更爱写成「## 关键词」再换行给词表，这种也要吃下来
        head = _KEYWORDS_HEAD_RE.search(text)
        match = head
    if not match:
        return []
    parts = re.split(r"[、,，;；/|]", match.group(1))
    return [part.strip("* #`") for part in parts if part.strip()][:30]


def get(kb_id: str, target_type: str, target_id: str) -> dict | None:
    """读一份已保存的摘要。"""
    access.assert_read(kb_id)
    row = db.one(f"SELECT * FROM {_TABLE} WHERE id=?", (_id(kb_id, target_type, target_id),))
    if not row:
        return None
    item = dict(row)
    try:
        import json
        item["keywords"] = json.loads(item.get("keywords") or "[]")
    except (TypeError, ValueError):
        item["keywords"] = []
    return item


def save(
    kb_id: str,
    target_type: str,
    target_id: str,
    content: str,
    title: str = "",
    keywords: list[str] | None = None,
    model: str = "",
) -> dict:
    import json

    access.assert_write(kb_id)
    now = time.time()
    record_id = _id(kb_id, target_type, target_id)
    row = {
        "id": record_id,
        "kb_id": kb_id,
        "target_type": target_type,
        "target_id": target_id,
        "title": str(title or "")[:200],
        "content": str(content or ""),
        "keywords": json.dumps(list(keywords or []), ensure_ascii=False),
        "model": str(model or ""),
        "created": now,
        "updated": now,
    }
    existing = db.one(f"SELECT created FROM {_TABLE} WHERE id=?", (record_id,))
    if existing:
        row["created"] = float(existing["created"] or now)
    db.upsert(_TABLE, "id", row)
    result = get(kb_id, target_type, target_id)
    return result or row


def list_all(kb_id: str, target_type: str = "") -> list[dict]:
    access.assert_read(kb_id)
    if target_type:
        rows = db.query(
            f"SELECT * FROM {_TABLE} WHERE kb_id=? AND target_type=? ORDER BY updated DESC",
            (kb_id, target_type),
        )
    else:
        rows = db.query(
            f"SELECT * FROM {_TABLE} WHERE kb_id=? ORDER BY updated DESC", (kb_id,)
        )
    import json
    items = []
    for row in rows:
        item = dict(row)
        try:
            item["keywords"] = json.loads(item.get("keywords") or "[]")
        except (TypeError, ValueError):
            item["keywords"] = []
        items.append(item)
    return items


def delete(kb_id: str, target_type: str, target_id: str) -> None:
    access.assert_write(kb_id)
    db.delete(_TABLE, "id=?", (_id(kb_id, target_type, target_id),))


def coverage(kb_id: str) -> dict:
    """摘要覆盖率，给统计面板用。"""
    access.assert_read(kb_id)
    from src.ingest import list_documents

    docs = list_documents(kb_id)
    saved = {
        item["target_id"]
        for item in list_all(kb_id, "document")
    }
    return {
        "documents": len(docs),
        "summarized": sum(1 for doc in docs if doc.get("id") in saved),
        "kb_summary": bool(get(kb_id, "kb", kb_id)),
    }


def _model_name() -> str:
    try:
        from src import models
        return models.current_model_name()
    except Exception:
        return ""


def generate_document(document_id: str, force: bool = False, kb_id: str = "") -> dict:
    """给单份文档生成摘要，命中缓存直接返回。"""
    kb_id = kb_id or kb.active_kb_id()
    access.assert_read(kb_id)
    _require_active(kb_id)
    from src.ingest import list_documents

    doc = next((x for x in list_documents(kb_id) if x.get("id") == document_id), None)
    if doc is None:
        raise KeyError(f"找不到文档：{document_id}")

    if not force:
        cached = get(kb_id, "document", document_id)
        if cached:
            return {**cached, "cached": True}

    from src import oplog, skills

    result = skills.answer_skill(
        "doc_summary", {"document_id": document_id, "question": ""}
    )
    content = str(result.get("answer") or "").strip()
    if not content:
        raise ValueError("模型没有返回摘要内容，请稍后重试。")
    item = save(
        kb_id,
        "document",
        document_id,
        content,
        title=str(doc.get("name") or ""),
        keywords=_keywords(content),
        model=_model_name(),
    )
    oplog.log(
        "auto_summary",
        target=str(doc.get("name") or document_id),
        kb_id=kb_id,
        detail=f"生成摘要 {len(content)} 字",
    )
    return {**item, "cached": False}


def generate_kb(kb_id: str = "", force: bool = False, question: str = "") -> dict:
    """给整个知识库生成总览摘要。"""
    kb_id = kb_id or kb.active_kb_id()
    access.assert_read(kb_id)
    _require_active(kb_id)

    if not force:
        cached = get(kb_id, "kb", kb_id)
        if cached:
            return {**cached, "cached": True}

    from src import oplog, skills

    result = skills.answer_skill(
        "kb_summary", {"question": question or "请总结这个知识库的整体内容"}
    )
    content = str(result.get("answer") or "").strip()
    if not content:
        raise ValueError("模型没有返回摘要内容，请稍后重试。")
    name = kb.active_kb().get("name", kb_id)
    item = save(
        kb_id,
        "kb",
        kb_id,
        content,
        title=str(name),
        keywords=_keywords(content),
        model=_model_name(),
    )
    oplog.log(
        "auto_summary",
        target=str(name),
        kb_id=kb_id,
        detail=f"生成知识库总览摘要 {len(content)} 字",
    )
    return {**item, "cached": False}
