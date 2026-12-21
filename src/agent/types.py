"""Agent 基础类型：工具描述、调用上下文、调用结果。

设计原则：
1. 工具只描述「能做什么 + 参数 schema」，模型看到的就是这份描述，
   所以 description 要写清使用时机，而不是只写功能。
2. 风险等级决定默认是否启用，以及是否需要人工确认，
   避免模型拿到 Python 执行、发邮件这类能力后无法无天。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from src.retrieval_result import RetrievalResult, score_of

# 风险等级：从低到高
RISK_READ = "read"        # 只读本地数据（检索、列文档）
RISK_WRITE = "write"      # 写文件，但只落在 data/exports 等受控目录
RISK_EXTERNAL = "external"  # 访问外网（搜索、抓网页、webhook）
RISK_EXECUTE = "execute"  # 执行代码 / 查数据库，可能影响本机
RISK_DANGER = "danger"    # 对外发消息、发邮件，不可撤回

RISK_ORDER = [RISK_READ, RISK_WRITE, RISK_EXTERNAL, RISK_EXECUTE, RISK_DANGER]

RISK_LABEL = {
    RISK_READ: "只读",
    RISK_WRITE: "写文件",
    RISK_EXTERNAL: "访问外网",
    RISK_EXECUTE: "执行",
    RISK_DANGER: "对外发送",
}

# 默认只放开前两档；其余必须由用户在「工具与权限」里显式打开
DEFAULT_ENABLED = {
    RISK_READ: True,
    RISK_WRITE: True,
    RISK_EXTERNAL: False,
    RISK_EXECUTE: False,
    RISK_DANGER: False,
}

# 这两档即使被启用，也要用户在面板里勾选「我了解风险」后才生效
CONFIRM_RISKS = {RISK_EXECUTE, RISK_DANGER}


class ToolError(RuntimeError):
    """工具执行失败，message 直接展示给用户。"""


class ToolPermissionError(ToolError):
    """工具被权限策略拦下（未启用 / 缺少确认）。"""


class ToolArgumentError(ToolError):
    """参数不合法（缺字段、类型不对）。"""


@dataclass
class ToolResult:
    """工具返回值。content 交给模型，data 留给程序自己用。"""

    ok: bool = True
    content: str = ""
    data: Any = None
    error: str = ""
    artifact: dict | None = None  # {name, path, kind, size}
    # 给界面轨迹用的一句话结果摘要；留空则回落到 content 首行
    summary: str = ""

    @classmethod
    def fail(cls, error: str, content: str = "") -> "ToolResult":
        return cls(ok=False, error=error, content=content or error)


@dataclass
class ToolContext:
    """一次 Agent 运行内的共享状态。

    sources / artifacts 由工具往里塞，界面据此渲染引用与下载按钮。
    """

    kb_id: str = ""
    kb_name: str = ""
    filters: dict = field(default_factory=dict)
    # 界面上的「问答范围」：限定只在这些文档里检索
    document_ids: list[str] | None = None
    top_k: int = 4
    min_score: float | None = None
    history: list[dict] = field(default_factory=list)
    sources: list[dict] = field(default_factory=list)
    artifacts: list[dict] = field(default_factory=list)
    trace: list[dict] = field(default_factory=list)
    run_id: str = ""
    # 当前用户 id：让 build_system_prompt 能注入该用户的长期记忆。
    # 不直接从 current_user() 取，是因为 API / CLI / 后台任务的上下文各不相同，
    # 显式传入更可靠，也避免把用户身份偷偷塞进工具上下文。
    memory_user_id: str = ""

    def add_source(self, hit: dict) -> int:
        """把命中的片段登记为引用，返回给模型看的编号（从 1 开始）。

        score 取自统一协议：``score_of`` 固定按 relevance → score → rerank →
        similarity 顺序读取，避免旧的 ``score or similarity`` 在 score=0 时取错。
        """
        row = RetrievalResult.from_hit(hit)
        metadata = row["metadata"]
        text = row["text"]
        flat = " ".join(text.split())
        self.sources.append(
            {
                "index": len(self.sources) + 1,
                "source": metadata.get("source", "未知文件"),
                "page": int(metadata.get("page", 0) or 0),
                "section": metadata.get("section", ""),
                "similarity": float(row.get("similarity") or 0.0),
                "relevance": round(score_of(row), 4),
                "score": round(score_of(row), 4),
                "rerank_score": row["scores"]["rerank"],
                "bm25": row["scores"]["bm25"],
                "snippet": flat if len(flat) <= 100 else flat[:100] + "…",
                "text": text,
                "kb_id": row["kb_id"],
            }
        )
        return len(self.sources)


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict
    handler: Callable[..., ToolResult]
    risk: str = RISK_READ
    category: str = "通用"
    # 给用户看的一句话说明，界面上显示在工具名下方
    summary: str = ""
    # 输出里是否可能产生下载文件
    produces_artifact: bool = False

    def schema(self) -> dict:
        """OpenAI function calling 需要的格式。"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }
