"""前沿 RAG 能力中心。

五项能力共用一套落盘与状态约定，但各自保留独立入口，方便单独调用与测试：

* ``graphrag``   实体社区发现 + 多跳图推理
* ``agentic``    自主决定检索/重检/工具的决策轨迹
* ``evaluation`` 评估 → 诊断 → 建议 → 补丁台账的闭环
* ``multimodal`` 文本/表格/图片/图表/音频/视频统一解析
* ``swarm``      Agent 间消息传递、辩论与加权投票

这里只放轻量的目录与状态，子模块按需导入 —— 状态查询不应该为了看一眼
开关就把向量模型、OCR 和视频解码全部加载进来。
"""

from __future__ import annotations

from src.config import (
    FRONTIER_AGENTIC_ROUNDS,
    FRONTIER_ENABLED,
    FRONTIER_EVAL_MIN_SAMPLES,
    FRONTIER_GRAPH_HOPS,
    FRONTIER_MEDIA_MAX_FRAMES,
    FRONTIER_SWARM_AGENTS,
)

CAPABILITIES = [
    {
        "id": "graphrag",
        "name": "GraphRAG 知识图谱检索",
        "summary": "实体社区发现与多跳关系推理，回答文本里没直接写出的关联",
        "entry": "src.frontier.graphrag.graph_query",
        "icon": "account_tree",
    },
    {
        "id": "agentic",
        "name": "Agentic RAG",
        "summary": "显式决策：是否检索、查哪些库、是否重检、是否调工具、何时停",
        "entry": "src.frontier.agentic.execute",
        "icon": "psychology",
    },
    {
        "id": "evaluation",
        "name": "RAG 自动评估",
        "summary": "自动出题与三层指标评估，诊断出可执行的优化建议",
        "entry": "src.frontier.evaluation.optimize",
        "icon": "monitoring",
    },
    {
        "id": "multimodal",
        "name": "多模态 RAG",
        "summary": "文本、表格、图片、图表、音频、视频统一解析成可检索块",
        "entry": "src.frontier.multimodal.parse",
        "icon": "perm_media",
    },
    {
        "id": "swarm",
        "name": "Multi-Agent 协作",
        "summary": "Agent 间传消息、正反辩论、加权投票与流水线执行",
        "entry": "src.frontier.swarm.run",
        "icon": "groups",
    },
]


def catalog() -> list[dict]:
    return [dict(item) for item in CAPABILITIES]


def require_enabled() -> None:
    if not FRONTIER_ENABLED:
        raise RuntimeError("前沿 RAG 能力中心已关闭（FRONTIER_ENABLED=false）。")


def status() -> dict:
    """给配置自检和界面首页用的只读状态，失败一律降级不抛。"""
    from . import store

    media: dict = {}
    try:
        from . import multimodal

        media = multimodal.capabilities()
    except Exception as exc:
        media = {"error": f"{type(exc).__name__}: {exc}"}
    eval_count = 0
    try:
        from src import evalkit

        eval_count = len(evalkit.list_runs(limit=200))
    except Exception:
        pass
    return {
        "enabled": FRONTIER_ENABLED,
        "capabilities": len(CAPABILITIES),
        "graph_hops": FRONTIER_GRAPH_HOPS,
        "agentic_rounds": FRONTIER_AGENTIC_ROUNDS,
        "eval_min_samples": FRONTIER_EVAL_MIN_SAMPLES,
        "eval_runs": eval_count,
        "media_frames": FRONTIER_MEDIA_MAX_FRAMES,
        "media": media,
        "swarm_agents": FRONTIER_SWARM_AGENTS,
        "runs": store.stats(),
    }
