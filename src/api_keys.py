"""API Key：给外部应用（脚本、内部系统、第三方集成）分配访问凭据。

设计要点：

- 明文只在创建时返回一次，落盘的是 `sha256(secret)`。库被拖走也拿不到可用的 Key。
- Key 自带 scope：要么 `["*"]`（全部可见库），要么精确列 kb_id。
  校验时取「用户 ACL ∩ Key scope」，两者都满足才放行 —— 这样给外包的 Key
  可以只开一个库，即便对方账号本身权限更大也越不出去。
- 每个 Key 可单独设 rpm，便于按客户限流，而不是全局限一个值。
"""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
import uuid
from datetime import datetime

from src import auth, db
from src.auth import AuthError, User

PREFIX = "mrag"
_LOCK = threading.RLock()


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def _decode(row: dict) -> dict:
    item = dict(row)
    item["scopes"] = json.loads(item.get("scopes") or '["*"]')
    item["revoked"] = bool(item.get("revoked"))
    item["calls"] = int(item.get("calls", 0) or 0)
    item["rpm"] = int(item.get("rpm", 0) or 0)
    item["expires_at"] = str(item.get("expires_at") or "")
    item["rotated_at"] = str(item.get("rotated_at") or "")
    return item


def _read() -> list[dict]:
    return [_decode(row) for row in db.query("SELECT * FROM api_keys ORDER BY created_at DESC")]


def _save(entry: dict) -> None:
    row = dict(entry)
    row["scopes"] = json.dumps(row.get("scopes") or ["*"], ensure_ascii=False)
    row["revoked"] = 1 if row.get("revoked") else 0
    row["calls"] = int(row.get("calls", 0) or 0)
    row["rpm"] = int(row.get("rpm", 0) or 0)
    db.upsert("api_keys", "id", row)


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _expired(entry: dict) -> bool:
    value = str(entry.get("expires_at") or "")
    if not value:
        return False
    try:
        return datetime.now().strftime("%Y-%m-%d") > value[:10]
    except Exception:
        return False


def create_key(
    name: str,
    user_id: str,
    scopes: list[str] | None = None,
    rpm: int | None = None,
    expires_at: str = "",
) -> tuple[dict, str]:
    """返回 (记录, 明文 Key)。明文只此一次，界面必须提示用户立刻保存。

    expires_at: YYYY-MM-DD，到期后 verify 直接拒绝（空表示永不过期）。
    """
    if auth.get_user(user_id) is None:
        raise ValueError("用户不存在。")
    if expires_at:
        try:
            datetime.strptime(str(expires_at)[:10], "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError("过期日期格式应为 YYYY-MM-DD。") from exc
    name = (name or "").strip() or "未命名 Key"
    secret = secrets.token_urlsafe(24)
    kid = f"k-{uuid.uuid4().hex[:8]}"
    plaintext = f"{PREFIX}_{kid}_{secret}"

    entry = {
        "id": kid,
        "name": name,
        "user_id": user_id,
        "hash": _hash(secret),
        "preview": f"{PREFIX}_{kid}_…{secret[-4:]}",
        "scopes": list(scopes or ["*"]),
        "rpm": int(rpm or 0),
        "created_at": _now(),
        "last_used": "",
        "calls": 0,
        "revoked": False,
        "expires_at": str(expires_at)[:10],
        "rotated_at": "",
    }
    with _LOCK:
        _save(entry)
    return entry, plaintext


def list_keys(user: User | None = None, include_revoked: bool = False) -> list[dict]:
    who = user or auth.current_user()
    items = _read()
    if not who.is_admin:
        items = [item for item in items if item.get("user_id") == who.id]
    if not include_revoked:
        items = [item for item in items if not item.get("revoked")]
    return sorted(items, key=lambda item: item.get("created_at", ""), reverse=True)


def revoke(key_id: str, user: User | None = None) -> None:
    who = user or auth.current_user()
    row = db.one("SELECT * FROM api_keys WHERE id = ?", (key_id,))
    if row is None:
        raise KeyError("找不到该 Key。")
    item = _decode(row)
    if not who.is_admin and item.get("user_id") != who.id:
        raise AuthError("只能吊销自己的 Key。")
    db.execute("UPDATE api_keys SET revoked = 1 WHERE id = ?", (key_id,))


def verify(raw: str, ip: str = "") -> tuple[User, dict]:
    """校验 Bearer Key，返回 (所属用户, Key 记录)。"""
    raw = (raw or "").strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    if not raw.startswith(f"{PREFIX}_"):
        raise AuthError("API Key 格式不正确。")

    # token_urlsafe 的字符集里含 "-" 和 "_"，所以只切前两段，剩下整段都是 secret
    parts = raw.split("_", 2)
    if len(parts) < 3:
        raise AuthError("API Key 格式不正确。")
    kid, secret = parts[1], parts[2]

    row = db.one("SELECT * FROM api_keys WHERE id = ?", (kid,))
    if row is None:
        raise AuthError("API Key 无效或已吊销。")
    entry = _decode(row)
    if entry.get("revoked"):
        raise AuthError("API Key 无效或已吊销。")
    if _expired(entry):
        raise AuthError("API Key 已过期，请联系管理员续期或重新创建。")
    if not secrets.compare_digest(_hash(secret), str(entry.get("hash", ""))):
        raise AuthError("API Key 无效或已吊销。")

    user = auth.get_user(entry.get("user_id", ""))
    if user is None or user.disabled:
        raise AuthError("该 Key 所属账号已停用。")

    touch(kid)
    return user, entry


def touch(key_id: str) -> None:
    """记录最近使用时间与调用次数（失败不影响主流程）。"""
    try:
        db.execute(
            "UPDATE api_keys SET last_used = ?, calls = calls + 1 WHERE id = ?",
            (_now(), key_id),
        )
    except Exception:
        pass


def allowed_kbs(user: User, key: dict) -> list[str]:
    """用户 ACL 与 Key scope 的交集。"""
    from src import access

    scopes = key.get("scopes") or ["*"]
    if "*" in scopes:
        return access.visible_kb_ids(user)
    return [kb_id for kb_id in scopes if access.can_read(user, kb_id)]


def stats() -> dict:
    row = db.one(
        "SELECT COUNT(*) AS total,"
        " SUM(CASE WHEN revoked = 0 THEN 1 ELSE 0 END) AS active,"
        " SUM(calls) AS calls"
        " FROM api_keys"
    ) or {}
    total = int(row.get("total") or 0)
    active = int(row.get("active") or 0)
    last = db.scalar(
        "SELECT MAX(last_used) AS t FROM api_keys WHERE revoked = 0", (), ""
    )
    return {
        "total": total,
        "active": active,
        "revoked": total - active,
        "calls": int(row.get("calls") or 0),
        "last_used": last or "",
    }


def rotate(key_id: str, user: User | None = None, *, expires_at: str | None = None) -> tuple[dict, str]:
    """原地换新 secret：id / 名称 / scope / 权限 / 统计都保留，旧 Key 立即失效。

    返回 (更新后的记录, 新明文)。只有本人或管理员能轮转。
    """
    who = user or auth.current_user()
    row = db.one("SELECT * FROM api_keys WHERE id = ?", (key_id,))
    if row is None:
        raise KeyError("找不到该 Key。")
    item = _decode(row)
    if not who.is_admin and item.get("user_id") != who.id:
        raise AuthError("只能轮转自己的 Key。")
    if item.get("revoked"):
        raise AuthError("已吊销的 Key 不能轮转，请重新创建。")

    secret = secrets.token_urlsafe(24)
    item["hash"] = _hash(secret)
    item["preview"] = f"{PREFIX}_{key_id}_…{secret[-4:]}"
    item["rotated_at"] = _now()
    if expires_at is not None:
        if expires_at:
            try:
                datetime.strptime(str(expires_at)[:10], "%Y-%m-%d")
            except ValueError as exc:
                raise ValueError("过期日期格式应为 YYYY-MM-DD。") from exc
        item["expires_at"] = str(expires_at)[:10]
    with _LOCK:
        _save(item)
    return item, f"{PREFIX}_{key_id}_{secret}"


def extend_expiry(key_id: str, expires_at: str, user: User | None = None) -> dict:
    """续期 / 改过期日期。expires_at 传空串表示永不过期。"""
    who = user or auth.current_user()
    row = db.one("SELECT * FROM api_keys WHERE id = ?", (key_id,))
    if row is None:
        raise KeyError("找不到该 Key。")
    item = _decode(row)
    if not who.is_admin and item.get("user_id") != who.id:
        raise AuthError("只能修改自己的 Key。")
    if expires_at:
        try:
            datetime.strptime(str(expires_at)[:10], "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError("过期日期格式应为 YYYY-MM-DD。") from exc
    item["expires_at"] = str(expires_at)[:10]
    with _LOCK:
        _save(item)
    return item


def usage_for_key(key_id: str, hours: int = 24 * 7) -> dict:
    """某个 Key 近期的 HTTP 调用明细（来自 api_call_logs，统计维度）。"""
    from src import api_usage

    cutoff = time.time() - max(1, min(int(hours), 24 * 90)) * 3600
    rows = db.query(
        "SELECT * FROM api_call_logs WHERE key_id = ? AND epoch >= ?"
        " ORDER BY epoch DESC LIMIT 200",
        (key_id, cutoff),
    )
    statuses: dict[str, int] = {}
    endpoints: dict[str, int] = {}
    for row in rows:
        code = str(int(row.get("status") or 0) // 100 * 100)
        statuses[code] = statuses.get(code, 0) + 1
        ep = api_usage.normalize(str(row.get("path") or ""))
        endpoints[ep] = endpoints.get(ep, 0) + 1
    return {
        "key_id": key_id,
        "requests": len(rows),
        "by_status": dict(sorted(statuses.items())),
        "by_endpoint": dict(sorted(endpoints.items(), key=lambda kv: -kv[1])),
        "recent": [
            {
                "ts": row.get("ts", ""),
                "method": row.get("method", ""),
                "path": row.get("path", ""),
                "status": int(row.get("status") or 0),
                "latency_ms": int(row.get("latency_ms") or 0),
            }
            for row in rows[:50]
        ],
    }
