"""文档版本管理：每次内容变更留一份可回滚的快照。

现有去重逻辑用内容哈希当文档 id，内容一变旧 id 的向量就被删掉、原文件也
被覆盖 —— 于是「上周那份」永远找不回来了。这里补上缺失的那一半：

* 用 **doc_key** 标识一份「逻辑文档」，它不随内容哈希变，改名/更新都还是同一份；
* 每次新增或内容更新，把旧版本的文件副本和完整元数据写进 ``document_versions``；
* 回滚直接读历史文件副本，重新走一遍标准导入流程（所以回滚本身也是可追溯的）。

三个约束：
1. 所有读写先过 ``access``，版本里存着原文副本，绝不能越权拿到别人的库；
2. 历史文件按相对路径登记，整个 data 目录搬家后仍然可用；
3. 版本模块只负责「快照/回滚」，不碰向量库 —— 索引的事仍由 ingest 统一管。
"""

from __future__ import annotations

import hashlib
import json
import shutil
import time
import uuid
from datetime import datetime
from pathlib import Path

from src import access, db, kb
from src.config import KB_DIR, VERSION_KEEP

_TABLE = "document_versions"


# ---------------------------- 基础 ----------------------------

def doc_key_for(name: str) -> str:
    """由文件名生成稳定的逻辑文档 id；大小写差异视为同一份。"""
    return hashlib.sha1(str(name or "").strip().lower().encode("utf-8")).hexdigest()[:16]


def _files_dir(kb_id: str) -> Path:
    path = KB_DIR / kb_id / "versions" / "files"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _safe_name(name: str) -> str:
    cleaned = "".join(ch for ch in str(name or "file") if ch not in '\\/:*?"<>|\r\n')
    return cleaned[:80] or "file"


def _dump(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _load(value, default):
    try:
        return json.loads(value or "")
    except (TypeError, ValueError):
        return default


def _row(row: dict | None) -> dict | None:
    if not row:
        return None
    item = dict(row)
    item["tags"] = _load(item.get("tags"), [])
    item["parsed"] = _load(item.get("parsed"), {})
    created = float(item.get("created") or 0)
    item["created_at"] = (
        datetime.fromtimestamp(created).strftime("%Y-%m-%d %H:%M") if created else ""
    )
    item.pop("kb_id", None)
    return item


# ---------------------------- 写入 ----------------------------

def record(kb_id: str, entry: dict, note: str = "") -> str | None:
    """给一份登记条目留快照，返回版本 id。

    同一份内容 + 同一个索引指纹只留一条，避免重建索引把版本列表刷屏。
    """
    if not entry or not entry.get("id"):
        return None

    doc_key = str(entry.get("doc_key") or doc_key_for(entry.get("name", "")))
    digest = str(entry.get("hash") or "")
    index_fp = str(entry.get("index") or "")

    dup = db.one(
        f"SELECT id FROM {_TABLE} WHERE kb_id=? AND doc_key=? AND hash=? AND index_fp=?",
        (kb_id, doc_key, digest, index_fp),
    )
    if dup:
        return dup["id"]

    version_id = f"v-{uuid.uuid4().hex[:10]}"
    source = Path(str(entry.get("path") or ""))
    rel_path = ""
    if source.exists():
        target = _files_dir(kb_id) / f"{version_id}_{_safe_name(entry.get('name'))}"
        try:
            shutil.copy2(source, target)
            rel_path = str(target.relative_to(KB_DIR))
        except OSError:
            rel_path = ""

    db.upsert(
        _TABLE,
        "id",
        {
            "id": version_id,
            "kb_id": kb_id,
            "doc_key": doc_key,
            "document_id": str(entry.get("id") or ""),
            "name": str(entry.get("name") or ""),
            "hash": digest,
            "chunks": int(entry.get("chunks") or 0),
            "size_bytes": int(entry.get("size_bytes") or 0),
            "size": str(entry.get("size") or ""),
            "pages": int(entry.get("pages") or 0),
            "index_fp": index_fp,
            "strategy": str(entry.get("strategy") or ""),
            "modality": str(entry.get("modality") or ""),
            "tags": _dump(entry.get("tags") or []),
            "parsed": _dump(entry.get("parsed") or {}),
            "file_path": rel_path,
            "note": str(note or "")[:200],
            "created": time.time(),
        },
    )
    _prune(kb_id, doc_key)
    return version_id


def touch_index(kb_id: str, entry: dict) -> None:
    """仅重建索引（内容没变）时同步最新版本记录的指纹，别制造新版本。"""
    doc_key = str(entry.get("doc_key") or doc_key_for(entry.get("name", "")))
    db.execute(
        f"UPDATE {_TABLE} SET index_fp=? WHERE id=("
        f"SELECT id FROM {_TABLE} WHERE kb_id=? AND doc_key=? AND hash=? "
        f"ORDER BY created DESC LIMIT 1)",
        (str(entry.get("index") or ""), kb_id, doc_key, str(entry.get("hash") or "")),
    )


def _prune(kb_id: str, doc_key: str) -> None:
    keep = int(VERSION_KEEP or 0)
    if keep <= 0:
        return
    rows = db.query(
        f"SELECT id, file_path FROM {_TABLE} WHERE kb_id=? AND doc_key=? ORDER BY created DESC",
        (kb_id, doc_key),
    )
    for row in rows[keep:]:
        if row.get("file_path"):
            (KB_DIR / str(row["file_path"])).unlink(missing_ok=True)
        db.delete(_TABLE, "id=?", (row["id"],))


# ---------------------------- 读取 ----------------------------

def list_versions(
    kb_id: str,
    doc_key: str = "",
    document_id: str = "",
    name: str = "",
    limit: int = 100,
) -> list[dict]:
    """返回某个逻辑文档的版本，新的在前；``version_no`` 从 1 开始按时间编号。"""
    access.assert_read(kb_id)
    clauses = ["kb_id=?"]
    params: list = [kb_id]
    # 内容一变 document_id（内容哈希）就变，但同一个 doc_key 下的版本是连续的。
    # 只按 document_id 查会漏掉更新后的新版本，所以先换成逻辑文档 id。
    if document_id and not doc_key:
        row = db.one(
            f"SELECT doc_key FROM {_TABLE} WHERE kb_id=? AND document_id=? "
            f"ORDER BY created DESC LIMIT 1",
            (kb_id, document_id),
        )
        if row:
            doc_key = str(row.get("doc_key") or "")
            document_id = ""
    if doc_key:
        clauses.append("doc_key=?")
        params.append(doc_key)
    if document_id:
        clauses.append("document_id=?")
        params.append(document_id)
    if name:
        clauses.append("name=?")
        params.append(name)
    params.append(int(limit))
    rows = db.query(
        f"SELECT * FROM {_TABLE} WHERE {' AND '.join(clauses)} "
        f"ORDER BY created ASC LIMIT ?",
        params,
    )
    items = [_row(item) for item in rows]
    items = [item for item in items if item]
    # rows 按时间升序：最早的是第 1 版；展示时再倒过来，最新的排前面
    for number, item in enumerate(items, start=1):
        item["version_no"] = number
    return list(reversed(items))


def get_version(kb_id: str, version_id: str) -> dict | None:
    access.assert_read(kb_id)
    row = db.one(f"SELECT * FROM {_TABLE} WHERE kb_id=? AND id=?", (kb_id, version_id))
    return _row(row)


def latest_version(kb_id: str, doc_key: str = "", document_id: str = "") -> dict | None:
    items = list_versions(kb_id, doc_key=doc_key, document_id=document_id, limit=1)
    return items[0] if items else None


def count_versions(kb_id: str) -> int:
    row = db.one(f"SELECT COUNT(*) AS n FROM {_TABLE} WHERE kb_id=?", (kb_id,))
    return int(row["n"]) if row else 0


def versioned_documents(kb_id: str) -> int:
    row = db.one(
        f"SELECT COUNT(DISTINCT doc_key) AS n FROM {_TABLE} WHERE kb_id=?", (kb_id,)
    )
    return int(row["n"]) if row else 0


def diff(kb_id: str, older_id: str, newer_id: str) -> list[dict]:
    """逐字段对比两个版本，给界面展示「这次改了什么」。"""
    before, after = get_version(kb_id, older_id), get_version(kb_id, newer_id)
    if not before or not after:
        raise KeyError("找不到要对比的版本")
    fields = [
        ("name", "文件名"),
        ("size", "大小"),
        ("size_bytes", "字节数"),
        ("chunks", "切片数"),
        ("pages", "页数"),
        ("strategy", "切片策略"),
        ("modality", "模态"),
        ("index_fp", "索引指纹"),
        ("indexed_at", "导入时间"),
    ]
    changes = []
    for key, label in fields:
        old, new = str(before.get(key) or "—"), str(after.get(key) or "—")
        if old != new:
            changes.append({"field": key, "label": label, "old": old, "new": new})
    old_tags, new_tags = set(before.get("tags") or []), set(after.get("tags") or [])
    if old_tags != new_tags:
        changes.append({
            "field": "tags",
            "label": "标签",
            "old": "、".join(sorted(old_tags)) or "无",
            "new": "、".join(sorted(new_tags)) or "无",
        })
    return changes


def _content(row: dict) -> bytes:
    rel = str(row.get("file_path") or "")
    if not rel:
        raise FileNotFoundError("这个版本没有保存原文副本")
    path = KB_DIR / rel
    if not path.exists():
        raise FileNotFoundError("版本原文副本已丢失")
    return path.read_bytes()


# ---------------------------- 回滚 / 删除 ----------------------------

def read_version_file(kb_id: str, version_id: str) -> bytes:
    """读取历史版本原文（下载按钮用），带权限校验。"""
    row = get_version(kb_id, version_id)
    if not row:
        raise KeyError(f"找不到版本：{version_id}")
    return _content(row)


def restore(kb_id: str, version_id: str) -> dict:
    """把某个历史版本重新导入为当前文档。

    走标准 ingest 路径而不是直接改向量库：这样去重、标签、缓存失效、
    操作日志都跟手动上传完全一致。回滚后该内容自然成为最新版本。
    """
    access.assert_write(kb_id)
    if kb.active_kb_id() != kb_id:
        raise ValueError("请先切换到这个知识库，再执行版本回滚。")
    row = get_version(kb_id, version_id)
    if not row:
        raise KeyError(f"找不到版本：{version_id}")
    from src import ingest
    from src import oplog

    content = _content(row)
    result = ingest._store(str(row.get("name") or ""), content)
    if result.get("status") != "skipped":
        result["status"] = "restored"
    oplog.log(
        "version_restore",
        target=str(row.get("name") or version_id),
        kb_id=kb_id,
        detail=f"回滚到版本 {version_id}",
    )
    return result


def delete_version(kb_id: str, version_id: str) -> None:
    """删除一份历史快照（不影响当前文档与向量索引）。"""
    access.assert_write(kb_id)
    row = get_version(kb_id, version_id)
    if not row:
        raise KeyError(f"找不到版本：{version_id}")
    if row.get("file_path"):
        (KB_DIR / str(row["file_path"])).unlink(missing_ok=True)
    db.delete(_TABLE, "id=?", (version_id,))
    from src import oplog
    oplog.log(
        "version_delete",
        target=str(row.get("name") or version_id),
        kb_id=kb_id,
        detail=version_id,
    )


def purge_document(kb_id: str, doc_key: str) -> int:
    """删除文档时清掉它的全部历史快照，返回清理的份数。"""
    access.assert_write(kb_id)
    rows = list_versions(kb_id, doc_key=doc_key, limit=1000)
    for row in rows:
        if row.get("file_path"):
            (KB_DIR / str(row["file_path"])).unlink(missing_ok=True)
    db.delete(_TABLE, "kb_id=? AND doc_key=?", (kb_id, doc_key))
    return len(rows)
