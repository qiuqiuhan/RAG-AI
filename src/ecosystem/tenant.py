"""多租户 SaaS：租户 = 一组用户 + 一组私有知识库 + 一份订阅。

关键取舍：不另建一套「租户内 ACL」。租户只负责「谁属于哪个组织」，
真正能不能读某个库，仍然由 src/access 的 owner/members/visibility 判定。
这样租户功能是加在现有隔离上的一层归属关系，而不是绕开隔离的第二条通路。

新增的租户成员不会自动获得任何库权限：必须由租户管理员通过 create_kb() 建库，
或显式走 access.grant()。这是故意的 —— 拉人进组织不等于把所有资料给他。
"""

from __future__ import annotations

import re
import secrets

from src import access, auth, oplog, usage as usagestore
from src import kb as kbstore
from src.config import ECOSYSTEM_ENABLED, ECOSYSTEM_SELF_SERVICE
from src.ecosystem import store

_ROLE_RANK = {"member": 1, "admin": 2, "owner": 3}
_ROLE_LABEL = {"member": "成员", "admin": "管理员", "owner": "所有者"}
_LEVEL_ROLE = {"read": 1, "write": 1, "admin": 2}


def _require_enabled() -> None:
    if not ECOSYSTEM_ENABLED:
        raise PermissionError("平台生态已关闭（ECOSYSTEM_ENABLED=false）。")


def _actor(user=None):
    who = user or auth.current_user()
    if not who or getattr(who, "is_guest", False):
        raise PermissionError("游客不能操作租户。")
    return who


def _slug(value: str) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", str(value or "").strip().lower()).strip("-")
    if len(text) < 2:
        raise ValueError("租户标识至少 2 位字母或数字。")
    return text[:32]


def create(name: str, slug: str = "", user=None, owner_id: str = "") -> dict:
    """创建租户。默认创建者就是所有者；只有管理员能替别人创建。"""
    _require_enabled()
    who = _actor(user)
    if not ECOSYSTEM_SELF_SERVICE and not who.is_admin:
        raise PermissionError("本实例关闭了租户自助注册，请联系管理员。")
    title = str(name or "").strip()
    if len(title) < 2:
        raise ValueError("租户名称至少 2 个字。")
    identifier = _slug(slug or title)
    if store.find("tenant", "slug", identifier):
        raise ValueError(f"租户标识「{identifier}」已被占用。")
    owner = owner_id or who.id
    if owner != who.id and not who.is_admin:
        raise PermissionError("不能把别人设为租户所有者。")
    # 单机模式（AUTH_ENABLED=false）下当前用户是 SYSTEM，它不在 users 表里，
    # 但确实是本机所有者；不特判的话 CLI 一建租户就会失败。
    target = auth.get_user(owner) or (auth.SYSTEM if owner == auth.SYSTEM.id else None)
    if target is None:
        raise ValueError("所有者账号不存在。")
    row = store.save(
        "tenant",
        {
            "id": store.new_id("tenant"),
            "name": title[:60],
            "slug": identifier,
            "owner_id": owner,
            "status": "active",
            "members": [
                {
                    "user_id": owner,
                    "username": target.username,
                    "role": "owner",
                    "role_label": _ROLE_LABEL["owner"],
                }
            ],
            "created_by": who.id,
        },
    )
    oplog.log("eco_tenant_create", target=row["id"], user=who, detail=identifier)
    store.log_event("tenant_create", tenant_id=row["id"], user_id=who.id)
    return row


def get(tenant_id: str) -> dict | None:
    return store.get("tenant", tenant_id)


def list_all(limit: int = 200) -> list[dict]:
    return store.list_all("tenant", limit=limit)


def visible(user=None) -> list[dict]:
    who = _actor(user)
    if who.is_admin:
        return list_all()
    return [row for row in list_all() if _role_of(row, who.id)]


def _role_of(tenant: dict, user_id: str) -> str:
    for item in tenant.get("members") or []:
        if item.get("user_id") == user_id:
            return str(item.get("role") or "member")
    return ""


def assert_member(tenant_id: str, user=None, level: str = "read") -> dict:
    """租户准入。level=admin 时要求 owner/admin 角色；管理员账号走全局旁路。"""
    who = _actor(user)
    row = get(tenant_id)
    if not row:
        raise KeyError(f"找不到租户 {tenant_id}")
    if who.is_admin:
        return row
    if row.get("status") != "active":
        raise PermissionError("租户已停用。")
    role = _role_of(row, who.id)
    need = _LEVEL_ROLE.get(level, 2)
    if not role or _ROLE_RANK.get(role, 0) < need:
        raise PermissionError(f"你不是该租户的{_ROLE_LABEL.get(level, '成员')}。")
    return row


def add_member(tenant_id: str, who_name: str, role: str = "member", user=None) -> dict:
    """按用户 id 或用户名拉人。只建归属，不自动授予任何知识库权限。"""
    _require_enabled()
    who = _actor(user)
    tenant = assert_member(tenant_id, who, level="admin")
    if role not in _ROLE_RANK or role == "owner":
        raise ValueError("成员角色只能是 admin 或 member；所有者请用转移接口。")
    key = str(who_name or "").strip()
    target = auth.get_user(key) or auth.find_user(key)
    if target is None:
        raise ValueError(f"找不到用户「{key}」。")
    members = [dict(item) for item in tenant.get("members") or []]
    for item in members:
        if item.get("user_id") == target.id:
            item["role"] = role
            item["role_label"] = _ROLE_LABEL[role]
            break
    else:
        members.append(
            {
                "user_id": target.id,
                "username": target.username,
                "role": role,
                "role_label": _ROLE_LABEL[role],
            }
        )
    tenant["members"] = members
    tenant = store.save("tenant", tenant)
    oplog.log("eco_tenant_member_add", target=tenant_id, user=who, detail=target.username)
    store.log_event("tenant_member_add", tenant_id=tenant_id, user_id=target.id)
    return tenant


def remove_member(tenant_id: str, member_id: str, user=None) -> dict:
    who = _actor(user)
    tenant = assert_member(tenant_id, who, level="admin")
    if member_id == tenant.get("owner_id"):
        raise ValueError("所有者不能移出租户。")
    members = [item for item in tenant.get("members") or [] if item.get("user_id") != member_id]
    if len(members) == len(tenant.get("members") or []):
        raise KeyError("该用户不是租户成员。")
    tenant["members"] = members
    tenant = store.save("tenant", tenant)
    # 归属与数据权限是两件事：移出租户要顺手收回该租户库上的授权
    for kb_id in _kb_ids(tenant):
        try:
            access.revoke(kb_id, member_id, by=who)
        except Exception:
            pass
    oplog.log("eco_tenant_member_remove", target=tenant_id, user=who, detail=member_id)
    return tenant


def _kb_ids(tenant: dict) -> list[str]:
    """租户库 = owner 或成员名下的库，且打了租户标记。"""
    tag = f"tenant:{tenant['id']}"
    rows = store.list_all("kbtconfig", limit=2000)
    tagged = {row.get("kb_id") for row in rows if tag in (row.get("tags") or [])}
    member_ids = {item.get("user_id") for item in tenant.get("members") or []}
    prefix = f"[{tenant.get('slug', '')}]"
    result = []
    for row in kbstore.list_all_knowledge_bases():
        kb_id = str(row.get("id") or "")
        # 只认打了租户标记的库，或早期版本按 [slug] 前缀建的库。
        # 不能用「成员名下的所有库」来判定，否则个人库会被算进租户账单。
        belongs = kb_id in tagged or (
            row.get("owner") in member_ids and str(row.get("name", "")).startswith(prefix)
        )
        if kb_id and belongs:
            result.append(kb_id)
    return result


def _effective_owner(tenant: dict) -> str:
    """SYSTEM 是虚拟管理员，不能当知识库 owner（access.transfer_owner 会查 users 表）。

    单机模式下落到一个本地服务账号上。否则会出现「建库人离组后仍因 owner 身份可读」
    的漏洞 —— 移出成员时只收回 grant，收不回 owner。
    """
    owner = str(tenant.get("owner_id") or "")
    if auth.get_user(owner):
        return owner
    if owner != auth.SYSTEM.id:
        return owner
    local = auth.find_user("eco_local")
    if local is None:
        local = auth.create_user(
            "eco_local",
            secrets.token_urlsafe(18),
            role="admin",
            name="生态本地账号",
        )
    return local.id


def create_kb(tenant_id: str, name: str, user=None) -> dict:
    """建租户库：先过订阅额度，再建真库并给成员授权，最后打租户标记。"""
    _require_enabled()
    who = _actor(user)
    tenant = assert_member(tenant_id, who, level="write")
    from src.ecosystem import billing

    error = billing.check_limit(tenant_id, "kb")
    if error:
        raise PermissionError(error)
    title = str(name or "").strip()
    if len(title) < 2:
        raise ValueError("知识库名称至少 2 个字。")
    created = kbstore.create_knowledge_base(f"[{tenant['slug']}] {title}", "租户知识库")
    kb_id = str(created.get("id") or "")
    # 顺序很关键：建库人此刻是 owner，必须先设可见性、先给成员授权，
    # 最后才转 owner。转完再授权就会因为没有 manage 权限而失败。
    access.set_visibility(kb_id, access.VIS_PRIVATE, by=who)
    for item in tenant.get("members") or []:
        member_id = str(item.get("user_id") or "")
        # SYSTEM 是虚拟账号，不在 users 表里，无法成为 grant 的对象；它天然是 admin。
        if member_id and auth.get_user(member_id):
            level = access.LEVEL_ADMIN if item.get("role") == "admin" else access.LEVEL_WRITE
            access.grant(kb_id, member_id, level, by=who)
    owner = _effective_owner(tenant)
    if owner != who.id:
        access.transfer_owner(kb_id, owner, by=who)
    store.save(
        "kbtconfig",
        {
            "id": kb_id,
            "kb_id": kb_id,
            "template_id": "",
            "name": title,
            "tenant_id": tenant_id,
            "tags": [f"tenant:{tenant_id}"],
            "chunk_strategy": "paragraph",
            "top_k": 4,
            "filters": {},
            "created_by": who.id,
        },
    )
    oplog.log("eco_tenant_kb_create", target=kb_id, user=who, detail=tenant_id)
    store.log_event("tenant_kb_create", tenant_id=tenant_id, kb_id=kb_id)
    return {"kb_id": kb_id, "name": created.get("name", title), "tenant_id": tenant_id}


def kbs(tenant_id: str, user=None) -> list[dict]:
    tenant = assert_member(tenant_id, user)
    wanted = set(_kb_ids(tenant))
    return [
        {"id": row.get("id"), "name": row.get("name"), "owner": row.get("owner")}
        for row in kbstore.list_knowledge_bases()
        if row.get("id") in wanted
    ]


def usage(tenant_id: str, period: str = "month", user=None) -> dict:
    who = _actor(user)
    tenant = assert_member(tenant_id, who)
    ids = [str(item.get("user_id") or "") for item in tenant.get("members") or []]
    rows = usagestore.by_user(period, user_id="")
    rows = [row for row in rows if row.get("user_id") in ids]
    return {
        "tenant_id": tenant_id,
        "period": period,
        "members": len(ids),
        "kbs": len(_kb_ids(tenant)),
        "llm_calls": sum(int(row.get("llm_calls") or 0) for row in rows),
        "tokens": sum(int(row.get("tokens") or 0) for row in rows),
        "api_requests": sum(int(row.get("api_requests") or 0) for row in rows),
        "cost": round(sum(float(row.get("cost") or 0) for row in rows), 4),
        "by_member": [
            {
                "user_id": row.get("user_id"),
                "username": row.get("username"),
                "llm_calls": row.get("llm_calls"),
                "tokens": row.get("tokens"),
                "api_requests": row.get("api_requests"),
                "cost": row.get("cost"),
            }
            for row in rows
        ],
    }


def status() -> dict:
    rows = list_all()
    return {
        "tenants": len(rows),
        "members": sum(len(row.get("members") or []) for row in rows),
        "self_service": bool(ECOSYSTEM_SELF_SERVICE),
    }
