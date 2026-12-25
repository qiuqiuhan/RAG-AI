"""Handler 组合：把各领域路由 Mixin 与基础处理器拼成对外暴露的 Handler。"""

from __future__ import annotations

from .base import HandlerBase
from .routes.meta import MetaRoutes
from .routes.knowledge import KnowledgeRoutes
from .routes.chat import ChatRoutes
from .routes.admin import AdminRoutes
from .routes.integrations import IntegrationRoutes
from .routes.decisions import DecisionRoutes
from .routes.ecosystem import EcosystemRoutes
from .routes.frontier import FrontierRoutes
from .routes.remote import RemoteRoutes


class Handler(
    MetaRoutes,
    KnowledgeRoutes,
    ChatRoutes,
    AdminRoutes,
    IntegrationRoutes,
    DecisionRoutes,
    EcosystemRoutes,
    FrontierRoutes,
    RemoteRoutes,
    HandlerBase,
):
    """MyRAG AI 的 HTTP 请求处理器：路由按业务域拆在 routes/*，公共能力在 base.py。"""
