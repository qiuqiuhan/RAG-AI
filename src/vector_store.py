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
import json
import threading
from datetime import datetime

# 必须先 import config，让 HF_ENDPOINT 等环境变量在 sentence-transformers 之前生效
from src.config import (
    BASE_DIR,
    CHROMA_DIR,
    DEFAULT_KB_ID,
    EMBEDDING_MODEL,
    CHUNK_SIZE,
    CHUNK_OVERLAP,
    CHUNK_MAX_SIZE,
    CHUNK_PROFILES,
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
from src.limits import embed_slot

import chromadb
from langchain_chroma import Chroma
from langchain_core.embeddings import Embeddings

_BATCH_SIZE = 256

# 切片逻辑本身的版本号：切法改了要一起换指纹，否则旧片段照样被当成有效索引
# 4：结构化解析（标题层级 / 表格 / 图片理解）+ 多切片策略
# 5：表格按行切时重复表头；新增 CSV / Excel 表格文件解析
# 6：索引指纹纳入解析配置（OCR / PDF 表格 / Vision），指纹格式改为 key=value 排序拼接
# 7：切片层重做——新增条款/语义/代码策略、max_size 硬上限、按文档类型分档参数、
#    父子切片、片段元数据补全（parent_id / checksum / version / embedding_version ...）
_CHUNKER_VERSION = "7"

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
    from src.chunker import current_strategy, custom_sizes

    sizes = custom_sizes()

    # 解析开关只在启用时才影响文本；关闭时把模型名折成 off，避免关掉后
    # 仅仅改了残留的 VISION_MODEL 配置就无谓地让全部索引失效。
    vision = f"{VISION_ENABLED}:{VISION_MODEL}" if VISION_ENABLED else "off"
    ocr = (
        f"{OCR_ENABLED}:{OCR_DPI}:{OCR_MIN_SCORE}:{OCR_LAYOUT}"
        if OCR_ENABLED else "off"
    )
    return {
        "embedding": EMBEDDING_MODEL,
        # 用户在设置页改过就以用户为准，否则用配置文件默认值。
        # 必须反映「实际生效值」：改了长度而指纹不变，旧向量会被当成有效索引。
        "chunk_size": str(sizes["size"] or CHUNK_SIZE),
        "chunk_overlap": str(CHUNK_OVERLAP if sizes["overlap"] is None else sizes["overlap"]),
        "chunk_max_size": str(sizes["max_size"] or CHUNK_MAX_SIZE),
        # 分档参数一起进指纹：改了代码文件或表格的块长，这些文档的切片就变了，
        # 不纳入指纹会出现「列表显示索引有效、实际切片早已不一致」。
        "chunk_profiles": "|".join(
            f"{key}:{tier['size']}/{tier['overlap']}/{tier['max_size']}/{tier['strategy']}"
            for key, tier in sorted(CHUNK_PROFILES.items())
        ),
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


def _onnx_embedding_backend():
    """安装包里内置了 ONNX 版嵌入模型就用它，省掉 torch（约 700MB）。

    判定顺序：EMBEDDING_BACKEND 显式指定 → 否则「有 ONNX 文件就用 ONNX」。
    加载失败不抛错，交给调用方继续走 sentence-transformers，
    保证本机开发环境（只有 ST 模型）行为完全不变。
    """
    import os

    mode = (os.getenv("EMBEDDING_BACKEND") or "auto").strip().lower()
    if mode == "st":
        return None
    try:
        from src.onnx_models import OnnxEmbeddings, onnx_available, onnx_model_dir

        if mode != "onnx" and not onnx_available(BASE_DIR, "bge-small-zh-v1.5"):
            return None
        return OnnxEmbeddings(onnx_model_dir(BASE_DIR, "bge-small-zh-v1.5"))
    except Exception:
        if mode == "onnx":
            raise
        return None


def get_embedding_model():
    """全项目唯一的嵌入模型实例（延迟加载 + 双重检查锁）。

    优先用安装包内置的 ONNX 模型（不需要 torch）；没有则退回
    LangChain HuggingFaceEmbeddings。两者接口一致，上层无感知。

    双重检查：外层 if 让热路径无锁；内层 if 防止两个线程同时通过外层后
    各加载一份。模型加载要十几秒，重复加载既慢又吃内存。
    """
    global _model
    if _model is None:
        with _model_lock:
            if _model is None:
                onnx_model = _onnx_embedding_backend()
                if onnx_model is not None:
                    _model = onnx_model
                else:
                    # 延迟导入：导入 langchain_huggingface 会连带加载 torch，光导入就要 10 秒左右。
                    # 放在这里，界面首次渲染不用等它，真正要检索时才加载。
                    try:
                        from langchain_huggingface import HuggingFaceEmbeddings
                    except ImportError as exc:
                        raise EmbeddingError(
                            "嵌入模型不可用：安装包里的 ONNX 模型没加载成功，"
                            "而本机也没有安装 sentence-transformers。\n\n"
                            "请重新安装 MyRAG，或检查 models\\onnx 目录是否完整。"
                        ) from exc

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
      doc_types: ["pdf", "word", "ppt", "text", "sheet", "image"]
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


def embedding_version() -> str:
    """嵌入向量的「模型 + 索引配置」版本。

    只写模型名不够：同一个模型换了切片参数，向量虽然同维却不同源。
    带指纹才能判断「这条向量是哪套配置算出来的」。
    """
    return f"{EMBEDDING_MODEL}#{index_fingerprint()}"


def chunk_id_of(document_id: str, index: int, chunk: dict | None = None) -> str:
    """片段 id：解析阶段给了就用给的，否则按文档 + 序号生成。"""
    given = str((chunk or {}).get("chunk_id") or "").strip()
    return given or f"{document_id}_{index}"


def parent_id_of(document_id: str, parent_index) -> str:
    """父块 id。没有父块（章节只有一片）返回空串。"""
    if parent_index is None:
        return ""
    try:
        return f"{document_id}_p{int(parent_index)}"
    except (TypeError, ValueError):
        return ""


def _clean_value(value):
    """Chroma 元数据只接受 str / int / float / bool。

    list / dict 会被直接拒绝（page_rect 就是 list），必须序列化成 JSON 字符串；
    None 会让整条写入失败，所以统一返回 None 由调用方丢弃。
    """
    if value is None or value == "" or value == [] or value == {}:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, (list, tuple, dict)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))[:1000]
    return str(value)[:2000]


def _finalize_meta(raw: dict) -> dict:
    """清掉空值并把值收敛到 Chroma 允许的类型。"""
    meta = {}
    for key, value in raw.items():
        cleaned = _clean_value(value)
        if cleaned is not None:
            meta[key] = cleaned
    return meta


# 这些字段**每条片段都必须存在**（没有意义时写空串 / 0），不能靠「有才写」：
# 下游（引用渲染、导出、迁移、统计）不该为了一个键是否存在而分支判断。
# 表格行列数、页码坐标这类只对特定片段有意义的字段则保持可选。
_ALWAYS_KEYS = {
    "chunk_id": "", "document_id": "", "parent_id": "", "kb_id": "", "doc_key": "",
    "source": "", "doc_type": "", "title": "", "section": "", "section_path": "",
    "page": 0, "sheet": "", "row_start": 0, "row_end": 0,
    "version": 1, "checksum": "", "created_at": "", "updated_at": "",
    "embedding_model": "", "embedding_version": "",
    "modality": "", "heading_level": 0, "chunk_index": 0, "char_len": 0,
    "strategy": "", "profile": "", "prev_chunk_id": "", "next_chunk_id": "",
    "index_fingerprint": "", "chunker_version": "",
    # 治理维度：检索时按这几项收窄范围（部门 / 项目 / 密级 / 文档状态）
    "tags": "", "folder": "", "department": "", "project": "",
    "level": "", "doc_status": "",
}

# 标签约定：用「键:值」的写法承载组织结构，不必为此改数据库表结构。
# 「部门:财务部」「项目:RAG」「密级:内部」「状态:草稿」以及英文写法都认。
_LABEL_KEYS = {
    "部门": "department", "dept": "department", "department": "department",
    "项目": "project", "project": "project",
    "密级": "level", "等级": "level", "level": "level", "security": "level",
    "状态": "doc_status", "status": "doc_status",
}
_LEVEL_ALIASES = {
    "公开": "public", "public": "public",
    "内部": "internal", "internal": "internal",
    "秘密": "secret", "secret": "secret",
    "机密": "confidential", "绝密": "confidential", "confidential": "confidential",
}
# 标签里直接出现这些词，就当作文档状态（没写「状态:」前缀也能认）
_STATUS_WORDS = {
    "草稿": "draft", "未发布": "draft", "draft": "draft",
    "失效": "archived", "作废": "archived", "归档": "archived", "archived": "archived",
    "已撤回": "revoked", "撤回": "revoked", "revoked": "revoked",
    "已发布": "active", "生效": "active", "active": "active",
}


def _label_list(tags) -> list[str]:
    """标签可能是 list、JSON 字符串、逗号串 —— 统一成列表。"""
    if not tags:
        return []
    if isinstance(tags, (list, tuple)):
        return [str(x).strip() for x in tags if str(x).strip()]
    text = str(tags).strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            data = json.loads(text)
            if isinstance(data, list):
                return [str(x).strip() for x in data if str(x).strip()]
        except Exception:
            pass
    return [part.strip() for part in text.split(",") if part.strip()]


def derive_labels(tags, folder: str = "") -> dict:
    """从标签与文件夹推导治理维度。

    这样做的好处是**零迁移成本**：现有文档只要打上「部门:财务部」这类标签，
    下一轮建索引时片段就带上 department，过滤立刻可用；
    没打标签的老片段保持空值，按 UNLABELED_POLICY 决定放行还是排除。
    """
    result = {"department": "", "project": "", "level": "", "doc_status": ""}
    for tag in _label_list(tags):
        if ":" in tag or "：" in tag:
            key, _, value = tag.replace("：", ":").partition(":")
            field = _LABEL_KEYS.get(key.strip().lower())
            if field and value.strip():
                raw = value.strip()
                if field == "level":
                    result["level"] = _LEVEL_ALIASES.get(raw.lower(), raw)
                elif field == "doc_status":
                    result["doc_status"] = _STATUS_WORDS.get(raw, raw)
                else:
                    result[field] = raw
            continue
        # 没有前缀的标签：只在能明确判定为状态词时使用，避免把普通标签当状态
        word = _STATUS_WORDS.get(tag)
        if word and not result["doc_status"]:
            result["doc_status"] = word

    # 文件夹当部门/项目的兜底：很多人的目录结构本身就是组织架构
    if folder and not result["department"]:
        leaf = str(folder).replace("\\", "/").strip("/").split("/")[0].strip()
        if 2 <= len(leaf) <= 20:
            result["department"] = leaf
    return result


def _chunk_metadata(
    chunk: dict,
    index: int,
    document_id: str,
    filename: str,
    base: dict,
    chunk_id: str = "",
    parent_id: str = "",
    prev_id: str = "",
    next_id: str = "",
) -> dict:
    """片段 → Chroma 元数据。

    字段设计原则：**每一条都能独立回答一个「这段是什么、从哪来、怎么算出来的」**。
    检索命中后只拿到元数据也要能定位回原文（页码/表位置/行区间/代码行），
    运维排查也要能看出是哪套切片参数与哪个 embedding 版本产出的。
    """
    text = str(chunk.get("text") or "")
    created = base.get("created_at") or base.get("indexed_at") or ""
    updated = base.get("indexed_at") or created

    raw = {
        # ---- 身份 ----
        "chunk_id": chunk_id,
        "document_id": document_id,
        "parent_id": parent_id,
        "kb_id": base.get("kb_id"),
        "doc_key": base.get("doc_key"),
        "source": filename,
        "doc_type": base.get("doc_type") or "text",
        # ---- 内容 ----
        "title": chunk.get("title"),
        "section": chunk.get("section"),
        "section_path": chunk.get("section_path"),
        "heading_level": int(chunk.get("heading_level") or 0),
        "list_level": chunk.get("list_level"),
        "clause": chunk.get("clause"),
        "modality": chunk.get("modality") or base.get("modality") or "text",
        # ---- 位置：页码 / 表格 / 工作表 / 代码 ----
        "page": int(chunk.get("page") or 0),
        "page_rect": chunk.get("page_rect"),
        "sheet": chunk.get("sheet"),
        "header_row": chunk.get("header_row"),
        "row_start": chunk.get("row_start"),
        "row_end": chunk.get("row_end"),
        "table_index": chunk.get("table_index"),
        "table_rows": chunk.get("table_rows"),
        "table_cols": chunk.get("table_cols"),
        "header": chunk.get("header"),
        "symbol": chunk.get("symbol"),
        "symbol_kind": chunk.get("symbol_kind"),
        "file_path": chunk.get("file_path"),
        "lang": chunk.get("lang"),
        "line_start": chunk.get("line_start"),
        "line_end": chunk.get("line_end"),
        "image_id": chunk.get("image_id"),
        # ---- 质量 ----
        "ocr_score": chunk.get("ocr_score"),
        "confidence": chunk.get("confidence"),
        "confidence_reason": chunk.get("confidence_reason"),
        # ---- 结构 / 版本 ----
        "chunk_index": index,
        "char_len": len(text),
        "checksum": hashlib.sha1(text.encode("utf-8")).hexdigest()[:16],
        "strategy": chunk.get("strategy") or base.get("strategy"),
        "profile": base.get("profile"),
        "version": base.get("version") or 1,
        "created_at": created,
        "updated_at": updated,
        "embedding_model": EMBEDDING_MODEL,
        "embedding_version": embedding_version(),
        "embedding_dim": base.get("embedding_dim"),
        "index_fingerprint": index_fingerprint(),
        "chunker_version": _CHUNKER_VERSION,
        "indexed_at": base.get("indexed_at"),
        "indexed_ts": _date_int(base.get("indexed_at")) or 0,
        "ingest_job_id": base.get("ingest_job_id"),
        # ---- 兄弟链：命中一片后可以向外扩读上下文 ----
        "prev_chunk_id": prev_id,
        "next_chunk_id": next_id,
        "continued": bool(chunk.get("continued")),
    }
    # ---- 治理维度：从文档标签 / 文件夹推导，供检索过滤 ----
    labels = derive_labels(base.get("tags"), str(base.get("folder") or ""))
    # 显式传入的值优先于标签推导：接口调用方 / 入库链路常常直接给
    # department、doc_status，如果还被「从标签猜出来」的空值覆盖掉，
    # 草稿文档就会丢掉 draft 标记，检索侧的「排除草稿」直接失效。
    for key in ("department", "project", "level", "doc_status"):
        explicit = str(base.get(key) or "").strip()
        if not explicit:
            continue
        if key == "level":
            labels[key] = _LEVEL_ALIASES.get(explicit.lower(), explicit)
        elif key == "doc_status":
            labels[key] = _STATUS_WORDS.get(explicit, explicit)
        else:
            labels[key] = explicit
    raw.update(
        {
            "tags": ",".join(_label_list(base.get("tags")))[:500],
            "folder": str(base.get("folder") or "")[:200],
            "department": labels["department"][:60],
            "project": labels["project"][:60],
            "level": labels["level"],
            "doc_status": labels["doc_status"],
        }
    )
    if chunk.get("low_confidence"):
        raw["low_confidence"] = True
    # 先清空值，再补回布尔（_clean_value 会把 False 当成空丢掉）
    meta = _finalize_meta(raw)
    if chunk.get("low_confidence"):
        meta["low_confidence"] = True
    # 必填字段兜底：没有意义也要有位置，值写默认（空串 / 0）
    for key, default in _ALWAYS_KEYS.items():
        if key not in meta:
            meta[key] = default
    return meta


# ---------------------------- 父块存储 ----------------------------
# 父块是「章节原文」，只用于取回上下文，不参与检索，所以不进向量库：
# 给它算 embedding 是纯浪费，而且会让所有「按 k 召回」的计数失真。


def save_parents(kb_id: str, document_id: str, parents: list[dict]) -> int:
    """写入某文档的父块（覆盖同 id）。kb_id 必填。"""
    if not parents:
        return 0
    target = str(kb_id or "").strip()
    if not target:
        raise ValueError("save_parents 必须显式指定 kb_id")
    from src import db

    written = 0
    for item in parents:
        index = item.get("index")
        pid = parent_id_of(document_id, index)
        if not pid:
            continue
        text = str(item.get("text") or "")
        db.upsert("chunk_parents", "id", {
            "id": pid,
            "kb_id": target,
            "document_id": document_id,
            "parent_index": int(index or 0),
            "title": str(item.get("title") or "")[:300],
            "section": str(item.get("section") or "")[:300],
            "section_path": str(item.get("section_path") or "")[:500],
            "page": int(item.get("page") or 0),
            "modality": str(item.get("modality") or "text"),
            "chunks": int(item.get("chunks") or 0),
            "chars": len(text),
            "text": text,
            "created": datetime.now().timestamp(),
        })
        written += 1
    return written


def get_parents(parent_ids: list[str], kb_id: str | None = None) -> dict[str, dict]:
    """按 id 批量取父块，返回 {parent_id: row}。缺失的 id 直接不出现在结果里。"""
    ids = [str(x) for x in (parent_ids or []) if str(x or "").strip()]
    if not ids:
        return {}
    from src import db

    result: dict[str, dict] = {}
    # SQLite 变量上限 999，分批查
    for start in range(0, len(ids), 400):
        batch = ids[start:start + 400]
        marks = ",".join("?" for _ in batch)
        rows = db.query(
            f"SELECT * FROM chunk_parents WHERE id IN ({marks})", tuple(batch)
        )
        for row in rows:
            result[row["id"]] = row
    return result


def delete_parents(document_id: str, kb_id: str = "") -> int:
    """删除某文档的全部父块。kb_id 必填。"""
    target = str(kb_id or "").strip()
    if not target:
        raise ValueError("delete_parents 必须显式指定 kb_id")
    from src import db

    return db.delete(
        "chunk_parents", "kb_id = ? AND document_id = ?", (target, document_id)
    )


def export_parents(kb_id: str) -> list[dict]:
    """导出某库全部父块（随索引 bundle 一起迁移，否则换机后只有子块没有上下文）。"""
    from src import db

    target = str(kb_id or "").strip()
    if not target:
        raise ValueError("export_parents 必须显式指定 kb_id")
    return db.query("SELECT * FROM chunk_parents WHERE kb_id = ?", (target,))


def add_chunks(
    chunks: list[dict],
    document_id: str,
    filename: str,
    metadata: dict | None = None,
    kb_id: str = "",
    parents: list[dict] | None = None,
) -> int:
    """写入片段。kb_id 必填 —— 向量写入不允许隐式落到「当前库」。

    `parents` 是 chunker.build_parents() 产出的父块：先落父块再写子块，
    保证任何一条子块的 parent_id 都能立刻取到对应的上下文。
    """
    if not chunks:
        return 0
    if not str(kb_id or "").strip():
        raise ValueError("add_chunks 必须显式指定 kb_id")

    collection = get_collection(kb_id=kb_id, write=True)
    texts = [chunk["text"] for chunk in chunks]
    base = dict(metadata or {})

    if parents:
        save_parents(kb_id, document_id, parents)

    ids = [chunk_id_of(document_id, i, chunk) for i, chunk in enumerate(chunks)]
    metadatas = []
    for index, chunk in enumerate(chunks):
        metadatas.append(
            _chunk_metadata(
                chunk,
                index,
                document_id,
                filename,
                base,
                chunk_id=ids[index],
                parent_id=parent_id_of(document_id, chunk.get("parent_index")),
                prev_id=ids[index - 1] if index else "",
                next_id=ids[index + 1] if index + 1 < len(ids) else "",
            )
        )

    # 分批写入（LangChain Chroma.add_texts 会用绑定的 Embeddings 自动向量化并 upsert）
    # 整段包在 embedding 闸门里：同一时刻最多 N 个任务在向量化，
    # 免得批量入库把本地嵌入式模型或第三方接口打满。
    with embed_slot():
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

