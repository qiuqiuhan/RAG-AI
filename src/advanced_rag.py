"""高级 RAG 编排层：八种检索增强能力，组装成一条可组合的流水线。

为什么单独一层：``retriever.retrieve()`` 只回答「哪些片段最相关」，而 GraphRAG /
CRAG / Self-RAG 这些架构要回答的是「该不该检索、检索几次、结果够不够、
要不要换个问法再来」。把决策放在检索之上，底层 hybrid + RRF + 重排仍然只有
一份实现，八种架构各自只负责一段编排，互不复制。

| 能力 | 落点 | 一句话 |
|---|---|---|
| Adaptive RAG | `classify` + `plan_for` | 先判断问题类型，再决定走哪条链 |
| GraphRAG | `graph_expand` | 从问句认出图谱实体，把一度关系当证据，并收窄检索范围 |
| CRAG | `assess` + `rewrite_query` | 检索结果不合格就换问法重检，还不行就降级/拒答 |
| Self-RAG | `needs_retrieval` / `assess` / `reflect_answer` | 检索前判断要不要查、检索后评相关性、生成后核支撑度 |
| Agentic RAG | `_agentic` | 检索 → 评估 → 再检索，多轮直到够用或到上限 |
| 多模态 RAG | `multimodal_fusion` | 命中正文时把同页图表/图片理解结果一起带进上下文 |
| 父子文档检索 | `expand_parent` | 用命中的小块定位，送给模型的是前后扩过的父窗口 |
| 分层检索 | `hierarchical_scope` | 先按文档画像粗排选文档，再只在选中文档里召回 |

几条贯穿的约束：

* **默认零 token**：分类、评估、改写全用规则（字符二元组 + 分数分布），
  只有显式打开 ``ADVANCED_RAG_LLM`` 才走模型，且失败一律静默回落。
* **权限不绕过**：所有取数都经过 ``retriever`` / ``vector_store.get_collection``，
  与普通检索共用同一道 ACL 闸门；本模块不认识用户，只认识 kb_id。
* **可解释**：每次检索都留 ``trace``，界面能显示「这一步做了什么、为什么」，
  否则「高级」会变成不可调试的黑盒。
* **不改变默认行为**：``basic`` 模式与原来的 ``retrieve()`` 完全等价，
  出问题可以一键退回。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path

from src.config import (
    ADVANCED_RAG_LLM,
    ADVANCED_RAG_MODE,
    AGENTIC_MAX_STEPS,
    CRAG_MAX_RETRY,
    HIERARCHICAL_DOCS,
    HYBRID_CANDIDATES,
    KB_DIR,
    MULTIMODAL_FUSION,
    PARENT_MAX_CHARS,
    PARENT_TOTAL_BUDGET,
    PARENT_WINDOW,
    SELF_RAG_CHECK,
    TOP_K,
)
from src.retriever import get_bm25, resolve_kb_scope, retrieve, tokenize
from src.vector_store import get_collection, index_revision
from src.retrieval_result import (
    EVIDENCE_GRAPH,
    EVIDENCE_MULTIMODAL,
    STATUS_SKIPPED,
    RetrievalResult,
    infer_status,
    score_of,
)

# 界面下拉用：key -> 说明。顺序即推荐顺序，auto 放第一个。
MODE_LABELS: dict[str, str] = {
    "auto": "自动（按问题类型选择）",
    "basic": "混合检索（基线）",
    "adaptive": "Adaptive RAG · 问题分类路由",
    "graph": "GraphRAG · 图谱关系扩展",
    "crag": "Corrective RAG · 检索纠错",
    "self_rag": "Self-RAG · 检索与答案自评",
    "agentic": "Agentic RAG · 多轮检索",
    "parent_child": "父子文档检索",
    "hierarchical": "分层检索（文档 → 片段）",
    "multimodal": "多模态 RAG · 图文证据融合",
}

# ---------------------------- 问题分类（Adaptive / Self-RAG 共用） -------------

_CHAT = re.compile(
    r"^(你好|您好|hi|hello|嗨|在吗|谢谢|感谢|你是谁|你叫什么|你能做什么|怎么用|使用说明|帮助)"
    r"[\s!！。?？~]*$",
    re.I,
)

_OVERVIEW_WORDS = (
    "总结", "概述", "概览", "综述", "整体内容", "主要讲", "讲了什么", "讲什么",
    "有哪些文档", "知识库里有什么", "全部内容", "全貌", "梳理", "归纳",
)
_GRAPH_WORDS = (
    "关系", "关联", "上下游", "依赖", "影响", "导致", "属于", "归口",
    "组织架构", "负责", "汇报", "上级", "下级", "对接", "包含哪些",
    "有哪些相关", "联系",
)
_COMPARE_WORDS = (
    "对比", "比较", "区别", "差异", "分别", "各自", "相比", "异同",
    "哪个更", "优缺点",
)
_MULTI_WORDS = ("为什么", "原因", "如何影响", "进而", "然后", "接着", "分别如何", "步骤")
_VISUAL_WORDS = (
    "图片", "截图", "示意图", "流程图", "架构图", "照片", "图表", "界面",
    "曲线", "柱状图", "折线图", "长什么样", "外观",
)

# 改写时去掉的疑问壳：留下的才是能拿去检索的实词
_QUESTION_SHELL = (
    "请问", "麻烦", "帮我", "我想", "想了解", "想问", "告诉我", "一下",
    "是什么", "有哪些", "为什么", "怎么样", "怎么办", "如何", "怎么", "怎样",
    "是否", "能否", "可以", "需要", "应该", "吗", "呢", "吧", "啊",
)

_STOP_CHARS = set("的了吗呢吧啊是在和与及或就都也还又而被把将对于关于这个那个哪些什么怎么如何请问我你他她它们")

# 文档画像缓存（分层检索用）。键含索引版本，重建索引后自动失效。
_PROFILE_CACHE: dict[tuple, list[dict]] = {}
_BM25_CACHE: dict[tuple, object] = {}
# 单文档块缓存：父窗口、同页图表融合都要按 chunk_index 取邻居，反复读 Chroma 很浪费
_DOC_CACHE: dict[tuple, dict[int, dict]] = {}
_DOC_CACHE_MAX = 24


def normalize_mode(name: str | None) -> str:
    value = str(name or "").strip().lower()
    return value if value in MODE_LABELS else (ADVANCED_RAG_MODE or "auto")


def _matches(text: str, words: tuple[str, ...]) -> list[str]:
    return [word for word in words if word in text]


def _clean_terms(text: str) -> str:
    value = str(text or "")
    for word in _QUESTION_SHELL:
        value = value.replace(word, " ")
    return value


def classify(query: str) -> dict:
    """判断问题类型。规则优先：可复现、零延迟、零 token。

    分类只影响「走哪条链」，判错了最差也只是回到混合检索，
    因此宁可简单也不要为了准确性引入一次模型调用。
    """
    text = (query or "").strip()
    if not text:
        return {"intent": "empty", "labels": [], "source": "rule"}
    if _CHAT.match(text) or len(text) <= 2:
        return {"intent": "chat", "labels": ["寒暄或元问题"], "source": "rule"}

    groups = {
        "overview": (_matches(text, _OVERVIEW_WORDS), 1.2),
        "graph": (_matches(text, _GRAPH_WORDS), 1.15),
        "multi_hop": (_matches(text, _MULTI_WORDS), 1.0),
        "compare": (_matches(text, _COMPARE_WORDS), 1.0),
        "visual": (_matches(text, _VISUAL_WORDS), 1.1),
    }
    scored: dict[str, float] = {}
    labels: dict[str, list[str]] = {}
    for intent, (found, weight) in groups.items():
        scored[intent] = len(found) * weight
        labels[intent] = found

    # 对比题本质是多跳：要分别找到两边的证据，再合起来比
    if scored["compare"]:
        scored["multi_hop"] = max(scored["multi_hop"], scored["compare"])
        labels["multi_hop"] = list(dict.fromkeys(labels["multi_hop"] + labels["compare"]))
    # 一句话里出现两个问号，多半是复合问题
    if text.count("？") + text.count("?") >= 2:
        scored["multi_hop"] = max(scored["multi_hop"], 1.0)

    scored["fact"] = 0.6
    labels.setdefault("fact", [])
    intent = max(scored, key=lambda key: scored[key])
    if scored[intent] <= 0.6:
        intent = "fact"
    return {
        "intent": intent,
        "labels": labels.get(intent) or [],
        "source": "rule",
        "scores": {key: round(value, 2) for key, value in scored.items()},
    }


def _llm_classify(query: str) -> dict | None:
    """可选的模型分类：口语化、跨领域的问题靠关键词抓不准时用。"""
    payload = _llm_json(
        "把用户问题归到下面一类，只输出 JSON："
        '{"intent":"fact|overview|graph|multi_hop|visual|chat"}\n'
        "- fact：查具体事实、参数、条款\n"
        "- overview：要总览、总结、梳理整份材料\n"
        "- graph：问实体之间的关系、归属、影响\n"
        "- multi_hop：要对比两件事，或需要多步推理\n"
        "- visual：问图片、界面、图表长什么样\n"
        "- chat：寒暄、问助手本身\n\n"
        f"问题：{query[:300]}",
        max_tokens=80,
    )
    intent = str((payload or {}).get("intent") or "").strip()
    allowed = {"fact", "overview", "graph", "multi_hop", "visual", "chat"}
    if intent not in allowed:
        return None
    return {"intent": intent, "labels": ["模型判定"], "source": "llm"}


def _llm_json(prompt: str, max_tokens: int = 200) -> dict | None:
    """小 JSON 调用（LangChain ChatOpenAI）。任何异常都返回 None —— 高级能力不能成为新的单点故障。"""
    try:
        from src import langchain_llm

        text = langchain_llm.chat_text(
            [{"role": "user", "content": prompt}],
            kind="rewrite",
            timeout=8.0,
            retries=0,
            temperature=0.0,
            max_tokens=max_tokens,
        )
        match = re.search(r"\{.*\}", text or "", re.S)
        return json.loads(match.group(0)) if match else None
    except Exception:
        return None


# ---------------------------- 计划 ----------------------------


_INTENT_PLANS: dict[str, list[str]] = {
    "chat": ["skip"],
    "fact": ["hybrid"],
    "overview": ["hierarchical"],
    "graph": ["graph", "hybrid"],
    "multi_hop": ["agentic"],
    "visual": ["hybrid", "multimodal"],
}

_MODE_PLANS: dict[str, list[str]] = {
    "graph": ["graph", "hybrid"],
    "agentic": ["agentic"],
    "self_rag": ["self_rag", "hybrid"],
    "crag": ["hybrid", "crag"],
    "multimodal": ["hybrid", "multimodal"],
    "parent_child": ["hybrid"],
    "hierarchical": ["hierarchical"],
}


def plan_for(query: str, mode: str = "", use_llm: bool | None = None) -> tuple[list[str], dict]:
    """返回 (执行计划, 问题画像)。

    计划是一串能力名，按顺序执行；``basic`` 只给 ["hybrid"]，
    和改造前的检索行为逐字节一致，用于回归对比。
    """
    mode = normalize_mode(mode)
    llm = ADVANCED_RAG_LLM if use_llm is None else use_llm

    if mode == "basic":
        return ["hybrid"], {"intent": "fact", "labels": [], "source": "basic"}

    # 只有显式选择 adaptive / self_rag 时才允许「不检索直接答」；
    # auto 永远至少查一次库，避免用户以为在查知识库、实际模型在自由发挥。
    if mode in {"auto", "adaptive", "self_rag"}:
        info = (_llm_classify(query) if llm else None) or classify(query)
        plan = list(_INTENT_PLANS.get(info["intent"], ["hybrid"]))
        if mode in {"auto", "adaptive"} and "skip" in plan:
            plan = ["hybrid"]
        info["source"] = info.get("source") or mode
    else:
        info = classify(query)
        info["source"] = "fixed"
        plan = list(_MODE_PLANS.get(mode, ["hybrid"]))

    # 父窗口统一在召回之后补：凡是真正召回了片段（含分层、Agentic）都要扩上下文
    if any(name in plan for name in ("hybrid", "hierarchical", "agentic")) and "parent" not in plan:
        plan.append("parent")
    if "self_rag" in plan and "assess" not in plan:
        plan.append("assess")
    return plan, info


# ---------------------------- 检索质量评估（CRAG / Self-RAG） -----------------

# 证据保留门槛：用**向量余弦**而不是重排分。
# 原因：bge-reranker 的输出尺度很不稳定（遇到过正确片段只得 0.09、
# 而无关片段 0.001 的情况），拿绝对值卡阈值会把好证据误杀；
# 余弦相似度的语义稳定得多（相关 0.45+，不相关 0.2~0.33）。
SIM_FLOOR = 0.34
# 重排分底线：cross-encoder 的打分才是「这段到底答不答得上」，
# 余弦相似度对中文泛问句普遍虚高（无关内容也能到 0.46），不能当相关性判据。
RERANK_FLOOR = float(os.getenv("RERANK_FLOOR", "0.05"))

def _sim(hit: dict) -> float:
    try:
        return float(hit.get("similarity") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _gate(min_score: float | None) -> float:
    """把界面阈值翻译成余弦门槛。

    高级模式统一用余弦判据，所以用户把滑块调高就是「更严格」，
    但不会低于 SIM_FLOOR —— 低于它基本都是无关内容。
    """
    try:
        value = float(min_score)
    except (TypeError, ValueError):
        return SIM_FLOOR
    if value <= 0:
        return SIM_FLOOR
    return max(SIM_FLOOR, min(value, 0.9))


def select_evidence(hits: list[dict], gate: float = SIM_FLOOR, limit: int = 0) -> list[dict]:
    """从候选池里挑出「敢拿给模型看」的片段。

    两个保留条件，满足其一即可：
    * 余弦相似度达标（语义相近）；
    * BM25 分数够高（型号 / 编号这类字面命中，向量反而不敏感）。

    不设「至少保留一条」的保底：库里确实没有相关内容时，
    宁可返回空走拒答，也不能为了凑数把不相关片段送进上下文。
    """
    kept: list[dict] = []
    for hit in hits:
        if hit.get("evidence") == "graph":
            kept.append(hit)
            continue
        bm25 = float(hit.get("bm25") or 0.0)
        if _sim(hit) >= gate or bm25 >= 1.5:
            kept.append(hit)
    return kept[:limit] if limit > 0 else kept


def _content_terms(text: str) -> set[str]:
    """问句实词的字符二元组。去掉疑问壳和停用字，避免「怎么」这类词刷高覆盖率。"""
    cleaned = _clean_terms(text)
    terms = set()
    for token in tokenize(cleaned):
        if len(token) < 2:
            continue
        if all(ch in _STOP_CHARS or ch.isdigit() for ch in token):
            continue
        terms.add(token)
    return terms


def _coverage(query: str, hits: list[dict]) -> float:
    """问句实词有多少能在召回片段里找到。这是「答得上」的最低门槛：
    片段再像，只要问句里的关键限定词一个都没出现，就不能算覆盖。
    """
    terms = _content_terms(query)
    if not terms:
        return 1.0
    if not hits:
        return 0.0
    pool: set[str] = set()
    for hit in hits[:5]:
        pool.update(tokenize(str(hit.get("text") or "")))
    return round(len(terms & pool) / len(terms), 3)


def assess(query: str, hits: list[dict]) -> dict:
    """判定召回质量：correct / ambiguous / incorrect。

    判据是「余弦相似度 + 问句实词覆盖率」，不看重排绝对分：
    * 正确：有片段语义确实接近（≥0.45），且问句的关键词在片段里出现过；
    * 错误：最高相似度连 0.34 都不到，或关键词几乎全没命中；
    * 其余算模糊 —— 交给 CRAG 决定要不要换个问法再找一次。

    图谱证据不参与打分：它的分数是人为给的相对值，混进来会污染
    「这批片段到底够不够」的判断；它只作为上下文补充存在。
    """
    scored_hits = [hit for hit in hits if hit.get("evidence") != "graph"]
    if not scored_hits:
        return {
            "label": "incorrect",
            "reason": "没有召回任何片段",
            "top_score": 0.0,
            "mean_score": 0.0,
            "coverage": 0.0,
            "scale": "none",
        }

    scale = "rerank" if scored_hits[0].get("rerank_score") is not None else "cosine"
    sims = [_sim(hit) for hit in scored_hits]
    top_sim = max(sims)
    mean_sim = sum(sims[:3]) / min(3, len(sims))
    cover = _coverage(query, scored_hits)

    if top_sim >= 0.45 and cover >= 0.20:
        label, reason = "correct", "片段语义接近且覆盖了问句关键词"
    elif top_sim >= SIM_FLOOR or cover >= 0.30:
        label, reason = "ambiguous", "有相关片段，但相似度或关键词覆盖处在中间地带"
    else:
        label, reason = "incorrect", "最高相似度低于门槛，问句关键词也基本没命中"

    return {
        "label": label,
        "reason": reason,
        "top_score": round(top_sim, 3),
        "mean_score": round(mean_sim, 3),
        "coverage": cover,
        "scale": scale,
        "rerank": round(float(scored_hits[0].get("score") or 0.0), 3),
    }


def rewrite_query(query: str, kb_id: str | None = None, use_llm: bool = False) -> str:
    """把口碑化问句改成更像文档的检索式。

    两种手段：
    1. 去掉「请问 / 是什么 / 吗」这类疑问壳，留下实词；
    2. 用 BM25 的 IDF 挑出信息量最高的词重新组合 —— 向量召回怕口语，
       关键词召回怕长句，拆成短查询往往能把漏掉的片段捞回来。
    """
    if use_llm or ADVANCED_RAG_LLM:
        payload = _llm_json(
            "把下面的问题改写成 1 条适合检索企业文档的查询式，只输出 JSON："
            '{"query":"..."}\n要求：保留型号、编号、时间等限定词，去掉疑问语气，不要回答问题。\n\n'
            f"问题：{query[:300]}",
            max_tokens=120,
        )
        candidate = str((payload or {}).get("query") or "").strip()
        if candidate and candidate != query:
            return candidate[:120]

    cleaned = " ".join(_clean_terms(query).split())
    if len(cleaned) >= 4:
        return cleaned[:120]

    try:
        bm25 = get_bm25(None, None, kb_id)
        terms = [term for term in dict.fromkeys(tokenize(query)) if len(term) > 1]
        ranked = sorted(terms, key=lambda term: bm25.idf.get(term, 0.0), reverse=True)[:6]
        alt = " ".join(ranked).strip()
        if alt:
            return alt[:120]
    except Exception:
        pass
    return cleaned or query


def needs_retrieval(query: str, info: dict | None = None) -> bool:
    """Self-RAG 的检索前判断：寒暄、问助手本身，不需要查库。"""
    intent = (info or classify(query)).get("intent")
    return intent != "chat"


# ---------------------------- 图谱扩展（GraphRAG） ----------------------------


def graph_expand(query: str, kb_ids: list[str], limit: int = 6) -> dict:
    """从问句里认实体，取一度关系当证据，并把实体的来源文档作为检索范围。

    返回的 ``triples`` 会作为一条独立证据进入上下文 —— 关系类问题（谁向谁汇报、
    A 依赖 B）在纯文本片段里往往是散的，三元组能把它们拼成一句可直接引用的话。
    """
    from src import kg

    entities: list[dict] = []
    relations: list[dict] = []
    doc_ids: list[str] = []

    for kb_id in kb_ids:
        if not kb_id:
            continue
        try:
            matched = kg.match_entities(kb_id, query, limit=3)
        except Exception:
            continue
        for entity in matched:
            name = str(entity.get("name") or "")
            if not name:
                continue
            entities.append({**entity, "kb_id": kb_id})
            for doc_id in entity.get("documents") or []:
                if doc_id not in doc_ids:
                    doc_ids.append(str(doc_id))
            try:
                near = kg.neighbors(kb_id, name, limit=limit)
            except Exception:
                continue
            for rel in near.get("relations") or []:
                key = (rel.get("source"), rel.get("type"), rel.get("target"))
                if not any(
                    (item.get("source"), item.get("type"), item.get("target")) == key
                    for item in relations
                ):
                    relations.append({**rel, "kb_id": kb_id})

    triples = [
        f"{rel.get('source')} —{rel.get('type') or '相关'}→ {rel.get('target')}"
        for rel in relations[: limit * 2]
    ]
    return {
        "entities": entities,
        "relations": relations,
        "triples": triples,
        "doc_ids": doc_ids,
    }


def _graph_hit(graph: dict, score: float) -> dict | None:
    if not graph.get("triples"):
        return None
    lines = [
        f"实体：{entity.get('name')}（{entity.get('type') or '概念'}）"
        + (f" — {entity.get('description')}" if entity.get("description") else "")
        for entity in graph["entities"][:4]
    ]
    text = "知识图谱中的实体与关系：\n" + "\n".join(
        [*lines, "", "关系：", *[f"- {item}" for item in graph["triples"]]]
    )
    digest = hashlib.md5(text.encode("utf-8")).hexdigest()[:12]
    # 图分数是人为相对值，不是相关性：放进 scores.graph，relevance 仍取它便于排序，
    # 但 distance 保持 None——图证据没有向量距离，不能和余弦阈值混用。
    return RetrievalResult(
        id=f"kg::{digest}",
        text=text,
        metadata={
            "source": "知识图谱",
            "section": "实体关系",
            "page": 0,
            "modality": "graph",
            "document_id": "",
        },
        kb_id=graph["entities"][0].get("kb_id") if graph.get("entities") else "",
        relevance=round(score, 4),
        similarity=0.0,
        evidence_type=EVIDENCE_GRAPH,
        scores={"graph": round(score, 4)},
    )


# ---------------------------- 父子检索 ----------------------------


def _doc_chunks(kb_id: str, document_id: str) -> dict[int, dict]:
    """取一份文档的全部片段，按 chunk_index 建索引（带缓存）。"""
    key = (kb_id, document_id, index_revision())
    if key in _DOC_CACHE:
        return _DOC_CACHE[key]

    chunks: dict[int, dict] = {}
    try:
        collection = get_collection(kb_id)
        result = collection.get(
            where={"document_id": document_id},
            include=["documents", "metadatas"],
        )
        for position, (text, meta) in enumerate(
            zip(result.get("documents") or [], result.get("metadatas") or [])
        ):
            meta = meta or {}
            try:
                index = int(meta.get("chunk_index", position))
            except (TypeError, ValueError):
                index = position
            chunks[index] = {"text": str(text or ""), "metadata": meta}
    except Exception:
        chunks = {}

    if len(_DOC_CACHE) >= _DOC_CACHE_MAX:
        _DOC_CACHE.pop(next(iter(_DOC_CACHE)))
    _DOC_CACHE[key] = chunks
    return chunks


def _stitch(parts: list[str]) -> str:
    """拼接相邻片段时去掉重叠带。

    切片本身有 overlap，直接把 2、3 块拼起来会出现重复句子，
    送进模型既浪费 token，也会让引用看起来像重复引用同一段。
    """
    out = ""
    for part in parts:
        piece = str(part or "").strip()
        if not piece:
            continue
        if out:
            limit = min(len(piece), 160)
            for size in range(limit, 0, -1):
                if out.endswith(piece[:size]):
                    piece = piece[size:]
                    break
        if piece:
            out = f"{out}\n{piece}" if out else piece
    return out


def _window(chunks: dict[int, dict], center: int, radius: int, limit: int) -> tuple[str, list[int]]:
    """以命中块为中心向两侧扩窗，总长不超过 limit。

    中心块永远完整保留：它是真正被检索命中的证据，宁可少带两句上下文，
    也不能把命中内容截断半句。
    """
    center_text = str(chunks[center]["text"])
    budget = max(0, limit - len(center_text))
    picked = {center}
    for step in range(1, max(0, radius) + 1):
        for index in (center - step, center + step):
            item = chunks.get(index)
            if not item:
                continue
            text = str(item["text"])
            if len(text) > budget:
                continue
            picked.add(index)
            budget -= len(text)
    ordered = sorted(picked)
    return _stitch([chunks[index]["text"] for index in ordered]), ordered


def expand_parent(
    hits: list[dict],
    window: int = PARENT_WINDOW,
    max_chars: int = PARENT_MAX_CHARS,
    total_budget: int = PARENT_TOTAL_BUDGET,
) -> tuple[list[dict], int]:
    """命中子块 → 返回父窗口。返回 (新 hits, 实际扩展条数)。

    total_budget 是「这一轮回答所有父窗口的总字数」上限：
    扩窗的收益是上下文完整，代价是 token 与「中间遗忘」，
    命中条数多的时候必须有个总闸，否则 top_k 一调大 prompt 就爆。
    """
    if window <= 0:
        return hits, 0

    expanded = 0
    remaining = int(total_budget) if total_budget and total_budget > 0 else 0
    result: list[dict] = []
    for hit in hits:
        meta = dict(hit.get("metadata") or {})
        document_id = str(meta.get("document_id") or "")
        try:
            center = int(meta.get("chunk_index"))
        except (TypeError, ValueError):
            result.append(hit)
            continue
        if not document_id:
            result.append(hit)
            continue

        # 预算用完就保持原样：宁可少给上下文，也不让后面的片段挤掉前面
        limit = max_chars
        if total_budget and total_budget > 0:
            if remaining <= len(str(hit.get("text") or "")):
                result.append(hit)
                continue
            limit = min(max_chars, remaining)

        chunks = _doc_chunks(hit.get("kb_id") or "", document_id)
        if center not in chunks:
            result.append(hit)
            continue

        text, span = _window(chunks, center, window, limit)
        if len(text) <= len(str(hit.get("text") or "")):
            result.append(hit)
            continue

        item = dict(hit)
        item["text"] = text
        item["metadata"] = {
            **meta,
            "parent_expanded": True,
            "parent_span": f"{span[0]}-{span[-1]}",
        }
        result.append(item)
        expanded += 1
        if total_budget and total_budget > 0:
            remaining -= len(text) - len(str(hit.get("text") or ""))
    return result, expanded


# ---------------------------- 分层检索 ----------------------------


def _doc_profiles(kb_id: str) -> list[dict]:
    """给每份文档建一份「画像」：文件名 + 章节 + 开头正文 + 已有摘要。

    不调模型：文档名和章节名本身就是最强的主题信号，摘要只是锦上添花。
    画像落盘缓存，重建索引（指纹变化）后自动重算。
    """
    key = (kb_id, index_revision())
    if key in _PROFILE_CACHE:
        return _PROFILE_CACHE[key]

    path: Path = KB_DIR / kb_id / "doc_profiles.json"
    try:
        cached = json.loads(path.read_text(encoding="utf-8"))
        if cached.get("index") == index_revision() and isinstance(cached.get("docs"), list):
            _PROFILE_CACHE[key] = cached["docs"]
            return cached["docs"]
    except Exception:
        pass

    from src.vector_store import all_chunks

    try:
        chunks = all_chunks(kb_id=kb_id)
    except Exception:
        chunks = []

    grouped: dict[str, dict] = {}
    for chunk in chunks:
        meta = chunk.get("metadata") or {}
        document_id = str(meta.get("document_id") or "")
        if not document_id:
            continue
        item = grouped.setdefault(
            document_id,
            {"id": document_id, "name": str(meta.get("source") or document_id), "sections": [], "head": ""},
        )
        section = str(meta.get("section") or "").strip()
        if section and section not in item["sections"] and len(item["sections"]) < 20:
            item["sections"].append(section[:60])
        if len(item["head"]) < 400:
            item["head"] += str(chunk.get("text") or "")[:200]

    # 已有摘要的文档，把摘要并进画像：摘要里的关键词比正文前 400 字更能代表主题
    try:
        from src import summaries

        for item in grouped.values():
            saved = summaries.get(kb_id, "document", item["id"])
            if saved:
                item["head"] = f"{saved.get('content', '')[:300]}\n{item['head']}"[:700]
    except Exception:
        pass

    docs = list(grouped.values())
    for item in docs:
        item["profile"] = " ".join(
            [item["name"], " ".join(item["sections"]), item["head"]]
        )[:1200]

    _PROFILE_CACHE[key] = docs
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"index": index_revision(), "docs": docs}, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception:
        pass
    return docs


def _doc_bm25(kb_id: str):
    key = (kb_id, index_revision())
    if key not in _BM25_CACHE:
        from src.retriever import BM25

        docs = _doc_profiles(kb_id)
        _BM25_CACHE[key] = BM25(
            [{"id": item["id"], "text": item["profile"]} for item in docs]
        )
    return _BM25_CACHE[key]


def hierarchical_scope(
    query: str,
    kb_ids: list[str],
    limit: int = HIERARCHICAL_DOCS,
    fill: bool = False,
) -> tuple[list[str], list[dict]]:
    """第一层：按文档画像粗排，返回候选文档 id 与 trace 明细。

    问「总结一下」时，逐片段召回会把同一份文档的碎块反复取出来；
    先选文档再在其中召回，能保证上下文来自少数几份真正相关的材料。

    fill=True（总览类问题）时把没被粗排选中的文档也补进来：
    「总结全部制度」如果只挑中一份，答案就缺了另外几份，那是比噪声更严重的问题。
    """
    picked: list[str] = []
    detail: list[dict] = []
    for kb_id in kb_ids:
        try:
            index = _doc_bm25(kb_id)
        except Exception:
            continue
        try:
            hits = index.search(query, n_results=max(1, int(limit)))
        except Exception:
            continue
        names = {item["id"]: item["name"] for item in _doc_profiles(kb_id)}
        for hit in hits:
            if float(hit.get("bm25") or 0) <= 0:
                continue
            if hit["id"] not in picked:
                picked.append(hit["id"])
                detail.append({"id": hit["id"], "name": names.get(hit["id"], hit["id"]), "score": round(float(hit["bm25"]), 2)})

    if fill:
        for kb_id in kb_ids:
            if len(picked) >= limit:
                break
            try:
                docs = _doc_profiles(kb_id)
            except Exception:
                continue
            for item in docs:
                if len(picked) >= limit:
                    break
                if item["id"] in picked:
                    continue
                picked.append(item["id"])
                detail.append({"id": item["id"], "name": item["name"], "score": 0.0})

    return picked, detail[: max(1, int(limit)) * 2]


# ---------------------------- 多模态融合 ----------------------------

# 命中正文时值得一起带上的「非纯文本证据」：图片理解结果、表格、扫描页
_SIDE_MODALITIES = {"vision", "table"}


def multimodal_fusion(hits: list[dict], top_k: int = TOP_K) -> tuple[list[dict], int]:
    """把同文档同页的图表/图片理解结果补进上下文。

    典型场景：用户问「SC-55 的接口有哪些」，正文只有「接口见下表」，
    真正的答案在表格里。纯文本检索只会命中那句废话，
    把同页表格一起送进去，模型才答得出来。
    """
    if not hits:
        return hits, 0

    extra: list[dict] = []
    added = 0
    seen_pages: set[tuple] = set()

    for hit in hits:
        meta = hit.get("metadata") or {}
        document_id = str(meta.get("document_id") or "")
        page = int(meta.get("page") or 0)
        if not document_id or page <= 0:
            continue
        key = (hit.get("kb_id"), document_id, page)
        if key in seen_pages:
            continue
        seen_pages.add(key)

        chunks = _doc_chunks(hit.get("kb_id") or "", document_id)
        for index, item in sorted(chunks.items()):
            item_meta = item.get("metadata") or {}
            if str(item_meta.get("modality") or "") not in _SIDE_MODALITIES:
                continue
            if int(item_meta.get("page") or 0) != page:
                continue
            if str(item.get("text") or "").strip() == str(hit.get("text") or "").strip():
                continue
            base = score_of(hit)
            extra.append(
                RetrievalResult(
                    id=f"{hit['id']}#m{index}",
                    text=str(item["text"]),
                    metadata={
                        **item_meta,
                        "source": item_meta.get("source") or meta.get("source") or "",
                        "evidence": EVIDENCE_MULTIMODAL,
                    },
                    kb_id=hit.get("kb_id"),
                    # 略低于主证据：它是补充材料，不应该挤掉真正命中的正文
                    relevance=round(base * 0.92, 4),
                    similarity=float(hit.get("similarity") or 0.0),
                    evidence_type=EVIDENCE_MULTIMODAL,
                    scores={"base": round(base, 4), "multimodal_weight": 0.92},
                )
            )
            added += 1
            if added >= max(1, int(top_k)):
                break
        if added >= max(1, int(top_k)):
            break

    return [*hits, *extra], added


# ---------------------------- 合并与去重 ----------------------------


def merge_hits(groups: list[list[dict]]) -> list[dict]:
    """多路召回合并：按 id 去重，分数取最高，保留先出现的完整字段。"""
    merged: dict[str, dict] = {}
    for hits in groups:
        for hit in hits:
            key = str(hit.get("id") or "")
            if not key:
                continue
            if key not in merged:
                merged[key] = dict(hit)
                continue
            current = merged[key]
            if float(hit.get("score") or 0) > float(current.get("score") or 0):
                current["score"] = float(hit.get("score") or 0)
                if hit.get("rerank_score") is not None:
                    current["rerank_score"] = hit["rerank_score"]
            for field, value in hit.items():
                if field not in current or current[field] in (None, "", 0):
                    current[field] = value
    return sorted(merged.values(), key=lambda item: float(item.get("score") or 0), reverse=True)


def _flat(text: str) -> str:
    return "".join(str(text or "").split())


# 去重口径：只有「同一份证据」才收敛。
# 短片段是长子串这件事本身不构成重复 —— 标题块（「SC-55 使用手册」）、
# 章节名（「保修政策」）天生就是正文的子串，按子串丢会把 top_k 吃空。
DEDUPE_MIN_CHARS = 40   # 短于此的片段（标题 / 页眉 / 一句结论）一律单独保留
DEDUPE_MIN_COVER = 0.6  # 短片段至少要占长片段六成内容，才可能是同一段的两种写法


def _doc_key(hit: dict) -> tuple[str, str]:
    meta = hit.get("metadata") or {}
    return str(hit.get("kb_id") or meta.get("kb_id") or ""), str(meta.get("document_id") or "")


def _same_document(left: dict, right: dict) -> bool:
    """同一文档才可能是同一份证据；缺 document_id 的补充证据不靠它判定。"""
    left_kb, left_doc = _doc_key(left)
    right_kb, right_doc = _doc_key(right)
    if not left_doc or not right_doc:
        return True
    if left_doc != right_doc:
        return False
    return not left_kb or not right_kb or left_kb == right_kb


def _span(hit: dict) -> tuple[int, int] | None:
    """片段在文档里的位置区间：父窗口用 parent_span，未扩窗的用单个 chunk_index。"""
    meta = hit.get("metadata") or {}
    span = str(meta.get("parent_span") or "")
    if span:
        left, _, right = span.partition("-")
        if left.strip().isdigit() and right.strip().isdigit():
            return int(left), int(right)
    try:
        index = int(meta.get("chunk_index"))
    except (TypeError, ValueError):
        return None
    return index, index


def _covers(outer: tuple[int, int], inner: tuple[int, int]) -> bool:
    return outer[0] <= inner[0] and inner[1] <= outer[1]


def _same_evidence(
    candidate: dict, existing: dict, candidate_text: str, existing_text: str
) -> bool:
    """两条命中是不是同一份证据。

    判定顺序：文本完全相同 → 同文档 + 位置区间互相包含（父窗口 vs 子块）→
    文本包含且覆盖度足够。刻意不做「短文本是长子串就丢」：
    那是标题块被正文吃掉的直接原因。
    """
    if candidate_text == existing_text:
        # 正文一字不差就是同一份证据：多留一份只会白占 prompt 与 top_k，
        # 引用的内容也不会因为换了个文档名而变得更多
        return True
    if not _same_document(candidate, existing):
        return False

    left, right = _span(candidate), _span(existing)
    if left and right:
        # 父窗口包含子块 → 同一段原文的两种粒度，留更完整的那个
        return _covers(left, right) or _covers(right, left)

    short, long = (candidate_text, existing_text)
    if len(short) > len(long):
        short, long = long, short
    if short not in long:
        return False
    if len(short) < DEDUPE_MIN_CHARS:
        return False
    return len(short) >= len(long) * DEDUPE_MIN_COVER


def dedupe(hits: list[dict], top_k: int) -> list[dict]:
    """按「同一份证据」收敛，然后截到 top_k。

    旧实现只要短片段是已保留长片段的子串就整条丢掉，于是「SC-55 使用手册」
    （10 字）和「保修政策」（4 字）这两个标题块被正文（70 字）吃掉，
    top_k=4 只回 1 条。现在只因为「文本相同 / 位置区间互相包含 /
    覆盖度六成以上的文本包含」这三种情况合并，且都要求同一份文档。
    """
    kept: list[dict] = []
    kept_text: list[str] = []
    for hit in hits:
        text = _flat(hit.get("text"))
        if not text:
            continue

        merged = False
        for index, existing_text in enumerate(kept_text):
            if not _same_evidence(hit, kept[index], text, existing_text):
                continue
            current = kept[index]
            # 新版本更长且分数没明显更低：用更完整的替换掉旧的（父窗口 vs 子块）
            if len(text) > len(existing_text) and float(hit.get("score") or 0) >= float(
                current.get("score") or 0
            ) * 0.9:
                kept[index] = hit
                kept_text[index] = text
            merged = True
            break
        if merged:
            continue

        kept.append(hit)
        kept_text.append(text)
        if len(kept) >= top_k:
            break
    return kept


# ---------------------------- Agentic 检索 ----------------------------


def _subqueries(query: str) -> list[str]:
    """把复合问句拆开。只按明确的分隔词切，「和 / 与」这类会切坏专名，不能动。"""
    parts = re.split(r"[，,。；;、]|以及|并且|同时|还有|分别|另外|顺便", query)
    pieces = [part.strip(" 　") for part in parts if len(part.strip()) >= 4]
    if len(pieces) <= 1:
        return []
    return pieces[:3]


def _agentic(
    query: str,
    *,
    top_k: int,
    document_ids: list | None,
    filters: dict | None,
    kb_id: str | None,
    kb_ids: list[str] | None,
    min_score: float | None,
    max_steps: int = AGENTIC_MAX_STEPS,
) -> tuple[list[dict], list[dict], dict]:
    """多轮检索：每轮评估，不够就补充问句再来一轮，直到够用或到上限。

    刻意限制步数：Agentic 的收益来自「第二次换个角度找」，而不是无限反思。
    企业场景里 3 轮之外基本是噪声，还会把响应时间拖到不可接受。
    """
    trace: list[dict] = []
    collected: list[dict] = []
    verdict: dict = {}
    pending = [query]
    tried = {query}

    for step in range(1, max(1, int(max_steps)) + 1):
        started = time.perf_counter()
        round_hits: list[dict] = []
        for item in pending:
            round_hits.extend(
                _hybrid(
                    item,
                    top_k=top_k,
                    document_ids=document_ids,
                    filters=filters,
                    kb_id=kb_id,
                    kb_ids=kb_ids,
                    min_score=min_score,
                )
            )
        collected = merge_hits([collected, round_hits])
        verdict = assess(query, collected)
        trace.append(
            {
                "step": f"agentic-{step}",
                "label": f"第 {step} 轮检索",
                "detail": f"查询 {len(pending)} 条，累计 {len(collected)} 条片段，判定 {verdict['label']}",
                "queries": list(pending),
                "ms": round((time.perf_counter() - started) * 1000, 1),
            }
        )

        if verdict["label"] == "correct" and len(collected) >= min(top_k, 3):
            break

        # 下一轮的候选：子问题 + 图谱实体名 + 关键词式查询
        candidates: list[str] = []
        candidates.extend(_subqueries(query))
        if kb_ids or kb_id:
            graph = graph_expand(query, resolve_kb_scope(kb_id, kb_ids), limit=3)
            for entity in graph["entities"][:2]:
                name = str(entity.get("name") or "")
                if name and len(name) <= 40:
                    candidates.append(name)
        if step == 1:
            candidates.append(rewrite_query(query, kb_id=kb_id or (kb_ids or [None])[0]))

        pending = [item for item in dict.fromkeys(candidates) if item and item not in tried][:2]
        if not pending:
            break
        tried.update(pending)

    return collected, trace, verdict


# ---------------------------- 主入口 ----------------------------


def _hybrid(
    query: str,
    *,
    top_k: int,
    document_ids: list | None,
    filters: dict | None,
    kb_id: str | None,
    kb_ids: list[str] | None,
    min_score: float | None,
    candidates: int | None = None,
    pool: bool = True,
    queries: list[str] | None = None,
) -> list[dict]:
    """混合召回。

    pool=True 时先拿「不过滤」的候选池，再由本层用余弦门槛筛选：
    retriever 内部的阈值是重排分，尺度不稳（见 SIM_FLOOR 的说明），
    高级模式的取舍必须自己来做。

    queries 是查询理解层拆出来的子查询：每一条都独立走向量 + BM25，
    全部进同一个 RRF。多主题问题（「A 和 B 分别怎么配」）这样召回的覆盖率
    明显高于把它们塞进一句话。
    """
    # pool=True 要按 2*top_k 去取：后面还有阈值过滤、多模态补充和去重三道关，
    # 只按 top_k 取回 4 条，去重掉一条就永远凑不满 4 条。retrieve 的
    # enforce_final_k 会把条数夹在 3~8 之间，要 2*top_k 也不会失控。
    fetch = max(int(top_k), 1) * (2 if pool else 1)
    raw = retrieve(
        query,
        top_k=fetch,
        document_ids=document_ids,
        filters=filters,
        kb_id=kb_id,
        kb_ids=kb_ids,
        # -1 = 不做阈值过滤，把决策留给 select_evidence
        min_score=-1 if pool else min_score,
        candidates=candidates or HYBRID_CANDIDATES,
        queries=queries,
    )
    if not pool:
        return raw
    return select_evidence(raw, _gate(min_score), limit=max(top_k * 2, top_k))


def _skipped(mode: str, info: dict, elapsed: float, reason: str) -> dict:
    verdict = {"label": STATUS_SKIPPED, "reason": reason}
    return {
        "hits": [],
        "mode": mode,
        "plan": ["skip"],
        "intent": info,
        "trace": [
            {"step": "route", "label": "跳过检索", "detail": reason, "ms": round(elapsed, 1)}
        ],
        "verdict": verdict,
        "queries": [],
        "skipped": True,
        "low_confidence": False,
        "status": STATUS_SKIPPED,
        "elapsed_ms": round(elapsed, 1),
    }


def retrieve_advanced(
    query: str,
    *,
    mode: str = "",
    top_k: int = TOP_K,
    document_ids: list[str] | None = None,
    filters: dict | None = None,
    kb_id: str | None = None,
    kb_ids: list[str] | None = None,
    min_score: float | None = None,
    use_llm: bool | None = None,
    queries_arg: list[str] | None = None,
) -> dict:
    """按指定架构检索。返回 hits 与可解释的 trace。

    hits 的形态与 ``retriever.retrieve()`` 完全一致，上层（rag / api / agent）
    不需要区分走的是哪条链。

    queries 是查询理解层给出的「主问句 + 子问题」。只影响召回宽度，
    不改变各模式自己的判定逻辑（GraphRAG 认实体、CRAG 判覆盖率仍按主问句来）。
    """
    started = time.perf_counter()
    plan, info = plan_for(query, mode, use_llm)
    mode = normalize_mode(mode)
    trace: list[dict] = []
    queries = [query]
    # 子查询单独一份：queries 这个变量下面要留给 CRAG 记录「试过哪些问法」
    plan_queries = [str(q).strip() for q in (queries_arg or []) if str(q or "").strip()] or [query]

    def step(name: str, label: str, detail: str, mark: float, **extra) -> None:
        trace.append(
            {"step": name, "label": label, "detail": detail, "ms": round((time.perf_counter() - mark) * 1000, 1), **extra}
        )

    if "skip" in plan:
        return _skipped(mode, info, (time.perf_counter() - started) * 1000, "问题属于寒暄/元问题，不需要查库")

    targets = resolve_kb_scope(kb_id, kb_ids)
    hits: list[dict] = []
    verdict: dict = {}
    graph_payload: dict = {}
    low_confidence = False
    scoped_ids = document_ids

    # ---- Self-RAG：检索前判断要不要查 ----
    if "self_rag" in plan:
        mark = time.perf_counter()
        need = needs_retrieval(query, info)
        step("needs_retrieval", "判断是否需要检索", "需要" if need else "不需要", mark)
        if not need:
            return _skipped(mode, info, (time.perf_counter() - started) * 1000, "Self-RAG 判定无需检索")

    # ---- GraphRAG：先认实体、收窄范围 ----
    if "graph" in plan:
        mark = time.perf_counter()
        graph_payload = graph_expand(query, targets)
        if graph_payload["doc_ids"]:
            scoped_ids = _intersect(document_ids, graph_payload["doc_ids"])
        step(
            "graph",
            "图谱扩展",
            f"命中实体 {len(graph_payload['entities'])} 个、关系 {len(graph_payload['triples'])} 条、"
            f"关联文档 {len(graph_payload['doc_ids'])} 份",
            mark,
        )

    # ---- 第一层召回 ----
    if "agentic" in plan:
        hits, agent_trace, verdict = _agentic(
            query,
            top_k=top_k,
            document_ids=scoped_ids,
            filters=filters,
            kb_id=kb_id,
            kb_ids=kb_ids,
            min_score=min_score,
        )
        trace.extend(agent_trace)
    elif "hierarchical" in plan:
        mark = time.perf_counter()
        scope, detail = hierarchical_scope(
            query, targets, fill=info.get("intent") == "overview"
        )
        step(
            "hierarchical",
            "分层检索 · 文档粗排",
            "候选：" + ("、".join(item["name"] for item in detail[:4]) or "无（回退全库）"),
            mark,
            documents=detail,
        )
        hits = _hybrid(
            query,
            top_k=top_k,
            document_ids=scope or document_ids,
            filters=filters,
            kb_id=kb_id,
            kb_ids=kb_ids,
            min_score=min_score,
            queries=plan_queries,
        )
    else:
        hits = _hybrid(
            query,
            top_k=top_k,
            document_ids=scoped_ids,
            filters=filters,
            kb_id=kb_id,
            kb_ids=kb_ids,
            min_score=min_score,
            # basic 是回归基线：必须一字不差地沿用原来的阈值行为
            pool=mode != "basic",
            queries=plan_queries,
        )

    mark = time.perf_counter()
    step("retrieve", "混合召回", f"命中 {len(hits)} 条片段", mark)

    # 图谱证据进上下文：关系题的关键信息常常不在任何单一片段里
    if graph_payload.get("triples"):
        top = float(hits[0].get("score") or 0.55) if hits else 0.55
        graph_hit = _graph_hit(graph_payload, top * 0.92)
        if graph_hit:
            hits = [graph_hit, *hits]

    # ---- CRAG：不合格就换问法重检 ----
    verdict = assess(query, hits)
    if "crag" in plan and verdict["label"] != "correct" and CRAG_MAX_RETRY > 0:
        # auto 只在「明显不对」时重检，避免每次提问都多跑一遍检索
        retry = verdict["label"] == "incorrect" or mode == "crag"
        if retry:
            mark = time.perf_counter()
            alt = rewrite_query(query, kb_id=kb_id or (targets[0] if targets else None), use_llm=use_llm or False)
            if alt and alt not in queries:
                queries.append(alt)
                more = _hybrid(
                    alt,
                    top_k=top_k,
                    document_ids=scoped_ids,
                    filters=filters,
                    kb_id=kb_id,
                    kb_ids=kb_ids,
                    # 重检不看用户阈值：目的是「换个问法把漏掉的捞回来」，宁多勿少
                    min_score=None,
                    # 纠错这条链只换主问法，不再叠加子查询，免得候选池被越滚越大
                    queries=[alt],
                )
                hits = merge_hits([hits, more])
                verdict = assess(query, hits)
                step("crag", "纠错重检", f"改写为「{alt}」，重检后判定 {verdict['label']}", mark, query=alt)
            else:
                step("crag", "纠错重检", "改写结果与原问句一致，跳过", mark)
    if "crag" in plan and verdict["label"] == "incorrect":
        # 证据确实对不上：与其让模型硬编，不如把低分证据清掉走拒答
        low_confidence = True
        if float(verdict.get("top_score") or 0) < SIM_FLOOR:
            hits = []
        graph_hits = [hit for hit in hits if hit.get("evidence") == "graph"]
        hits = graph_hits or hits

    if "self_rag" in plan or "assess" in plan:
        mark = time.perf_counter()
        step(
            "assess",
            "结果自评",
            f"相关性 {verdict['label']}（top={verdict.get('top_score')}, cover={verdict.get('coverage')}）",
            mark,
            verdict=verdict,
        )

    # ---- 多模态融合（基于原始片段定位同页图表）----
    if "multimodal" in plan and MULTIMODAL_FUSION:
        mark = time.perf_counter()
        hits, added = multimodal_fusion(hits, top_k=top_k)
        if added:
            step("multimodal", "图文证据融合", f"补充同页图表/图片证据 {added} 条", mark)

    # ---- 父子检索：最后扩窗，避免扩窗后的文本干扰排序与融合 ----
    if "parent" in plan:
        mark = time.perf_counter()
        hits, expanded = expand_parent(hits)
        if expanded:
            step("parent", "父子检索 · 上下文扩窗", f"{expanded} 条片段扩展为父窗口", mark)

    # basic 是回归基线：hits 必须与 retrieve() 逐条一致（见 README 的「basic 是回归基线」）。
    # 它的计划只有 ["hybrid"]，没有父窗口 / 多模态 / 图谱补充证据需要收敛，
    # 再跑一遍 dedupe 只会把标题块吃掉、把基线打破。
    if mode != "basic":
        hits = dedupe(hits, top_k)

    # 统一相关性出口：前面的 CRAG 重检为了「不漏」会放宽阈值（min_score=None），
    # 捞回来的噪声也一并进了候选。这里用重排分做最后一道闸 ——
    # 全部命中都带重排分且最高分仍低于底线，说明这批证据根本答不上这个问题，
    # 与其把 0.02 分的片段当依据让模型硬编，不如老实返回「未找到」。
    if hits and "graph" not in plan:
        rerank_scores = [
            float((hit.get("scores") or {}).get("rerank"))
            for hit in hits
            if (hit.get("scores") or {}).get("rerank") is not None
        ]
        if len(rerank_scores) == len(hits) and rerank_scores and max(rerank_scores) < RERANK_FLOOR:
            low_confidence = True
            hits = []

    status = infer_status(
        hits,
        low_confidence=low_confidence,
        verdict_label=str(verdict.get("label") or ""),
    )
    return {
        "hits": hits,
        "mode": mode,
        "plan": plan,
        "intent": info,
        "trace": trace,
        "verdict": verdict,
        "queries": queries,
        "skipped": False,
        "low_confidence": low_confidence,
        "status": status,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
    }


def _intersect(limit_ids: list[str] | None, candidate_ids: list[str]) -> list[str] | None:
    """用户限定的范围 ∩ 图谱给出的文档。交集为空时退回用户原范围，不能查空。"""
    if not limit_ids:
        return candidate_ids or None
    overlap = [item for item in limit_ids if item in set(candidate_ids)]
    return overlap or limit_ids


# ---------------------------- Self-RAG：答案自评 ----------------------------


# 带单位的数字：「3 年」「5 万元」「30 天」。单字符数字在 faithfulness 里
# 是被跳过的（噪音太大），但「保修 3 年 vs 5 年」恰恰是最要命的错误，
# 所以这里单独按「数字 + 单位」再核一遍。
_UNIT_NUM = re.compile(
    r"(\d+(?:\.\d+)?)\s*(个工作日|个月|万元|亿元|年|天|次|个|元|台|件|人|%|％)"
)
_CITE_MARK = re.compile(r"[\[【]\s*\d{1,2}\s*[\]】]")


def _unit_pairs(text: str) -> set[tuple[str, str]]:
    flat = _CITE_MARK.sub(" ", str(text or ""))
    pairs: set[tuple[str, str]] = set()
    for number, unit in _UNIT_NUM.findall(flat):
        normalized = str(float(number)).rstrip("0").rstrip(".") or "0"
        pairs.add((normalized, unit.replace("％", "%")))
    return pairs


def reflect_answer(question: str, answer: str, sources: list[dict]) -> dict:
    """生成后的自我核验：答案里的每句话有没有证据、数字对不对得上。

    复用 ``faithfulness`` 的启发式核验（零 token），但做了两处校正：
    * 问句里本来就有的型号 / 数字不算「编造」—— 答案复述问题是正常的，
      原实现会把「SC-55」判成证据里没有的数字；
    * 补一遍「数字 + 单位」的比对，这是企业问答里代价最高的一类幻觉。
    """
    from src import faithfulness

    detection = faithfulness.detect_hallucination(answer, sources)
    ground = detection["groundedness"]
    support = float(ground["score"])
    avg_cover = float(ground["avg_coverage"])
    # 原信号里的数字提示会在下面按「豁免问句后」重算，先剔掉避免重复且误报
    signals = [
        item
        for item in detection["signals"]
        if not item.startswith("证据中不存在的数字")
    ]

    # 1) 问句里已出现的数字/型号豁免
    asked = faithfulness.extract_numbers(question)
    model_missing = [
        item for item in detection["numbers"].get("unsupported") or [] if item not in asked
    ]
    # 2) 补「数字 + 单位」核对，同样豁免问句里出现过的
    asked_pairs = _unit_pairs(question)
    answer_pairs = _unit_pairs(answer) - asked_pairs
    evidence_pairs = _unit_pairs(faithfulness.evidence_text(sources))
    unit_missing = sorted(f"{num}{unit}" for num, unit in answer_pairs - evidence_pairs)

    if model_missing:
        signals.append(f"证据中不存在的数字 {len(model_missing)} 个")
    if unit_missing:
        signals.append(f"与证据不一致的数值：{'、'.join(unit_missing[:4])}")

    total = len(answer_pairs) + len(
        [item for item in detection["numbers"].get("numbers") or [] if item not in asked]
    )
    bad = len(unit_missing) + len(model_missing)
    consistency = round(1 - bad / total, 3) if total else None

    score = 0.6 * (1 - support) + 0.4 * (1 - avg_cover)
    if consistency is not None:
        score += 0.35 * (1 - consistency)
    if detection.get("refusal"):
        score = 0.05
    score = round(min(1.0, max(0.0, score)), 3)

    if score >= 0.5:
        risk = "high"
    elif score >= 0.25:
        risk = "medium"
    else:
        risk = "low"

    if risk == "high":
        verdict = "reject"
    elif not detection.get("refusal") and (risk == "medium" or support < 0.6):
        # 拒答本身就是「没依据就不硬编」，不能因为「支撑度低」再罚它一次
        verdict = "revise"
    else:
        verdict = "pass"

    return {
        "verdict": verdict,
        "risk": risk,
        "score": score,
        "support": support,
        "number_consistency": consistency,
        "signals": signals,
        "advice": {
            "pass": "答案有证据支撑",
            "revise": "部分断言缺少证据，建议人工复核",
            "reject": "答案与证据不一致，建议改用原文核对",
        }[verdict],
    }


def describe(mode: str = "") -> dict:
    """给界面 / 健康检查用的能力说明。"""
    picked = normalize_mode(mode)
    return {
        "mode": picked,
        "label": MODE_LABELS.get(picked, picked),
        "modes": MODE_LABELS,
        "llm": ADVANCED_RAG_LLM,
        "parent_window": PARENT_WINDOW,
        "parent_budget": PARENT_TOTAL_BUDGET,
        "hierarchical_docs": HIERARCHICAL_DOCS,
        "agentic_steps": AGENTIC_MAX_STEPS,
        "crag_retry": CRAG_MAX_RETRY,
        "self_rag_check": SELF_RAG_CHECK,
        "multimodal_fusion": MULTIMODAL_FUSION,
    }
