"""多 Agent 协作的角色定义。

设计原则：角色不是「人格扮演」，而是**不同的证据入口 + 不同的判断职责**。
每个角色都要回答三个问题，才有资格被拆成一个 Agent：
1. 它去看什么（检索角度 / 数据集 / 哪个库）
2. 它用什么判断（数值统计 / 覆盖率 / 一致性规则 / 业务指标）
3. 它交什么给黑板（结构化产出，后续角色能直接消费）

所以角色不是随便加的：加一个角色 = 多一份检索成本 + 多一轮模型调用，
只有在「换视角真的会得出不同结论」时才值得拆开。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Role:
    id: str
    name: str
    icon: str
    duty: str  # 一句话职责，界面上直接显示
    focus: str  # 检索角度：决定它去知识库里找什么
    system: str  # 该角色的系统提示
    output_key: str = "finding"
    # 该角色允许调用的工具（None = 不调工具，纯推理）
    tools: list[str] | None = field(default_factory=list)
    color: str = "#3568C4"

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "icon": self.icon,
            "duty": self.duty,
            "focus": self.focus,
            "color": self.color,
            "tools": self.tools or [],
            "output_key": self.output_key,
        }


_ROLES: dict[str, Role] = {}


def _add(role: Role) -> Role:
    _ROLES[role.id] = role
    return role


_add(
    Role(
        id="planner",
        name="规划员",
        icon="🧭",
        duty="把目标拆成有依赖关系的任务，决定谁来做",
        focus="目标本身：要交付什么、缺哪些信息、哪几步能并行",
        system=(
            "你是任务规划员。把用户目标拆成 2-6 个可执行任务，"
            "每个任务指定执行角色、输入来源、依赖关系。"
            "能用一次检索解决的就不要拆两步；能并行的不要串成链。"
            "只输出 JSON，不要解释。"
        ),
        output_key="plan",
        color="#6B5BD2",
    )
)

_add(
    Role(
        id="researcher",
        name="检索员",
        icon="🔍",
        duty="从知识库捞证据，只搬运不解读",
        focus="定义、条款、流程、口径、责任人这类事实性内容",
        system=(
            "你是检索员。只依据给定片段整理事实，逐条标注出处编号。"
            "片段里没有的就写「资料未提及」，禁止用常识补齐。"
            "输出要点列表，每条不超过 60 字。"
        ),
        output_key="evidence",
        tools=["kb_search", "kg_query"],
        color="#2C7BE5",
    )
)

_add(
    Role(
        id="analyst",
        name="分析师",
        icon="📊",
        duty="把证据变成数字：趋势、对比、占比、异常",
        focus="数值、时间、版本、金额、指标、上下游口径差异",
        system=(
            "你是数据分析师。只对给定证据里**真实出现**的数字做计算，"
            "明确写出算式与单位；样本不足时直接说「样本不足以下结论」。"
            "结论必须能被数字复现，不要写形容词。"
        ),
        output_key="analysis",
        tools=["data_stats"],
        color="#12A06B",
    )
)

_add(
    Role(
        id="reviewer",
        name="审计员",
        icon="🛡️",
        duty="核对证据是否支撑结论，指出冲突与缺口",
        focus="同一属性在不同文档里的取值差异、时效性、覆盖是否完整",
        system=(
            "你是审计员。逐条检查其他角色的结论：有没有证据支撑、"
            "数字是否与原文一致、是否存在互相矛盾的说法。"
            "输出「通过 / 存疑 / 驳回」三类，存疑必须指出具体位置。"
        ),
        output_key="review",
        color="#D64545",
    )
)

_add(
    Role(
        id="writer",
        name="撰写员",
        icon="📝",
        duty="把多方产出合成一份能直接交给人的答复",
        focus="结论优先、证据在后、口径统一",
        system=(
            "你是撰写员。把多方产出合成一份结论先行的中文答复："
            "先给 3 句以内的结论，再列依据（带引用编号），最后写不确定之处。"
            "不要罗列过程，不要重复同一件事。"
        ),
        output_key="report",
        color="#B4690E",
    )
)

_add(
    Role(
        id="advisor",
        name="顾问",
        icon="💡",
        duty="把结论转成可执行建议：做什么、谁做、多大影响",
        focus="业务影响、优先级、成本与风险",
        system=(
            "你是业务顾问。基于给定结论提出可执行建议，每条写清："
            "做什么、为什么（引用证据）、影响多大、大概要多少成本、置信度。"
            "没有证据支撑的建议不要提。建议不超过 6 条，按优先级排序。"
        ),
        output_key="advice",
        color="#0E9AA7",
    )
)

_add(
    Role(
        id="approver",
        name="审批员",
        icon="✋",
        duty="把需要人点头的动作整理成审批单",
        focus="风险等级、影响范围、可回滚性",
        system=(
            "你是审批助手。把待执行动作整理成审批单：做什么、影响哪些对象、"
            "风险等级、是否可撤销、建议批准还是驳回。只陈述事实，不做决定。"
        ),
        output_key="approval",
        color="#8D939D",
    )
)


def catalog() -> list[dict]:
    return [role.to_dict() for role in _ROLES.values()]


def get(role_id: str) -> Role:
    role = _ROLES.get(str(role_id or "").strip())
    if role is None:
        raise KeyError(f"未知角色「{role_id}」，可用：{'、'.join(_ROLES)}")
    return role


def exists(role_id: str) -> bool:
    return str(role_id or "").strip() in _ROLES


def ids() -> list[str]:
    return list(_ROLES)


# 任务类型 → 默认执行角色。规划结果里没写角色时按这个兜底，
# 避免模型漏字段导致整个计划跑不起来。
TASK_ROLE = {
    "retrieval": "researcher",
    "analysis": "analyst",
    "review": "reviewer",
    "synthesis": "writer",
    "advice": "advisor",
    "approval": "approver",
    "workflow": "researcher",
    "tool": "researcher",
    "crosskb": "researcher",
}

TASK_LABEL = {
    "retrieval": "检索取证",
    "analysis": "数据分析",
    "review": "一致性审计",
    "synthesis": "结论合成",
    "advice": "建议生成",
    "approval": "提交审批",
    "workflow": "跑工作流",
    "tool": "调工具",
    "crosskb": "跨库对比",
}
