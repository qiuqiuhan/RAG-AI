"""界面层「登录后才加载」的重型依赖（从 app.py 原样搬出）。

登录页只导入 components，不导入这里；登录门通过后 app.py 再导入它，
各对话框模块按需从本模块取名字（chromadb / openai 等大件只加载一次）。
"""

from __future__ import annotations

# ---------- 重型导入（登录后才加载，登录页不用等） ----------
from src import cache as qa_cache  # noqa: E402
from src import jobs  # noqa: E402
from src import models  # noqa: E402
from src import skills as skillstore  # noqa: E402
from src import chats as chatstore  # noqa: E402
from src import feedback as feedbackstore  # noqa: E402
from src import workflows as workflowstore  # noqa: E402
# stats 需要 chromadb（ingest 本来就要加载），性价比高，保持直接导入；
# preview 连带 pymupdf，只在打开预览弹窗时用，改成函数内按需导入。
from src import stats as statsmod  # noqa: E402


class _LazyModule:
    """按需导入的模块代理。

    ``src.rag`` 会连带 openai（约 0.9s），但首屏只是渲染工作台，根本用不到它；
    等真正提问/预览时再导入，首次着色能快一步。用法与真实模块完全一致。
    """

    __slots__ = ("_name", "_mod")

    def __init__(self, name: str) -> None:
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_mod", None)

    def __getattr__(self, attr: str):
        mod = object.__getattribute__(self, "_mod")
        if mod is None:
            import importlib

            mod = importlib.import_module(object.__getattribute__(self, "_name"))
            object.__setattr__(self, "_mod", mod)
        return getattr(mod, attr)


_rag = _LazyModule("src.rag")
from src.ingest import (  # noqa: E402
    ingest_uploaded_file,
    list_documents,
    delete_document,
    rebuild_index,
    reindex_document,
    stale_documents,
    current_fingerprint,
    orphan_chunks,
    purge_orphans,
    all_tags,
    document_ids_by_tags,
    set_document_tags,
)
from src.chunker import (  # noqa: E402
    STRATEGIES as CHUNK_STRATEGIES,
    current_strategy as current_chunk_strategy,
    set_strategy as set_chunk_strategy,
)
from src.vector_store import EmbeddingError, count_chunks  # noqa: E402
from src.retriever import reranker_status  # noqa: E402
from src.advanced_rag import MODE_LABELS as RAG_MODES, normalize_mode  # noqa: E402
# Agent 执行链连带 src.rag → openai（约 1.3s）；只在真正跑 Agent 时才需要，
# 首屏（看文档、读指标）不该为它等，改成按需导入。
_agent_loop = _LazyModule("src.agent.loop")
from src import versions as versionstore  # noqa: E402
from src import summaries as summarystore  # noqa: E402
from src import kg as kgstore  # noqa: E402
from src import ingest as ingeststore  # noqa: E402
from src import memory as memorystore  # noqa: E402
from src import api_usage as apiusage  # noqa: E402
from src import usage as usagestore  # noqa: E402
from src import rbac as rbacstore  # noqa: E402
from src import log_viewer as logviewer  # noqa: E402
from src import faithfulness as faithfulstore  # noqa: E402
from src import resilience as resilstore  # noqa: E402
from src import backup as backupstore  # noqa: E402
from src import db as dbmod  # noqa: E402
from src import migrations as migrationstore  # noqa: E402
from src import knowledge_ops as opsstore  # noqa: E402
from src import integrations as integ  # noqa: E402
from src import ecosystem as ecosys  # noqa: E402
from src import frontier as frontstore  # noqa: E402
from src.ecosystem import billing as ecbilling  # noqa: E402
from src.ecosystem import developer as ecdeveloper  # noqa: E402
from src.ecosystem import market as ecmarket  # noqa: E402
from src.ecosystem import tenant as ectenant  # noqa: E402

# ====================================================================
# 知识管理：版本 / 摘要 / 图谱 / 权限，集中在一个大对话框里
