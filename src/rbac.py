"""功能级 RBAC：角色 → 能力点映射，可配置覆盖。

项目已有的 access.py 是「数据权限」——谁能读写哪个知识库；本模块是「功能权限」——
谁能进管理后台、谁能改用户、谁能看日志、谁能调 Agent。两者正交，互不替代。

默认映射（可用 set_role_caps 覆盖，存 db settings）：
    admin  全开
    user   问答 / 检索 / 技能 / Agent / 工作流 / 知识管理 / 导出
    guest  问答 / 检索（只读类）

设计：
- capabilities 是代码里的固定清单；角色名沿用 auth.ROLE_RANK（admin/user/guest），
  不新增角色类型，避免和现有用户表、界面下拉脱节。
- 映射存 settings 的 "rbac_role_caps"：{role: [cap, ...]}。
- has() 一律返回 bool；未知角色/能力一律拒绝（fail closed）。
- RBAC_ENABLED=false 时回落老行为：admin 全开，非 admin 只保留基础问答能力。
"""

from __future__ import annotations

from src import auth, db
from src.config import RBAC_ENABLED

# 能力点清单（顺序即界面展示顺序）
CAPS: tuple[str, ...] = (
    "query",          # 知识库问答
    "search",         # 只检索不生成
    "upload",         # 上传 / 删除文档
    "skill",          # 运行技能
    "agent",          # Agent 模式
    "workflow",       # 工作流
    "knowledge",      # 知识管理（版本/摘要/图谱）
    "export",         # 导出对话 / 引用
    "memory",         # 长期记忆
    "admin_users",    # 管理用户与角色
    "admin_keys",     # 管理 API Key
    "admin_logs",     # 查看系统日志 / 操作日志
    "admin_metrics",  # 查看监控 / 统计 / 评估
    "admin_system",   # 系统管理面板（配额 / 角色 / 日志）
)

CAP_LABEL = {
    "query": "知识库问答",
    "search": "检索",
    "upload": "上传文档",
    "skill": "运行技能",
    "agent": "Agent 模式",
    "workflow": "工作流",
    "knowledge": "知识管理",
    "export": "导出",
    "memory": "长期记忆",
    "admin_users": "管理用户",
    "admin_keys": "管理 API Key",
    "admin_logs": "查看日志",
    "admin_metrics": "查看监控与统计",
    "admin_system": "系统管理",
}

_DEFAULT_CAPS: dict[str, tuple[str, ...]] = {
    auth.ROLE_ADMIN: CAPS,
    auth.ROLE_USER: (
        "query", "search", "upload", "skill", "agent", "workflow",
        "knowledge", "export", "memory",
    ),
    auth.ROLE_GUEST: ("query", "search"),
}

_SETTING_KEY = "rbac_role_caps"


def defaults() -> dict[str, list[str]]:
    return {role: list(caps) for role, caps in _DEFAULT_CAPS.items()}


def role_caps(role: str) -> list[str]:
    """某角色当前的能力列表（已配置覆盖优先，非法值过滤掉）。"""
    configured = db.get_setting(_SETTING_KEY, {}) or {}
    raw = configured.get(role) if isinstance(configured, dict) else None
    if raw is None:
        raw = _DEFAULT_CAPS.get(role, ())
    if not isinstance(raw, (list, tuple)):
        raw = ()
    return [cap for cap in raw if cap in CAPS]


def all_role_caps() -> dict[str, list[str]]:
    return {role: role_caps(role) for role in auth.ROLE_RANK}


def set_role_caps(role: str, caps: list[str]) -> dict[str, list[str]]:
    if role not in auth.ROLE_RANK:
        raise ValueError(f"未知角色 {role}")
    configured = db.get_setting(_SETTING_KEY, {}) or {}
    if not isinstance(configured, dict):
        configured = {}
    configured[role] = [cap for cap in (caps or []) if cap in CAPS]
    db.set_setting(_SETTING_KEY, configured)
    return all_role_caps()


def reset() -> dict[str, list[str]]:
    db.set_setting(_SETTING_KEY, {})
    return all_role_caps()


def has(user, capability: str) -> bool:
    """用户是否具备某能力。user 可为 None / User，fail closed。"""
    if capability not in CAPS:
        return False
    if user is None:
        user = auth.peek_user() or auth.SYSTEM
    if getattr(user, "is_admin", False):
        return True
    if not RBAC_ENABLED:
        # 老行为：非管理员仅保留基础能力
        return capability in ("query", "search")
    return capability in role_caps(str(getattr(user, "role", "")))


def require(user, capability: str) -> None:
    if not has(user, capability):
        raise PermissionError(f"当前角色无权使用「{CAP_LABEL.get(capability, capability)}」。")


def summary() -> dict:
    return {
        "enabled": bool(RBAC_ENABLED),
        "caps": [{"id": cap, "label": CAP_LABEL[cap]} for cap in CAPS],
        "roles": {
            role: {
                "label": auth.ROLE_LABEL.get(role, role),
                "caps": role_caps(role),
            }
            for role in auth.ROLE_RANK
        },
    }
