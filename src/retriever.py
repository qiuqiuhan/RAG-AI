"""混合检索：向量召回 + BM25 关键词召回 → RRF 融合 → CrossEncoder 重排。

为什么需要 BM25：
向量模型擅长语义相近，但对「SC-55」「npm start」「3.0GHz」这类
型号、命令、编号极不敏感 —— 换个说法就找不到了。
BM25 走的是字面匹配，两者互补。

为什么中文用字符二元组而不是分词：
jieba 之类会引入依赖和词典维护成本；对中文检索来说，
相邻两字组成的二元组已经足够区分，且对未登录词（型号、人名）天然友好。
"""

import json
import math
import re
from collections import defaultdict
from pathlib import Path

from src.config import (
    BASE_DIR,
    EXCLUDED_DOC_STATUS,
    FINAL_K_MAX,
    FINAL_K_MIN,
    LEVEL_ORDER,
    MIN_RERANK_SCORE,
    MIN_SIMILARITY,
    RECALL_POOL,
    RERANK_API_BATCH,
    RERANK_API_KEY,
    RERANK_API_MODEL,
    RERANK_API_TIMEOUT,
    RERANK_API_URL,
    RERANK_BACKEND,
    RERANK_MODEL,
    RRF_K,
    TOP_K,
    UNLABELED_POLICY,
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


def _onnx_reranker_ready() -> bool:
    """安装包里是否带了 ONNX 版重排模型（带了就不用 torch）。"""
    try:
        from src.onnx_models import onnx_available

        return onnx_available(BASE_DIR, "bge-reranker-base")
    except Exception:
        return False


def _model_cached(model_name: str) -> bool:
    """只查本地是否已有模型，绝不触发下载。ONNX 版（安装包内置）也算有。"""
    if _onnx_reranker_ready():
        return True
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
        # 安装包里内置的是 ONNX 版重排模型：有它就用 onnxruntime，
        # 不需要 torch；本机开发环境没有 ONNX 文件，照旧走 CrossEncoder
        if _onnx_reranker_ready():
            from src.onnx_models import OnnxCrossEncoder, onnx_model_dir

            _reranker = OnnxCrossEncoder(onnx_model_dir(BASE_DIR, "bge-reranker-base"))
            _reranker_state.update(state="ok", detail="onnx")
            return _reranker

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
    backend = rerank_backend()
    if backend == "off":
        if not USE_RERANKER or (RERANK_BACKEND or "").lower() == "off":
            return "missing", "已在配置中关闭重排"
        if (RERANK_BACKEND or "").lower() == "api":
            return "missing", "选了 API 重排，但没配 RERANK_API_URL"
        if (RERANK_BACKEND or "").lower() == "local":
            return "missing", f"本地没有 {RERANK_MODEL}"
        return "missing", f"本地没有 {RERANK_MODEL}，也没配 API 重排"
    if backend == "api":
        return "ready", f"走远程接口 {RERANK_API_MODEL}"
    if _reranker is not None:
        return "ok", ""
    if not _model_cached(RERANK_MODEL):
        return "missing", f"本地没有 {RERANK_MODEL}"
    return "ready", ""


def reranker_available() -> bool:
    return get_reranker() is not None


def rerank_backend() -> str:
    """决定这次用哪个重排后端：local / api / off。

    auto 的顺序是「本地优先」：本地模型免费、不依赖网络、延迟稳定；
    只有本地没有模型（第一次用、或机器装不下 1GB）时，才退到远程接口。
    显式配了 local / api 就照配的来，配了但条件不满足则视为 off，
    让调用方拿到「没有重排」这个事实，而不是悄悄降级后还宣称做过重排。
    """
    if not USE_RERANKER:
        return "off"
    mode = (RERANK_BACKEND or "auto").lower()
    if mode == "off":
        return "off"
    if mode == "local":
        return "local" if _model_cached(RERANK_MODEL) else "off"
    if mode == "api":
        return "api" if RERANK_API_URL else "off"
    if _model_cached(RERANK_MODEL):
        return "local"
    if RERANK_API_URL:
        return "api"
    return "off"


def _api_rerank(query: str, hits: list[dict]) -> list[float] | None:
    """调用 OpenAI 兼容的 /rerank 接口给候选打分。

    用 urllib 而不是引入 requests/openai：这里只有一次 POST，
    为它加一个依赖不值得，而且 urllib 在任何环境都可用。
    接口按条计费，所以只送前 RERANK_API_BATCH 条（其余保持原序）。
    """
    if not hits:
        return None
    batch = hits[:RERANK_API_BATCH]
    payload = {
        "model": RERANK_API_MODEL,
        "query": query,
        "documents": [str(hit.get("text") or "")[:2000] for hit in batch],
        "top_n": len(batch),
    }
    headers = {"Content-Type": "application/json"}
    if RERANK_API_KEY:
        headers["Authorization"] = f"Bearer {RERANK_API_KEY}"

    try:
        import urllib.request

        request = urllib.request.Request(
            RERANK_API_URL,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=RERANK_API_TIMEOUT) as response:
            data = json.loads(response.read().decode("utf-8") or "{}")
    except Exception:
        # 网络/鉴权/协议任何一环出问题都算「这次没有重排」，由上层回落
        return None

    rows = data.get("results") or data.get("data") or []
    if not isinstance(rows, list) or not rows:
        return None

    scores = [0.0] * len(hits)
    for position, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        index = row.get("index", position)
        try:
            index = int(index)
        except Exception:
            index = position
        if not (0 <= index < len(batch)):
            continue
        raw = row.get("relevance_score", row.get("score", row.get("similarity")))
        try:
            scores[index] = _to_probability(float(raw))
        except (TypeError, ValueError):
            continue
    return scores


def _hit_meta(hit: dict) -> dict:
    meta = hit.get("metadata")
    return meta if isinstance(meta, dict) else {}


def _content_date_terms(filters: dict) -> list[str]:
    """把「2025年3月」这类内容日期展开成几种常见写法，用于正文软匹配。

    中文文档里同一个月份至少有四种写法（2025-03 / 2025年3月 / 2025/03 / 2025年03月），
    只匹配一种几乎必然漏掉，所以统一展开。
    """
    start = str((filters or {}).get("content_date_from") or "").strip()
    end = str((filters or {}).get("content_date_to") or "").strip()
    terms: list[str] = []

    def add(value: str) -> None:
        if value and value not in terms:
            terms.append(value)

    for raw in (start, end):
        if not raw or len(raw) < 7:
            continue
        year, month = raw[:4], raw[5:7]
        add(f"{year}-{month}")
        add(f"{year}/{month}")
        add(f"{year}年{int(month)}月")
        add(f"{year}年{month}月")
        if len(raw) == 10:
            day = raw[8:10]
            add(f"{year}年{int(month)}月{int(day)}日")
            add(raw)
    return terms


def _post_filter(hits: list[dict], filters: dict | None) -> list[dict]:
    """按治理维度收窄结果。

    为什么不全部塞进 Chroma 的 where：
    1. 老片段没有这些字段，Chroma 的 $nin/$in 会把「字段缺失」直接判成不匹配，
       等于把历史数据一刀切掉；这里显式按 UNLABELED_POLICY 决定放行还是排除。
    2. 部门这类中文值要做「包含」匹配（库里写「财务」，问的是「财务部」），
       Chroma 的等值过滤表达不了。
    3. 型号/工号/错误码本质是字面匹配，BM25 已经在做，这里只做「命中则前置、
       未命中则沉底」的软排序，硬删会把「问机型但文档只提了系列」这类合理命中误杀。
    """
    filters = filters or {}
    depts = [str(x).lower() for x in (filters.get("departments") or []) if str(x).strip()]
    projects = [str(x).lower() for x in (filters.get("projects") or []) if str(x).strip()]
    # 密级上限只认「用户权限 ∩ 问句要求」：问句里写「密级:机密」在权限不够时
    # 只能收到自己的上限，不能把自己抬上去。夹取放在这里，是因为所有检索路径
    # （界面 / HTTP / Agent 工具 / 脚本）最后都会走到 _post_filter。
    max_level = ""
    try:
        from src import policy

        max_level = str(policy.clamp_filters(filters).get("max_level") or "").strip().lower()
    except Exception:
        max_level = str(filters.get("max_level") or "").strip().lower()
    allowed_levels = (
        set(LEVEL_ORDER[: LEVEL_ORDER.index(max_level) + 1])
        if max_level in LEVEL_ORDER
        else None
    )
    excluded_status = {s.lower() for s in EXCLUDED_DOC_STATUS}
    deny_unlabeled = (UNLABELED_POLICY or "allow").lower() == "deny"

    # 片段里的 doc_status 只是建索引那一刻的快照；撤回是「立即生效」的操作，
    # 所以再读一次登记表的当前状态兜底。import 放函数内是为了避开
    # retriever ← ingest ← retriever 的循环导入。
    docstatus = None
    try:
        from src import doc_status as docstatus_mod

        docstatus = docstatus_mod
    except Exception:
        docstatus = None

    kept: list[dict] = []
    for hit in hits:
        meta = _hit_meta(hit)
        status = str(meta.get("doc_status") or "").strip().lower()
        # 草稿 / 失效 / 已撤回 绝不能当依据：这是硬规则，与「未标注」区分开
        if status and status in excluded_status:
            continue
        if docstatus is not None:
            document_id = str(meta.get("document_id") or "")
            if document_id:
                try:
                    if docstatus.is_excluded(
                        document_id, meta.get("kb_id") or hit.get("kb_id") or ""
                    ):
                        continue
                except Exception:
                    pass

        if depts:
            value = str(meta.get("department") or "").strip().lower()
            if value:
                if not any(item in value or value in item for item in depts):
                    continue
            elif deny_unlabeled:
                continue

        if projects:
            value = str(meta.get("project") or "").strip().lower()
            if value:
                if not any(item in value or value in item for item in projects):
                    continue
            elif deny_unlabeled:
                continue

        if allowed_levels is not None:
            value = str(meta.get("level") or "").strip().lower()
            if value:
                if value not in allowed_levels:
                    continue
            elif deny_unlabeled:
                continue

        kept.append(hit)

    # 内容日期：问题里点明「2025年3月」时，把正文确实提到这个月的片段前置。
    # 只做软排序不做硬删 —— 正文常常只写「3月」或「本季度」，硬过滤会全丢；
    # 真正的入库时间过滤仍由 filters["date_from"/"date_to"]（indexed_ts）负责。
    date_terms = _content_date_terms(filters)
    if date_terms:
        for hit in kept:
            text = str(hit.get("text") or "")
            hit["date_hits"] = [term for term in date_terms if term in text]

    entities = [
        str(x)
        for x in [
            *(filters.get("models") or []),
            *(filters.get("employees") or []),
            *(filters.get("error_codes") or []),
        ]
        if str(x).strip()
    ]
    if entities:
        for hit in kept:
            text = str(hit.get("text") or "").lower()
            matched = [item for item in entities if item.lower() in text]
            hit["entity_hits"] = matched
    if entities or date_terms:
        # 稳定排序：实体命中优先于日期命中，同组内保持 RRF 名次不动
        kept.sort(
            key=lambda item: (
                len(item.get("entity_hits") or []),
                len(item.get("date_hits") or []),
            ),
            reverse=True,
        )
    return kept


def _rrf_fuse(result_lists: list[list[dict]], k: int = RRF_K) -> list[dict]:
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
    candidates: int = RECALL_POOL,
    min_score: float | None = None,
    filters: dict | None = None,
    kb_id: str | None = None,
    kb_ids: list[str] | None = None,
    queries: list[str] | None = None,
    enforce_final_k: bool = True,
) -> list[dict]:
    """混合召回 + 重排，返回按最终相关性排序的片段。

    min_score=None 时使用配置里的阈值；传 -1 可拿到未过滤的结果，
    方便评估脚本观察分数分布、扫描合适的阈值。
    filters 用于元数据过滤：{"doc_types": ["pdf","sheet"], "date_from": "...",
      "date_to": "...", "departments": ["财务部"], "projects": ["RAG"],
      "max_level": "internal", "models": ["SC-55"], "employees": ["EMP001"]}。
    kb_ids 传多个库时做联合检索：每个库各自走向量 + BM25，再用 RRF 统一排名。
    queries 传多条时做「多子问题召回」：每条子问题都独立走向量 + BM25，
    全部进同一个 RRF，避免把 A、B 两个主题混在一句里互相稀释。
    enforce_final_k=True 时最终条数会被夹到 FINAL_K_MIN~FINAL_K_MAX（3~8）；
    评估脚本要看完整分布时传 False。
    """
    rerank_gate = MIN_RERANK_SCORE if min_score is None else min_score
    vector_gate = MIN_SIMILARITY if min_score is None else min_score

    targets = resolve_kb_scope(kb_id, kb_ids)
    multi = len(targets) > 1
    # 单库沿用原候选量；多库按库数放大每库候选，避免大库把小库整段淹没
    per_kb = candidates if not multi else max(top_k * 2, 8)

    # 多子问题：主查询在前，子查询依次展开；去重并丢掉空串
    routes: list[str] = []
    for item in (queries or [query]):
        text = str(item or "").strip()
        if text and text not in routes:
            routes.append(text)
    if not routes:
        routes = [query]

    result_lists: list[list[dict]] = []
    for target in targets:
        for position, route in enumerate(routes):
            vector_hits = search_vectors(
                route,
                n_results=per_kb,
                document_ids=document_ids,
                filters=filters,
                kb_id=target,
            )
            bm25_hits = get_bm25(document_ids, filters, target).search(
                route, n_results=per_kb
            )
            for hit in vector_hits + bm25_hits:
                hit.setdefault("kb_id", target)
                # 记下这条命中来自哪一路：多子问题排查「是哪一问捞上来的」全看它
                hit["recall_route"] = f"{'vector' if hit.get('similarity') is not None else 'bm25'}:{position}"
            if vector_hits:
                result_lists.append(vector_hits)
            if bm25_hits:
                result_lists.append(bm25_hits)

    if not result_lists:
        return []

    fused = _rrf_fuse(result_lists)
    # 治理维度过滤放在融合之后：先让两路把候选捞全，再按部门/密级/状态筛，
    # 这样即使某个部门只有一小撮文档，也不会在召回阶段就被挤没
    governed = _post_filter(fused, filters)
    # 单库保持原有候选池；多库时放宽到能覆盖各库头部片段
    pool = candidates if not multi else min(candidates * 2, top_k * len(targets) * 2)
    shortlist = governed[: max(pool, top_k)]

    backend = rerank_backend()
    target_k = int(top_k)
    if enforce_final_k:
        # 3~8 是「答得全」与「prompt 不脏」的折中区间：调用方要 20 条也不给，
        # 要 1 条也不至于只剩一句碎片（评估脚本用 enforce_final_k=False 绕开）
        target_k = min(max(target_k, FINAL_K_MIN), FINAL_K_MAX)

    rerank_scores: list[float] | None = None
    rerank_used = ""

    if backend == "local":
        reranker = get_reranker()
        if reranker is not None and shortlist:
            pairs = [(routes[0], hit["text"]) for hit in shortlist]
            try:
                # LangChain HuggingFaceCrossEncoder.score(pairs) → 每条 (query, doc) 的相关性分
                raw_scores = list(reranker.score(pairs))
            except Exception:
                raw_scores = None
            if raw_scores is not None:
                rerank_scores = [_to_probability(float(x)) for x in raw_scores]
                rerank_used = "local"
    elif backend == "api" and shortlist:
        api_scores = _api_rerank(routes[0], shortlist)
        if api_scores is not None:
            rerank_scores = api_scores
            rerank_used = "api"

    if rerank_scores is not None:
        for hit, score in zip(shortlist, rerank_scores):
            hit["rerank_score"] = float(score)
        shortlist.sort(key=lambda item: item["rerank_score"], reverse=True)
        for hit in shortlist:
            hit["score"] = hit["rerank_score"]
        kept = [hit for hit in shortlist if hit["rerank_score"] >= rerank_gate]
    else:
        # 没有重排：用向量相似度兜底打分（BM25 独有的命中没有 similarity，
        # 用融合分归一化后的值代替，免得它们全被阈值误杀）
        for hit in shortlist:
            similarity = hit.get("similarity")
            if similarity is None:
                similarity = min(float(hit.get("fusion_score") or 0.0) * 20, 1.0)
            hit["score"] = float(similarity)
            hit["rerank_score"] = None
        kept = [hit for hit in shortlist if hit["score"] >= vector_gate]

    # 全链路分数留档：出问题时能一眼看出是「没召回到」还是「召回被重排压下去」。
    # 键名必须用 RetrievalResult 的规范四键（cosine/bm25/fusion/rerank），
    # 自己另造 vector、rrf 之类的名字会在 parse_hits 归一化时被丢掉，界面拿不到。
    for hit in kept:
        hit["scores"] = {
            "cosine": hit.get("similarity"),
            "bm25": hit.get("bm25"),
            "fusion": hit.get("fusion_score"),
            "rerank": hit.get("rerank_score"),
        }
        hit["rerank_backend"] = rerank_used or "off"
        hit["routes"] = routes[:4]

    return _finalize_hits(kept, target_k, multi)


def _finalize_hits(hits: list[dict], top_k: int, multi: bool) -> list[dict]:
    """收尾三连：限流 → 补父块上下文 → 归一化成 RetrievalResult。

    父块必须在 parse_hits **之前**挂上：parse_hits 会把未知键当 legacy 原样保留，
    之后再往 RetrievalResult 上加字段就会绕过它的字段规整。
    """
    return parse_hits(_attach_parents(_cap_per_kb(hits, top_k, multi)))


def _attach_parents(hits: list[dict]) -> list[dict]:
    """给命中片段补上所在章节的父块原文（检索子块，返回父块）。

    子块是「一句话就能答」的检索单元，但模型看到 300 字碎片时，
    很难回答「这一章还讲了什么」。父块挂在命中上，由 build_context
    决定用多少 —— 检索侧只负责把上下文取到手。
    """
    if not hits:
        return hits

    parent_ids = []
    for hit in hits:
        pid = str((hit.get("metadata") or {}).get("parent_id") or "")
        if pid:
            parent_ids.append(pid)
    if not parent_ids:
        return hits

    try:
        from src.vector_store import get_parents

        table = get_parents(parent_ids)
    except Exception:
        return hits  # 父块取不到不影响检索本身

    for hit in hits:
        meta = hit.get("metadata") or {}
        pid = str(meta.get("parent_id") or "")
        row = table.get(pid)
        if not row:
            continue
        text = str(row.get("text") or "")
        if not text or text.strip() == str(hit.get("text") or "").strip():
            continue
        hit["parent_id"] = pid
        hit["parent_text"] = text
        hit["parent_title"] = str(row.get("title") or "")
        hit["parent_chunks"] = int(row.get("chunks") or 0)
        meta["parent_title"] = hit["parent_title"]
    return hits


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


def suggest_thresholds(
    pairs: list[tuple[float, bool]],
    grid: list[float] | None = None,
) -> dict:
    """用标注样本反推合适的阈值，替代「拍脑袋填一个数字」。

    pairs 是 [(分数, 是否相关)]。扫描一遍网格，同时报：
    - precision：留下的里面有多少真的是相关的（低 → 答案里混垃圾）
    - recall：相关片段里留下了多少（低 → 答不全）
    - rejected_relevant：被阈值误杀的相关片段条数（最该警惕的一项）

    推荐值取 F1 最高者；F1 相同则取阈值更高的那个（同等效果下宁可少给垃圾。
    不会为了「看起来答得多」而放宽阈值）。
    """
    data = [(float(score), bool(flag)) for score, flag in pairs if score is not None]
    if not data:
        return {"best": None, "table": [], "reason": "没有可用的标注样本"}

    positives = sum(1 for _, flag in data if flag)
    if positives == 0:
        return {"best": None, "table": [], "reason": "样本里没有相关片段，无法评估"}

    gates = grid or [round(0.05 * i, 2) for i in range(1, 20)]
    table: list[dict] = []
    best: dict | None = None
    for gate in gates:
        kept = [(score, flag) for score, flag in data if score >= gate]
        tp = sum(1 for _, flag in kept if flag)
        precision = tp / len(kept) if kept else 0.0
        recall = tp / positives
        f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
        row = {
            "gate": gate,
            "kept": len(kept),
            "precision": round(precision, 3),
            "recall": round(recall, 3),
            "f1": round(f1, 3),
            "rejected_relevant": positives - tp,
        }
        table.append(row)
        if best is None or (row["f1"], gate) > (best["f1"], best["gate"]):
            best = row

    return {"best": best, "table": table, "reason": ""}
