"""内置工具模块，import 即注册。"""

from src.agent.builtin import data, knowledge, mcp, notify, office, skills_tool, web  # noqa: F401

__all__ = ["knowledge", "office", "data", "web", "notify", "mcp", "skills_tool"]
