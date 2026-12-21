"""多知识库：每个库拥有独立的上传目录与登记表，向量集合按库前缀隔离。

目录结构：

    data/
      knowledge_bases.json      # 库列表
      kb_state.json             # 当前选中的库
      kb/<kb_id>/uploads/       # 原始文件 + documents.json
      chroma/                   # 统一向量库，集合名 myrag_<kb_id>_<指纹>

为什么向量库不按库分目录：Windows 上 sqlite 文件会被 Chroma 客户端占用，
删库时 rmtree 容易失败；共用一个目录、按集合名区分，删库只需要
delete_collection + 删上传目录，干净且不会留下半个库。

旧版单库数据（data/uploads）会在首次运行时自动迁移到 data/kb/default，
data/chroma 沿用，默认库的集合名与旧版一致，已有索引不需要重建。
"""

from __future__ import annotations

import contextvars
import json
import re
import shutil
import time
import uuid
from datetime import datetime
from pathlib import Path

from src import db
from src.config import (
    DEFAULT_KB_ID,
    DEFAULT_KB_NAME,
    KB_DIR,
    UPLOAD_DIR,
)

_NAME_LIMIT = 30
_initialized = False

# 请求级的「当前库」：HTTP 服务器是多线程的，同一用户的两个并发请求
# 可能一个带 X-KB-Id=A、一个带 X-KB-Id=B。若都写进 kb_state 这一份持久状态，
# 后写的会覆盖先写的，前一个请求中途就串到 B 库去了。
# 用 contextvar 让「本次请求用哪个库」跟线程/任务走，持久的 kb_state 只保留给
# 界面切换器用。底层写入口仍接受显式 kb_id，这里只是没有显式指定时的兜底。
_request_kb: contextvars.ContextVar[str] = contextvars.ContextVar("myrag_request_kb", default="")


def bind_request_kb(kb_id: str):
    """绑定本次请求/任务使用的库，返回 token 供 reset。空串表示取消绑定。"""
    return _request_kb.set(str(kb_id or ""))


def reset_request_kb(token) -> None:
    _request_kb.reset(token)


def request_kb_id() -> str:
    """仅看请求级绑定，不回落到持久状态。用于日志与调试。"""
    return _request_kb.get()


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def _read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return default


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _clean_name(name: str) -> str:
    cleaned = re.sub(r"\s+", " ", str(name or "")).strip()
    if not cleaned:
        raise ValueError("知识库名称不能为空。")
    if len(cleaned) > _NAME_LIMIT:
        raise ValueError(f"知识库名称不能超过 {_NAME_LIMIT} 个字符。")
    return cleaned


def kb_paths(kb_id: str | None = None) -> dict[str, Path]:
    """返回某个库的上传目录与登记表（默认当前库）。

    向量库统一放在 data/chroma，用集合名区分库，不在这里。
    """
    resolved = kb_id or active_kb_id()
    root = KB_DIR / resolved
    uploads = root / "uploads"
    return {
        "root": root,
        "uploads": uploads,
        "registry": uploads / "documents.json",
    }


def _ensure_paths(kb_id: str) -> dict[str, Path]:
    paths = kb_paths(kb_id)
    for key in ("root", "uploads"):
        paths[key].mkdir(parents=True, exist_ok=True)
    return paths


def _legacy_has_data() -> bool:
    """旧版 data/uploads 里是否真的有文档（空目录不迁移）。"""
    registry = UPLOAD_DIR / "documents.json"
    try:
        if registry.exists() and json.loads(registry.read_text(encoding="utf-8")):
            return True
    except (json.JSONDecodeError, OSError):
        pass
    try:
        return any(item.name != ".gitkeep" for item in UPLOAD_DIR.iterdir())
    except OSError:
        return False


def _migrate_legacy() -> None:
    """把旧的单库数据搬进 data/kb/default，只做一次。"""
    target = KB_DIR / DEFAULT_KB_ID
    if target.exists():
        return

    target.mkdir(parents=True, exist_ok=True)
    if _legacy_has_data():
        destination = target / "uploads"
        if not destination.exists() and UPLOAD_DIR.exists():
            try:
                shutil.move(str(UPLOAD_DIR), str(destination))
            except OSError:
                # 迁移失败时保留旧目录，宁可下次再试也不要丢文件
                pass


def _ensure_registry_file() -> None:
    for kb in _raw_list():
        registry = kb_paths(kb["id"])["registry"]
        if not registry.exists():
            uploads = registry.parent
            uploads.mkdir(parents=True, exist_ok=True)
            _write_json(registry, [])


def _raw_list() -> list[dict]:
    """库列表来自数据库，按创建顺序稳定排序（sort 列保证改名/授权不打乱顺序）。"""
    rows = db.query(
        "SELECT id, name, created_at, description, owner, visibility, members"
        " FROM knowledge_bases ORDER BY sort ASC, created_at ASC"
    )
    items = []
    for row in rows:
        item = dict(row)
        try:
            item["members"] = json.loads(item.get("members") or "{}")
        except (TypeError, ValueError):
            item["members"] = {}
        if not isinstance(item["members"], dict):
            item["members"] = {}
        items.append(item)
    return items


def _purge_trash() -> None:
    """清掉上次删除失败留下的 .trash-* 目录。"""
    for item in KB_DIR.glob(".trash-*"):
        shutil.rmtree(item, ignore_errors=True)


def _remove_tree(path: Path) -> bool:
    for _ in range(3):
        try:
            shutil.rmtree(path)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            time.sleep(0.2)
    # 仍然删不掉（文件被占用）：改名成 .trash-*，下次启动再清
    try:
        path.rename(path.with_name(f".trash-{path.name}-{int(time.time())}"))
    except OSError:
        pass
    return False


def ensure_layout() -> None:
    """首次启动：迁移旧数据、建立默认库、补齐目录。"""
    global _initialized
    if _initialized:
        return

    _migrate_legacy()
    _purge_trash()

    items = _raw_list()
    if not items:
        entry = {
            "id": DEFAULT_KB_ID,
            "name": DEFAULT_KB_NAME,
            "created_at": _now(),
            "description": "",
            # 默认库不设 owner（视为管理员私有），避免升级上来的老数据突然公开
            "owner": "",
            "visibility": "private",
            "members": {},
            "sort": 0,
        }
        db.upsert(
            "knowledge_bases",
            "id",
            {**entry, "members": json.dumps({}, ensure_ascii=False)},
        )
        items = [entry]

    for kb in items:
        _ensure_paths(kb["id"])

    state = db.get_setting("kb_state", {}) or {}
    active = state.get("active") if isinstance(state, dict) else None
    known = {kb["id"] for kb in items}
    if active not in known:
        state = state if isinstance(state, dict) else {}
        state["active"] = items[0]["id"]
        db.set_setting("kb_state", state)

    _ensure_registry_file()
    _initialized = True


def list_knowledge_bases(accessible_only: bool = True) -> list[dict]:
    """当前用户能访问到的库。

    隔离的第一层：界面、CLI、HTTP 都从这里取库列表，
    拿不到的库不会出现在切换器里，也切不过去。
    """
    ensure_layout()
    items = _raw_list()
    if not accessible_only:
        return items
    from src import access

    return [item for item in items if access.can_read(access.current_user(), item["id"])]


def list_all_knowledge_bases() -> list[dict]:
    """跳过 ACL 的全量列表，只给管理面板和内部统计用。"""
    ensure_layout()
    return _raw_list()


def get_knowledge_base(kb_id: str) -> dict:
    for kb in list_knowledge_bases():
        if kb["id"] == kb_id:
            return kb
    raise KeyError(f"找不到知识库：{kb_id}")


def active_kb_id() -> str:
    """当前用户选中的库。

    多用户下一份全局状态会互相打架，所以 kb_state 里按 user_id 分开记：
        {"active": "default", "users": {"u-xxxx": "kb-yyyy"}}
    老格式（只有 active）仍然能读，兼容单用户升级上来的场景。
    """
    ensure_layout()
    from src import access

    user = access.current_user()

    # 请求级绑定优先（API 按 X-KB-Id 设定），且同样要过 ACL ——
    # contextvar 是服务端自己设的，但值追根究底来自客户端参数，不能信任。
    bound = _request_kb.get()
    if bound and access.can_read(user, bound):
        return bound

    state = db.get_setting("kb_state", {}) or {}
    state = state if isinstance(state, dict) else {}
    per_user = state.get("users") if isinstance(state.get("users"), dict) else {}

    chosen = per_user.get(user.id) or state.get("active")
    if chosen and access.can_read(user, chosen):
        return chosen

    fallback = access.default_kb_for(user)
    if fallback:
        return fallback
    # 一个库都看不到（例如访客还没有 public 库）：返回 id 而不是崩，
    # 上层会渲染「没有可用的知识库」
    items = _raw_list()
    return items[0]["id"] if items else DEFAULT_KB_ID


def active_kb() -> dict:
    kb_id = active_kb_id()
    try:
        info = get_knowledge_base(kb_id)
    except KeyError:
        info = {"id": kb_id, "name": kb_id, "created_at": _now()}
    return {**info, **kb_paths(kb_id)}


def set_active_kb(kb_id: str) -> None:
    from src import access

    # 先判权限再判存在：无权限的库统一回「没有权限」，
    # 不用「找不到」这种含糊说法，避免调用方误以为 id 写错了
    access.assert_read(kb_id)
    get_knowledge_base(kb_id)
    state = db.get_setting("kb_state", {}) or {}
    state = state if isinstance(state, dict) else {}
    per_user = state.get("users") if isinstance(state.get("users"), dict) else {}
    per_user[access.current_user().id] = kb_id
    state["users"] = per_user
    state.setdefault("active", kb_id)
    db.set_setting("kb_state", state)


def create_knowledge_base(name: str, description: str = "") -> dict:
    from src import access

    cleaned = _clean_name(name)
    items = list_all_knowledge_bases()
    if any(item.get("name") == cleaned for item in items):
        raise ValueError(f"已经有一个叫「{cleaned}」的知识库了。")

    owner = access.current_user()
    entry = {
        "id": f"kb-{uuid.uuid4().hex[:8]}",
        "name": cleaned,
        "created_at": _now(),
        "description": str(description or "").strip(),
        # 新建的库默认私有：只有创建者能看，要共享得显式授权
        "owner": owner.id if owner else "",
        "visibility": access.VIS_PRIVATE,
        "members": {},
    }
    db.upsert(
        "knowledge_bases",
        "id",
        {
            **entry,
            "members": json.dumps({}, ensure_ascii=False),
            "sort": len(items),
        },
    )
    _ensure_paths(entry["id"])
    _write_json(kb_paths(entry["id"])["registry"], [])
    return entry


def rename_knowledge_base(kb_id: str, name: str) -> dict:
    from src import access

    access.assert_manage(kb_id)
    cleaned = _clean_name(name)
    items = list_all_knowledge_bases()
    if any(item.get("name") == cleaned and item["id"] != kb_id for item in items):
        raise ValueError(f"已经有一个叫「{cleaned}」的知识库了。")

    for item in items:
        if item["id"] == kb_id:
            db.execute(
                "UPDATE knowledge_bases SET name = ? WHERE id = ?", (cleaned, kb_id)
            )
            item = {**item, "name": cleaned}
            return item
    raise KeyError(f"找不到知识库：{kb_id}")


def delete_knowledge_base(kb_id: str, confirm: bool = False) -> None:
    """删除库及其全部文件。必须显式 confirm=True，且要有管理权限。"""
    if not confirm:
        raise ValueError("删除知识库需要二次确认。")
    from src import access

    access.assert_manage(kb_id)

    items = list_all_knowledge_bases()
    if len(items) <= 1:
        raise ValueError("至少要保留一个知识库。")
    if not any(item["id"] == kb_id for item in items):
        raise KeyError(f"找不到知识库：{kb_id}")

    remaining = [item for item in items if item["id"] != kb_id]
    db.execute("DELETE FROM knowledge_bases WHERE id = ?", (kb_id,))

    # 先删向量集合（此时客户端可用），再删上传目录
    try:
        from src.vector_store import delete_kb_collections

        delete_kb_collections(kb_id)
    except Exception:
        pass

    root = KB_DIR / kb_id
    if root.exists():
        _remove_tree(root)

    state = db.get_setting("kb_state", {}) or {}
    if isinstance(state, dict):
        per_user = state.get("users") if isinstance(state.get("users"), dict) else {}
        per_user = {k: v for k, v in per_user.items() if v != kb_id}
        state["users"] = per_user
        if state.get("active") == kb_id:
            state["active"] = remaining[0]["id"]
        db.set_setting("kb_state", state)


def set_members(kb_id: str, members: dict) -> None:
    """更新授权名单（access.grant/revoke 的唯一写入口）。"""
    db.execute(
        "UPDATE knowledge_bases SET members = ? WHERE id = ?",
        (json.dumps(members or {}, ensure_ascii=False), kb_id),
    )


def set_visibility(kb_id: str, visibility: str) -> None:
    db.execute(
        "UPDATE knowledge_bases SET visibility = ? WHERE id = ?", (visibility, kb_id)
    )


def set_owner(kb_id: str, owner_id: str) -> None:
    db.execute("UPDATE knowledge_bases SET owner = ? WHERE id = ?", (owner_id, kb_id))


def document_count(kb_id: str | None = None) -> int:
    """只读登记表，不打开向量库，用于切换器上显示「N 篇」。"""
    items = _read_json(kb_paths(kb_id)["registry"], [])
    return len(items) if isinstance(items, list) else 0


def delete_all_knowledge_bases_for_tests() -> None:
    global _initialized
    shutil.rmtree(KB_DIR, ignore_errors=True)
    try:
        db.database().clear("knowledge_bases")
        db.set_setting("kb_state", {})
    except Exception:
        pass
    _initialized = False


ensure_layout()
