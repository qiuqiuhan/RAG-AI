"""平台生态：把「能力」变成「可被别人用的产品」。

七项能力分成两组：
    市场侧  plugin / skill / agent template / kb template —— 内容分发与安装
    平台侧  developer / tenant / billing —— 身份、隔离、计量与结算

共同约束：不绕开 auth/access/rbac/usage 这四个既有闸门。生态只负责发行与归属，
不承担鉴权；一旦在这里另造身份体系，前面所有隔离工作都会被架空。
"""

from __future__ import annotations

from src.config import ECOSYSTEM_ENABLED

CAPABILITIES = [
    {"id": "plugins", "name": "插件市场", "module": "market", "summary": "一键安装业务套件，卸载只删市场文件"},
    {"id": "skills", "name": "技能市场", "module": "market", "summary": "技能模板装进既有技能目录，即刻可执行"},
    {"id": "agents", "name": "Agent 模板市场", "module": "market", "summary": "工具白名单 + 系统提示，生成可运行配置"},
    {"id": "kbtemplates", "name": "知识库模板市场", "module": "market", "summary": "从模板建库，检索配置按库保存"},
    {"id": "developers", "name": "开放开发者平台", "module": "developer", "summary": "开发者 / 应用 / Key / Webhook / OpenAPI"},
    {"id": "tenants", "name": "多租户 SaaS 服务", "module": "tenant", "summary": "组织归属叠加在既有 ACL 之上"},
    {"id": "billing", "name": "商业化订阅与计费", "module": "billing", "summary": "套餐 / 计量 / 估算账单 / 可选强配额"},
]


def catalog() -> list[dict]:
    return [dict(item) for item in CAPABILITIES]


def require_enabled() -> None:
    if not ECOSYSTEM_ENABLED:
        raise PermissionError("平台生态已关闭（ECOSYSTEM_ENABLED=false）。")


def status() -> dict:
    from src.ecosystem import billing, developer, market, store, tenant

    return {
        "enabled": bool(ECOSYSTEM_ENABLED),
        "capabilities": len(CAPABILITIES),
        **market.status(),
        **developer.status(),
        **tenant.status(),
        **billing.status(),
        "events": len(store.events(limit=1000)),
    }
