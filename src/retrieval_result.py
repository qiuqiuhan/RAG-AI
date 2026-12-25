"""统一检索返回协议：一套结构、一套分数语义、一套解析器。

为什么需要这一层
----------------

历史遗留下来 6 种「单条命中」形态和 5 种「跳过检索」表示：

* ``retriever.retrieve()``       → ``{id, text, metadata, score, similarity, distance, ...}``
* ``advanced_rag`` 的图谱命中     → 顶层 ``evidence="graph"``，其余字段自己拼
* ``graphrag`` 的图证据           → ``evidence`` 塞在 ``metadata`` 里，``id`` 前缀又是 ``graph-``
* ``swarm`` 的证据                → 扁平 ``{no, text, source, kb_id, score}``，没有 ``metadata``
* ``rag`` 的 sources              → ``{index, source, page, section, snippet, ...}``
* ``agent.ToolContext.sources``   → 比 rag.sources 少了 ``text`` / ``kb_id``

分数同样乱：``score``、``similarity``、``rerank_score``、``bm25``、``fusion_score``
混着用，``score or similarity`` 与 ``similarity or score`` 两种回退顺序同时存在
（``score=0`` 时会取错字段）。

本模块给出唯一答案：

**单条结果 ``RetrievalResult``**
    - ``relevance``：归一化相关性，**越大越相关**，取值 0~1。这是唯一的判分字段。
    - ``score``：``relevance`` 的兼容别名，永远相等，避免老代码拿到另一套值。
    - ``distance``：向量库原始余弦距离，**越小越近**，只来自向量通道；
      非向量命中为 ``None``。**distance 不是 relevance，两者不能互相替代，
      也不能拿同一档阈值去卡。** ``1 - distance`` 只是相似度的一个近似来源。
    - ``scores``：各通道原始分（cosine / rerank / bm25 / fusion）的分解，便于解释，
      但不参与阈值判断——跨通道分数尺度不同，直接比较会误杀正确证据。

**整体响应 ``RetrievalResponse``**
    - ``status``：``ok`` / ``skipped`` / ``low_confidence`` / ``no_hit`` / ``error``，
      取代散落各处的 ``skipped: bool``、``stop: str``、``message`` 文案推断。
    - ``results``：``list[RetrievalResult]``；``hits`` 是它的兼容别名（同一个对象）。

**解析器 ``parse_result()``**
    一条入口吃下 RAG / Advanced RAG / Agent / Swarm 四种返回以及裸命中列表，
    输出同样的 ``RetrievalResponse``。所有检索模式共用它，上层不再写 ``if mode == ...``。

实现上 ``RetrievalResult`` / ``RetrievalResponse`` 都是 ``dict`` 子类：保留全部旧字段，
只补规范字段。这样现有 ``hit["text"]``、``**result``、JSON 序列化都照常工作，
迁移是增量而非破坏式。
"""

from __future__ import annotations

from typing import Any, Iterable

# ---------------------------- 状态枚举 ----------------------------

STATUS_OK = "ok"
STATUS_SKIPPED = "skipped"
STATUS_LOW_CONFIDENCE = "low_confidence"
STATUS_NO_HIT = "no_hit"
STATUS_ERROR = "error"
STATUSES = (STATUS_OK, STATUS_SKIPPED, STATUS_LOW_CONFIDENCE, STATUS_NO_HIT, STATUS_ERROR)

STATUS_LABEL = {
    STATUS_OK: "正常",
    STATUS_SKIPPED: "未检索（无需检索）",
    STATUS_LOW_CONFIDENCE: "证据匹配度低",
    STATUS_NO_HIT: "没有命中",
    STATUS_ERROR: "出错",
}

# ---------------------------- 证据类型 ----------------------------

EVIDENCE_TEXT = "text"
EVIDENCE_GRAPH = "graph"
EVIDENCE_MULTIMODAL = "multimodal"
EVIDENCE_PARENT = "parent"
EVIDENCE_WEB = "web"
EVIDENCE_TYPES = (
    EVIDENCE_TEXT, EVIDENCE_GRAPH, EVIDENCE_MULTIMODAL, EVIDENCE_PARENT, EVIDENCE_WEB
)

# "skipped" 状态的文案锚点：RAG 用 message 表达跳过/拒答，据此反推 status
_SKIP_MARKERS = ("无需检索",)
_LOW_CONF_MARKERS = ("匹配度太低", "不敢据此作答")


def _as_float(value: Any, default: float | None = None) -> float | None:
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _first_float(*values: Any) -> float:
    """按给定顺序取第一个「存在」的分数。

    刻意用 ``is not None`` 而不是 ``or``——``score=0`` 是合法分数（表示完全不相关），
    历史代码里两处 ``score or similarity`` / ``similarity or score`` 顺序相反，
    正是靠 ``or`` 把 0 当成缺失才取错字段。这里一次性定死顺序。
    """
    for value in values:
        number = _as_float(value)
        if number is not None:
            return number
    return 0.0


# ---------------------------- 单条结果 ----------------------------

class RetrievalResult(dict):
    """单条检索命中（dict 子类，向后兼容所有旧字段）。

    规范字段
    --------
    id / chunk_id : str
        切片 id，两者恒等。``chunk_id`` 是规范名，``id`` 留给旧代码。
    text : str
    metadata : dict
    kb_id : str
    relevance : float
        归一化相关性，越大越相关。唯一判分字段。
    score : float
        ``relevance`` 的别名，恒等。
    distance : float | None
        原始余弦距离，越小越近；非向量命中为 None。
    similarity : float | None
        ``1 - distance``，兼容字段；无法推算时为 None（旧代码假定 0，读取请用 ``score_of``）。
    evidence_type : str
        ``text`` / ``graph`` / ``multimodal`` / ``parent`` / ``web``。
    scores : dict
        ``{cosine, rerank, bm25, fusion}``，各通道原始分，用于解释，不用于卡阈值。
    """

    def __init__(
        self,
        *,
        id: str = "",
        text: str = "",
        metadata: dict | None = None,
        kb_id: str = "",
        relevance: float = 0.0,
        distance: float | None = None,
        similarity: float | None = None,
        evidence_type: str = EVIDENCE_TEXT,
        scores: dict | None = None,
        **legacy: Any,
    ) -> None:
        value = float(relevance)
        dist = _as_float(distance)
        sim = _as_float(similarity)
        if sim is None and dist is not None:
            sim = max(0.0, min(1.0, 1.0 - dist))
        # 旧代码普遍写 float(hit.get("similarity", 0.0))，若键存在却是 None 会抛 TypeError。
        # BM25 独占命中本来就没有相似度，这里统一落 0.0，保持历史行为。
        if sim is None:
            sim = 0.0
        meta = dict(metadata or {})
        if evidence_type != EVIDENCE_TEXT:
            # 旧链路有两种 evidence 位置，统一在顶层，同时保留 metadata 里的副本兼容
            meta.setdefault("evidence", evidence_type)
        row: dict[str, Any] = {
            "id": str(id),
            "chunk_id": str(id),
            "text": str(text),
            "metadata": meta,
            "kb_id": str(kb_id or meta.get("kb_id") or ""),
            "relevance": value,
            "score": value,
            "distance": dist,
            "similarity": sim,
            "evidence_type": evidence_type,
            "scores": {
                "cosine": None,
                "rerank": None,
                "bm25": None,
                "fusion": None,
                **(scores or {}),
            },
        }
        # 旧字段（bm25 / rerank_score / rerank_raw / fusion_score / evidence / ...）原样保留
        for key, item in legacy.items():
            if item is not None:
                row[key] = item
        row.setdefault("evidence", evidence_type)
        super().__init__(row)

    @classmethod
    def from_hit(
        cls,
        hit: dict,
        *,
        evidence_type: str | None = None,
        kb_id: str | None = None,
    ) -> "RetrievalResult":
        """从任意历史 hit 形态归一化；已是 RetrievalResult 则原样返回（幂等）。"""
        if isinstance(hit, cls):
            return hit
        raw = hit if isinstance(hit, dict) else {}
        meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
        meta = dict(meta or {})
        chunk_id = str(raw.get("id") or raw.get("chunk_id") or raw.get("no") or "")

        # 证据类型：显式 > 顶层 evidence > metadata.evidence > 默认 text
        etype = str(
            evidence_type
            or raw.get("evidence_type")
            or raw.get("evidence")
            or meta.get("evidence")
            or EVIDENCE_TEXT
        )
        if etype not in EVIDENCE_TYPES:
            etype = EVIDENCE_TEXT
        if raw.get("modality") and "modality" not in meta:
            meta["modality"] = raw["modality"]

        # Swarm 等扁平结构：source/page/section 没进 metadata，补回去
        for key in ("source", "page", "section", "modality", "doc_type", "document_id",
                    "ocr_score"):
            if key not in meta and raw.get(key) is not None:
                meta[key] = raw[key]

        distance = _as_float(raw.get("distance"))
        cosine = _as_float(raw.get("similarity"))
        if cosine is None and distance is not None:
            cosine = max(0.0, min(1.0, 1.0 - distance))
        rerank = _as_float(raw.get("rerank_score"))
        bm25 = _as_float(raw.get("bm25"))
        fusion = _as_float(raw.get("fusion_score"))

        # 唯一判分来源：显式 relevance > score > rerank > cosine > bm25 > 0
        # 顺序固定，且只在「字段不存在」时回退，score=0 不会被误当成缺失。
        relevance = _first_float(
            raw.get("relevance"), raw.get("score"), rerank, cosine, bm25, 0.0
        )

        legacy: dict[str, Any] = {}
        for key in ("rerank_raw", "rerank_score", "bm25", "fusion_score", "evidence"):
            if key in raw and raw[key] is not None:
                legacy[key] = raw[key]
        for key, value in raw.items():
            if key not in {
                "id", "chunk_id", "text", "metadata", "kb_id", "score", "relevance",
                "distance", "similarity", "evidence", "evidence_type", "scores",
            } and key not in legacy:
                legacy[key] = value

        return cls(
            id=chunk_id,
            text=str(raw.get("text") or ""),
            metadata=meta,
            kb_id=str(kb_id or raw.get("kb_id") or meta.get("kb_id") or ""),
            relevance=relevance,
            distance=distance,
            similarity=cosine,
            evidence_type=etype,
            scores={
                "cosine": cosine, "rerank": rerank,
                "bm25": bm25, "fusion": fusion,
            },
            **legacy,
        )

    @property
    def source(self) -> str:
        return str((self.get("metadata") or {}).get("source") or "")

    @property
    def page(self) -> int:
        return int((self.get("metadata") or {}).get("page") or 0)

    @property
    def section(self) -> str:
        return str((self.get("metadata") or {}).get("section") or "")

    @property
    def document_id(self) -> str:
        return str((self.get("metadata") or {}).get("document_id") or "")


def parse_hits(hits: Iterable[dict] | None, *, evidence_type: str | None = None) -> list[RetrievalResult]:
    """把任意历史命中列表归一化为 ``list[RetrievalResult]``（幂等）。"""
    return [RetrievalResult.from_hit(hit, evidence_type=evidence_type) for hit in (hits or [])]


def score_of(hit: dict | None) -> float:
    """唯一的 relevance 读取器：修掉 ``score or similarity`` 两种顺序的坑。"""
    if not isinstance(hit, dict):
        return 0.0
    for key in ("relevance", "score", "rerank_score", "similarity"):
        value = _as_float(hit.get(key))
        if value is not None:
            return value
    value = _as_float(hit.get("bm25"))
    return value if value is not None else 0.0


def distance_of(hit: dict | None) -> float | None:
    """读取原始距离。注意它越小越近，绝不能与 relevance 阈值混用。"""
    return _as_float(hit.get("distance")) if isinstance(hit, dict) else None


# ---------------------------- 整体响应 ----------------------------

class RetrievalResponse(dict):
    """一次检索的整体返回（dict 子类，旧键全保留）。

    ``status`` 取 ``STATUSES`` 之一；``results`` 是规范命中列表，
    ``hits`` 指向同一个列表，老代码读 ``hits`` 不受影响。
    """

    def __init__(
        self,
        results: Iterable[RetrievalResult] | None,
        *,
        status: str = STATUS_OK,
        source: str = "",
        **fields: Any,
    ) -> None:
        rows = list(results or [])
        row: dict[str, Any] = {
            "status": status if status in STATUSES else STATUS_OK,
            "results": rows,
            "hits": rows,  # 兼容别名，同一对象
            "source": source,
            "skipped": status == STATUS_SKIPPED,
            "low_confidence": status == STATUS_LOW_CONFIDENCE,
        }
        row.update(fields)
        super().__init__(row)

    # dict 子类不自动暴露键为属性；显式给出常用字段，两种写法都能用
    @property
    def status(self) -> str:
        return str(self.get("status") or STATUS_OK)

    @property
    def results(self) -> list[RetrievalResult]:
        return list(self.get("results") or [])

    @property
    def source(self) -> str:
        return str(self.get("source") or "")

    @property
    def ok(self) -> bool:
        return self["status"] == STATUS_OK and bool(self["results"])


def infer_status(
    results: list[RetrievalResult] | None = None,
    *,
    status: str = "",
    skipped: bool = False,
    low_confidence: bool = False,
    stop: str = "",
    verdict_label: str = "",
    message: str = "",
    error: str = "",
    default: str = STATUS_OK,
) -> str:
    """把 5 种历史「跳过」表示收敛为一个 status。优先级从强到弱。

    生产者若已显式给出 ``status``，直接采信（避免再从文案猜）；否则按
    error → skipped → low_confidence → message 文案 → 空命中 的顺序推断。
    """
    if status in STATUSES:
        return status
    if error or default == STATUS_ERROR:
        return STATUS_ERROR
    if skipped or stop == "skip":
        return STATUS_SKIPPED
    if low_confidence or stop in {"no_kb", "no_progress", "rounds"} and not results:
        return STATUS_LOW_CONFIDENCE if low_confidence else STATUS_NO_HIT
    # advanced_rag.assess() 的 verdict 用 incorrect 表示「召回不合格」
    if verdict_label in {"incorrect", "skipped"} and not results:
        return STATUS_NO_HIT
    text = str(message or "")
    if any(mark in text for mark in _SKIP_MARKERS):
        return STATUS_SKIPPED
    if any(mark in text for mark in _LOW_CONF_MARKERS):
        return STATUS_LOW_CONFIDENCE
    if not results:
        return STATUS_NO_HIT if default == STATUS_OK else default
    return STATUS_OK


def _extract_hits(payload: dict) -> list[dict]:
    """从四种链路的整体返回里取出原始命中列表。"""
    for key in ("results", "hits", "evidence"):
        value = payload.get(key)
        if isinstance(value, list):
            return value
    data = payload.get("data")
    if isinstance(data, dict) and isinstance(data.get("hits"), list):
        return data["hits"]
    return []


def parse_result(payload: Any, *, source: str = "", default_status: str = STATUS_OK) -> RetrievalResponse:
    """统一结果解析器：RAG / Advanced RAG / Agent / Swarm / 裸命中列表通用。

    已经解析过的 ``RetrievalResponse`` 原样返回，可安全重复调用。
    """
    if isinstance(payload, RetrievalResponse):
        return payload

    if isinstance(payload, (list, tuple)):
        rows = parse_hits(payload)
        return RetrievalResponse(
            rows,
            status=infer_status(rows, default=default_status),
            source=source or "hits",
        )
    if not isinstance(payload, dict):
        return RetrievalResponse(
            [], status=STATUS_ERROR, source=source or "unknown", error=str(payload)
        )

    raw = _extract_hits(payload)
    results = parse_hits(raw)
    status = infer_status(
        results,
        status=str(payload.get("status") or ""),
        skipped=bool(payload.get("skipped")),
        low_confidence=bool(payload.get("low_confidence")),
        stop=str(payload.get("stop") or ""),
        message=str(payload.get("message") or ""),
        error=str(payload.get("error") or ""),
        default=default_status,
    )

    fields = {
        key: payload[key]
        for key in (
            "mode", "plan", "intent", "trace", "verdict", "queries",
            "elapsed_ms", "message", "answer", "sources", "intention",
            "retrieval_query", "rewrite_method", "confidence", "scores",
            "messages", "evidence", "rounds", "winner", "ranking", "ballots",
            "data", "content", "ok", "reflection",
        )
        if key in payload
    }
    if not source:
        source = _detect_source(payload)
    return RetrievalResponse(results, status=status, source=source, **fields)


def _detect_source(payload: dict) -> str:
    if "plan" in payload and "trace" in payload:
        return "advanced"
    if "answer" in payload and "sources" in payload and "steps" in payload:
        return "agent"
    if "evidence" in payload and "messages" in payload:
        return "swarm"
    if "messages" in payload and "sources" in payload and "hits" in payload:
        return "rag"
    if "message" in payload and "sources" in payload and "hits" in payload:
        return "rag"
    if "answer" in payload and "sources" in payload:
        return "rag"
    if "ok" in payload and "content" in payload:
        return "agent"
    return "hits"


class RetrievalParser:
    """解析器门面：所有检索模式共用这一个入口。"""

    parse = staticmethod(parse_result)
    hits = staticmethod(parse_hits)
    score = staticmethod(score_of)
    distance = staticmethod(distance_of)
    status = staticmethod(infer_status)


__all__ = [
    "STATUS_OK", "STATUS_SKIPPED", "STATUS_LOW_CONFIDENCE", "STATUS_NO_HIT",
    "STATUS_ERROR", "STATUSES", "STATUS_LABEL",
    "EVIDENCE_TEXT", "EVIDENCE_GRAPH", "EVIDENCE_MULTIMODAL", "EVIDENCE_PARENT",
    "EVIDENCE_WEB", "EVIDENCE_TYPES",
    "RetrievalResult", "RetrievalResponse", "RetrievalParser",
    "parse_hits", "parse_result", "score_of", "distance_of", "infer_status",
]
