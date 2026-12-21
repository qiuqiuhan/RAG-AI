"""混合检索：向量召回 + BM25 关键词召回 → RRF 融合 → CrossEncoder 重排。

为什么需要 BM25：
向量模型擅长语义相近，但对「SC-55」「npm start」「3.0GHz」这类
型号、命令、编号极不敏感 —— 换个说法就找不到了。
BM25 走的是字面匹配，两者互补。

为什么中文用字符二元组而不是分词：
jieba 之类会引入依赖和词典维护成本；对中文检索来说，
相邻两字组成的二元组已经足够区分，且对未登录词（型号、人名）天然友好。
"""

import math
import re
from collections import Counter, defaultdict
from pathlib import Path

from src.config import (
    BASE_DIR,
    HYBRID_CANDIDATES,
    MIN_RERANK_SCORE,
    MIN_SIMILARITY,
    RERANK_MODEL,
    TOP_K,
    USE_RERANKER,
)
from src.vector_store import (
    all_chunks,
    collection_name,
    index_revision,
    search_vectors,
)
from src.retrieval_result import parse_hits

_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
_WORD = re.compile(r"[a-z0-9][a-z0-9\-_.]*")

# 多槽缓存：联合检索会在多个库之间来回取 BM25，单槽会被反复顶掉重建
_bm25_cache: dict = {}
_BM25_CACHE_MAX = 8
_reranker = None
_reranker_state = {"state": "unknown", "detail": ""}


def _lc_community_attr(module_name: str, attr: str):
    """延迟导入 langchain_community 里的组件（BM25Retriever / HuggingFaceCrossEncoder）。

    import 放在函数里：避免拖慢应用启动；同时屏蔽 langchain-community 的
    sunset 提示，业务日志里不需要这条第三方维护声明。
    """
    import importlib
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        module = importlib.import_module(module_name)
    return getattr(module, attr)


class RerankerError(RuntimeError):
    """重排模型加载失败。"""


def _resolve_model_path(model_name: str) -> str:
    """允许 RERANK_MODEL 写成项目内的相对路径（如 models/bge-reranker-base）。"""
    path = Path(model_name)
    if not path.is_absolute():
        path = BASE_DIR / path
    if (path / "config.json").exists():
        return str(path)
    return model_name


def _model_cached(model_name: str) -> bool:
    """只查本地是否已有模型，绝不触发下载。"""
    resolved = _resolve_model_path(model_name)
    if Path(resolved).is_dir():
        return True
    try:
        from huggingface_hub import snapshot_download

        snapshot_download(resolved, local_files_only=True)
        return True
    except Exception:
        return False


def tokenize(text: str) -> list[str]:
    """中文按字二元组，英文/数字按词，兼顾语义与型号匹配。"""
    lowered = str(text).lower()
    tokens = _WORD.findall(lowered)
    for run in _CJK_RUN.findall(lowered):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i:i + 2] for i in range(len(run) - 1))
    return tokens


class BM25:
    """关键词召回：基于 LangChain `BM25Retriever`（底层 rank_bm25 的 BM25Okapi）。

    * 语料以 LangChain `Document` 形式交给 `BM25Retriever.from_documents`；
    * 中文分词通过 `preprocess_func=tokenize`（字符二元组 + 英文/数字按词）注入，
      弥补 rank_bm25 默认按空格切词对中文无效的问题；
    * 保留原接口：`search()` 返回带 `bm25` 原始分的片段，`idf / avgdl / total`
      代理到底层 vectorizer，供高级 RAG 做词权重分析与候选重排。
    """

    def __init__(self, chunks: list[dict], k1: float = 1.5, b: float = 0.75):
        self.chunks = list(chunks or [])
        self.k1 = k1
        self.b = b
        self.retriever = None
        if not self.chunks:
            return

        BM25Retriever = _lc_community_attr("langchain_community.retrievers", "BM25Retriever")
        from langchain_core.documents import Document

        documents = [
            Document(
                page_content=str(chunk.get("text") or ""),
                metadata={"id": str(chunk.get("id") or "")},
                id=str(chunk.get("id") or "") or None,
            )
            for chunk in self.chunks
        ]
        self.retriever = BM25Retriever.from_documents(
            documents,
            bm25_params={"k1": k1, "b": b},
            preprocess_func=tokenize,
            k=min(12, len(documents)),
        )

    @property
    def vectorizer(self):
        return self.retriever.vectorizer if self.retriever is not None else None

    @property
    def total(self) -> int:
        return int(getattr(self.vectorizer, "corpus_size", 0) or 0)

    @property
    def avgdl(self) -> float:
        return float(getattr(self.vectorizer, "avgdl", 0.0) or 0.0)

    @property
    def idf(self) -> dict:
        return dict(getattr(self.vectorizer, "idf", {}) or {})

    def search(self, query: str, n_results: int = 12) -> list[dict]:
        vectorizer = self.vectorizer
        if vectorizer is None or not self.chunks:
            return []
        tokens = tokenize(query)
        if not tokens:
            return []
        scores = vectorizer.get_scores(tokens)
        ranked = sorted(
            (
                (index, float(score))
                for index, score in enumerate(scores)
                if float(score) > 0
            ),
            key=lambda item: item[1],
            reverse=True,
        )[:n_results]
        return [{**self.chunks[index], "bm25": score} for index, score in ranked]


def get_bm25(
    document_ids: list[str] | None = None,
    filters: dict | None = None,
    kb_id: str | None = None,
) -> BM25:
    """按（知识库 + 集合 + 写入版本 + 范围 + 元数据条件）缓存，变了自动重建。

    kb_id 必须进缓存键：否则 A 库建好索引后，B 库会复用到 A 的 BM25 索引，
    造成跨租户召回 —— 这是最隐蔽的一类串库。
    """
    from src import kb

    scope = tuple(
        sorted(
            (key, tuple(value) if isinstance(value, (list, tuple)) else value)
            for key, value in (filters or {}).items()
        )
    )
    resolved = kb_id or kb.active_kb_id()
    key = (
        resolved,
        collection_name(resolved),
        index_revision(),
        tuple(sorted(document_ids or ())),
        scope,
    )
    if key not in _bm25_cache:
        if len(_bm25_cache) >= _BM25_CACHE_MAX:
            # 简单的 FIFO 淘汰：联合检索最多选几个库，8 条足够覆盖
            _bm25_cache.pop(next(iter(_bm25_cache)))
        _bm25_cache[key] = BM25(all_chunks(document_ids, filters, resolved))
    return _bm25_cache[key]


def get_reranker():
    """按需加载重排模型。

    刻意不做「联网自动下载」：cross-encoder 动辄 1GB，
    首次提问时静默下载会让界面卡好几分钟，看起来像死机。
    本地没有就直接跳过，由调用方降级并提示如何手动下载。
    """
    global _reranker
    if _reranker is not None:
        return _reranker
    if _reranker_state["state"] in {"missing", "error"}:
        return None

    if not USE_RERANKER:
        _reranker_state.update(state="missing", detail="已在配置中关闭重排")
        return None

    if not _model_cached(RERANK_MODEL):
        _reranker_state.update(
            state="missing",
            detail=f"本地没有 {RERANK_MODEL}",
        )
        return None

    try:
        HuggingFaceCrossEncoder = _lc_community_attr(
            "langchain_community.cross_encoders", "HuggingFaceCrossEncoder"
        )

        _reranker = HuggingFaceCrossEncoder(model_name=_resolve_model_path(RERANK_MODEL))
        _reranker_state.update(state="ok", detail="")
    except Exception as exc:
        _reranker_state.update(state="error", detail=f"{type(exc).__name__}: {exc}")
        _reranker = None
    return _reranker


def reranker_status() -> tuple[str, str]:
    """返回 (状态, 说明)。状态取值：ok=已加载 / ready=本地有但未加载 / missing / error。

    刻意不在这里加载模型：状态检查是界面每次渲染都要做的事，
    为一个提示文字去加载 1GB 的 CrossEncoder（约 16 秒）不值得。
    真正的加载发生在 get_reranker()，也就是第一次真正要用重排的检索。
    """
    if _reranker is not None:
        return "ok", ""
    if not USE_RERANKER:
        return "missing", "已在配置中关闭重排"
    if not _model_cached(RERANK_MODEL):
        return "missing", f"本地没有 {RERANK_MODEL}"
    return "ready", ""


def reranker_available() -> bool:
    return get_reranker() is not None


def _rrf_fuse(result_lists: list[list[dict]], k: int = 60) -> list[dict]:
    """Reciprocal Rank Fusion：只看名次不看分数，免去两套分数归一化的麻烦。"""
    fused: dict[str, dict] = {}
    scores: dict[str, float] = defaultdict(float)

    for results in result_lists:
        for rank, hit in enumerate(results, start=1):
            chunk_id = hit["id"]
            scores[chunk_id] += 1.0 / (k + rank)
            if chunk_id in fused:
                # 同一个片段可能被两路同时召回，把另一路的分数补上，
                # 否则界面无法显示「关键词命中了」
                entry = fused[chunk_id]
                for key in ("similarity", "bm25", "distance"):
                    if key in hit and key not in entry:
                        entry[key] = hit[key]
            else:
                fused[chunk_id] = dict(hit)

    ordered = sorted(fused.values(), key=lambda item: scores[item["id"]], reverse=True)
    for item in ordered:
        item["fusion_score"] = scores[item["id"]]
    return ordered


def _sigmoid(value: float) -> float:
    if value >= 0:
        return 1.0 / (1.0 + math.exp(-value))
    exp = math.exp(value)
    return exp / (1.0 + exp)


def _to_probability(value: float) -> float:
    """把重排输出统一成 0~1 概率。

    有的 cross-encoder（如 bge-reranker-base）取值时已经过 Sigmoid，
    有的直接给 logits。对已归一化的输出再套一层 sigmoid，
    会把 0.94 压成 0.72、0.0001 压成 0.5，阈值直接失效。
    """
    if 0.0 <= value <= 1.0:
        return value
    return _sigmoid(value)


def resolve_kb_scope(
    kb_id: str | None = None,
    kb_ids: list[str] | None = None,
) -> list[str]:
    """把「单库 / 多库联合 / 默认当前库」统一成去重后的库列表。

    kb_ids 优先于 kb_id，两者都空时回落到当前选中的库。
    这里只做「选哪些库」，权限判定仍由 vector_store.get_collection 逐库把关。
    """
    if kb_ids:
        picked: list[str] = []
        for item in kb_ids:
            text = str(item or "").strip()
            if text and text not in picked:
                picked.append(text)
        if picked:
            return picked

    if kb_id:
        return [str(kb_id)]

    from src import kb as kbstore

    return [kbstore.active_kb_id()]


def retrieve(
    query: str,
    top_k: int = TOP_K,
    document_ids: list[str] | None = None,
    candidates: int = HYBRID_CANDIDATES,
    min_score: float | None = None,
    filters: dict | None = None,
    kb_id: str | None = None,
    kb_ids: list[str] | None = None,
) -> list[dict]:
    """混合召回 + 重排，返回按最终相关性排序的片段。

    min_score=None 时使用配置里的阈值；传 -1 可拿到未过滤的结果，
    方便评估脚本观察分数分布、扫描合适的阈值。
    filters 用于元数据过滤：{"doc_types": ["pdf", "sheet"], "date_from": "...", "date_to": "..."}。
    kb_ids 传多个库时做联合检索：每个库各自走向量 + BM25，再用 RRF 统一排名。
    """
    rerank_gate = MIN_RERANK_SCORE if min_score is None else min_score
    vector_gate = MIN_SIMILARITY if min_score is None else min_score

    targets = resolve_kb_scope(kb_id, kb_ids)
    multi = len(targets) > 1
    # 单库沿用原候选量；多库按库数放大每库候选，避免大库把小库整段淹没
    per_kb = candidates if not multi else max(top_k * 2, 8)

    result_lists: list[list[dict]] = []
    for target in targets:
        vector_hits = search_vectors(
            query,
            n_results=per_kb,
            document_ids=document_ids,
            filters=filters,
            kb_id=target,
        )
        bm25_hits = get_bm25(document_ids, filters, target).search(
            query, n_results=per_kb
        )
        for hit in vector_hits + bm25_hits:
            hit.setdefault("kb_id", target)
        if vector_hits:
            result_lists.append(vector_hits)
        if bm25_hits:
            result_lists.append(bm25_hits)

    if not result_lists:
        return []

    fused = _rrf_fuse(result_lists)
    # 单库保持原有候选池；多库时放宽到能覆盖各库头部片段
    pool = candidates if not multi else min(candidates * 2, top_k * len(targets) * 2)
    shortlist = fused[: max(pool, top_k)]

    reranker = get_reranker() if USE_RERANKER else None
    if reranker is not None and shortlist:
        pairs = [(query, hit["text"]) for hit in shortlist]
        try:
            # LangChain HuggingFaceCrossEncoder.score(pairs) → 每条 (query, doc) 的相关性分
            raw_scores = list(reranker.score(pairs))
        except Exception:
            raw_scores = None

        if raw_scores is not None:
            for hit, raw in zip(shortlist, raw_scores):
                hit["rerank_raw"] = float(raw)
                hit["rerank_score"] = _to_probability(float(raw))
            shortlist.sort(key=lambda item: item["rerank_score"], reverse=True)
            for hit in shortlist:
                hit["score"] = hit["rerank_score"]
            kept = [hit for hit in shortlist if hit["rerank_score"] >= rerank_gate]
            # 统一结构：dict 子类，旧字段全保留，只补 relevance / distance 语义
            return parse_hits(_cap_per_kb(kept, top_k, multi))

    # 没有重排：用向量相似度兜底打分
    for hit in shortlist:
        hit["score"] = float(hit.get("similarity", 0.0))
        hit["rerank_score"] = None

    kept = [hit for hit in shortlist if hit["score"] >= vector_gate]
    return parse_hits(_cap_per_kb(kept, top_k, multi))


def _cap_per_kb(hits: list[dict], top_k: int, multi: bool) -> list[dict]:
    """联合检索时给单库设上限，防止一个库（如超大全库）占满所有引用位。"""
    if not multi:
        return hits[:top_k]

    # 每个库至少保留 1 个位置，其余按相关度分配，单库不超过 ceil(top_k / 2) + 1
    quota = max(2, top_k // 2 + 1)
    used: dict[str, int] = {}
    primary: list[dict] = []
    overflow: list[dict] = []

    for hit in hits:
        owner = str(hit.get("kb_id") or "")
        if used.get(owner, 0) < quota:
            used[owner] = used.get(owner, 0) + 1
            primary.append(hit)
        else:
            overflow.append(hit)
        if len(primary) >= top_k:
            break

    if len(primary) < top_k:
        primary.extend(overflow[: top_k - len(primary)])
    return primary[:top_k]
