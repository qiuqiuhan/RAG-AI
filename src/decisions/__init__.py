"""AI 智能决策：把「检索到的知识」变成「可执行的判断」。

七项能力与模块对应关系：

| 能力 | 入口 | 说明 |
| --- | --- | --- |
| 多 Agent 协作 | `collab.run_team` | 规划 → 分工 → 并行 → 汇总，黑板传递 |
| 复杂任务自动规划 | `planner.plan` | 目标拆成带依赖的 DAG，模型不可用走规则 |
| 自动执行工作流 | `collab` 的 workflow 任务节点 | 命中已编排工作流就直接跑 |
| 跨知识库推理 | `crosskb.reason` | 分库取证 → 共识/独有/冲突对账 |
| 数据分析与报告 | `analytics` | 统计由代码算，模型只叙述 |
| 自动生成业务建议 | `advisor.advise` | 影响×置信度÷成本排序，带出处 |
| 人机协同审批 | `approval` | 风险分级、自批拦截、一次性凭据 |

统一约定：**没有模型也要能用**。每个能力都有确定性实现，
模型只负责让表达更顺，不让功能依赖网络。
"""

from __future__ import annotations

from src.config import DECISIONS_ENABLED
from src.decisions import (  # noqa: F401
    advisor,
    analytics,
    approval,
    collab,
    crosskb,
    evidence,
    llm,
    planner,
    roles,
    store,
)

CAPABILITIES = [
    {
        "id": "team",
        "name": "多 Agent 协作",
        "summary": "规划员拆任务，检索员/分析师/审计员/撰写员分工并行，黑板汇总",
        "entry": "collab.run_team",
    },
    {
        "id": "plan",
        "name": "复杂任务自动规划",
        "summary": "一句话目标 → 带依赖的任务图，支持失败补救",
        "entry": "planner.plan",
    },
    {
        "id": "workflow",
        "name": "自动执行工作流",
        "summary": "规划时命中已编排工作流，直接作为一个任务节点执行",
        "entry": "collab + workflows.run_workflow",
    },
    {
        "id": "crosskb",
        "name": "跨知识库推理",
        "summary": "分库取证，输出共识 / 独有 / 口径冲突，不让高分掩盖分歧",
        "entry": "crosskb.reason",
    },
    {
        "id": "analysis",
        "name": "数据分析与报告生成",
        "summary": "CSV/XLSX 或证据数字 → 统计表 + 报告，数字全部由代码计算",
        "entry": "analytics.analyze_table / analyze_evidence",
    },
    {
        "id": "advice",
        "name": "自动生成业务建议",
        "summary": "运营问题 + 分析信号 + 差评 → 带出处、可排序的建议卡",
        "entry": "advisor.advise",
    },
    {
        "id": "approval",
        "name": "人机协同审批",
        "summary": "风险分级、自动通过低风险、高风险必须他人点头、一次一凭据",
        "entry": "approval.submit / decide",
    },
]


class DecisionError(RuntimeError):
    """决策模块的统一对外错误。"""


def catalog() -> list[dict]:
    return [dict(item) for item in CAPABILITIES]


def status() -> dict:
    """给自检脚本 / API / 界面用的概览。"""
    from src.config import DECISIONS_AUTO_APPROVE_RISK, DECISIONS_MAX_TASKS

    summary = approval.summary()
    runs = store.list_runs(limit=5)
    return {
        "enabled": DECISIONS_ENABLED,
        "capabilities": len(CAPABILITIES),
        "roles": len(roles.catalog()),
        "llm": llm.available(),
        "runs": summary_runs(),
        "recent": runs,
        "tickets": summary,
        "auto_threshold": DECISIONS_AUTO_APPROVE_RISK,
        "max_tasks": DECISIONS_MAX_TASKS,
    }


def summary_runs() -> int:
    return len(store.list_runs(limit=1000))


def require_enabled() -> None:
    if not DECISIONS_ENABLED:
        raise DecisionError("决策中心已关闭（DECISIONS_ENABLED=false）。")
