"""向量存储：索引带指纹版本，换模型或改切片参数不会被旧向量污染。

多知识库：共用一个 Chroma 客户端，集合名带库前缀
（默认库沿用 myrag_knowledge_<fp>，与旧版索引兼容）。
删除某个库时只需删掉它的集合与上传目录，不会碰到 Windows 上
被 sqlite 占用的数据库文件。

**后端抽象**：`VectorBackend` 定义了迁移到 pgvector / Milvus 时需要的接口契约。
当前只实现 `ChromaBackend`；`PgVectorBackend` 是显式的占位实现，
配成 `VECTOR_BACKEND=pgvector` 会给出明确报错而不是静默降级 ——
这样「换向量库」是一个有边界的工作，而不是散落在各处的隐式假设。
`get_backend()` 目前只用于健康检查（`info()`），真正的读写一律走下面模块级函数。

**写入必须显式 kb_id**：所有会改动向量的函数（add_chunks / delete_* / reset /
purge）在缺少 kb_id 时直接抛错，绝不回落到「当前库」。读取函数（search_* /
all_chunks / count）才允许回落到当前库 —— 那是用户正在看的库，属 UX 默认值，
且第一阶段已把它收敛到请求级 contextvar（并发安全），与写入的全局可变状态是两回事。
"""

import hashlib
import threading
from datetime import datetime

# 必须先 import config，让 HF_ENDPOINT 等环境变量在 sentence-transformers 之前生效
from src.config import (
    CHROMA_DIR,
    DEFAULT_KB_ID,
    EMBEDDING_MODEL,
    CHUNK_SIZE,
    CHUNK_OVERLAP,
    MIN_SIMILARITY,
    OCR_ENABLED,
    OCR_DPI,
    OCR_MIN_SCORE,
    OCR_LAYOUT,
    PDF_TABLE_ENABLED,
    PDF_FIGURE_OCR,
    VISION_ENABLED,
    VISION_MODEL,
    PGVECTOR_TABLE,
    QUERY_INSTRUCTION,
    VECTOR_BACKEND,
)

from src import kb

import chromadb
from langchain_chroma import Chroma
from langchain_core.embeddings import Embeddings

_BATCH_SIZE = 256

# 切片逻辑本身的版本号：切法改了要一起换指纹，否则旧片段照样被当成有效索引
# 4：结构化解析（标题层级 / 表格 / 图片理解）+ 多切片策略
# 5：表格按行切时重复表头；新增 CSV / Excel 表格文件解析
# 6：索引指纹纳入解析配置（OCR / PDF 表格 / Vision），指纹格式改为 key=value 排序拼接
_CHUNKER_VERSION = "6"

_client = None
_client_lock = threading.RLock()
_collections: dict[str, object] = {}

# Embedding 单例：全项目唯一的模型实例。
# 用双重检查锁而非裸 if —— 首次检索可能由多个并发请求同时触发，
# 无锁时每个线程都会各加载一份 100MB 模型，内存直接翻倍甚至 OOM。
_model = None
_model_lock = threading.Lock()

# 每次写入/删除都自增，供 BM25 之类的外部缓存判断是否需要重建
_revision = 0


def index_revision() -> int:
    return _revision


def bump_revision() -> None:
    global _revision
    _revision += 1


class EmbeddingError(RuntimeError):
    """嵌入模型无法加载（多半是首次下载失败或网络受限）。"""


class VectorBackendError(RuntimeError):
    """向量后端不可用，或配置了尚未实现的后端。"""


def index_fingerprint_fields() -> dict[str, str]:
    """指纹的全部输入项，单独暴露给备份清单 / 诊断界面比对。

    凡是「改了就会让同一份原文的切片内容或向量不一样」的配置都必须在这里。
    只影响检索期行为的参数（TOP_K / MIN_SIMILARITY / RERANK_* 等）不入库，不加入。

    注意 QUERY_INSTRUCTION 只在查询侧拼到 query 上、不进文档向量，故不纳入。
    OCR_DPI / OCR_LAYOUT / OCR_MIN_SCORE 决定 OCR 出来的文字内容；
    PDF_TABLE_ENABLED / PDF_FIGURE_OCR 决定表格与插图是否进入文本；
    VISION_MODEL 决定图片描述文本——三者都直接改变入库文本，必须纳入。
    """
    from src.chunker import current_strategy

    # 解析开关只在启用时才影响文本；关闭时把模型名折成 off，避免关掉后
    # 仅仅改了残留的 VISION_MODEL 配置就无谓地让全部索引失效。
    vision = f"{VISION_ENABLED}:{VISION_MODEL}" if VISION_ENABLED else "off"
    ocr = (
        f"{OCR_ENABLED}:{OCR_DPI}:{OCR_MIN_SCORE}:{OCR_LAYOUT}"
        if OCR_ENABLED else "off"
    )
    return {
        "embedding": EMBEDDING_MODEL,
        "chunk_size": str(CHUNK_SIZE),
        "chunk_overlap": str(CHUNK_OVERLAP),
        "strategy": str(current_strategy()),
        "pdf_table": "on" if PDF_TABLE_ENABLED else "off",
        "pdf_figure_ocr": "on" if PDF_FIGURE_OCR else "off",
        "ocr": ocr,
        "vision": vision,
        "chunker_version": _CHUNKER_VERSION,
    }


def index_fingerprint() -> str:
    """索引指纹：模型 / 切片 / 解析配置变了，指纹就变，旧索引自然失效。

    输入项见 `index_fingerprint_fields()`（有序拼接，保证同配置恒定）。
    """
    fields = index_fingerprint_fields()
    raw = "|".join(f"{key}={fields[key]}" for key in sorted(fields))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]


def kb_prefix(kb_id: str) -> str:
    """某个库的集合名前缀。默认库沿用旧名，保证已有索引不用重建。

    kb_id 必填：集合名是数据隔离的根，隐式取「当前库」会让后台任务在
    并发时把 A 库的片段写进 B 库的集合（第一阶段治理的核心教训）。
    """
    resolved = str(kb_id or "").strip()
    if not resolved:
        raise ValueError("kb_prefix 必须显式指定 kb_id")
    if resolved == DEFAULT_KB_ID:
        return "myrag_knowledge"
    return f"myrag_{resolved}"


def collection_name(kb_id: str) -> str:
    return f"{kb_prefix(kb_id)}_{index_fingerprint()}"


def get_client():
    global _client
    if VECTOR_BACKEND != "chroma":
        raise VectorBackendError(
            f"VECTOR_BACKEND={VECTOR_BACKEND} 尚未实现。\n"
            "当前版本只带 Chroma 后端；接口已按 VectorBackend 抽象，"
            "pgvector 后端需要在 src/vector_store.py 里补齐 PgVectorBackend 的四个方法。"
        )
    if _client is None:
        # 首次打开页面会并发请求多个接口，这里必须串行初始化，否则 chromadb 内部会互相拆台报错
        with _client_lock:
            if _client is None:
                CHROMA_DIR.mkdir(parents=True, exist_ok=True)
                _client = chromadb.PersistentClient(path=str(CHROMA_DIR))
    return _client


def get_collection(kb_id: str, write: bool = False) -> Chroma:
    """取某个库的 LangChain Chroma 向量库实例。kb_id 必填 —— 集合归属不允许隐式猜测。

    **多租户隔离的存储层闸门**：集合名由 kb_id 派生，所以只要在这里校验一次，
    任何调用方（界面 / HTTP / CLI / Agent 工具 / 脚本）都无法拿到未授权库的句柄。
    读操作要求 read 权限，写操作还要 write 权限。

    返回的 `langchain_chroma.Chroma` 同时是 LangChain `VectorStore`（可 as_retriever、
    similarity_search、add_texts、get、delete），底层仍复用同一个 chromadb 客户端与
    既有持久化目录，旧索引无需迁移即可继续使用。

    读取方若手里没有明确 kb_id，应自己调 `kb.active_kb_id()` 解析当前库再传入；
    写入方必须一路显式透传，不许把「当前库」当作隐式写入目标。
    """
    from src import access

    resolved = str(kb_id or "").strip()
    if not resolved:
        raise ValueError("get_collection 必须显式指定 kb_id，不能回落到当前库")
    if write:
        access.assert_write(resolved)
    else:
        access.assert_read(resolved)

    name = collection_name(resolved)
    if name not in _collections:
        with _client_lock:
            if name not in _collections:
                _collections[name] = Chroma(
                    client=get_client(),
                    collection_name=name,
                    embedding_function=_chroma_embeddings(),
                    collection_metadata={"hnsw:space": "cosine"},
                )
    return _collections[name]


def get_embedding_model():
    """全项目唯一的嵌入模型实例（LangChain HuggingFaceEmbeddings，延迟加载 + 双重检查锁）。

    双重检查：外层 if 让热路径无锁；内层 if 防止两个线程同时通过外层后
    各加载一份。模型加载要十几秒，重复加载既慢又吃内存。
    返回对象遵循 LangChain `Embeddings` 接口：embed_documents / embed_query。
    """
    global _model
    if _model is None:
        with _model_lock:
            if _model is None:
                # 延迟导入：导入 langchain_huggingface 会连带加载 torch，光导入就要 10 秒左右。
                # 放在这里，界面首次渲染不用等它，真正要检索时才加载。
                from langchain_huggingface import HuggingFaceEmbeddings

                try:
                    _model = HuggingFaceEmbeddings(
                        model_name=EMBEDDING_MODEL,
                        encode_kwargs={
                            "normalize_embeddings": True,
                            "batch_size": 32,
                        },
                        show_progress=False,
                    )
                except Exception as exc:
                    raise EmbeddingError(
                        f"加载嵌入模型失败：{EMBEDDING_MODEL}\n\n"
                        f"原始错误：{type(exc).__name__}: {exc}\n\n"
                        "排查方向：\n"
                        "1. 首次运行需要联网下载模型（约 100MB）；\n"
                        "2. 国内网络可在 .env 里设置 HF_ENDPOINT=https://hf-mirror.com；\n"
                        "3. 若模型已下载过，可设置 HF_HUB_OFFLINE=1 跳过联网校验。"
                    ) from exc
    return _model


def reset_embedding_model() -> None:
    """丢弃模型单例。仅用于备份恢复 / 测试切换模型后重新加载。"""
    global _model
    with _model_lock:
        _model = None


def embed_texts(texts: list[str]) -> list[list[float]]:
    """文档向量：走 LangChain Embeddings.embed_documents（已归一化）。"""
    return get_embedding_model().embed_documents(list(texts))


# bge 中文模型官方建议：查询加指令前缀、文档不加，检索效果更好
_BGE_ZH_INSTRUCTION = "为这个句子生成表示以用于检索相关文章："


def query_prefix() -> str:
    if QUERY_INSTRUCTION:
        return QUERY_INSTRUCTION
    name = EMBEDDING_MODEL.lower()
    if name.startswith("baai/bge") and ("zh" in name or "m3" in name):
        return _BGE_ZH_INSTRUCTION
    return ""


def embed_query(query: str) -> list[list[float]]:
    """查询向量：查询侧拼上 bge 指令前缀后再交给 LangChain Embeddings.embed_query。"""
    return [get_embedding_model().embed_query(query_prefix() + str(query))]


class _QueryInstructionEmbeddings(Embeddings):
    """交给 langchain_chroma.Chroma 的 Embeddings 适配器。

    文档侧原样编码；查询侧自动加 bge 指令前缀 —— 这样 Chroma 的
    `similarity_search_with_score(query, ...)` / `as_retriever()` 不用调用方操心前缀。
    """

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return get_embedding_model().embed_documents(list(texts))

    def embed_query(self, text: str) -> list[float]:
        return get_embedding_model().embed_query(query_prefix() + str(text))


def _chroma_embeddings() -> Embeddings:
    return _QueryInstructionEmbeddings()


def _date_int(value) -> int | None:
    """把 YYYY-MM-DD / date / datetime 统一成 8 位整数，供 Chroma 范围过滤。

    Chroma 的 $gte/$lte 只接受数字，字符串日期会被直接拒绝，
    所以元数据里同时存一份 indexed_ts（如 20261116）。
    """
    if value is None or value == "":
        return None
    text = str(getattr(value, "isoformat", lambda: value)())[:10]
    digits = text.replace("-", "").replace("/", "")
    return int(digits) if digits.isdigit() else None


def build_where(
    document_ids: list[str] | None = None,
    filters: dict | None = None,
) -> dict | None:
    """把检索范围条件翻译成 Chroma 的 where 语法。

    filters 支持：
      doc_types: ["pdf", "word", "text", "sheet", "image"]
      date_from / date_to: "YYYY-MM-DD"（含边界）
    """
    filters = filters or {}
    clauses: list[dict] = []

    if document_ids:
        clauses.append({"document_id": {"$in": list(document_ids)}})

    doc_types = [x for x in (filters.get("doc_types") or []) if x]
    if doc_types:
        clauses.append({"doc_type": {"$in": doc_types}})

    date_from = _date_int(filters.get("date_from"))
    if date_from is not None:
        clauses.append({"indexed_ts": {"$gte": date_from}})

    date_to = _date_int(filters.get("date_to"))
    if date_to is not None:
        clauses.append({"indexed_ts": {"$lte": date_to}})

    if not clauses:
        return None
    if len(clauses) == 1:
        return clauses[0]
    return {"$and": clauses}


def add_chunks(
    chunks: list[dict],
    document_id: str,
    filename: str,
    metadata: dict | None = None,
    kb_id: str = "",
) -> int:
    """写入片段。kb_id 必填 —— 向量写入不允许隐式落到「当前库」。"""
    if not chunks:
        return 0
    if not str(kb_id or "").strip():
        raise ValueError("add_chunks 必须显式指定 kb_id")

    collection = get_collection(kb_id=kb_id, write=True)
    texts = [chunk["text"] for chunk in chunks]
    base = metadata or {}

    ids = [f"{document_id}_{i}" for i in range(len(chunks))]
    metadatas = [
        {
            "document_id": document_id,
            "source": filename,
            "chunk_index": i,
            "page": int(chunk.get("page", 0) or 0),
            "section": str(chunk.get("section", "") or "")[:120],
            "section_path": str(chunk.get("section_path", "") or "")[:200],
            "modality": str(chunk.get("modality") or base.get("modality") or "text"),
            "doc_type": str(base.get("doc_type") or "text"),
            "indexed_at": str(base.get("indexed_at") or ""),
            "indexed_ts": _date_int(base.get("indexed_at")) or 0,
        }
        for i, chunk in enumerate(chunks)
    ]

    # 分批写入（LangChain Chroma.add_texts 会用绑定的 Embeddings 自动向量化并 upsert）
    for start in range(0, len(texts), _BATCH_SIZE):
        end = start + _BATCH_SIZE
        collection.add_texts(
            texts=texts[start:end],
            metadatas=metadatas[start:end],
            ids=ids[start:end],
        )

    bump_revision()
    return len(texts)


def search_vectors(
    query: str,
    n_results: int = 8,
    document_ids: list[str] | None = None,
    filters: dict | None = None,
    kb_id: str | None = None,
) -> list[dict]:
    """向量召回（LangChain Chroma.similarity_search_with_score），不做阈值过滤，供混合检索融合使用。

    读取方允许 kb_id 为空回落当前库（请求级 contextvar 已隔离并发）。
    """
    collection = get_collection(kb_id or kb.active_kb_id())
    total = _collection_count(collection)
    if total == 0:
        return []

    pairs = collection.similarity_search_with_score(
        query,
        k=min(n_results, total),
        filter=build_where(document_ids, filters),
    )

    hits = []
    for document, distance in pairs:
        dist = float(distance)
        hits.append(
            {
                "id": str(getattr(document, "id", "") or ""),
                "text": document.page_content,
                "metadata": dict(document.metadata or {}),
                "distance": dist,
                # 集合空间是 cosine，Chroma 返回余弦距离，转成相似度
                "similarity": 1.0 - dist,
            }
        )
    return hits


def search_chunks(
    query: str,
    top_k: int = 4,
    min_similarity: float = MIN_SIMILARITY,
    document_ids: list[str] | None = None,
    filters: dict | None = None,
    kb_id: str | None = None,
) -> list[dict]:
    """纯向量检索 + 阈值过滤（混合检索关闭时使用，也用于评估脚本对比）。"""
    hits = search_vectors(
        query,
        n_results=top_k,
        document_ids=document_ids,
        filters=filters,
        kb_id=kb_id,
    )
    hits = [hit for hit in hits if hit["similarity"] >= min_similarity]
    hits.sort(key=lambda item: item["similarity"], reverse=True)
    return hits


def all_chunks(
    document_ids: list[str] | None = None,
    filters: dict | None = None,
    kb_id: str | None = None,
) -> list[dict]:
    """取出全部片段，用于构建 BM25 索引。"""
    collection = get_collection(kb_id or kb.active_kb_id())
    result = collection.get(
        where=build_where(document_ids, filters),
        include=["documents", "metadatas"],
    )
    return [
        {"id": chunk_id, "text": text, "metadata": metadata}
        for chunk_id, text, metadata in zip(
            result["ids"], result["documents"], result["metadatas"]
        )
    ]


def _collection_count(collection: Chroma) -> int:
    """集合里的片段数。LangChain Chroma 没暴露 count()，走它包着的底层 collection。"""
    try:
        return int(collection._collection.count())
    except Exception:
        try:
            return len(collection.get(include=[])["ids"])
        except Exception:
            return 0


def count_chunks(kb_id: str | None = None) -> int:
    try:
        return _collection_count(get_collection(kb_id or kb.active_kb_id()))
    except Exception:
        return 0


def _collection_names() -> list[str]:
    names = []
    try:
        for item in get_client().list_collections():
            name = item if isinstance(item, str) else getattr(item, "name", None)
            if name:
                names.append(name)
    except Exception:
        pass
    return names


def _kb_collection_names(kb_id: str) -> list[str]:
    """指定库名下的全部集合（含其它指纹留下的历史集合）。kb_id 必填。"""
    prefix = f"{kb_prefix(kb_id)}_"
    return [name for name in _collection_names() if name.startswith(prefix)]


def get_collection_for_name(name: str) -> Chroma:
    """按集合名取 LangChain Chroma 句柄（用于清理历史指纹集合），不做 kb 鉴权。"""
    if name not in _collections:
        with _client_lock:
            if name not in _collections:
                _collections[name] = Chroma(
                    client=get_client(),
                    collection_name=name,
                    embedding_function=None,
                    create_collection_if_not_exists=False,
                )
    return _collections[name]


def delete_document_vectors(document_id: str, kb_id: str = "") -> None:
    """只清理指定库的历史集合，避免误删别的库里同哈希的文档。kb_id 必填。"""
    from src import access

    target = str(kb_id or "").strip()
    if not target:
        raise ValueError("delete_document_vectors 必须显式指定 kb_id")
    access.assert_write(target)
    for name in _kb_collection_names(target):
        try:
            get_collection_for_name(name).delete(where={"document_id": document_id})
        except Exception:
            continue
    bump_revision()


def delete_chunks(chunk_ids: list[str], kb_id: str = "") -> None:
    """按片段 id 删除（清理孤立片段用）。kb_id 必填。"""
    if not chunk_ids:
        return
    if not str(kb_id or "").strip():
        raise ValueError("delete_chunks 必须显式指定 kb_id")
    try:
        get_collection(kb_id, write=True).delete(ids=list(chunk_ids))
    except Exception:
        return
    bump_revision()


def reset_collection(kb_id: str = "") -> None:
    """重建索引用：删掉指定库、当前指纹对应的集合。kb_id 必填。"""
    from src import access

    target = str(kb_id or "").strip()
    if not target:
        raise ValueError("reset_collection 必须显式指定 kb_id")
    access.assert_write(target)
    name = collection_name(target)
    try:
        get_client().delete_collection(name)
    except Exception:
        pass
    _collections.pop(name, None)
    bump_revision()


def purge_stale_collections(kb_id: str = "") -> int:
    """删除指定库其它指纹下的历史集合。重建完成后调用。kb_id 必填。"""
    target = str(kb_id or "").strip()
    if not target:
        raise ValueError("purge_stale_collections 必须显式指定 kb_id")
    removed = 0
    current = collection_name(target)
    for name in _kb_collection_names(target):
        if name == current:
            continue
        try:
            get_client().delete_collection(name)
            _collections.pop(name, None)
            removed += 1
        except Exception:
            continue
    return removed


def delete_kb_collections(kb_id: str) -> int:
    """删除某个知识库的全部集合（删除库时调用）。"""
    removed = 0
    for name in _kb_collection_names(kb_id):
        try:
            get_client().delete_collection(name)
            _collections.pop(name, None)
            removed += 1
        except Exception:
            continue
    bump_revision()
    return removed


def drop_kb_cache(kb_id: str) -> None:
    """删库后清掉内存里的集合引用。"""
    prefix = f"{kb_prefix(kb_id)}_"
    for name in [n for n in _collections if n.startswith(prefix)]:
        _collections.pop(name, None)


def drop_all_cache() -> int:
    """清空全部集合引用。备份恢复后用：磁盘文件已被整目录替换，
    内存里留着的旧句柄可能指向被换掉的文件，必须全部丢弃重新打开。

    返回清掉的集合数，方便日志核对。
    """
    import gc

    global _client
    count = len(_collections)
    _collections.clear()
    # Chroma 客户端持有目录级连接 + HNSW 的 C++ 内存映射向量文件
    # （data_level0.bin）。必须显式 close() 再置 None：只丢引用在 Windows 上
    # 不会释放 mmap，随后移动/删除文件会报 WinError 1224/32。
    if _client is not None:
        try:
            close = getattr(_client, "close", None)
            if callable(close):
                close()
        except Exception:
            pass
    _client = None
    gc.collect()
    return count


# ---------------------------- 后端抽象 ----------------------------


class VectorBackend:
    """后端元信息接口。换库时给出自己的 `info()` 即可。

    读写能力不再放在后端类里：全项目只有 `backend_info()` 通过 `get_backend()`
    取 `info()` 做健康检查，真正的读写一律走模块级函数（add_chunks /
    search_vectors / delete_document_vectors ...），它们天然带显式 kb_id。
    曾经这里有一组 upsert/query/all/delete/count 转发方法，但没有任何调用方，
    只会让人误以为存在「第二套写入入口」，已删除。迁移到 pgvector 时，
    应在模块级函数里按 VECTOR_BACKEND 分流，而不是复活这些转发壳。
    """

    name = "base"

    def info(self) -> dict:
        return {"backend": self.name, "ready": True, "detail": ""}


class ChromaBackend(VectorBackend):
    """当前实现：嵌入式 Chroma，本地目录持久化。仅提供健康状态。"""

    name = "chroma"

    def info(self) -> dict:
        return {
            "backend": "chroma",
            "ready": True,
            "path": str(CHROMA_DIR),
            "collections": len(_collection_names()),
            "detail": "嵌入式持久化，无需独立服务",
        }


class PgVectorBackend(VectorBackend):
    """占位实现：给出明确报错，实现留给后续版本。

    刻意不「假装能用」：如果只写个空类然后让上层静默回落，
    部署方会以为自己在用 PostgreSQL，实际还在写本地 chroma 目录。
    """

    name = "pgvector"

    def __init__(self) -> None:
        raise VectorBackendError(
            "pgvector 后端尚未实现（预留接口）。请使用 VECTOR_BACKEND=chroma，"
            "或参考 ChromaBackend 补齐 PgVectorBackend。"
        )


_BACKENDS = {"chroma": ChromaBackend, "pgvector": PgVectorBackend}
_BACKEND_INSTANCE: VectorBackend | None = None


def get_backend() -> VectorBackend:
    global _BACKEND_INSTANCE
    if _BACKEND_INSTANCE is None:
        factory = _BACKENDS.get(VECTOR_BACKEND)
        if factory is None:
            raise VectorBackendError(
                f"未知向量后端 {VECTOR_BACKEND}，可选：{', '.join(_BACKENDS)}"
            )
        _BACKEND_INSTANCE = factory()
    return _BACKEND_INSTANCE


def backend_info() -> dict:
    """给健康检查与管理后台用的后端状态，失败也不抛。"""
    try:
        return get_backend().info()
    except Exception as exc:
        return {
            "backend": VECTOR_BACKEND,
            "ready": False,
            "detail": str(exc)[:300],
            "pgvector_table": PGVECTOR_TABLE if VECTOR_BACKEND == "pgvector" else None,
        }


def export_chunks(kb_id: str | None = None) -> list[dict]:
    """导出某个库的全部片段（含向量），用于迁移到其它向量库。

    返回结构刻意与 Chroma 的 get() 对齐，迁移脚本可以直接灌进 pgvector。
    读取操作允许回落当前库。
    """
    resolved = kb_id or kb.active_kb_id()
    collection = get_collection(resolved)
    result = collection.get(include=["documents", "metadatas", "embeddings"])
    ids = result.get("ids") or []
    documents = result.get("documents") or []
    metadatas = result.get("metadatas") or []
    embeddings = result.get("embeddings")
    if embeddings is None:
        embeddings = [None] * len(ids)
    return [
        {
            "id": chunk_id,
            "document": documents[index] if index < len(documents) else "",
            "metadata": metadatas[index] if index < len(metadatas) else {},
            "embedding": embeddings[index] if index < len(embeddings) else None,
            "kb_id": resolved,
        }
        for index, chunk_id in enumerate(ids)
    ]


# ---------------------------------------------------------------------------
# 向量索引完整导入导出（跨机迁移 / 异机恢复）
# ---------------------------------------------------------------------------

INDEX_BUNDLE_FORMAT = "myrag-index-bundle-v1"


def export_index_bundle(kb_id: str) -> dict:
    """导出某个库的完整索引：元数据 + 指纹 + 全部片段（含原始向量）。

    与物理整目录备份互补：这个 JSON bundle 与后端无关，可直接灌进另一台机器
    的 Chroma 或作为将来 pgvector 的迁移输入。`kb_id` 必填，读取走访问权限。
    """
    resolved = str(kb_id or "").strip()
    if not resolved:
        raise ValueError("export_index_bundle 必须显式指定 kb_id")
    chunks = export_chunks(resolved)
    return {
        "format": INDEX_BUNDLE_FORMAT,
        "kb_id": resolved,
        "fingerprint": index_fingerprint(),
        "fingerprint_fields": index_fingerprint_fields(),
        "embedding_model": EMBEDDING_MODEL,
        "chunker_version": _CHUNKER_VERSION,
        "count": len(chunks),
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "chunks": chunks,
    }


def import_index_bundle(
    bundle: dict,
    kb_id: str | None = None,
    *,
    replace: bool = False,
    strict_fingerprint: bool = True,
) -> dict:
    """导入索引 bundle，按原始向量写回（不重新 embedding，保证异机结果一致）。

    参数：
      - kb_id：目标库，缺省用 bundle 里的库 id；写入口强制显式，不允许隐式当前库。
      - replace：先清空目标集合再写入；默认追加（同 id 会被 Chroma 覆盖）。
      - strict_fingerprint：指纹与当前代码不一致时拒绝导入 —— 换过解析配置的向量
        混进新索引会让检索结果不可复现，默认拒绝；确需迁移时显式关掉。

    返回写入统计。失败抛 ValueError / VectorBackendError，让调用方可见。
    """
    import numpy as np  # Chroma 接受 ndarray 或 list，这里统一转 float

    if not isinstance(bundle, dict):
        raise ValueError("索引 bundle 必须是 dict")
    fmt = bundle.get("format")
    if fmt != INDEX_BUNDLE_FORMAT:
        raise ValueError(f"不认识的索引格式：{fmt!r}（期望 {INDEX_BUNDLE_FORMAT}）")
    if strict_fingerprint:
        want = bundle.get("fingerprint")
        have = index_fingerprint()
        if want and want != have:
            raise ValueError(
                f"索引指纹不匹配：bundle={want}，当前={have}。"
                "解析/切片配置已变化，直接导入会得到不可复现的向量；"
                "如确需跨配置迁移，请传 strict_fingerprint=False 并重建索引。"
            )
    target = str(kb_id or bundle.get("kb_id") or "").strip()
    if not target:
        raise ValueError("import_index_bundle 必须显式指定 kb_id")

    chunks = bundle.get("chunks") or []
    if not isinstance(chunks, list):
        raise ValueError("bundle.chunks 必须是 list")
    if replace:
        reset_collection(target)

    collection = get_collection(kb_id=target, write=True)
    ids: list[str] = []
    documents: list[str] = []
    metadatas: list[dict] = []
    embeddings: list[list[float]] = []
    for index, chunk in enumerate(chunks):
        if not isinstance(chunk, dict):
            continue
        chunk_id = str(chunk.get("id") or f"imported_{index}")
        embedding = chunk.get("embedding")
        if embedding is None:
            continue  # 没有向量无法恢复，跳过而不是写一条空向量污染检索
        try:
            vec = np.asarray(embedding, dtype="float32").tolist()
        except (TypeError, ValueError):
            continue
        ids.append(chunk_id)
        documents.append(str(chunk.get("document") or ""))
        meta = dict(chunk.get("metadata") or {})
        meta.setdefault("kb_id", target)
        metadatas.append(meta)
        embeddings.append(vec)

    written = 0
    # LangChain Chroma 的公开写入接口（add_texts/add_documents）只接受文本、会重新算向量；
    # 索引 bundle 要保留「原始向量」，所以这里透传到底层 collection.upsert 按原向量写回。
    raw_collection = collection._collection
    for start in range(0, len(ids), _BATCH_SIZE):
        end = min(start + _BATCH_SIZE, len(ids))
        raw_collection.upsert(
            ids=ids[start:end],
            documents=documents[start:end],
            metadatas=metadatas[start:end],
            embeddings=embeddings[start:end],
        )
        written += end - start
    if written:
        bump_revision()
    return {
        "kb_id": target,
        "received": len(chunks),
        "written": written,
        "skipped": len(chunks) - written,
        "fingerprint": index_fingerprint(),
        "replace": bool(replace),
    }

