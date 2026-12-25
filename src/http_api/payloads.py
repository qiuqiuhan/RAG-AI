"""接口层的视图/配置载荷组装函数（从 api.py 拆出，保持原逻辑）。"""

from __future__ import annotations


from src.config import (
    ENABLE_QUERY_PLAN,
    EXCLUDED_DOC_STATUS,
    FINAL_K_MAX,
    FINAL_K_MIN,
    LEVEL_ORDER,
    MIN_RERANK_SCORE,
    MIN_SIMILARITY,
    QUERY_PLAN_MAX_SUBQUERIES,
    RECALL_POOL,
    RERANK_BACKEND,
    RRF_K,
    TOP_K,
    UNLABELED_POLICY,
    USE_RERANKER,
)
from src.retriever import rerank_backend as rerank_backend_active
from src import models
from src import profile as profilemod
from src.advanced_rag import MODE_LABELS, normalize_mode
from src import chunker
from src import db


_SETTINGS_RETRIEVAL_KEY = "retrieval_settings"

def _default_min_score() -> float:
    """与服务端默认一致：开了重排走重排分阈值，否则走向量相似度阈值。"""
    return float(MIN_RERANK_SCORE if USE_RERANKER else MIN_SIMILARITY)


def _retrieval_settings() -> dict:
    """读取运行时检索参数（top_k / min_score / mode），缺省回落到 .env 默认值。"""
    raw = {}
    try:
        raw = db.get_setting(_SETTINGS_RETRIEVAL_KEY, {}) or {}
    except Exception:
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    try:
        top_k = int(raw.get("top_k", TOP_K))
    except (TypeError, ValueError):
        top_k = TOP_K
    top_k = max(1, min(10, top_k))
    try:
        min_score = float(raw.get("min_score", _default_min_score()))
    except (TypeError, ValueError):
        min_score = _default_min_score()
    min_score = max(0.0, min(0.95, min_score))
    mode = normalize_mode(str(raw.get("mode") or "").strip() or None)
    return {
        "top_k": top_k,
        "min_score": round(min_score, 2),
        "mode": mode,
        # 检索流水线参数：只读展示。这些走 .env / 常量，切换会直接改变
        # 答案质量与资源占用（尤其重排后端），所以界面只呈现不提供随意改。
        "pipeline": {
            "recall_pool": RECALL_POOL,
            "final_k_min": FINAL_K_MIN,
            "final_k_max": FINAL_K_MAX,
            "rrf_k": RRF_K,
            "rerank_backend": RERANK_BACKEND,
            "rerank_backend_active": rerank_backend_active(),
            "unlabeled_policy": UNLABELED_POLICY,
            "excluded_doc_status": list(EXCLUDED_DOC_STATUS),
            "level_order": list(LEVEL_ORDER),
            "query_plan": bool(ENABLE_QUERY_PLAN),
            "query_plan_max_subqueries": QUERY_PLAN_MAX_SUBQUERIES,
        },
    }


def _settings_payload() -> dict:
    sizes = chunker.custom_sizes()
    return {
        "chunk_strategy": chunker.current_strategy(),
        "strategies": dict(chunker.STRATEGIES),
        # 三段长度：null 表示这一项按文档类型自动分档
        "chunk_sizes": {
            "size": sizes["size"],
            "overlap": sizes["overlap"],
            "max_size": sizes["max_size"],
        },
        # 各类型默认档位，给界面展示「表格 600 / 代码 500」这类差异
        "chunk_profiles": {
            key: dict(tier) for key, tier in chunker.CHUNK_PROFILES.items()
        },
        "retrieval": _retrieval_settings(),
        "modes": dict(MODE_LABELS),
        "defaults": {
            "top_k": TOP_K,
            "min_score": round(_default_min_score(), 2),
            "mode": normalize_mode(None),
        },
    }


def _model_public(item: dict) -> dict:
    """模型档案对外视图：永不返回 api_key，只给是否已填 + 末尾四位提示。"""
    clean = {k: v for k, v in item.items() if k != "api_key"}
    key = str(item.get("api_key") or "")
    has_key = bool(key) and key != "not-needed"
    clean["has_key"] = has_key
    clean["key_hint"] = (f"••••{key[-4:]}" if len(key) >= 12 else "已保存") if has_key else ""
    return clean


def _profile_payload() -> dict:
    """个人资料：头像直接编码成 data URI，128px PNG 很小，省掉单独图片接口。"""
    info = profilemod.load_profile()
    avatar = info.get("avatar")
    return {
        "name": info.get("name") or profilemod.DEFAULT_NAME,
        "avatar": profilemod.avatar_data_uri(avatar) if avatar and avatar.exists() else "",
    }


def _models_payload() -> dict:
    return {
        "models": [_model_public(item) for item in models.profiles()],
        "active": models.active_id(),
        "tasks": dict(models.TASK_LABEL),
        "routes": models.routes(),
    }
