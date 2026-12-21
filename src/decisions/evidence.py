"""决策链的取证入口：取「未过滤」的候选，再自己判相关性。

为什么不用默认检索阈值：`MIN_RERANK_SCORE=0.15` 是按「重排分」卡的，
而 bge-reranker 对**正确片段**只给 0.09 左右（对无关片段 0.001）。
于是默认阈值下，小知识库常常一条都召不回来 —— 决策链会显示「0 命中」，
用户看到的是「知识库没内容」，实际是阈值把正确证据误杀了。

这是 7.10 里已经踩过的坑：**重排分是相对排序，不能当绝对阈值**。
所以这里统一用「余弦相似度 + 问句实词覆盖」做准入，重排只管排序：

1. 先按 `min_score=-1` 取回未过滤的候选（默认取 top_k 的两倍，留出淘汰余量）
2. 余弦 ≥ `COS_FLOOR` 直接算相关
3. 否则看问句实词覆盖率 ≥ `COVER_FLOOR`
4. 都不满足但候选非空时，保留余弦最高的一条（短问句下覆盖率算不准，
   宁可给一条弱证据让上层判断，也不要让下游任务凭空失败）

所有决策子模块（协作、跨库）都走这里，保证「同一问题在不同能力里取证一致」。
"""

from __future__ import annotations

import re

COS_FLOOR = 0.30
COVER_FLOOR = 0.34
_WORD_RE = re.compile(r"[\u4e00-\u9fa5A-Za-z0-9]+")
_STOP = {"的", "了", "是", "在", "和", "与", "对", "有", "吗", "呢", "什么", "怎么", "多少"}


def _bigrams(text: str) -> set[str]:
    flat = "".join(str(text or "").split())
    return {flat[i : i + 2] for i in range(len(flat) - 1)}


def query_terms(query: str) -> set[str]:
    """问句实词：优先用二元组，保证「保修期」能对上「保修 3 年」。"""
    terms = set()
    for word in _WORD_RE.findall(str(query or "")):
        if word in _STOP or len(word) < 1:
            continue
        if len(word) <= 3:
            terms.add(word)
        else:
            terms |= _bigrams(word)
    return terms


def coverage(query: str, text: str) -> float:
    terms = query_terms(query)
    if not terms:
        return 0.0
    corpus = _bigrams(text) | set(_WORD_RE.findall(str(text or "")))
    hit = sum(1 for term in terms if term in corpus)
    return hit / len(terms)


def relevant(query: str, hit: dict) -> bool:
    text = str(hit.get("text") or "")
    cosine = float(hit.get("similarity") or 0.0)
    if cosine >= COS_FLOOR:
        return True
    return coverage(query, text) >= COVER_FLOOR


def search(
    query: str,
    kb_ids: list[str] | None = None,
    top_k: int = 5,
    filters: dict | None = None,
) -> list[dict]:
    """按决策链的标准取证。返回按相关性排序的 top_k 条。"""
    from src.retriever import retrieve

    text = str(query or "").strip()
    if not text:
        return []
    targets = [str(kb) for kb in (kb_ids or []) if str(kb)]

    try:
        if len(targets) == 1:
            hits = retrieve(
                text,
                top_k=max(top_k * 2, top_k + 2),
                kb_id=targets[0],
                filters=filters or None,
                min_score=-1,
            )
        elif targets:
            hits = retrieve(
                text,
                top_k=max(top_k * 2, top_k + 2),
                kb_ids=targets,
                filters=filters or None,
                min_score=-1,
            )
        else:
            hits = retrieve(
                text, top_k=max(top_k * 2, top_k + 2), filters=filters or None, min_score=-1
            )
    except Exception:
        return []

    hits = [hit for hit in (hits or []) if float(hit.get("similarity") or 0) > 0 or hit.get("text")]

    kept = [hit for hit in hits if relevant(text, hit)][:top_k]
    if kept:
        return kept
    # 兜底：全都被判不相关时，留余弦最高的一条，让上层（以及人）自己判断
    if hits:
        best = max(hits, key=lambda hit: float(hit.get("similarity") or 0))
        if float(best.get("similarity") or 0) >= 0.2:
            return [best]
    return []
