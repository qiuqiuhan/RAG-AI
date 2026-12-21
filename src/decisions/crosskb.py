"""跨知识库推理：同一个问题分别去每个库取证，再判断「共识 / 独有 / 冲突」。

为什么不能把多个库的片段混在一起直接喂模型：
混在一起后，答案里就分不清「这是 A 库的说法还是 B 库的说法」，
而跨库推理最有价值的产出恰恰是**分歧**——A 库说保修 3 年、B 库说 2 年，
这种矛盾在混合检索里会被最高分那条掩盖掉。

所以这里坚持「先分库取证，再对账」：
- 共识：多个库都出现的术语/口径 → 可信度高
- 独有：只有一个库有的信息 → 可能是局部知识，也可能是缺口
- 冲突：同名属性不同取值 → 必须人工确认
"""

from __future__ import annotations

import re

from src import access
from src.config import DECISIONS_MAX_KBS, DECISIONS_TASK_TOP_K
from src.decisions import analytics, llm
from src.retrieval_result import score_of

_SENTENCE_RE = re.compile(r"[^。！？\n；;]+")


def visible_kb_ids(kb_ids: list[str] | None = None) -> list[str]:
    """只保留当前用户可读的库；显式传入的顺序保留（用户选的优先级）。"""
    allowed = set(access.visible_kb_ids())
    wanted = [str(kb) for kb in (kb_ids or []) if str(kb)]
    if not wanted:
        wanted = list(allowed)
    seen: list[str] = []
    for kb_id in wanted:
        if kb_id in allowed and kb_id not in seen:
            seen.append(kb_id)
    return seen[:DECISIONS_MAX_KBS]


def _terms(text: str, limit: int = 400) -> set[str]:
    """术语集合：优先复用知识运营那套切词，保证跨模块口径一致。"""
    try:
        from src.knowledge_ops import terms

        return set(list(terms(text))[:limit])
    except Exception:
        flat = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]+", " ", str(text or ""))
        return {word for word in flat.split() if len(word) >= 2}


_SEGMENT_RE = re.compile(r"[\u4e00-\u9fa5A-Za-z0-9]+")


def _segments(text: str) -> list[str]:
    """按标点/空白切成连续片段。

    切了再取 n-gram，短语就不会跨句拼在一起（「政策整机保修」这种），
    这是可读性的关键一步。
    """
    return [seg for seg in _SEGMENT_RE.findall(str(text or "")) if seg]


def _flat(text: str) -> str:
    return "".join(_segments(text))


def _phrases(
    text: str, min_len: int = 2, max_len: int = 8, limit: int = 6000, needs_repeat: int = 1
) -> dict[str, int]:
    """候选短语及出现次数（连续汉字/字母数字的 n-gram，按片段内取）。

    为什么要自己造而不用切词：切词把「整机保修」切成「整机」「保修」，
    跨库共识里就会出现「机保」「时内」这种碎片，人根本看不懂。

    两个必须注意的点：
    1. **从长到短生成**。从小到大生成时，片段上限会被二元组占满，
       结果永远只出碎片（「整机」而不是「整机保修」）。
    2. 含数字的片段不能被切开。否则「3999元」会贡献一个「99元」，
       看着像另一条口径，实际是同一串数字的尾巴。
    """
    counts: dict[str, int] = {}
    for segment in _segments(text):
        for size in range(max_len, min_len - 1, -1):
            if len(segment) < size:
                continue
            for index in range(0, len(segment) - size + 1):
                piece = segment[index : index + size]
                if size <= 2 and piece.isdigit():
                    continue
                if any(ch.isdigit() for ch in piece):
                    before = segment[index - 1] if index > 0 else ""
                    after = (
                        segment[index + size] if index + size < len(segment) else ""
                    )
                    if before.isdigit() or after.isdigit():
                        continue
                counts[piece] = counts.get(piece, 0) + 1
                if len(counts) >= limit:
                    break
    if needs_repeat > 1:
        counts = {key: value for key, value in counts.items() if value >= needs_repeat}
    return counts


def _shared_phrases(corpora: dict[str, str], min_kbs: int = 2, limit: int = 12) -> list[str]:
    """跨库共有的短语。长短语优先，且丢弃已被更长短语包含的片段。"""
    counts: dict[str, int] = {}
    for text in corpora.values():
        for phrase in _phrases(text):
            counts[phrase] = counts.get(phrase, 0) + 1
    candidates = [p for p, n in counts.items() if n >= min_kbs and len(p) >= 2]
    candidates.sort(key=lambda p: (len(p), counts[p]), reverse=True)
    kept: list[str] = []
    for phrase in candidates:
        if any(phrase in existing for existing in kept):
            continue
        kept.append(phrase)
        if len(kept) >= limit:
            break
    return kept


def _own_phrases(corpora: dict[str, str], kb_id: str, shared: list[str], limit: int = 5) -> list[str]:
    """只在这个库出现的短语。

    只保留**在该库内部至少出现两次**的 3~8 字片段：
    重复说明它是这个库的主题词；只出现一次的窗口几乎都是随机切片
    （「机保修3年屏幕面」这种），列出来反而降低可读性。
    """
    text = corpora.get(kb_id) or ""
    others = _flat("".join(value for key, value in corpora.items() if key != kb_id))
    counts = _phrases(text, min_len=3, max_len=8, needs_repeat=2)
    candidates = [
        (phrase, count) for phrase, count in counts.items() if phrase not in others
    ]
    candidates.sort(key=lambda item: (item[1], len(item[0])), reverse=True)

    kept: list[str] = []
    for phrase, _ in candidates:
        if any(phrase in item or item in phrase for item in shared + kept):
            continue
        kept.append(phrase)
        if len(kept) >= limit:
            break
    return kept


def _retrieve(query: str, kb_id: str, top_k: int, filters: dict | None) -> list[dict]:
    from src.decisions import evidence

    try:
        hits = evidence.search(query, kb_ids=[kb_id], top_k=top_k, filters=filters)
    except Exception as exc:  # 某个库索引坏了不能拖垮整次跨库推理
        return [{"__error__": f"{type(exc).__name__}: {exc}"}]
    return hits or []


def _kb_name(kb_id: str) -> str:
    try:
        from src import kb as kbstore

        return str(kbstore.get_knowledge_base(kb_id).get("name") or kb_id)
    except Exception:
        return kb_id


def compare(
    query: str,
    kb_ids: list[str] | None = None,
    top_k: int = DECISIONS_TASK_TOP_K,
    filters: dict | None = None,
) -> dict:
    """逐库取证并做术语对账，完全不调模型（零 token、可测试）。"""
    text = str(query or "").strip()
    if not text:
        raise ValueError("跨库推理的问题不能为空。")

    targets = visible_kb_ids(kb_ids)
    if not targets:
        return {
            "query": text,
            "kbs": [],
            "per_kb": [],
            "consensus": [],
            "unique": {},
            "conflicts": [],
            "errors": ["当前账号没有可读的知识库"],
            "findings": ["没有可读的知识库，无法跨库推理"],
        }

    per_kb: list[dict] = []
    errors: list[str] = []
    for kb_id in targets:
        hits = _retrieve(text, kb_id, top_k, filters)
        if hits and hits[0].get("__error__"):
            errors.append(f"{_kb_name(kb_id)}：{hits[0]['__error__']}")
            continue
        corpus = "\n".join(str(hit.get("text") or "") for hit in hits)
        per_kb.append(
            {
                "kb_id": kb_id,
                "name": _kb_name(kb_id),
                "hits": len(hits),
                "best": round(
                    max(
                        (
                            score_of(hit)
                            for hit in hits
                        ),
                        default=0.0,
                    ),
                    3,
                ),
                "terms": sorted(_terms(corpus)),
                "snippets": [
                    {
                        "source": (hit.get("metadata") or {}).get("source", ""),
                        "page": int((hit.get("metadata") or {}).get("page", 0) or 0),
                        "text": " ".join(str(hit.get("text") or "").split())[:220],
                        "score": round(score_of(hit), 3),
                    }
                    for hit in hits
                ],
                "evidence": hits,
                "corpus": corpus,
            }
        )

    # 短语对账：取「跨库共有」和「单库独有」，比单字二元组可读得多
    corpora = {item["kb_id"]: item["corpus"] for item in per_kb}
    shared = _shared_phrases(corpora, min_kbs=2) if len(per_kb) >= 2 else []
    consensus = [
        {
            "term": phrase,
            "kbs": [
                kb_id
                for kb_id, text in corpora.items()
                if phrase in _flat(text)
            ],
        }
        for phrase in shared
    ]
    unique: dict[str, list[str]] = {
        item["kb_id"]: _own_phrases(corpora, item["kb_id"], shared)
        for item in per_kb
    }

    conflicts = _conflicts(per_kb)

    findings: list[str] = []
    if per_kb:
        findings.append(
            f"共检索 {len(per_kb)} 个知识库：" + "、".join(
                f"{item['name']}（{item['hits']} 条）" for item in per_kb
            )
        )
    empty = [item["name"] for item in per_kb if item["hits"] == 0]
    if empty:
        findings.append("以下库没有命中：" + "、".join(empty) + "，可能是缺口或索引未建")
    if consensus:
        findings.append(
            f"{len(consensus)} 个术语在多个库中同时出现，属于跨库共识："
            + "、".join(row["term"] for row in consensus[:8])
        )
    if conflicts:
        findings.append(f"发现 {len(conflicts)} 处跨库口径冲突，需要人工确认")
    for item in per_kb:
        own = unique.get(item["kb_id"]) or []
        if own:
            findings.append(f"只有「{item['name']}」提到的概念：{'、'.join(own[:5])}")

    return {
        "query": text,
        "kbs": [{"kb_id": item["kb_id"], "name": item["name"]} for item in per_kb],
        "per_kb": per_kb,
        "consensus": consensus,
        "unique": unique,
        "conflicts": conflicts,
        "errors": errors,
        "findings": findings,
    }


def _conflicts(per_kb: list[dict]) -> list[dict]:
    """跨库冲突：同名属性在不同库里取值不同。"""
    by_attr: dict[tuple[str, str], list[dict]] = {}
    for item in per_kb:
        for claim in analytics.extract_claims(item.get("corpus") or "", item["name"]):
            by_attr.setdefault((claim["attribute"], claim["unit"]), []).append(
                {**claim, "kb_id": item["kb_id"], "kb_name": item["name"]}
            )

    conflicts = []
    for (attribute, unit), rows in by_attr.items():
        by_kb: dict[str, set[float]] = {}
        for row in rows:
            by_kb.setdefault(row["kb_name"], set()).add(row["value"])
        distinct = {value for values in by_kb.values() for value in values}
        if len(by_kb) >= 2 and len(distinct) > 1:
            conflicts.append(
                {
                    "attribute": attribute,
                    "unit": unit,
                    "values": [
                        {"kb": name, "value": sorted(values)}
                        for name, values in sorted(by_kb.items())
                    ],
                }
            )
    return conflicts[:20]


def render(comparison: dict) -> str:
    """对比结果渲染成 Markdown。不调模型也能直接给人看。

    标题用加粗而不是 H1：这段文本常被塞进「决策结论」里，
    H1 在对话框内会渲染成超大字号，把版面撑坏。
    """
    lines = [f"**跨库对比：{comparison.get('query', '')}**", ""]
    per_kb = comparison.get("per_kb") or []
    if per_kb:
        lines.append("| 知识库 | 命中 | 最高分 | 主要来源 |")
        lines.append("| --- | --- | --- | --- |")
        for item in per_kb:
            sources = "、".join(
                sorted({s["source"].split("/")[-1] for s in item["snippets"][:4] if s["source"]})
            ) or "—"
            lines.append(f"| {item['name']} | {item['hits']} | {item['best']} | {sources} |")
        lines.append("")

    consensus = comparison.get("consensus") or []
    if consensus:
        lines.append("**跨库共识**")
        for row in consensus[:10]:
            lines.append(f"- **{row['term']}**（{len(row['kbs'])} 个库）")
        lines.append("")

    conflicts = comparison.get("conflicts") or []
    if conflicts:
        lines.append("**口径冲突（需人工确认）**")
        for row in conflicts:
            values = "；".join(
                f"{item['kb']}={'/'.join(str(v) for v in item['value'])}{row['unit']}"
                for item in row["values"]
            )
            lines.append(f"- **{row['attribute']}**：{values}")
        lines.append("")

    for item in per_kb:
        if not item["snippets"]:
            continue
        lines.append(f"**{item['name']} 的依据**")
        for snippet in item["snippets"][:3]:
            lines.append(f"- {snippet['text']}")
        lines.append("")

    if comparison.get("errors"):
        lines.append("**异常**")
        for error in comparison["errors"]:
            lines.append(f"- {error}")
    return "\n".join(lines)


def reason(
    query: str,
    kb_ids: list[str] | None = None,
    top_k: int = DECISIONS_TASK_TOP_K,
    use_llm: bool = True,
) -> dict:
    """跨库推理：compare → 模型综合（可选）→ 兜底走结构化对比。"""
    data = compare(query, kb_ids=kb_ids, top_k=top_k)
    answer = ""
    if use_llm and data.get("per_kb"):
        evidence = "\n\n".join(
            f"【{item['name']}】\n" + "\n".join(f"- {s['text']}" for s in item["snippets"][:4])
            for item in data["per_kb"]
            if item["snippets"]
        )
        answer = llm.try_chat(
            [
                {
                    "role": "system",
                    "content": (
                        "你在做跨知识库推理。依据下面的分库证据回答，必须区分来源："
                        "哪些是多个库一致的说法、哪些只有一个库提到、哪些互相矛盾。"
                        "矛盾时不要擅自选一个，明确指出需要人工确认。用中文，结论先行。"
                    ),
                },
                {"role": "user", "content": f"问题：{query}\n\n分库证据：\n{evidence}"},
            ],
            timeout=90.0,
            kind="decision_crosskb",
        )
    if not answer:
        answer = render(data)
        data["fallback"] = True
    data["answer"] = answer
    data["sources"] = [
        {
            "kb_id": item["kb_id"],
            "kb_name": item["name"],
            "source": snippet["source"],
            "page": snippet["page"],
            "snippet": snippet["text"][:100],
        }
        for item in data.get("per_kb") or []
        for snippet in item["snippets"][:2]
    ]
    return data
