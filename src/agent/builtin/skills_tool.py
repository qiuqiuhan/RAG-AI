"""把技能中心暴露成一个工具，让 Agent 能「按流程办事」。

模型自己不知道「文档总结」该按什么结构写，但知道什么时候需要总结。
所以这里把每个技能包装成一次调用：模型选技能、给参数，拿回成品文本，
再决定是否继续调用 excel_write / docx_write 落成文件。

典型链路：
    用户：总结这份报告并生成 Excel
    → run_skill(doc_summary, document_id=...)
    → excel_write(filename=..., markdown=<技能输出里的表格>)
"""

from __future__ import annotations

from src.agent.registry import register
from src.agent.types import RISK_READ, ToolContext, ToolResult


@register(
    name="run_skill",
    description=(
        "执行一个预置技能，返回该技能产出的完整文本。"
        "技能适合「总结 / 对比 / 抽取 / 写报告 / 带引用问答」这类有固定流程的任务，"
        "比你自己临时组织提示词更稳定。可用技能见系统提示里的技能清单。"
        "拿到文本后可以继续调用 excel_write / docx_write 生成文件。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "skill": {"type": "string", "description": "技能 id，例如 doc_summary、doc_compare、info_extract"},
            "question": {"type": "string", "description": "用户的诉求或补充要求，可留空"},
            "document_id": {"type": "string", "description": "单文档技能要处理的文档 id"},
            "doc_a": {"type": "string", "description": "对比技能里的文档 A id"},
            "doc_b": {"type": "string", "description": "对比技能里的文档 B id"},
        },
        "required": ["skill"],
    },
    risk=RISK_READ,
    category="技能",
    summary="按预置流程执行技能（总结/对比/抽取/报告/问答）",
)
def run_skill(
    ctx: ToolContext,
    skill: str,
    question: str | None = None,
    document_id: str | None = None,
    doc_a: str | None = None,
    doc_b: str | None = None,
) -> ToolResult:
    from src.skills import SkillError, answer_skill, list_skills

    available = {item.id: item for item in list_skills()}
    if skill not in available:
        return ToolResult.fail(
            f"没有名为「{skill}」的技能。可用：" + "、".join(available.keys())
        )

    values = {
        "question": question or "",
        "document_id": document_id or "",
        "doc_a": doc_a or "",
        "doc_b": doc_b or "",
    }
    try:
        result = answer_skill(
            skill,
            values,
            history=ctx.history,
            filters=ctx.filters or None,
            top_k=ctx.top_k,
            min_score=ctx.min_score,
        )
    except SkillError as exc:
        return ToolResult.fail(str(exc))
    except Exception as exc:
        return ToolResult.fail(f"技能执行失败：{type(exc).__name__}: {exc}")

    answer = (result.get("answer") or "").strip()
    if not answer:
        return ToolResult.fail("技能没有返回内容。")

    note = ""
    if result.get("sources"):
        note = f"\n\n（该技能引用了 {len(result['sources'])} 段资料，编号在技能输出内部有效）"
    return ToolResult(
        ok=True,
        content=f"技能「{available[skill].name}」的输出：\n\n{answer}{note}",
        data={"skill": skill, "sources": result.get("sources", []), "doc_names": result.get("doc_names", [])},
    )
