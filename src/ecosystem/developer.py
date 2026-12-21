"""开放开发者平台：开发者 → 应用 → API Key → Webhook → 文档。

这里只做「发行与治理」，不重复实现鉴权：
    - 真正的 Key 校验走 src/api_keys.verify（sha256 存哈希，明文只返回一次）
    - 真正的数据权限走 src/access（用户 ACL ∩ Key scope）
    - 真正的配额走 src/usage.set_quota
开发者平台如果自己再发一套 token，等于开了第二个、而且没人审计的认证后门。

应用停用会吊销已签发的 Key，这是故意的：只改自己库里的 status 而 Key 仍然有效，
停用就是假的。重新启用必须重新签发 Key，界面与 CLI 都要提示这一步。
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from urllib.parse import urlparse

from src import access, api_keys, auth, oplog
from src.config import ECOSYSTEM_ENABLED
from src.ecosystem import store

_SCOPES = {"query", "search", "upload", "skill", "agent", "workflow", "knowledge", "export"}
_WEBHOOK_EVENTS = {"document.ingested", "query.answered", "kb.updated", "invoice.created"}


def _require_enabled() -> None:
    if not ECOSYSTEM_ENABLED:
        raise PermissionError("平台生态已关闭（ECOSYSTEM_ENABLED=false）。")


def _actor(user=None):
    who = user or auth.current_user()
    if not who or getattr(who, "is_guest", False):
        raise PermissionError("游客不能操作开发者平台。")
    return who


def _hash(value: str) -> str:
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()


def register(name: str, email: str = "", org: str = "", user=None) -> dict:
    """注册开发者。默认待审核；审核通过后才能创建应用。"""
    _require_enabled()
    who = _actor(user)
    title = str(name or "").strip()
    if len(title) < 2:
        raise ValueError("开发者名称至少 2 个字。")
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise ValueError("邮箱格式不正确。")
    row = store.save(
        "developer",
        {
            "name": title[:40],
            "email": str(email or "").strip()[:120],
            "org": str(org or "").strip()[:80],
            "owner_id": who.id,
            "status": "pending",
            "reviewed_by": "",
        },
    )
    oplog.log("eco_developer_register", target=row["id"], user=who)
    store.log_event("developer_register", developer_id=row["id"], user_id=who.id)
    return row


def approve(developer_id: str, ok: bool = True, user=None) -> dict:
    """审核开发者。只有管理员能批，且不能由开发者本人自批。"""
    who = _actor(user)
    if not who.is_admin:
        raise PermissionError("开发者审核需要管理员权限。")
    row = store.get("developer", developer_id)
    if not row:
        raise KeyError(f"找不到开发者 {developer_id}")
    if row.get("owner_id") == who.id and not who.username == "system":
        raise PermissionError("不能审核自己注册的开发者。")
    row["status"] = "approved" if ok else "rejected"
    row["reviewed_by"] = who.id
    row = store.save("developer", row)
    oplog.log("eco_developer_review", target=developer_id, user=who, ok=bool(ok))
    store.log_event("developer_review", developer_id=developer_id, ok=bool(ok), user_id=who.id)
    return row


def developers(user=None, limit: int = 100) -> list[dict]:
    who = _actor(user)
    rows = store.list_all("developer", limit=limit)
    if who.is_admin:
        return rows
    return [row for row in rows if row.get("owner_id") == who.id]


def _owned_developer(developer_id: str, who) -> dict:
    row = store.get("developer", developer_id)
    if not row:
        raise KeyError(f"找不到开发者 {developer_id}")
    if row.get("owner_id") != who.id and not who.is_admin:
        raise PermissionError("只能操作自己的开发者账号。")
    if row.get("status") != "approved":
        raise PermissionError("开发者尚未审核通过，不能创建应用。")
    return row


def create_app(
    developer_id: str,
    name: str,
    kb_ids: list[str] | None = None,
    scopes: list[str] | None = None,
    rpm: int = 0,
    tenant_id: str = "",
    user=None,
) -> tuple[dict, str]:
    """创建应用。scope 是知识库 id 列表；空表示继承用户全部可见库。"""
    _require_enabled()
    who = _actor(user)
    dev = _owned_developer(developer_id, who)
    title = str(name or "").strip()
    if len(title) < 2:
        raise ValueError("应用名称至少 2 个字。")

    targets = [str(item) for item in (kb_ids or []) if str(item)]
    for kb_id in targets:
        # 开发者不能给自己授予比账号本身更大的库权限
        access.assert_read(kb_id, user=who)
    scope = targets or ["*"]
    wanted = [str(item) for item in (scopes or []) if str(item) in _SCOPES]

    client_id = f"app-{secrets.token_hex(8)}"
    secret = secrets.token_urlsafe(32)
    row = store.save(
        "app",
        {
            "id": client_id,
            "client_id": client_id,
            "secret_hash": _hash(secret),
            "name": title[:60],
            "developer_id": developer_id,
            "owner_id": dev["owner_id"],
            "tenant_id": str(tenant_id or ""),
            "scopes": scope,
            "capabilities": wanted,
            "rpm": max(0, int(rpm or 0)),
            "status": "pending_key",
            "key_id": "",
            "key_preview": "",
            "suspended_reason": "",
        },
    )
    oplog.log("eco_app_create", target=client_id, user=who)
    store.log_event("app_create", app_id=client_id, developer_id=developer_id, user_id=who.id)
    return row, secret


def apps(user=None, limit: int = 100) -> list[dict]:
    who = _actor(user)
    rows = store.list_all("app", limit=limit)
    if who.is_admin:
        return rows
    return [row for row in rows if row.get("owner_id") == who.id]


def _owned_app(app_id: str, who) -> dict:
    row = store.get("app", app_id)
    if not row:
        raise KeyError(f"找不到应用 {app_id}")
    if row.get("owner_id") != who.id and not who.is_admin:
        raise PermissionError("只能操作自己的应用。")
    return row


def verify_app(client_id: str, client_secret: str) -> dict:
    """校验 client_id + client_secret。只读校验，不代替 API Key 的 Bearer 鉴权。"""
    row = store.get("app", str(client_id or "").strip())
    if not row or row.get("status") == "suspended":
        raise PermissionError("应用不存在或已停用。")
    if not hmac.compare_digest(row.get("secret_hash", ""), _hash(client_secret)):
        raise PermissionError("应用密钥不正确。")
    return row


def _key_owner_id(owner_id: str) -> str:
    """单机模式下 SYSTEM 不在 users 表里，而 API Key 必须挂在真实用户上。

    这里创建一个专用的本地服务账号（随机密码，不打印），让 Key 仍有明确归属与 ACL；
    不能图省事把 Key 挂到 SYSTEM —— 那会让所有审计里的调用人变成 system。
    """
    if auth.get_user(owner_id):
        return owner_id
    if owner_id != auth.SYSTEM.id:
        raise ValueError("应用所属账号不存在，无法签发 Key。")
    local = auth.find_user("eco_local")
    if local is None:
        local = auth.create_user(
            "eco_local",
            secrets.token_urlsafe(18),
            role="admin",
            name="生态本地账号",
        )
    return local.id


def issue_key(app_id: str, user=None) -> tuple[dict, str]:
    """给应用签一张 API Key。明文只返回一次，库里只留 id 与预览。"""
    _require_enabled()
    who = _actor(user)
    row = _owned_app(app_id, who)
    if row.get("status") == "suspended":
        raise PermissionError("应用已停用，停用状态下不能签 Key。")
    if row.get("key_id"):
        raise ValueError("该应用已有 Key。请先吊销，再重新签发。")
    if row.get("tenant_id"):
        from src.ecosystem import billing

        error = billing.check_limit(row["tenant_id"], "app")
        if error:
            raise PermissionError(error)
    key_record, plaintext = api_keys.create_key(
        f"app:{row['name']}",
        _key_owner_id(row["owner_id"]),
        scopes=row.get("scopes") or ["*"],
        rpm=row.get("rpm") or 0,
    )
    row["key_id"] = key_record["id"]
    row["key_preview"] = key_record.get("preview", "")
    row["status"] = "active"
    row = store.save("app", row)
    oplog.log("eco_app_key_issue", target=app_id, user=who)
    store.log_event("app_key_issue", app_id=app_id, key_id=key_record["id"], user_id=who.id)
    return row, plaintext


def revoke_key(app_id: str, user=None) -> dict:
    """吊销 Key，但不停用应用 —— 吊销后可以重新签发。"""
    who = _actor(user)
    row = _owned_app(app_id, who)
    if not row.get("key_id"):
        raise ValueError("该应用还没有签发过 Key。")
    api_keys.revoke(row["key_id"], who)
    row["key_id"] = ""
    row["key_preview"] = ""
    row["status"] = "pending_key"
    row = store.save("app", row)
    store.log_event("app_key_revoke", app_id=app_id, user_id=who.id)
    return row


def suspend(app_id: str, reason: str = "", user=None) -> dict:
    """停用必须真吊销 Key，否则 status 只是自欺欺人。"""
    who = _actor(user)
    row = _owned_app(app_id, who)
    if row.get("key_id"):
        api_keys.revoke(row["key_id"], who)
    row["key_id"] = ""
    row["key_preview"] = ""
    row["status"] = "suspended"
    row["suspended_reason"] = str(reason or "")[:200]
    row = store.save("app", row)
    oplog.log("eco_app_suspend", target=app_id, user=who, detail=row["suspended_reason"])
    store.log_event("app_suspend", app_id=app_id, user_id=who.id)
    return row


def resume(app_id: str, user=None) -> dict:
    """恢复只是解开停用标记；调用方必须重新签发 Key，旧 Key 不会复活。"""
    who = _actor(user)
    row = _owned_app(app_id, who)
    if row.get("status") != "suspended":
        raise ValueError("应用没有处于停用状态。")
    row["status"] = "pending_key"
    row["suspended_reason"] = ""
    row = store.save("app", row)
    return row


def register_webhook(app_id: str, url: str, event_names: list[str], user=None) -> dict:
    """登记事件回调。签名沿用 HMAC-SHA256，不自己实现分组密码。"""
    _require_enabled()
    who = _actor(user)
    row = _owned_app(app_id, who)
    parsed = urlparse(str(url or ""))
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("回调地址必须是合法的 http(s) URL。")
    chosen = [str(name) for name in (event_names or []) if str(name) in _WEBHOOK_EVENTS]
    if not chosen:
        raise ValueError(f"至少要订阅一个事件：{', '.join(sorted(_WEBHOOK_EVENTS))}")
    secret = secrets.token_urlsafe(24)
    hook = store.save(
        "webhook",
        {
            "id": store.new_id("webhook"),
            "app_id": app_id,
            "url": str(url).strip()[:500],
            "events": chosen,
            "secret": secret,  # 本地文件，仅用于出站签名；界面展示时调用方必须打码
            "enabled": True,
            "created_by": who.id,
        },
    )
    store.log_event("webhook_register", app_id=app_id, webhook_id=hook["id"])
    return hook


def sign(secret: str, body: str) -> str:
    return "sha256=" + hmac.new(
        (secret or "").encode("utf-8"), (body or "").encode("utf-8"), hashlib.sha256
    ).hexdigest()


def verify_signature(secret: str, body: str, signature: str) -> bool:
    return hmac.compare_digest(sign(secret, body), str(signature or ""))


def webhooks(app_id: str = "", user=None) -> list[dict]:
    rows = store.list_all("webhook", limit=200, **({"app_id": app_id} if app_id else {}))
    who = _actor(user)
    if who.is_admin:
        return rows
    mine = {row["id"] for row in apps(user=who)}
    return [row for row in rows if row.get("app_id") in mine]


def openapi() -> dict:
    """给开发者看的接口清单。故意保持静态：文档不会随内部实现漂移。"""
    paths = {
        "/query": ["POST"],
        "/search": ["POST"],
        "/documents": ["GET"],
        "/knowledge_bases": ["GET", "POST"],
        "/skills": ["GET"],
        "/workflows": ["GET"],
        "/agents/run": ["POST"],
        "/decisions/team": ["POST"],
        "/ecosystem": ["GET"],
    }
    return {
        "openapi": "3.0.3",
        "info": {
            "title": "MyRAG AI Open API",
            "version": "1.0.0",
            "description": (
                "Bearer <API Key> 鉴权；Key 的 scope 决定能访问哪些知识库，"
                "账号自身的 ACL 仍然生效（两者取交集）。"
            ),
        },
        "paths": {
            path: {
                method.lower(): {
                    "summary": f"{method} {path}",
                    "security": [{"ApiKeyAuth": []}],
                    "responses": {"200": {"description": "成功"}},
                }
                for method in methods
            }
            for path, methods in paths.items()
        },
        "components": {
            "securitySchemes": {
                "ApiKeyAuth": {"type": "http", "scheme": "bearer", "description": "mrag_ 开头的 API Key"}
            }
        },
    }


def docs_markdown() -> str:
    return """## 开发者平台快速开始

1. **注册开发者**：`python cli.py --ecosystem dev:register:我的团队`
2. **管理员审核**：`python cli.py --ecosystem dev:approve:<dev_id>`
3. **创建应用**：`python cli.py --ecosystem app:create:<dev_id>:我的应用`
   —— 返回 `client_id` 与 `client_secret`，密钥只显示这一次。
4. **签发 API Key**：`python cli.py --ecosystem app:key:<client_id>`
   —— 同样只显示一次；Key 的权限 = 应用 scope ∩ 开发者账号 ACL。
5. **调用**：`curl -H "Authorization: Bearer <API Key>" -H "Content-Type: application/json" \\
   -d '{"question":"保修多久"}' http://127.0.0.1:8000/query`

停用应用会**吊销**已签发的 Key；重新启用后必须再签一张，旧 Key 不会复活。
Webhook 出站签名用 `sha256=HMAC_SHA256(secret, body)`，建议同时校验时间戳防重放。

边界：这里不接真实支付网关，也不发 JWT；开发者平台只负责应用的发行与治理。
"""


def status() -> dict:
    devs = store.list_all("developer", limit=1000)
    rows = store.list_all("app", limit=1000)
    return {
        "developers": len(devs),
        "pending_developers": len([row for row in devs if row.get("status") == "pending"]),
        "apps": len(rows),
        "active_apps": len([row for row in rows if row.get("status") == "active"]),
        "webhooks": len(store.list_all("webhook", limit=1000)),
    }
