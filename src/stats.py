"""知识库数据统计：文档 / 切片 / 存储 / 提问量 / 检索成功率 / Token 费用。

数据全部来自现有流水（不新增埋点）：
- 文档与切片：登记表 + 向量集合 count；
- 提问量、Token、费用：data/logs/llm_calls.jsonl（telemetry 写的）；
- 检索成功率：操作日志里「query」行的「N 条引用」。

为什么不在提问时顺手写一张统计表：jsonl 已经记了全部事实，
按需聚合即可；多写一份汇总表就要多维护「两处数据对不对得上」的问题。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path

from src.config import (
    CHROMA_DIR,
    KB_DIR,
    LLM_LOG,
    OPLOG_FILE,
)
from src.ingest import list_documents
from src.vector_store import count_chunks, index_fingerprint

_CITE_RE = re.compile(r"(\d+)\s*条引用")


def _dir_size(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for item in path.rglob("*"):
        try:
            if item.is_file():
                total += item.stat().st_size
        except OSError:
            continue
    return total


def _iter_jsonl(path: Path):
    if not path.exists():
        return
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except ValueError:
                    continue
    except OSError:
        return


def kb_stats(kb_id: str, days: int = 7) -> dict:
    """某个库的内容统计 + 最近 N 天的使用统计。"""
    docs = list_documents(kb_id)
    fingerprint = index_fingerprint()
    stale = [doc for doc in docs if doc.get("index") and doc["index"] != fingerprint]

    types: dict[str, int] = {}
    for doc in docs:
        key = str(doc.get("type") or "text")
        types[key] = types.get(key, 0) + 1

    uploads = KB_DIR / kb_id / "uploads"

    usage = usage_stats(days)
    return {
        "kb_id": kb_id,
        "documents": len(docs),
        "chunks": count_chunks(kb_id),
        "stale": len(stale),
        "types": types,
        "storage_bytes": _dir_size(uploads),
        "vector_bytes": _dir_size(CHROMA_DIR),
        "usage": usage,
        "knowledge": knowledge_stats(kb_id, docs),
    }


def knowledge_stats(kb_id: str, docs: list[dict] | None = None) -> dict:
    """知识管理维度：标签/模态分布、版本、摘要覆盖、图谱规模、最近活动。

    这里刻意做成「软依赖」：版本/摘要/图谱模块任一不可用都不影响基础统计。
    """
    if docs is None:
        docs = list_documents(kb_id)

    modalities: dict[str, int] = {}
    tags: dict[str, int] = {}
    untagged = 0
    total_bytes = 0
    for doc in docs:
        key = str(doc.get("modality") or "text")
        modalities[key] = modalities.get(key, 0) + 1
        doc_tags = doc.get("tags") or []
        if doc_tags:
            for tag in doc_tags:
                tag = str(tag)
                tags[tag] = tags.get(tag, 0) + 1
        else:
            untagged += 1
        total_bytes += int(doc.get("size_bytes") or 0)

    largest = sorted(docs, key=lambda d: int(d.get("size_bytes") or 0), reverse=True)[:8]
    recent = sorted(docs, key=lambda d: str(d.get("indexed_at") or ""), reverse=True)[:8]

    versions: dict = {}
    summaries: dict = {}
    graph: dict = {}
    try:
        from src import versions as versions_mod

        versions = {
            "snapshots": versions_mod.count_versions(kb_id),
            "documents": versions_mod.versioned_documents(kb_id),
        }
    except Exception:
        pass
    try:
        from src import summaries as summaries_mod

        summaries = summaries_mod.coverage(kb_id)
    except Exception:
        pass
    try:
        from src import kg as kg_mod

        graph = kg_mod.stats(kb_id)
    except Exception:
        pass

    return {
        "modalities": modalities,
        "tags": dict(sorted(tags.items(), key=lambda kv: -kv[1])[:12]),
        "untagged": untagged,
        "total_bytes": total_bytes,
        "largest": [
            {"name": d.get("name", ""), "size_bytes": int(d.get("size_bytes") or 0),
             "chunks": int(d.get("chunks") or 0)}
            for d in largest
        ],
        "recent": [
            {"name": d.get("name", ""), "indexed_at": d.get("indexed_at", ""),
             "type": d.get("type", "")}
            for d in recent
        ],
        "versions": versions,
        "summaries": summaries,
        "graph": graph,
    }


def usage_stats(days: int = 7) -> dict:
    """最近 N 天：每天提问次数、Token、费用；以及检索成功率。"""
    since = datetime.now() - timedelta(days=days)
    daily: dict[str, dict] = {}
    for stamp in range(days):
        day = (datetime.now() - timedelta(days=stamp)).strftime("%Y-%m-%d")
        daily.setdefault(
            day, {"questions": 0, "tokens": 0, "cost": 0.0, "calls": 0}
        )

    for row in _iter_jsonl(LLM_LOG):
        ts = row.get("ts") or ""
        try:
            when = datetime.strptime(str(ts)[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        if when < since:
            continue
        day = when.strftime("%Y-%m-%d")
        if day not in daily:
            continue
        entry = daily[day]
        entry["calls"] += 1
        if str(row.get("kind")) == "qa":
            entry["questions"] += 1
        entry["tokens"] += int(row.get("total_tokens") or 0)
        entry["cost"] += float(row.get("cost") or 0.0)

    asked, hit = 0, 0
    cached_hits = 0
    for row in _iter_jsonl(OPLOG_FILE):
        if row.get("action") != "query":
            continue
        try:
            when = datetime.strptime(
                str(row.get("ts") or "")[:19], "%Y-%m-%d %H:%M:%S"
            )
        except ValueError:
            continue
        if when < since:
            continue
        detail = str(row.get("detail") or "")
        # 缓存命中的提问压根没去检索（答案直接复用），把它算进分母只会让成功率
        # 越用越低：单独计数，不进分子也不进分母。
        if "命中缓存" in detail:
            cached_hits += 1
            continue
        asked += 1
        match = _CITE_RE.search(detail)
        if match and int(match.group(1)) > 0:
            hit += 1

    return {
        "daily": daily,
        "questions": sum(x["questions"] for x in daily.values()),
        "tokens": sum(x["tokens"] for x in daily.values()),
        "cost": sum(x["cost"] for x in daily.values()),
        "queries": asked,
        "retrieval_hits": hit,
        "cache_hits": cached_hits,
        "retrieval_success_rate": (hit / asked) if asked else None,
    }
