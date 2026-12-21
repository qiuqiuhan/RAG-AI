"""智能知识运营：缺口发现 / 冲突检测 / 过期识别 / 自动更新 / 重复清理 / 质量评分 / 反馈优化。

七个能力建立在同一份只读事实之上：登记表（库里有什么）、片段（正文写了什么）、
版本（改过几次）、图谱（有哪些实体）、反馈（用户不满意什么）、操作日志（谁问过什么）。

三条设计原则：

1. **默认零 token**：术语覆盖、数值对比、有效期解析、重复度都是规则判断，
   结果可复现、可解释；需要语义裁决的地方（两个数字到底哪个对）交给人，
   打开 ``KNOWLEDGE_OPS_LLM`` 才会多一次模型调用。
2. **分析不动库**：除了 ``sync_inbox`` 与 ``remove_duplicate``，其余函数全部只读；
   这两个写操作也走标准 ingest 路径，版本快照、缓存失效、操作日志一个不落。
3. **不猜结论**：每条判断都带证据（文档名、命中的数值、原始句子、关联反馈），
   界面上能点回原文再决定要不要改 —— 运营工具最怕「建议很漂亮但没法验证」。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import date, datetime
from pathlib import Path

from src import access, kb, oplog
from src.config import (
    CHUNK_SIZE,
    KB_DIR,
    KNOWLEDGE_DUP_CHUNK_THRESHOLD,
    KNOWLEDGE_DUP_THRESHOLD,
    KNOWLEDGE_OPS_MAX_DOCS,
    KNOWLEDGE_STALE_DAYS,
)
from src.ingest import list_documents
from src.vector_store import all_chunks, index_revision

# ============================ 文本工具 ============================

# 问句里高频但不携带信息的片段：不去掉的话「请问」会和任何文档都算「有覆盖」
_STOP_PHRASES = (
    "请问", "什么", "怎么", "怎样", "如何", "哪些", "哪个", "哪里", "多少", "是否",
    "可以", "需要", "这个", "那个", "我们", "他们", "你们", "目前", "现在", "一下",
    "相关", "有关", "问题", "情况", "内容", "资料", "文档", "知识", "告诉", "介绍",
    "说明", "解释", "以及", "还有", "但是", "如果", "因为", "所以", "时候", "地方",
    "东西", "具体", "主要", "一般", "分别", "区别", "对比", "总结", "概括",
    "多久", "多长", "几次", "几年", "几个", "能否", "可否", "为什么", "怎么办",
)
_STOP_GRAMS = {p[i : i + 2] for p in _STOP_PHRASES for i in range(len(p) - 1)}

_CITE_RE = re.compile(r"\[\d+\]")
_SPLIT_RE = re.compile(r"[。；;！!？?\n]")
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]*|[\u4e00-\u9fa5]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fa5]")


def terms(text: str) -> set[str]:
    """把中文切成字符二元组、英文数字整体保留，并过滤停用片段。

    不引 jieba：一个二元组召回已经足够判断「这段话里有没有提到这个概念」，
    而多一个分词依赖就多一份词典维护和启动开销。
    """
    found: set[str] = set()
    for run in _TOKEN_RE.findall(str(text or "")):
        if re.fullmatch(r"[A-Za-z0-9_.\-]+", run):
            if len(run) >= 2:
                found.add(run.lower())
            continue
        if len(run) < 2:
            continue
        for index in range(len(run) - 1):
            gram = run[index : index + 2]
            if gram not in _STOP_GRAMS:
                found.add(gram)
    return found


def _coverage(query_terms: set[str], corpus: set[str]) -> float:
    if not query_terms:
        return 1.0
    return len(query_terms & corpus) / len(query_terms)


_PUNCT_RE = re.compile(r"[\s，。；：！？、,.!?;:、“”\"'（）()【】\[\]《》<>—\-…·~`]+")


def _norm(text: str) -> str:
    """去引用编号、去标点与空白、统一大小写，用于重复度判断。

    标点必须一起抹平：同一段话被复制两次经常只差一个句号或换行，
    不去掉的话「完全相同」判不出来，用户会以为工具漏报。
    """
    flat = _CITE_RE.sub("", str(text or ""))
    return _PUNCT_RE.sub("", flat).lower()


def _shingles(text: str, size: int = 3) -> set[str]:
    flat = _norm(text)
    if len(flat) <= size:
        return {flat} if flat else set()
    return {flat[i : i + size] for i in range(len(flat) - size + 1)}


def _jaccard(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _missing_phrases(question: str, blob: str, limit: int = 4) -> list[str]:
    """找出问句里「库中完全没出现过」的短语。

    比直接报「缺失的二元组」好看得多：二元组会把「保修几年」切成「修几」这种
    没有意义的碎片，而人真正想知道的是「缺了哪个概念」。做法是从长到短枚举
    问句片段，只保留「不在正文里、也不是已选长片段子串」的那些。
    """
    flat_blob = re.sub(r"\s+", "", str(blob or ""))
    found: list[str] = []
    for run in re.findall(r"[\u4e00-\u9fa5]{2,}", str(question or "")):
        length = len(run)
        while length >= 2 and len(found) < limit:
            for start in range(0, len(run) - length + 1):
                phrase = run[start : start + length]
                if phrase in flat_blob or phrase in _STOP_PHRASES:
                    continue
                if any(phrase in item for item in found):
                    continue
                found.append(phrase)
                if len(found) >= limit:
                    break
            length -= 1
    return found


def _short(text: str, limit: int = 120) -> str:
    flat = " ".join(str(text or "").split())
    return flat[:limit] + ("…" if len(flat) > limit else "")


# ============================ 数据准备 ============================


# 一次看板要连做五六个分析，每次都把全库片段取一遍太浪费。
# 缓存键带上索引修订号：同进程里上传/删除会 bump，缓存自然失效，不会看到旧数据。
_CHUNK_CACHE: dict[tuple[str, int], tuple[float, list[dict]]] = {}
_CHUNK_TTL = 15.0


def _chunks(kb_id: str, limit_docs: int | None = None) -> list[dict]:
    """取本库全部片段；超过文档上限时按文档截断，避免大库把分析拖成分钟级。"""
    key = (kb_id, index_revision())
    now = time.time()
    cached = _CHUNK_CACHE.get(key)
    if cached and now - cached[0] < _CHUNK_TTL:
        items = cached[1]
    else:
        items = all_chunks(kb_id=kb_id)
        if len(_CHUNK_CACHE) > 8:
            _CHUNK_CACHE.clear()
        _CHUNK_CACHE[key] = (now, items)

    if not limit_docs:
        return items
    seen: list[str] = []
    for item in items:
        doc_id = str((item.get("metadata") or {}).get("document_id") or "")
        if doc_id and doc_id not in seen:
            if len(seen) >= limit_docs:
                continue
            seen.append(doc_id)
    allowed = set(seen)
    return [
        item
        for item in items
        if str((item.get("metadata") or {}).get("document_id") or "") in allowed
    ]


def _by_document(items: list[dict]) -> dict[str, dict]:
    """按文档聚合：{document_id: {name, texts, sections, pages, chunks}}。"""
    grouped: dict[str, dict] = {}
    for item in items:
        meta = item.get("metadata") or {}
        doc_id = str(meta.get("document_id") or "")
        if not doc_id:
            continue
        entry = grouped.setdefault(
            doc_id,
            {
                "document_id": doc_id,
                "name": str(meta.get("source") or ""),
                "texts": [],
                "sections": 0,
                "pages": set(),
                "modality": str(meta.get("modality") or "text"),
            },
        )
        entry["texts"].append(str(item.get("text") or ""))
        if str(meta.get("section") or "").strip():
            entry["sections"] += 1
        try:
            page = int(meta.get("page") or 0)
        except (TypeError, ValueError):
            page = 0
        if page:
            entry["pages"].add(page)
    for entry in grouped.values():
        entry["chunks"] = len(entry["texts"])
        entry["full_text"] = "\n".join(entry["texts"])
        entry["pages"] = len(entry["pages"])
    return grouped


def _corpus(items: list[dict]) -> tuple[set[str], str]:
    blob = "\n".join(str(item.get("text") or "") for item in items)
    return terms(blob), blob


def index_state(kb_id: str) -> dict:
    """登记表与向量库是否对得上。

    这是所有运营结论的前置条件：登记表说有 4 份文档、向量库却一个片段都没有时，
    「覆盖率 0%」「没有冲突」「质量分低」全是假象 —— 真问题是索引没了。
    把它显式暴露出来，比让用户去猜「为什么每道题都说缺知识」要好。
    """
    docs = list_documents(kb_id)
    items = _chunks(kb_id)
    return {
        "documents": len(docs),
        "chunks": len(items),
        "registry_chunks": sum(int(doc.get("chunks") or 0) for doc in docs),
        "index_empty": bool(docs) and not items,
    }


def _question_pool(kb_id: str, limit: int = 600) -> list[dict]:
    """问过什么、答得好不好：反馈 + 操作日志两路合并。

    反馈能说明「答错了」，操作日志的「0 条引用」能说明「根本没找到」——
    两个信号指向的知识缺口不是一回事，所以分开计数而不是合成一个满意度。
    """
    from src import feedback as feedback_store

    pool: dict[str, dict] = {}

    def touch(question: str) -> dict:
        key = re.sub(r"\s+", "", question).lower()[:200]
        return pool.setdefault(
            key,
            {
                "question": question.strip()[:200],
                "asked": 0,
                "bad": 0,
                "good": 0,
                "zero_hit": 0,
                "reasons": {},
                "last": "",
            },
        )

    try:
        records = feedback_store.list_recent(limit=2000)
    except Exception:
        records = []
    for item in records:
        entry_kb = str(item.get("kb_id") or "")
        if entry_kb and entry_kb != kb_id:
            continue
        question = str(item.get("question") or "").strip()
        if not question:
            continue
        row = touch(question)
        if item.get("rating") == "bad":
            row["bad"] += 1
            for reason in item.get("reasons") or []:
                row["reasons"][reason] = row["reasons"].get(reason, 0) + 1
        elif item.get("rating") == "good":
            row["good"] += 1
        stamp = item.get("ts")
        if stamp:
            row["last"] = max(row["last"], time.strftime("%Y-%m-%d", time.localtime(float(stamp))))

    for row in oplog.recent(limit=5000, action="query", kb_id=kb_id):
        question = str(row.get("target") or "").strip()
        if not question:
            continue
        item = touch(question)
        item["asked"] += 1
        item["last"] = max(item["last"], str(row.get("ts") or "")[:10])
        match = re.search(r"(\d+)\s*条引用", str(row.get("detail") or ""))
        if match and int(match.group(1)) == 0:
            item["zero_hit"] += 1

    items = sorted(
        pool.values(),
        key=lambda x: (x["bad"] * 2 + x["zero_hit"], x["asked"]),
        reverse=True,
    )
    return items[:limit]


def _cluster(items: list[dict], text_key: str = "question", threshold: float = 0.5) -> list[list[dict]]:
    """按术语重合度做贪心聚类（同一件事的不同问法归成一组）。"""
    clusters: list[dict] = []
    for item in items:
        item_terms = terms(item.get(text_key) or "")
        for cluster in clusters:
            if _jaccard(item_terms, cluster["terms"]) >= threshold:
                cluster["items"].append(item)
                cluster["terms"] |= item_terms
                break
        else:
            clusters.append({"terms": set(item_terms), "items": [item]})
    return [cluster["items"] for cluster in clusters]


# ============================ 1. 知识缺口 ============================


# 只有这几类差评说明「知识缺了或答偏了」；「内容过时」「引用不准确」属于过期/冲突，
# 归到缺口里会让运营清单重复，也会误导人「再去补一份文档」。
_GAP_REASONS = {"答非所问", "答案错误", "其他"}


def gap_analysis(kb_id: str, min_coverage: float = 0.34, limit: int = 20) -> dict:
    """找出「用户问了、库里答不上」的地方。

    判据三条，任一命中即算缺口：
    - 问句术语在本库正文里的覆盖率低于阈值（没提过这个概念）；
    - 操作日志显示这次提问 0 条引用（检索层面就空了）；
    - 用户点了踩（找到了但答得不对，说明这段知识有但不可用）。

    覆盖率低 + 缺失词明确的那一类最有价值：它直接告诉你「该补什么文档」。
    """
    access.assert_read(kb_id)
    state = index_state(kb_id)
    if state["index_empty"]:
        # 索引空的时候继续算下去只会产出一堆「覆盖率 0%」的假缺口
        return {
            "kb_id": kb_id,
            "documents": state["documents"],
            "questions": 0,
            "gaps": [],
            "index_empty": True,
            "message": (
                f"登记表里有 {state['documents']} 份文档（共 {state['registry_chunks']} 个片段），"
                "但向量库里检索不到内容。请先重建索引，再做缺口分析。"
            ),
            "stats": {
                "scanned_questions": 0,
                "gap_questions": 0,
                "bad_feedback": 0,
                "zero_hit": 0,
                "corpus_terms": 0,
                "index_empty": True,
            },
        }

    items = _chunks(kb_id, limit_docs=KNOWLEDGE_OPS_MAX_DOCS)
    corpus, blob = _corpus(items)
    questions = _question_pool(kb_id)

    scored: list[dict] = []
    for row in questions:
        question = row["question"]
        q_terms = terms(question)
        cover = _coverage(q_terms, corpus)
        missing = _missing_phrases(question, blob)
        gap_bad = (
            sum(count for reason, count in row["reasons"].items() if reason in _GAP_REASONS)
            if row["reasons"]
            else row["bad"]
        )
        is_gap = cover < min_coverage or row["zero_hit"] > 0 or gap_bad > 0
        if not is_gap:
            continue
        severity = (
            (1.0 - cover) * 0.55
            + min(1.0, row["zero_hit"] * 0.5) * 0.25
            + min(1.0, gap_bad * 0.5) * 0.2
        )
        reasons = []
        if cover < min_coverage:
            reasons.append(f"术语覆盖率 {cover:.0%}（阈值 {min_coverage:.0%}）")
        if row["zero_hit"]:
            reasons.append(f"{row['zero_hit']} 次检索 0 命中")
        if gap_bad:
            top_reason = max(row["reasons"].items(), key=lambda kv: kv[1])[0] if row["reasons"] else ""
            reasons.append(f"{gap_bad} 次点踩" + (f"（{top_reason}）" if top_reason else ""))
        scored.append(
            {
                **row,
                "bad": gap_bad,
                "coverage": round(cover, 2),
                "missing": missing[:6],
                # 整句都没出现过：单独标出来，界面就不用把问句再念一遍
                "whole_missing": bool(missing) and _norm(missing[0]) == _norm(question),
                "severity": round(min(1.0, severity), 2),
                "reasons": reasons,
            }
        )

    scored.sort(key=lambda x: x["severity"], reverse=True)
    clusters = _cluster(scored, threshold=0.45)

    gaps: list[dict] = []
    for group in clusters:
        head = max(group, key=lambda x: x["severity"])
        missing: dict[str, int] = {}
        for item in group:
            for term in item["missing"]:
                missing[term] = missing.get(term, 0) + 1
        ranked = [k for k, _ in sorted(missing.items(), key=lambda kv: (-kv[1], -len(kv[0])))]
        # 只有被多个问法共同提到的缺失词才配当「主题」；单次出现时用问句本身更可信
        repeated = [term for term in ranked if missing[term] >= 2]
        topic = (repeated or [None])[0] or (head["missing"] or [None])[0] or _short(head["question"], 18)
        gaps.append(
            {
                "topic": topic,
                "question": head["question"],
                "variants": [_short(item["question"], 60) for item in group[:4]],
                "asked": sum(item["asked"] for item in group),
                "bad": sum(item["bad"] for item in group),
                "zero_hit": sum(item["zero_hit"] for item in group),
                "coverage": head["coverage"],
                "missing": ranked[:5],
                "whole_missing": bool(head.get("whole_missing")),
                "severity": head["severity"],
                "reasons": head["reasons"],
                "suggestion": (
                    f"补充关于「{topic}」的文档或章节"
                    if head["missing"]
                    else "这段知识已有记录但答案不可用，建议人工核对并补充一条权威说明"
                ),
            }
        )
    gaps.sort(key=lambda x: x["severity"], reverse=True)

    return {
        "kb_id": kb_id,
        "documents": len({str((i.get("metadata") or {}).get("document_id")) for i in items}),
        "questions": len(questions),
        "gaps": gaps[:limit],
        "stats": {
            "scanned_questions": len(questions),
            "gap_questions": len(scored),
            "bad_feedback": sum(row["bad"] for row in questions),
            "zero_hit": sum(row["zero_hit"] for row in questions),
            "corpus_terms": len(corpus),
        },
    }


# ============================ 2. 知识冲突 ============================

# 只认「数值 + 单位」这种可对比的断言：「3 年」「5 万元」「30 个工作日」。
# 纯数字（页码、编号）不参与，否则满篇都是假冲突。
_UNTI_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(个工作日|工作日|个月|年|万元|亿元|元|天|周|小时|分钟|秒|%|％|台|人|次|个|页|GB|MB)"
)
_ATTR_STRIP = "的了和与及或在对为是把被将等各该其此这那些条项"


def _attribute(before: str) -> str:
    """从数值前面那段文字里取出「属性名」。

    「整机保修 3 年」→ 整机保修；「2024 年 1 月」→ 2024 被丢弃（没有实义汉字）。
    """
    clean = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", str(before or ""))[-14:]
    clean = clean.lstrip(_ATTR_STRIP)
    if len(clean) < 2 or not _CJK_RE.search(clean):
        return ""
    if re.fullmatch(r"\d{4}年?", clean):
        return ""
    return clean


def _normalize_value(value: str) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if number == int(number):
        return str(int(number))
    return f"{number:g}"


def _claims(items: list[dict]) -> list[dict]:
    """从片段里抽出「属性 = 数值 + 单位」的断言。"""
    out: list[dict] = []
    for item in items:
        meta = item.get("metadata") or {}
        doc_id = str(meta.get("document_id") or "")
        name = str(meta.get("source") or "")
        text = _CITE_RE.sub(" ", str(item.get("text") or ""))
        for sentence in _SPLIT_RE.split(text):
            sentence = sentence.strip()
            if not sentence:
                continue
            for match in _UNTI_RE.finditer(sentence):
                attribute = _attribute(sentence[: match.start()])
                if not attribute:
                    continue
                out.append(
                    {
                        "attribute": attribute,
                        "unit": match.group(2).replace("％", "%"),
                        "value": _normalize_value(match.group(1)),
                        "document_id": doc_id,
                        "document": name,
                        "quote": _short(sentence, 100),
                    }
                )
    return out


def _merge_attributes(groups: dict[tuple[str, str], dict]) -> list[dict]:
    """把说法相近的属性合并成一个冲突组（「整机保修」与「整机保修期」）。"""
    merged: list[dict] = []
    for (attribute, unit), bucket in groups.items():
        attr_terms = terms(attribute)
        for row in merged:
            if row["unit"] != unit:
                continue
            if _jaccard(attr_terms, row["terms"]) >= 0.8:
                row["attributes"].append(attribute)
                row["terms"] |= attr_terms
                for value, payload in bucket["values"].items():
                    slot = row["values"].setdefault(value, {"value": value, "documents": [], "quotes": []})
                    for name in payload["documents"]:
                        if name not in slot["documents"]:
                            slot["documents"].append(name)
                    slot["quotes"].extend(payload["quotes"][:2])
                break
        else:
            merged.append(
                {
                    "attribute": attribute,
                    "attributes": [attribute],
                    "unit": unit,
                    "terms": set(attr_terms),
                    "values": {k: json.loads(json.dumps(v)) for k, v in bucket["values"].items()},
                }
            )
    return merged


def conflicts(kb_id: str, limit: int = 20) -> dict:
    """同一件事在不同文档里给出了不同的数值。

    典型场景：两份制度写着不同的报销时限、产品手册两版写了不同的保修年限。
    做法是抽「属性 + 数值 + 单位」，按属性聚类后看数值是否唯一 —— 只要同一属性
    出现了两个以上不同数值，就是需要人工确认的冲突点。

    不做的事：不判断哪个数值是对的（那需要权威来源与时间上下文），
    只把双方原文摆出来。
    """
    access.assert_read(kb_id)
    items = _chunks(kb_id, limit_docs=KNOWLEDGE_OPS_MAX_DOCS)
    claims = _claims(items)

    groups: dict[tuple[str, str], dict] = {}
    for claim in claims:
        key = (claim["attribute"], claim["unit"])
        bucket = groups.setdefault(key, {"values": {}})
        slot = bucket["values"].setdefault(
            claim["value"], {"value": claim["value"], "documents": [], "quotes": []}
        )
        if claim["document"] not in slot["documents"]:
            slot["documents"].append(claim["document"])
        if len(slot["quotes"]) < 3:
            slot["quotes"].append(claim["quote"])

    found: list[dict] = []
    for row in _merge_attributes(groups):
        values = list(row["values"].values())
        if len(values) < 2:
            continue
        documents = {name for value in values for name in value["documents"]}
        if not documents:
            continue
        internal = len(documents) == 1
        severity = "high" if (not internal and len(values) >= 3) else ("medium" if not internal else "low")
        found.append(
            {
                "attribute": row["attribute"],
                "aliases": [a for a in row["attributes"] if a != row["attribute"]],
                "unit": row["unit"],
                "values": [
                    {
                        "value": value["value"],
                        "documents": value["documents"],
                        "quotes": value["quotes"][:2],
                    }
                    for value in sorted(values, key=lambda v: v["value"])
                ],
                "documents": sorted(documents),
                "scope": "document" if internal else "cross_document",
                "severity": severity,
                "suggestion": (
                    "同一份文档前后数值不一致，建议核对原文"
                    if internal
                    else "不同文档给出了不同数值，建议确认哪份是当前有效版本，并把过时的那份标记或下线"
                ),
            }
        )

    found.sort(key=lambda x: (x["severity"] != "high", -len(x["values"])))
    return {
        "kb_id": kb_id,
        "conflicts": found[:limit],
        "stats": {
            "claims": len(claims),
            "attributes": len(groups),
            "conflicts": len(found),
            "documents": len({str((i.get("metadata") or {}).get("document_id")) for i in items}),
            "index_empty": not items and bool(list_documents(kb_id)),
        },
    }


# ============================ 3. 过期知识 ============================

_EXPIRE_RE = re.compile(
    r"(?:有效期至|有效期到|有效期截止|截止(?:日期|时间)?|执行至|适用至|到期(?:日|日期)?)[：:\s]*"
    r"((?:19|20)\d{2})\s*[-年/.]\s*(\d{1,2})\s*[-月/.]\s*(\d{1,2})"
)
_TITLE_YEAR_RE = re.compile(r"((?:19|20)\d{2})\s*年?(?:度|版)?")
_VOLATILE_WORDS = ("暂行", "试行", "征求意见稿", "草案", "过渡期")


def _parse_day(text: str) -> date | None:
    flat = str(text or "").strip()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(flat[: len(fmt) + 2], fmt).date()
        except ValueError:
            continue
    try:
        return datetime.strptime(flat[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _expired_in_text(text: str, today: date) -> list[str]:
    out: list[str] = []
    for match in _EXPIRE_RE.finditer(text):
        try:
            when = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            continue
        if when < today:
            out.append(f"{when.isoformat()}（已过期 {(today - when).days} 天）")
    return out


def stale_documents(
    kb_id: str,
    days: int | None = None,
    today: date | None = None,
    limit: int = 50,
) -> dict:
    """识别「可能已经过时」的文档，并说清依据。

    五个信号，权重不同：
    - 正文写着「有效期至 X」，而 X 已过（最硬，直接过期）；
    - 导入超过 ``days`` 天（软信号，只是「该复核了」）；
    - 标题里带早于当前年度的年份（《2022 年度制度》）；
    - 含「暂行 / 试行 / 征求意见稿」且已存续较久；
    - 用户反馈里有人标注「内容过时」。

    都是「建议复核」而不是「自动下线」—— 知识库里的老文档有时仍然有效，
    机器只负责把可疑的挑出来。
    """
    access.assert_read(kb_id)
    days = int(days if days is not None else KNOWLEDGE_STALE_DAYS)
    today = today or date.today()
    items = _chunks(kb_id, limit_docs=KNOWLEDGE_OPS_MAX_DOCS)
    grouped = _by_document(items)

    from src import feedback as feedback_store

    outdated: dict[str, int] = {}
    try:
        for item in feedback_store.list_recent(limit=2000, rating="bad"):
            if "内容过时" not in (item.get("reasons") or []):
                continue
            if str(item.get("kb_id") or "") not in {"", kb_id}:
                continue
            for source in item.get("sources") or []:
                name = str(source.get("source") or "")
                if name:
                    outdated[name] = outdated.get(name, 0) + 1
    except Exception:
        pass

    rows: list[dict] = []
    docs_list = list_documents(kb_id)
    total_docs = len(docs_list)
    for doc in docs_list:
        doc_id = str(doc.get("id") or "")
        name = str(doc.get("name") or "")
        data = grouped.get(doc_id) or {}
        text = str(data.get("full_text") or "")

        reasons: list[str] = []
        score = 0.0

        expired = _expired_in_text(text, today)
        if expired:
            score += 0.6
            reasons.append("正文有效期已过：" + "、".join(expired[:2]))

        indexed = _parse_day(str(doc.get("indexed_at") or ""))
        age = (today - indexed).days if indexed else None
        if age is not None and age > days:
            score += min(0.35, 0.15 + (age - days) / max(days, 1) * 0.2)
            reasons.append(f"导入已 {age} 天（阈值 {days} 天），建议复核")

        title_year = _TITLE_YEAR_RE.search(name)
        if title_year:
            year = int(title_year.group(1))
            if year < today.year:
                score += 0.2
                reasons.append(f"标题年份 {year}，早于当前年度 {today.year}")

        volatile = [word for word in _VOLATILE_WORDS if word in text or word in name]
        if volatile and age is not None and age > days // 2:
            score += 0.15
            reasons.append("含「" + "、".join(volatile[:2]) + "」表述，建议确认是否已转正或废止")

        hits = outdated.get(name, 0)
        if hits:
            score += 0.3
            reasons.append(f"{hits} 条反馈标记「内容过时」")

        if not reasons:
            continue
        score = min(1.0, score)
        rows.append(
            {
                "document_id": doc_id,
                "name": name,
                "indexed_at": doc.get("indexed_at", ""),
                "age_days": age,
                "chunks": int(doc.get("chunks") or 0),
                "score": round(score, 2),
                "level": "high" if score >= 0.6 else ("medium" if score >= 0.3 else "low"),
                "reasons": reasons,
                "suggestion": (
                    "优先替换为最新版本（可放进 inbox 目录走自动更新）"
                    if score >= 0.6
                    else "排进复核清单，确认是否仍然有效"
                ),
            }
        )

    rows.sort(key=lambda x: x["score"], reverse=True)
    return {
        "kb_id": kb_id,
        "stale": rows[:limit],
        "stats": {
            "documents": total_docs,
            "stale": len(rows),
            "high": sum(1 for row in rows if row["level"] == "high"),
            "days": days,
            "index_empty": not items and bool(total_docs),
        },
    }


# ============================ 4. 自动更新 ============================

_DONE_DIR = ".done"


def inbox_dir(kb_id: str) -> Path:
    """外部投放目录：把新版本文件丢进来，同步时自动走标准导入。"""
    path = KB_DIR / kb_id / "inbox"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _iter_inbox(base: Path):
    for path in sorted(base.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(base)
        if any(part.startswith(".") for part in rel.parts):
            continue
        yield path, rel


def scan_inbox(kb_id: str) -> dict:
    """对比 inbox 与登记表：哪些是新增、哪些内容变了、哪些完全一样。"""
    access.assert_read(kb_id)
    registry = {str(doc.get("name") or ""): str(doc.get("hash") or "") for doc in list_documents(kb_id)}
    base = inbox_dir(kb_id)
    result: dict[str, list[dict]] = {"new": [], "changed": [], "same": []}
    for path, rel in _iter_inbox(base):
        try:
            data = path.read_bytes()
        except OSError:
            continue
        digest = hashlib.sha256(data).hexdigest()
        name = path.name
        row = {
            "name": name,
            "relative": str(rel),
            "size_bytes": len(data),
            "modified": datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
            "digest": digest[:12],
        }
        if name not in registry:
            result["new"].append(row)
        elif registry[name] and registry[name] != digest:
            result["changed"].append(row)
        else:
            result["same"].append(row)
    result["pending"] = len(result["new"]) + len(result["changed"])
    result["inbox"] = str(base)
    return result


def sync_inbox(kb_id: str, dry_run: bool = True, limit: int = 20) -> dict:
    """把 inbox 里的新文件 / 新版本同步进库（知识自动更新）。

    默认 ``dry_run=True`` 只出计划，确认后才真正入库。写入走 ``ingest._store``，
    因此去重、版本快照、缓存失效、摘要排队与手动上传完全一致；成功后文件被移到
    ``inbox/.done/``，失败的留在原地等修。

    注意：ingest 只对「当前知识库」生效，所以非当前库会临时切换再切回。
    """
    plan = scan_inbox(kb_id)
    todo = (plan["new"] + plan["changed"])[: max(1, int(limit))]
    if dry_run:
        return {"dry_run": True, "kb_id": kb_id, "plan": plan, "applied": [], "failed": []}
    if not todo:
        return {"dry_run": False, "kb_id": kb_id, "plan": plan, "applied": [], "failed": []}

    access.assert_write(kb_id)
    from src import ingest

    base = Path(plan["inbox"])
    done_dir = base / _DONE_DIR

    applied: list[dict] = []
    failed: list[dict] = []
    # 显式传 kb_id 给 _store，不再临时切全局 active_kb ——
    # 后台同步跑在服务端，切全局会和正在浏览的用户互相串库。
    for row in todo:
        path = base / row["relative"]
        try:
            data = path.read_bytes()
            result = ingest._store(row["name"], data, kb_id=kb_id)
            applied.append(
                {
                    "name": row["name"],
                    "status": result.get("status", "indexed"),
                    "message": result.get("message", ""),
                    "document_id": (result.get("entry") or {}).get("id", ""),
                }
            )
            try:
                done_dir.mkdir(parents=True, exist_ok=True)
                path.replace(done_dir / f"{datetime.now():%Y%m%d%H%M%S}_{path.name}")
            except OSError:
                pass
        except Exception as exc:  # 单个文件失败不阻断整批
            failed.append({"name": row["name"], "error": f"{type(exc).__name__}: {exc}"})

    oplog.log(
        "ops_sync",
        target=f"inbox {len(todo)} 个文件",
        kb_id=kb_id,
        detail=f"成功 {len(applied)}，失败 {len(failed)}",
    )
    return {
        "dry_run": False,
        "kb_id": kb_id,
        "plan": plan,
        "applied": applied,
        "failed": failed,
    }


# ============================ 5. 重复知识清理 ============================


def duplicates(
    kb_id: str,
    threshold: float | None = None,
    chunk_threshold: float | None = None,
    limit: int = 30,
) -> dict:
    """找出内容重复的文档与片段。

    两级判据：
    - 文档级：正文 3-gram 集合的 Jaccard 相似度 ≥ 阈值（默认 0.85）；
    - 片段级：归一化文本完全相同（精确重复），或前 40 字相同且 3-gram 相似度 ≥ 阈值。

    为什么不用向量相似度算文档重复：主题相近的两份制度向量很像，但内容并不重复，
    用向量会把「同一主题的不同文件」全报成重复。字面重复度才对应「清掉一份不丢信息」。

    注意：内容完全相同的文件在入库阶段就被内容哈希拦住了（不会产生两份），
    所以这里真正抓到的是「近似重复」——改过几句、换了模板的同一份材料。
    """
    access.assert_read(kb_id)
    threshold = float(threshold if threshold is not None else KNOWLEDGE_DUP_THRESHOLD)
    chunk_threshold = float(
        chunk_threshold if chunk_threshold is not None else KNOWLEDGE_DUP_CHUNK_THRESHOLD
    )
    items = _chunks(kb_id, limit_docs=KNOWLEDGE_OPS_MAX_DOCS)
    grouped = _by_document(items)
    docs = list(grouped.values())[: max(2, min(len(grouped), KNOWLEDGE_OPS_MAX_DOCS))]

    signatures = {doc["document_id"]: _shingles(doc["full_text"][:12000]) for doc in docs}
    pairs: list[dict] = []
    for index, left in enumerate(docs):
        for right in docs[index + 1 :]:
            left_sig = signatures[left["document_id"]]
            right_sig = signatures[right["document_id"]]
            jaccard = _jaccard(left_sig, right_sig)
            # 包含度：短的几乎整份出现在长的里面（改了个模板、加了一节附则的「同一份文件」）
            # 只用 Jaccard 会漏掉这类，因为多出来的那节把并集撑大了。
            smallest = min(len(left_sig), len(right_sig))
            contained = (len(left_sig & right_sig) / smallest) if smallest else 0.0
            similarity = max(jaccard, contained * 0.98) if smallest >= 20 else jaccard
            if similarity < threshold:
                continue
            same_hash = (
                _norm(left["full_text"]) == _norm(right["full_text"])
                and bool(left["full_text"].strip())
            )
            pairs.append(
                {
                    "a": {"document_id": left["document_id"], "name": left["name"], "chunks": left["chunks"]},
                    "b": {"document_id": right["document_id"], "name": right["name"], "chunks": right["chunks"]},
                    "similarity": round(similarity, 3),
                    "jaccard": round(jaccard, 3),
                    "containment": round(contained, 3),
                    "same_content": same_hash,
                    "suggestion": (
                        "内容完全相同，保留一份即可（删掉的那份会带走它的版本快照）"
                        if same_hash
                        else "内容高度重合，建议合并成一份权威文档后删掉另一份"
                    ),
                }
            )
    pairs.sort(key=lambda x: x["similarity"], reverse=True)

    exact: dict[str, dict] = {}
    buckets: dict[str, list[dict]] = {}
    for item in items:
        meta = item.get("metadata") or {}
        text = str(item.get("text") or "")
        flat = _norm(text)
        if len(flat) < 40:
            continue
        buckets.setdefault(flat[:40], []).append(
            {
                "flat": flat,
                "text": text,
                "document": str(meta.get("source") or ""),
                "document_id": str(meta.get("document_id") or ""),
                "section": str(meta.get("section") or ""),
                "page": int(meta.get("page") or 0),
            }
        )

    for entries in buckets.values():
        if len(entries) < 2:
            continue
        # 桶内再分：完全相同 / 近似
        seen: list[list[dict]] = []
        for entry in entries:
            for group in seen:
                if entry["flat"] == group[0]["flat"]:
                    group.append(entry)
                    break
                if _jaccard(_shingles(entry["flat"]), _shingles(group[0]["flat"])) >= chunk_threshold:
                    group.append(entry)
                    break
            else:
                seen.append([entry])
        for group in seen:
            if len(group) < 2:
                continue
            names = sorted({item["document"] for item in group})
            kind = "exact" if len({item["flat"] for item in group}) == 1 else "near"
            key = hashlib.sha1((kind + group[0]["flat"][:60]).encode("utf-8")).hexdigest()[:12]
            exact[key] = {
                "kind": kind,
                "count": len(group),
                "documents": names,
                "section": group[0]["section"],
                "page": group[0]["page"],
                "text": _short(group[0]["text"], 160),
                "suggestion": "同一段内容出现在多份文档里，建议只保留权威那份",
            }

    chunks = sorted(exact.values(), key=lambda x: x["count"], reverse=True)
    return {
        "kb_id": kb_id,
        "documents": pairs[:limit],
        "chunks": chunks[:limit],
        "stats": {
            "documents": len(docs),
            "document_pairs": len(pairs),
            "chunk_groups": len(chunks),
            "threshold": threshold,
            "chunk_threshold": chunk_threshold,
            "index_empty": not items and bool(list_documents(kb_id)),
        },
    }


def remove_duplicate(kb_id: str, document_id: str, dry_run: bool = True) -> dict:
    """删除一份重复文档（走标准 delete_document，版本快照与摘要一并清理）。"""
    access.assert_read(kb_id)
    target = next((doc for doc in list_documents(kb_id) if str(doc.get("id")) == str(document_id)), None)
    if not target:
        raise KeyError(f"找不到文档：{document_id}")
    if dry_run:
        return {"dry_run": True, "document_id": document_id, "name": target.get("name", "")}

    access.assert_write(kb_id)
    from src import ingest

    # 显式传 kb_id，不再切全局 active_kb（并发清理不同库时不会串）
    ingest.delete_document(document_id, kb_id=kb_id)
    oplog.log(
        "ops_dedup_delete",
        target=str(target.get("name") or document_id),
        kb_id=kb_id,
        detail="重复知识清理",
    )
    return {"dry_run": False, "document_id": document_id, "name": target.get("name", ""), "deleted": True}


# ============================ 6. 质量评分 ============================

_QUALITY_WEIGHTS = {
    "completeness": 0.20,
    "structure": 0.20,
    "retrievability": 0.20,
    "freshness": 0.15,
    "richness": 0.15,
    "trust": 0.10,
}


def _grade(score: float) -> str:
    if score >= 85:
        return "A"
    if score >= 70:
        return "B"
    if score >= 55:
        return "C"
    return "D"


def quality_scores(kb_id: str, limit: int | None = None) -> dict:
    """给每份文档打一个 0~100 的可解释分数。

    六个维度都来自已有事实，没有主观打分：
    - 完整性：字符量与切片数是否够（太短的文档几乎答不了问题）；
    - 结构：多少片段带章节标题、有没有页码可定位；
    - 可检索性：片段长度是否落在可检索区间，过碎或过长都会掉召回；
    - 新鲜度：导入距今多久（复用过期阈值）；
    - 丰富度：标签、摘要、表格 / 图片解析结果是否齐；
    - 可信度：被引用后用户点踩的比例。
    """
    access.assert_read(kb_id)
    items = _chunks(kb_id, limit_docs=KNOWLEDGE_OPS_MAX_DOCS)
    grouped = _by_document(items)

    from src import feedback as feedback_store
    from src import summaries as summary_store

    bad_by_doc: dict[str, int] = {}
    good_by_doc: dict[str, int] = {}
    try:
        for item in feedback_store.list_recent(limit=2000):
            if str(item.get("kb_id") or "") not in {"", kb_id}:
                continue
            bucket = bad_by_doc if item.get("rating") == "bad" else good_by_doc
            for source in item.get("sources") or []:
                name = str(source.get("source") or "")
                if name:
                    bucket[name] = bucket.get(name, 0) + 1
    except Exception:
        pass

    today = date.today()
    rows: list[dict] = []
    for doc in list_documents(kb_id):
        doc_id = str(doc.get("id") or "")
        name = str(doc.get("name") or "")
        data = grouped.get(doc_id) or {}
        texts: list[str] = data.get("texts") or []
        chars = sum(len(text) for text in texts)
        chunks = int(doc.get("chunks") or len(texts) or 0)
        avg_len = chars / chunks if chunks else 0
        # 登记表说它有片段、向量库里却取不到：索引缺失，任何质量结论都要先说明这一点
        index_missing = bool(chunks) and not texts

        dims: dict[str, dict] = {}

        # 完整性：1000 字以上且至少 3 个片段才算「能支撑问答」
        completeness = min(1.0, chars / 1200) * 0.6 + min(1.0, chunks / 4) * 0.4
        if index_missing:
            completeness = min(completeness, 0.2)
        dims["completeness"] = {
            "label": "完整性",
            "score": round(completeness * 100),
            "note": f"{chars} 字 / {chunks} 片",
        }

        sections = int(data.get("sections") or 0)
        pages = int(data.get("pages") or 0)
        structure = (sections / chunks if chunks else 0) * 0.7 + (0.3 if pages else 0.0)
        dims["structure"] = {
            "label": "结构",
            "score": round(min(1.0, structure) * 100),
            "note": (
                "索引缺失，无法判断结构" if index_missing
                else f"{sections} 片带章节" + (f" · {pages} 页" if pages else " · 无页码")
            ),
        }

        # 可检索性：以配置的切片尺寸为基准判断，别写死绝对长度
        # （CHUNK_SIZE 是可调的，写死 150~600 会让改过切片策略的库全被判低分）
        ideal_low, ideal_high = CHUNK_SIZE * 0.45, CHUNK_SIZE * 1.8
        if index_missing or not chunks:
            retrievability = 0.0
        elif avg_len < CHUNK_SIZE * 0.25:
            retrievability = 0.5
        elif avg_len < ideal_low:
            retrievability = 0.8
        elif avg_len <= ideal_high:
            retrievability = 1.0
        else:
            retrievability = 0.7
        dims["retrievability"] = {
            "label": "可检索性",
            "score": round(retrievability * 100),
            "note": f"平均 {avg_len:.0f} 字/片（目标 {ideal_low:.0f}~{ideal_high:.0f}）",
        }

        indexed = _parse_day(str(doc.get("indexed_at") or ""))
        age = (today - indexed).days if indexed else KNOWLEDGE_STALE_DAYS
        freshness = max(0.0, 1.0 - age / max(KNOWLEDGE_STALE_DAYS * 2, 1))
        dims["freshness"] = {
            "label": "新鲜度",
            "score": round(freshness * 100),
            "note": f"{age} 天前导入",
        }

        parsed = doc.get("parsed") or {}
        has_tags = bool(doc.get("tags"))
        has_summary = False
        try:
            has_summary = bool(summary_store.get(kb_id, "document", doc_id))
        except Exception:
            pass
        has_rich_block = any(int(parsed.get(key) or 0) for key in ("tables", "ocr", "vision"))
        richness = (
            (0.30 if has_tags else 0.0)
            + (0.35 if has_summary else 0.0)
            + (0.20 if has_rich_block else 0.0)
            + (0.15 if str(doc.get("type") or "text") not in {"text", ""} else 0.0)
        )
        dims["richness"] = {
            "label": "丰富度",
            "score": round(min(1.0, richness) * 100),
            "note": "标签 " + ("✓" if has_tags else "✗")
            + " · 摘要 " + ("✓" if has_summary else "✗")
            + " · 表格/图片 " + ("✓" if has_rich_block else "✗"),
        }

        bad = bad_by_doc.get(name, 0)
        good = good_by_doc.get(name, 0)
        total = bad + good
        # 没有反馈时给中性分而不是满分：没人评价过不等于质量好
        trust = 0.7 if total == 0 else max(0.0, good / total)
        dims["trust"] = {
            "label": "可信度",
            "score": round(trust * 100),
            "note": f"被引用后好评 {good} / 差评 {bad}" if total else "还没有反馈（中性分）",
        }

        score = sum(dims[key]["score"] * weight for key, weight in _QUALITY_WEIGHTS.items())
        weakest = min(dims.items(), key=lambda kv: kv[1]["score"])
        advice = "向量索引与登记表不一致，先在「检索与索引设置」里重建索引，质量分才有意义" if index_missing else {
            "completeness": "文档偏薄，建议补充完整章节或合并相关材料",
            "structure": "缺少标题层级，建议按「章 — 节」重排后再导入",
            "retrievability": "片段长度不理想，可在导入时换切片策略（heading / sentence）",
            "freshness": "内容较旧，建议核对是否有新版本",
            "richness": "补充标签或生成摘要，能明显提升检索与总览效果",
            "trust": "被引用后差评较多，建议核对原文或替换为权威版本",
        }[weakest[0]]

        rows.append(
            {
                "document_id": doc_id,
                "name": name,
                "index_missing": index_missing,
                "score": round(score, 1),
                "grade": _grade(score),
                "dimensions": dims,
                "weakest": weakest[0],
                "advice": advice,
                "chunks": chunks,
                "chars": chars,
                "indexed_at": doc.get("indexed_at", ""),
            }
        )

    rows.sort(key=lambda x: x["score"])
    avg = sum(row["score"] for row in rows) / len(rows) if rows else 0.0
    return {
        "kb_id": kb_id,
        "documents": rows[: limit or len(rows)],
        "stats": {
            "average": round(avg, 1),
            "grade": _grade(avg),
            "documents": len(rows),
            "by_grade": {g: sum(1 for row in rows if row["grade"] == g) for g in "ABCD"},
            "missing_index": sum(1 for row in rows if row.get("index_missing")),
            "index_empty": not items and bool(rows),
        },
    }


# ============================ 7. 反馈驱动优化 ============================


def feedback_insights(kb_id: str, limit: int = 20) -> dict:
    """把用户反馈变成可执行的优化动作。

    三类信号分开处理，因为对应动作完全不同：
    - 「内容过时 / 引用不准确」→ 该文档要更新或下线（转给过期识别）；
    - 「答非所问 / 答案错误」→ 该主题缺知识或有歧义（转给缺口分析）；
    - 「给了正确答案」→ 直接变成一条待入库的补充知识。
    """
    access.assert_read(kb_id)
    from src import feedback as feedback_store

    records = [
        item
        for item in feedback_store.list_recent(limit=2000)
        if str(item.get("kb_id") or "") in {"", kb_id}
    ]
    good = sum(1 for item in records if item.get("rating") == "good")
    bad = sum(1 for item in records if item.get("rating") == "bad")

    by_document: dict[str, dict] = {}
    reason_counts: dict[str, int] = {}
    drafts: list[dict] = []
    bad_questions: list[dict] = []

    for item in records:
        sources = item.get("sources") or []
        for source in sources:
            name = str(source.get("source") or "")
            if not name:
                continue
            row = by_document.setdefault(name, {"name": name, "good": 0, "bad": 0})
            row["good" if item.get("rating") == "good" else "bad"] += 1

        if item.get("rating") != "bad":
            continue
        for reason in item.get("reasons") or []:
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
        bad_questions.append(
            {
                "question": str(item.get("question") or "")[:160],
                "reasons": item.get("reasons") or [],
                "sources": [str(s.get("source") or "") for s in sources][:3],
                "ts": time.strftime("%Y-%m-%d", time.localtime(float(item.get("ts") or 0))),
            }
        )
        if item.get("correct_answer"):
            drafts.append(
                {
                    "id": item.get("id", ""),
                    "question": str(item.get("question") or "")[:160],
                    "answer": str(item.get("correct_answer") or "")[:600],
                    "sources": [str(s.get("source") or "") for s in sources][:3],
                }
            )

    clusters = _cluster(bad_questions, threshold=0.45)
    topics = []
    for group in clusters[:limit]:
        reasons: dict[str, int] = {}
        for item in group:
            for reason in item["reasons"]:
                reasons[reason] = reasons.get(reason, 0) + 1
        topics.append(
            {
                "topic": _short(max(group, key=lambda x: len(x["question"]))["question"], 24),
                "count": len(group),
                "examples": [item["question"] for item in group[:3]],
                "reasons": reasons,
                "sources": sorted({name for item in group for name in item["sources"]}),
                "action": (
                    "更新或下线这些文档" if "内容过时" in reasons
                    else "补充这段知识，或在文档里写清术语定义" if "答非所问" in reasons
                    else "核对这些文档的表述与数值"
                ),
            }
        )

    worst_docs = sorted(
        by_document.values(),
        key=lambda x: (x["bad"] - x["good"]),
        reverse=True,
    )
    actions: list[dict] = []
    for doc in worst_docs[:5]:
        if doc["bad"] and doc["bad"] >= doc["good"]:
            actions.append(
                {
                    "kind": "document",
                    "target": doc["name"],
                    "detail": f"差评 {doc['bad']} / 好评 {doc['good']}",
                    "suggestion": "优先复核这份文档：数值、时效、术语准确性",
                }
            )
    if drafts:
        actions.append(
            {
                "kind": "draft",
                "target": f"{len(drafts)} 条用户修正答案",
                "detail": "可以一键整理成《问答补充》文档并入库",
                "suggestion": "用户在点踩时提供了正确答案，这是最便宜的知识增量",
            }
        )

    return {
        "kb_id": kb_id,
        "stats": {
            "total": len(records),
            "good": good,
            "bad": bad,
            "bad_rate": round(bad / len(records), 3) if records else 0.0,
            "reasons": reason_counts,
            "drafts": len(drafts),
        },
        "topics": topics,
        "documents": worst_docs[:10],
        "drafts": drafts[:limit],
        "actions": actions,
    }


def draft_from_feedback(kb_id: str, name: str = "", dry_run: bool = True) -> dict:
    """把「点踩 + 用户给了正确答案」整理成一份补充文档，放进 inbox。

    不直接入库：这类答案只有用户一句陈述、没有上下文，先进 inbox 让人过一眼，
    再走 ``sync_inbox`` 同步 —— 保持「机器整理、人来拍板」的边界。
    """
    access.assert_write(kb_id) if not dry_run else access.assert_read(kb_id)
    insights = feedback_insights(kb_id)
    drafts = insights.get("drafts") or []
    if not drafts:
        raise ValueError("还没有「点踩并附正确答案」的反馈，暂时没有可整理的素材。")

    lines = [
        "# 问答补充（来自用户反馈）",
        "",
        f"> 生成时间：{datetime.now():%Y-%m-%d %H:%M} · 来源：用户点踩时提交的修正答案",
        "> 用途：作为知识库的补充条目，回答里出现分歧时以这里为准；请人工核对后再同步入库。",
        "",
    ]
    for index, item in enumerate(drafts, start=1):
        lines.append(f"## {index}. {item['question']}")
        lines.append("")
        lines.append(item["answer"])
        if item["sources"]:
            lines.append("")
            lines.append("原引用：" + "、".join(item["sources"]))
        lines.append("")

    content = "\n".join(lines).encode("utf-8")
    filename = name.strip() or f"问答补充-{datetime.now():%Y%m%d}.md"
    if not filename.endswith(".md"):
        filename += ".md"

    if dry_run:
        return {
            "dry_run": True,
            "name": filename,
            "drafts": len(drafts),
            "preview": content.decode("utf-8")[:800],
        }

    base = inbox_dir(kb_id)
    path = base / filename
    path.write_bytes(content)
    oplog.log("ops_draft", target=filename, kb_id=kb_id, detail=f"{len(drafts)} 条反馈修正")
    return {
        "dry_run": False,
        "name": filename,
        "path": str(path),
        "drafts": len(drafts),
        "bytes": len(content),
    }


# ============================ 总览：健康度与行动清单 ============================

_HEALTH_CACHE: dict[str, tuple[float, dict]] = {}
_HEALTH_TTL = 60.0


def report(kb_id: str, use_cache: bool = True) -> dict:
    """七项能力汇总成一张运营看板：健康度 + 待办清单。

    健康度是「有问题的地方扣多少分」，不是精确指标：
    冲突和过期最伤信任，缺口影响可用性，重复只是浪费存储与注意力。
    """
    cached = _HEALTH_CACHE.get(kb_id)
    if use_cache and cached and time.time() - cached[0] < _HEALTH_TTL:
        return cached[1]

    gaps = gap_analysis(kb_id)
    stale = stale_documents(kb_id)
    conflict_data = conflicts(kb_id)
    dup_data = duplicates(kb_id)
    quality = quality_scores(kb_id)
    feedback_data = feedback_insights(kb_id)

    gap_count = len(gaps["gaps"])
    stale_high = stale["stats"]["high"]
    stale_all = stale["stats"]["stale"]
    conflict_high = sum(1 for row in conflict_data["conflicts"] if row["severity"] == "high")
    dup_docs = len(dup_data["documents"])
    avg = quality["stats"]["average"]
    missing_index = int(quality["stats"].get("missing_index") or 0)
    index_empty = bool(quality["stats"].get("index_empty"))

    penalty = (
        min(25, (missing_index + (5 if index_empty else 0)) * 5)
        + conflict_high * 6
        + min(20, (len(conflict_data["conflicts"]) - conflict_high) * 2)
        + stale_high * 4
        + min(12, (stale_all - stale_high) * 1.5)
        + min(15, gap_count * 2.5)
        + min(10, dup_docs * 3)
        + max(0.0, (75 - avg) * 0.5)
        + min(10, feedback_data["stats"]["bad_rate"] * 25)
    )
    health = max(0.0, min(100.0, 100 - penalty))

    actions: list[dict] = []
    if missing_index or index_empty:
        actions.append(
            {
                "priority": 1,
                "kind": "index",
                "title": (
                    "向量索引为空，先重建索引" if index_empty
                    else f"{missing_index} 份文档的索引与登记表不一致"
                ),
                "detail": "索引没建好时，缺口、冲突、质量分全都是假象，先修这个再谈内容",
            }
        )
    for row in conflict_data["conflicts"][:3]:
        actions.append(
            {
                "priority": 1 if row["severity"] == "high" else 2,
                "kind": "conflict",
                "title": f"核对「{row['attribute']}」的取值",
                "detail": "、".join(f"{v['value']}{row['unit']}" for v in row["values"])
                + f"（{len(row['documents'])} 份文档）",
            }
        )
    for row in stale["stale"][:3]:
        if row["level"] == "high":
            actions.append(
                {
                    "priority": 1,
                    "kind": "stale",
                    "title": f"更新过期文档《{row['name']}》",
                    "detail": row["reasons"][0],
                }
            )
    for row in gaps["gaps"][:3]:
        actions.append(
            {
                "priority": 2,
                "kind": "gap",
                "title": f"补充知识：{row['topic']}",
                "detail": f"{row['asked']} 次提问 · 覆盖率 {row['coverage']:.0%}",
            }
        )
    for row in dup_data["documents"][:2]:
        actions.append(
            {
                "priority": 3,
                "kind": "duplicate",
                "title": f"合并重复文档《{row['b']['name']}》",
                "detail": f"与《{row['a']['name']}》相似度 {row['similarity']:.0%}",
            }
        )
    for doc in quality["documents"][:2]:
        if doc["score"] < 55 and not doc.get("index_missing"):
            actions.append(
                {
                    "priority": 3,
                    "kind": "quality",
                    "title": f"提升《{doc['name']}》可用性",
                    "detail": doc["advice"],
                }
            )
    actions.sort(key=lambda x: x["priority"])

    result = {
        "kb_id": kb_id,
        "health": round(health, 1),
        "grade": _grade(health),
        "counts": {
            "documents": quality["stats"]["documents"],
            "gaps": gap_count,
            "conflicts": len(conflict_data["conflicts"]),
            "conflicts_high": conflict_high,
            "stale": stale_all,
            "stale_high": stale_high,
            "duplicate_documents": dup_docs,
            "duplicate_chunks": len(dup_data["chunks"]),
            "quality_average": avg,
            "bad_rate": feedback_data["stats"]["bad_rate"],
            "drafts": feedback_data["stats"]["drafts"],
            "index_missing": missing_index,
            "index_empty": index_empty,
        },
        "actions": actions[:8],
        "sections": {
            "gaps": gaps["stats"],
            "conflicts": conflict_data["stats"],
            "stale": stale["stats"],
            "duplicates": dup_data["stats"],
            "quality": quality["stats"],
            "feedback": feedback_data["stats"],
        },
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    _HEALTH_CACHE[kb_id] = (time.time(), result)
    return result


def invalidate(kb_id: str = "") -> None:
    """库内容变了（上传 / 删除 / 同步）后清掉看板缓存。"""
    if kb_id:
        _HEALTH_CACHE.pop(kb_id, None)
    else:
        _HEALTH_CACHE.clear()
    for key in list(_CHUNK_CACHE):
        if not kb_id or key[0] == kb_id:
            _CHUNK_CACHE.pop(key, None)
