"""文档可检索状态：以「登记表」为唯一权威来源。

为什么要有这一层：

片段元数据里的 ``doc_status`` 是**建索引那一刻**的快照。文档被撤回以后，
如果只改向量库里的字段，得等整库重建（几十分钟）才生效；如果不重建，
就会出现「已经撤回的文档还能被检索到、还能被引用」——这是验收里明确
不允许的。

所以状态判断改成读登记表（``uploads`` 同级的 registry JSON）的**当前标签**：

* 撤回/作废/转草稿 → 下一次检索立刻不再命中，不需要重建索引；
* 发布回来 → 立刻恢复可检索（片段还在，直接放行）；
* 没打状态标签的老文档 → 保持原样放行，不做「一刀切」。

缓存按文件 ``mtime_ns + size`` 失效，读一次 JSON 的开销远小于一次向量检索，
但同一个请求里几百条命中不该重复读盘，所以保留一层极薄缓存。
"""

from __future__ import annotations

import threading
from pathlib import Path

from src import ingest
from src.config import EXCLUDED_DOC_STATUS
from src.vector_store import derive_labels

# 中文/英文写法统一到规范值；界面与接口只认这四个
_STATUS_CANON = {
    "active": "active", "已发布": "active", "发布": "active", "生效": "active",
    "draft": "draft", "草稿": "draft", "未发布": "draft",
    "archived": "archived", "归档": "archived", "失效": "archived", "作废": "archived",
    "revoked": "revoked", "撤回": "revoked", "已撤回": "revoked",
}
# 写回标签时用的中文写法：和 ingest / 前端展示的约定保持一致
_STATUS_LABEL = {
    "active": "已发布",
    "draft": "草稿",
    "archived": "归档",
    "revoked": "已撤回",
}

_LOCK = threading.Lock()
# kb_id -> (签名, {document_id: status})
_CACHE: dict[str, tuple[tuple[int, int], dict[str, str]]] = {}


def normalize_status(value: str) -> str:
    """把各种写法收敛成规范值；认不出来就返回空串（表示「不改」）。"""
    text = str(value or "").strip()
    return _STATUS_CANON.get(text.lower(), _STATUS_CANON.get(text, ""))


def known_statuses() -> list[str]:
    return list(_STATUS_LABEL.keys())


def is_excluded_status(status: str) -> bool:
    """该状态是否禁止作为检索依据（默认 draft/archived/revoked/deleted）。"""
    return str(status or "").strip().lower() in {s.lower() for s in EXCLUDED_DOC_STATUS}


def _registry_path(kb_id: str | None) -> Path:
    return ingest._registry_path(kb_id or "")


def _signature(path: Path) -> tuple[int, int]:
    try:
        stat = path.stat()
        return (int(stat.st_mtime_ns), int(stat.st_size))
    except OSError:
        return (0, 0)


def status_map(kb_id: str | None = None) -> dict[str, str]:
    """document_id → 规范状态（没打状态标签的文档不出现在这个 map 里）。"""
    key = kb_id or ""
    path = _registry_path(key)
    sig = _signature(path)
    with _LOCK:
        cached = _CACHE.get(key)
        if cached and cached[0] == sig:
            return dict(cached[1])

    result: dict[str, str] = {}
    try:
        for item in ingest._read_registry(key):
            doc_id = str(item.get("id") or "")
            if not doc_id:
                continue
            status = normalize_status(derive_labels(item.get("tags") or []).get("doc_status", ""))
            if status:
                result[doc_id] = status
    except Exception:
        result = {}

    with _LOCK:
        _CACHE[key] = (sig, result)
    return dict(result)


def invalidate(kb_id: str | None = None) -> None:
    """写完状态后主动丢缓存（mtime 精度不够时也不会读到旧值）。"""
    with _LOCK:
        if kb_id is None:
            _CACHE.clear()
        else:
            _CACHE.pop(kb_id or "", None)


def status_of(document_id: str, kb_id: str | None = None) -> str:
    return status_map(kb_id).get(str(document_id or ""), "")


def is_excluded(document_id: str, kb_id: str | None = None) -> bool:
    """文档当前是否不允许被检索。

    登记表里查不到这个 id（历史遗留片段、外部同步进来的片段、测试桩数据）
    时返回 False：宁可不删，也不能因为「查不到」把正常文档一并抹掉。
    """
    return is_excluded_status(status_of(document_id, kb_id))


def set_status(document_id: str, status: str, kb_id: str | None = None) -> dict:
    """改一份文档的状态，返回 {document_id, status, status_label, tags}。

    实现方式是**重写标签**而不是新增数据库字段：
    状态本来就以「状态:值」的标签在系统里流转（ingest / vector_store / 前端
    都认这套写法），复用它可以零迁移地让检索、列表、引用标签同时生效。
    """
    doc_id = str(document_id or "").strip()
    if not doc_id:
        raise ValueError("缺少 document_id。")
    canon = normalize_status(status)
    if not canon:
        raise ValueError(
            f"未知状态：{status}。可选 {'/'.join(known_statuses())} 或对应中文。"
        )

    target = kb_id or ""
    items = ingest._read_registry(target)
    hit = None
    for item in items:
        if str(item.get("id") or "") == doc_id:
            hit = item
            break
    if hit is None:
        raise KeyError(f"找不到文档：{doc_id}")

    kept: list[str] = []
    for tag in hit.get("tags") or []:
        name = str(tag).strip()
        if not name:
            continue
        # 旧的「状态:xx」标签全部摘掉，避免一份文档同时挂着「草稿」和「已发布」
        if derive_labels([name]).get("doc_status"):
            continue
        kept.append(name)
    kept.append(f"状态:{_STATUS_LABEL[canon]}")

    hit["tags"] = kept
    ingest._write_registry(items, target)
    invalidate(target)
    return {
        "document_id": doc_id,
        "status": canon,
        "status_label": _STATUS_LABEL[canon],
        "retrievable": not is_excluded_status(canon),
        "tags": kept,
    }


def summary(kb_id: str | None = None) -> dict:
    """给文档列表/健康检查用的统计：各状态多少份。"""
    counts: dict[str, int] = {}
    for status in status_map(kb_id).values():
        counts[status] = counts.get(status, 0) + 1
    return {"counts": counts, "excluded_status": list(EXCLUDED_DOC_STATUS)}