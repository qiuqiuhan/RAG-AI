"""GraphRAG：在实体图上做社区发现与多跳推理，而不只是取一度邻居。

现有 ``kg`` 已经能把文档抽成实体/关系并做一度扩展，但它回答不了
「A 和 C 没有直接连边、却通过 B 间接相关」这类问题。这里在它之上补三层：

1. 社区发现：用并查集把连通的实体聚成社区，给社区起一个人能读的名字；
   刻意不用 networkx，图很小的时候自己算更稳，也少一个运行期依赖。
2. 多跳遍历：从问句命中的实体出发做受控 BFS，保留完整路径（不是只留终点），
   每条路径都带着关系类型和来源文档，才能解释「凭什么这么说」。
3. 跨文档推理：把路径翻译成一段结论，并标出它跨了几份文档。
   结论由代码按模板拼，不交给模型自由发挥 —— 数字和关系不能凭空长出来。

所有读图入口都过 ``access.assert_read``，跨库读图同样受 ACL 约束。
"""

from __future__ import annotations

import re
import time

from src import access, kg
from src.config import FRONTIER_GRAPH_COMMUNITIES, FRONTIER_GRAPH_HOPS
from src.retrieval_result import (
    EVIDENCE_GRAPH, STATUS_NO_HIT, STATUS_OK,
    RetrievalResult, parse_hits,
)

from . import store


def _normalize(name: str) -> str:
    """与 kg._normalize 保持一致，否则图的 id 拼不出来。"""
    return re.sub(r"\s+", "", str(name or "")).strip().lower()[:80]


def _eid(kb_id: str, name: str) -> str:
    return f"{kb_id}:{_normalize(name)}"


def _graph(kb_id: str, limit: int = 4000) -> dict:
    access.assert_read(kb_id)
    return kg.get_graph(kb_id, limit=limit)


# ---------------------------- 社区发现 ----------------------------

def community_detect(kb_id: str, limit: int | None = None) -> list[dict]:
    """把连通的实体聚成社区，返回按规模排序的社区摘要。

    孤立节点不进社区：一个只出现一次、没有任何关系的实体无法支撑推理，
    展示出来只会让界面显得很多其实没用。
    """
    graph = _graph(kb_id)
    entities = graph.get("entities") or []
    relations = graph.get("relations") or []
    if not entities:
        return []

    parent = {str(item.get("id") or ""): str(item.get("id") or "") for item in entities}

    def find(node: str) -> str:
        while parent.get(node) != node:
            parent[node] = parent.get(parent[node], parent[node])
            node = parent[node]
        return node

    def union(left: str, right: str) -> None:
        a, b = find(left), find(right)
        if a != b:
            parent[b] = a

    for rel in relations:
        left = _eid(kb_id, str(rel.get("source") or ""))
        right = _eid(kb_id, str(rel.get("target") or ""))
        if left in parent and right in parent:
            union(left, right)

    groups: dict[str, list[dict]] = {}
    for item in entities:
        groups.setdefault(find(str(item.get("id") or "")), []).append(item)

    communities: list[dict] = []
    for members in groups.values():
        if len(members) < 2:
            continue
        ranked = sorted(
            members,
            key=lambda item: (-int(item.get("mentions") or 0), str(item.get("name") or "")),
        )
        names = [str(item.get("name") or "") for item in ranked[:4]]
        docs = sorted({str(doc) for item in members for doc in (item.get("documents") or [])})
        score = round(
            min(1.0, 0.25 + 0.08 * len(members) + 0.06 * len(docs)), 3
        )
        communities.append(
            {
                "id": f"community-{len(communities) + 1}",
                "label": " / ".join(names[:3]),
                "size": len(members),
                "entities": names,
                "documents": docs,
                "score": score,
            }
        )

    communities.sort(key=lambda item: (-item["size"], -item["score"], item["label"]))
    cap = int(limit or FRONTIER_GRAPH_COMMUNITIES)
    return communities[:cap]


# ---------------------------- 多跳遍历 ----------------------------

def multi_hop(
    kb_id: str,
    seeds: list[str],
    hops: int | None = None,
    max_paths: int = 24,
) -> list[dict]:
    """从种子实体做受控 BFS，返回带关系与来源文档的路径。

    为什么要保留路径而不是只取终点：问答里真正有价值的是
    「为什么相关」，终点节点本身往往只是一句常识。
    """
    seeds = [str(item or "").strip() for item in (seeds or []) if str(item or "").strip()]
    if not seeds:
        return []
    graph = _graph(kb_id)
    relations = graph.get("relations") or []
    entity_by_key = {
        _normalize(item.get("name")): item for item in (graph.get("entities") or [])
    }

    adjacency: dict[str, list[tuple[str, dict]]] = {}
    for rel in relations:
        left = _normalize(rel.get("source"))
        right = _normalize(rel.get("target"))
        if not left or not right:
            continue
        adjacency.setdefault(left, []).append((right, rel))
        adjacency.setdefault(right, []).append((left, rel))

    depth = max(1, int(hops or FRONTIER_GRAPH_HOPS))
    paths: list[dict] = []
    for seed in seeds:
        key = _normalize(seed)
        if not key:
            continue
        paths.append(
            {
                "nodes": [key],
                "labels": [str(entity_by_key.get(key, {}).get("name") or seed)],
                "edges": [],
                "hops": 0,
                "documents": sorted(
                    {str(doc) for doc in (entity_by_key.get(key, {}).get("documents") or [])}
                ),
                "used": set(),
            }
        )

    finished: list[dict] = []
    for _ in range(depth):
        next_paths: list[dict] = []
        seen: set[tuple] = set()
        for path in paths:
            tail = path["nodes"][-1]
            options = adjacency.get(tail) or []
            if not options:
                finished.append(path)
                continue
            for neighbor, rel in options:
                edge_key = (
                    tail,
                    neighbor,
                    str(rel.get("type") or ""),
                )
                if edge_key in path["used"]:
                    continue
                # 简单路径：A→B→A 这种来回走只是同一条边的两次朗读，
                # 既不是多跳推理，还会把真正有价值的路径挤出展示位。
                if neighbor in path["nodes"]:
                    continue
                signature = (tuple(path["nodes"]), neighbor)
                if signature in seen:
                    continue
                seen.add(signature)
                node = entity_by_key.get(neighbor) or {}
                docs = {str(doc) for doc in (node.get("documents") or [])}
                docs.update(str(doc) for doc in (rel.get("documents") or []))
                next_paths.append(
                    {
                        "nodes": path["nodes"] + [neighbor],
                        "labels": path["labels"]
                        + [str(node.get("name") or neighbor)],
                        "edges": path["edges"]
                        + [
                            {
                                "from": str(rel.get("source") or tail),
                                "type": str(rel.get("type") or "相关"),
                                "to": str(rel.get("target") or neighbor),
                                # BFS 是有向遍历，反向走时把箭头掉个头才不会读反
                                "reverse": _normalize(rel.get("source")) != tail,
                            }
                        ],
                        "hops": path["hops"] + 1,
                        "documents": sorted(set(path["documents"]) | docs),
                        "used": path["used"] | {edge_key},
                    }
                )
        paths = next_paths[: max(1, int(max_paths))]
        if not paths:
            break
    finished.extend(paths)

    result: list[dict] = []
    for path in finished:
        item = dict(path)
        item["used"] = sorted(f"{a}|{b}|{c}" for a, b, c in path["used"])
        item["confidence"] = round(
            min(0.98, 0.42 + 0.12 * path["hops"] + 0.05 * len(path["documents"])), 3
        )
        result.append(item)
    result.sort(key=lambda item: (-item["hops"], -item["confidence"], -len(item["documents"])))
    return result[: max(1, int(max_paths))]


def path_text(path: dict) -> str:
    """把一条路径渲染成可读文本，反向边用箭头方向表达清楚。"""
    labels = path.get("labels") or []
    if not labels:
        return ""
    pieces: list[str] = [labels[0]]
    for index, edge in enumerate(path.get("edges") or []):
        rel = edge.get("type") or "相关"
        # 反向走时箭头要掉头，否则读者会把因果读反
        pieces.append(f" ←{rel}— " if edge.get("reverse") else f" —{rel}→ ")
        if index + 1 < len(labels):
            pieces.append(labels[index + 1])
    return "".join(pieces)


# ---------------------------- 主入口 ----------------------------

def _evidence(kb_id: str, paths: list[dict], seeds: list[str]) -> list[dict]:
    """把图路径变成与 retriever 同形态的命中，方便上层统一消费。"""
    graph = _graph(kb_id)
    descriptions = {
        _normalize(item.get("name")): str(item.get("description") or "")
        for item in (graph.get("entities") or [])
    }
    result: list[dict] = []
    seen: set[str] = set()
    for path in paths:
        line = path_text(path)
        notes = [
            str(descriptions.get(key) or "").strip()
            for key in path["nodes"]
            if str(descriptions.get(key) or "").strip()
        ]
        text = line + ("；" + "；".join(dict.fromkeys(notes)) if notes else "")
        if text in seen:
            continue
        seen.add(text)
        score = round(max(0.3, 0.95 - 0.09 * path["hops"]), 4)
        result.append(
            RetrievalResult(
                id=f"graph-{abs(hash((kb_id, line))) % 10**8}",
                text=text[:1200],
                metadata={
                    "source": "知识图谱",
                    "section": "图推理路径",
                    "modality": "graph",
                    "documents": path["documents"],
                    "hops": path["hops"],
                },
                kb_id=kb_id,
                relevance=score,
                # 置信度不是余弦相似度，不塞进 similarity 冒充向量分数
                similarity=None,
                evidence_type=EVIDENCE_GRAPH,
                scores={"graph": score, "confidence": round(path.get("confidence") or 0.0, 4)},
            )
        )
    return result[:12]


def reason(question: str, seeds: list[str], paths: list[dict], communities: list[dict]) -> dict:
    """按模板生成跨文档推理结论：只陈述图里真的有的边。"""
    if not paths:
        return {
            "text": "知识图谱里没有与这个问题直接相连的实体路径，建议先构建图谱或换一个实体名再试。",
            "confidence": 0.0,
            "cross_documents": 0,
        }
    lines: list[str] = []
    if seeds:
        lines.append(f"以「{'、'.join(seeds[:3])}」为起点，图谱中找到 {len(paths)} 条关联路径。")
    for path in paths[:3]:
        line = path_text(path)
        docs = path.get("documents") or []
        suffix = f"（涉及 {len(docs)} 份文档）" if docs else ""
        lines.append(f"- {line}{suffix}")
    multi = [item for item in paths if item["hops"] >= 2 and len(item["documents"]) >= 2]
    if multi:
        lines.append(
            f"其中 {len(multi)} 条是跨文档多跳关系，说明这些实体并非直接写在同一段文字里，"
            "而是通过中间概念串联。"
        )
    if communities:
        lines.append(f"相关实体主要集中在「{communities[0]['label']}」社区。")
    docs = sorted({doc for path in paths for doc in path.get("documents") or []})
    confidence = min(
        0.95,
        0.3 + 0.08 * min(len(paths), 8) + 0.06 * min(len(docs), 5),
    )
    return {
        "text": "\n".join(lines),
        "confidence": round(confidence, 3),
        "cross_documents": len(docs),
    }


def graph_query(
    question: str,
    kb_id: str,
    *,
    hops: int | None = None,
    limit: int = 5,
    save: bool = True,
) -> dict:
    """GraphRAG 主入口：实体识别 → 社区 → 多跳 → 证据 → 可读结论。"""
    started = time.perf_counter()
    access.assert_read(kb_id)
    seeds_rows = kg.match_entities(kb_id, question, limit=max(1, int(limit)))
    seeds = [str(row.get("name") or "") for row in seeds_rows if row.get("name")]
    communities = community_detect(kb_id)
    paths = multi_hop(kb_id, seeds, hops=hops)
    evidence = _evidence(kb_id, paths, seeds)
    reasoning = reason(question, seeds, paths, communities)
    graph = _graph(kb_id)
    involved = {key for path in paths for key in path["nodes"]}
    subgraph = {
        "entities": [
            item for item in (graph.get("entities") or [])
            if _normalize(item.get("name")) in involved
        ][:60],
        "relations": [
            item for item in (graph.get("relations") or [])
            if _normalize(item.get("source")) in involved
            and _normalize(item.get("target")) in involved
        ][:120],
    }
    result = {
        "question": question,
        "kb_id": kb_id,
        "seeds": seeds,
        "communities": communities,
        "paths": [
            {**path, "text": path_text(path)} for path in paths
        ],
        "subgraph": subgraph,
        "evidence": evidence,
        "results": parse_hits(evidence),
        "status": STATUS_OK if evidence else STATUS_NO_HIT,
        "reasoning": reasoning,
        "stats": {
            "entities": len(graph.get("entities") or []),
            "relations": len(graph.get("relations") or []),
            "communities": len(communities),
            "paths": len(paths),
        },
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
    }
    if save:
        return store.save_run("graphrag", result)
    return result
