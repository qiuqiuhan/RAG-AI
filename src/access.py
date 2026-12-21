"""知识库访问控制（多租户隔离的唯一判定处）。

为什么必须有这个模块：隔离不能靠「界面上不显示另一个库」来实现——
只要有人直接调接口、或者 Agent 工具里传了别的 kb_id，就能绕过界面。
所以判定必须下沉到**每次读写向量库之前**，由 `vector_store.get_collection()`
调用 `assert_read()`，任何路径（界面 / HTTP / CLI / Agent 工具）都绕不过去。

存储层还有第二道锁：每个知识库的向量集合名由 kb_id 派生（`myrag_<kb_id>_<指纹>`），
而 kb_id 只能从通过 ACL 校验的库列表里来，因此不存在「名字猜对了就能读」的情况。

权限模型：
    每个知识库一个 owner（创建者）+  成员表 {user_id: read|write} + visibility
        private  仅 owner 与成员可见（默认）
        public   任何已登录用户可读（只读，写入仍需 owner/成员）
    admin      全库可读写，可管理
    guest      只能读 public 库
"""

from __future__ import annotations

import time
from datetime import datetime

from src import auth
from src.auth import ROLE_ADMIN, ROLE_GUEST, User, current_user

LEVEL_READ = "read"
LEVEL_WRITE = "write"
LEVEL_ADMIN = "admin"
LEVEL_RANK = {LEVEL_READ: 1, LEVEL_WRITE: 2, LEVEL_ADMIN: 3}
LEVEL_LABEL = {LEVEL_READ: "只读", LEVEL_WRITE: "可写", LEVEL_ADMIN: "管理员"}

VIS_PRIVATE = "private"
VIS_PUBLIC = "public"
VIS_LABEL = {VIS_PRIVATE: "私有", VIS_PUBLIC: "全员可见"}


class AccessDenied(PermissionError):
    """无权限。界面展示 message，接口回 403。"""


def _registry():
    """延迟导入：kb.py 依赖 config，access 依赖 kb，避免模块级循环。"""
    from src import kb

    return kb


def _entry(kb_id: str) -> dict | None:
    for item in _registry()._raw_list():
        if item.get("id") == kb_id:
            return item
    return None


def owner_of(kb_id: str) -> str:
    entry = _entry(kb_id) or {}
    return str(entry.get("owner") or "")


def visibility_of(kb_id: str) -> str:
    entry = _entry(kb_id) or {}
    return str(entry.get("visibility") or VIS_PUBLIC)


def members_of(kb_id: str) -> dict:
    entry = _entry(kb_id) or {}
    members = entry.get("members") or {}
    return dict(members) if isinstance(members, dict) else {}


def level_of(user: User, kb_id: str) -> str | None:
    """返回该用户对这个库的权限级别，没有权限返回 None。"""
    if user is None:
        return None
    if user.id in {"system"} or user.role == ROLE_ADMIN:
        return LEVEL_ADMIN

    entry = _entry(kb_id)
    if entry is None:
        return None

    owner = str(entry.get("owner") or "")
    if owner and owner == user.id:
        return LEVEL_ADMIN
    if not owner:
        # 迁移前建的老库没有 owner。按「管理员私有」处理，
        # 否则企业环境里任何登录用户都能写默认库 —— 那等于没有隔离。
        # 需要共享时由管理员显式授权或改成 public。
        return None

    members = entry.get("members") or {}
    granted = members.get(user.id) if isinstance(members, dict) else None
    if granted in LEVEL_RANK:
        if user.role == ROLE_GUEST:
            return LEVEL_READ if granted != LEVEL_ADMIN else LEVEL_READ
        return granted

    if str(entry.get("visibility") or VIS_PUBLIC) == VIS_PUBLIC:
        return LEVEL_READ
    return None


def can_read(user: User, kb_id: str) -> bool:
    return level_of(user, kb_id) is not None


def can_write(user: User, kb_id: str) -> bool:
    level = level_of(user, kb_id)
    return level in {LEVEL_WRITE, LEVEL_ADMIN}


def can_manage(user: User, kb_id: str) -> bool:
    return level_of(user, kb_id) == LEVEL_ADMIN


def assert_read(kb_id: str, user: User | None = None) -> str:
    who = user or current_user()
    if not can_read(who, kb_id):
        _deny(who, kb_id, "读取")
    return kb_id


def assert_write(kb_id: str, user: User | None = None) -> str:
    who = user or current_user()
    if not can_write(who, kb_id):
        _deny(who, kb_id, "写入")
    return kb_id


def assert_manage(kb_id: str, user: User | None = None) -> str:
    who = user or current_user()
    if not can_manage(who, kb_id):
        _deny(who, kb_id, "管理")
    return kb_id


def _deny(user: User, kb_id: str, action: str) -> None:
    name = (user.display if user else "未登录") or "未登录"
    raise AccessDenied(f"当前账号（{name}）没有{action}知识库「{kb_id}」的权限。")


def visible_kbs(user: User | None = None) -> list[dict]:
    """该用户能看到的库（含权限级别，界面据此决定按钮是否可点）。"""
    who = user or current_user()
    result = []
    for item in _registry()._raw_list():
        level = level_of(who, item["id"])
        if level is None:
            continue
        result.append(
            {
                **item,
                "my_level": level,
                "my_level_label": LEVEL_LABEL.get(level, level),
                "owner": item.get("owner") or "",
                "visibility": item.get("visibility") or VIS_PUBLIC,
            }
        )
    return result


def visible_kb_ids(user: User | None = None) -> list[str]:
    return [item["id"] for item in visible_kbs(user)]


def default_kb_for(user: User | None = None) -> str | None:
    """该用户的默认库：优先自己建的，其次任意可写的，最后任意可读的。"""
    who = user or current_user()
    items = visible_kbs(who)
    if not items:
        return None
    for item in items:
        if str(item.get("owner") or "") == who.id:
            return item["id"]
    for item in items:
        if item["my_level"] in {LEVEL_WRITE, LEVEL_ADMIN}:
            return item["id"]
    return items[0]["id"]


# ---------------------------- 授权管理 ----------------------------


def grant(kb_id: str, user_id: str, level: str = LEVEL_READ, by: User | None = None) -> None:
    if level not in LEVEL_RANK:
        raise ValueError(f"未知权限级别：{level}")
    manager = by or current_user()
    assert_manage(kb_id, manager)
    if auth.get_user(user_id) is None:
        raise ValueError("用户不存在。")

    entry = _entry(kb_id)
    if entry is None:
        raise KeyError(f"找不到知识库：{kb_id}")
    members = dict(entry.get("members") or {})
    members[user_id] = level
    _registry().set_members(kb_id, members)


def revoke(kb_id: str, user_id: str, by: User | None = None) -> None:
    manager = by or current_user()
    assert_manage(kb_id, manager)
    entry = _entry(kb_id)
    if entry is None:
        raise KeyError(f"找不到知识库：{kb_id}")
    members = dict(entry.get("members") or {})
    members.pop(user_id, None)
    _registry().set_members(kb_id, members)


def set_visibility(kb_id: str, visibility: str, by: User | None = None) -> None:
    if visibility not in VIS_LABEL:
        raise ValueError(f"未知可见性：{visibility}")
    manager = by or current_user()
    assert_manage(kb_id, manager)
    if _entry(kb_id) is None:
        raise KeyError(f"找不到知识库：{kb_id}")
    _registry().set_visibility(kb_id, visibility)


def transfer_owner(kb_id: str, user_id: str, by: User | None = None) -> None:
    manager = by or current_user()
    assert_manage(kb_id, manager)
    if auth.get_user(user_id) is None:
        raise ValueError("用户不存在。")
    if _entry(kb_id) is None:
        raise KeyError(f"找不到知识库：{kb_id}")
    _registry().set_owner(kb_id, user_id)


def summary(kb_id: str) -> dict:
    """给管理面板用：owner 名字、成员名单、可见性。"""
    entry = _entry(kb_id) or {}
    members = entry.get("members") or {}
    rows = []
    for user_id, level in (members.items() if isinstance(members, dict) else []):
        user = auth.get_user(user_id)
        rows.append(
            {
                "user_id": user_id,
                "username": user.username if user else user_id,
                "name": user.display if user else "（已删除）",
                "level": level,
                "level_label": LEVEL_LABEL.get(level, level),
            }
        )
    owner_id = str(entry.get("owner") or "")
    owner = auth.get_user(owner_id) if owner_id else None
    return {
        "owner_id": owner_id,
        "owner": owner.display if owner else ("（系统）" if not owner_id else "（已删除）"),
        "visibility": entry.get("visibility") or VIS_PUBLIC,
        "visibility_label": VIS_LABEL.get(entry.get("visibility") or VIS_PUBLIC, ""),
        "members": sorted(rows, key=lambda r: r["level"], reverse=True),
    }


def audit_hint(note: str) -> str:
    """日志里带一行可读的授权变更说明，排查「谁给谁开了权限」。"""
    return f"[{datetime.now():%Y-%m-%d %H:%M}] {note} {int(time.time())}"
