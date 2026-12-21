"""用户系统：注册、登录、会话、角色。

三条约束决定了这里的写法：

1. **不引第三方依赖**。密码用标准库 `pbkdf2_hmac`（加盐 + 可调迭代次数），
   会话用 `secrets.token_urlsafe`，都是标准库能自证清白的东西。
2. **当前用户是一个 contextvar**。检索层、向量层都要知道「现在是谁在查」，
   把用户一路往函数里传会污染所有签名；用 contextvar 设一次，底层按需读取。
3. **未设置时回落到 system**。本地脚本、CLI、后台任务没有登录流程，
   按「机器主人」对待；Web 与 HTTP 入口必须在入口处显式设置用户。

角色：
    admin  全部知识库，可管理用户、API Key、看操作日志
    user   自己建的库 + 被授权的库
    guest  只能读被标记为 public 的库，不能写入
"""

from __future__ import annotations

import contextvars
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime

from src import db
from src.config import (
    ADMIN_PASSWORD,
    ADMIN_USERNAME,
    AUTH_DIR,
    AUTH_ENABLED,
    AUTH_USERS,
    LOGIN_LOCK_MINUTES,
    LOGIN_MAX_FAILS,
    PASSWORD_ROUNDS,
    SESSION_DAYS,
)

ROLE_ADMIN = "admin"
ROLE_USER = "user"
ROLE_GUEST = "guest"

ROLE_RANK = {ROLE_GUEST: 1, ROLE_USER: 2, ROLE_ADMIN: 3}
ROLE_LABEL = {ROLE_ADMIN: "管理员", ROLE_USER: "普通用户", ROLE_GUEST: "访客"}

_LOCK = threading.RLock()
_initialized = False

# 「在此设备保持登录」：只保存会话令牌，不保存密码。
# 令牌本身就是数据库里的一条会话（库中只存哈希），失效/退出时立即删这个文件。
REMEMBER_FILE = AUTH_DIR / "remember.json"


class AuthError(RuntimeError):
    """登录失败、权限不足、账号被禁用都抛它，界面直接展示 message。"""


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


@dataclass
class User:
    id: str
    username: str
    role: str = ROLE_USER
    name: str = ""
    email: str = ""
    created_at: str = ""
    disabled: bool = False
    last_login: str = ""
    # 仅内存字段，不落盘
    extra: dict = field(default_factory=dict)

    @property
    def is_admin(self) -> bool:
        return self.role == ROLE_ADMIN

    @property
    def is_guest(self) -> bool:
        return self.role == ROLE_GUEST

    @property
    def display(self) -> str:
        return self.name or self.username

    def public(self) -> dict:
        return {
            "id": self.id,
            "username": self.username,
            "name": self.display,
            "role": self.role,
            "role_label": ROLE_LABEL.get(self.role, self.role),
            "email": self.email,
            "created_at": self.created_at,
            "disabled": self.disabled,
            "last_login": self.last_login,
        }


SYSTEM = User(
    id="system", username="system", role=ROLE_ADMIN, name="本机", created_at="", 
)
ANONYMOUS = User(id="anon", username="guest", role=ROLE_GUEST, name="未登录", created_at="")

_current: contextvars.ContextVar[User | None] = contextvars.ContextVar(
    "myrag_current_user", default=None
)


def peek_user() -> User | None:
    """只看 contextvar，不回落。登录门用它判断「到底登没登录」。"""
    return _current.get()


def current_user() -> User:
    """取当前用户。没有显式设置时按本机管理员处理（脚本 / CLI / 后台任务）。"""
    user = _current.get()
    if user is None:
        return SYSTEM if not AUTH_ENABLED else SYSTEM
    return user


def set_current_user(user: User | None) -> None:
    _current.set(user)


def reset_current_user() -> None:
    _current.set(None)


def require_user() -> User:
    """需要真实登录用户的场景（鉴权接口）调用它。"""
    user = _current.get()
    if user is None:
        raise AuthError("请先登录。")
    if user.disabled:
        raise AuthError("账号已被禁用，请联系管理员。")
    return user


def require_admin() -> User:
    user = require_user()
    if not user.is_admin:
        raise AuthError("需要管理员权限。")
    return user


# ---------------------------- 存储 ----------------------------
#
# 用户、会话都放在数据库里（src/db.py）：JSON 时代两个人同时注册会互相覆盖，
# 多副本部署时更是一个副本改了另一个看不见。表结构见 db._SCHEMA。


def _hash_password(password: str, salt: str | None = None, rounds: int | None = None) -> str:
    salt = salt or secrets.token_hex(8)
    rounds = rounds or PASSWORD_ROUNDS
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), rounds
    ).hex()
    return f"pbkdf2_sha256${rounds}${salt}${digest}"


def _verify_password(password: str, stored: str) -> bool:
    try:
        algo, rounds, salt, digest = stored.split("$", 3)
    except ValueError:
        return False
    if algo != "pbkdf2_sha256":
        return False
    candidate = _hash_password(password, salt, int(rounds))
    return hmac.compare_digest(candidate, stored)


def _raw_users() -> list[dict]:
    return db.query("SELECT * FROM users ORDER BY created_at ASC, username ASC")


def _to_user(item: dict) -> User:
    return User(
        id=item.get("id", ""),
        username=item.get("username", ""),
        role=item.get("role", ROLE_USER),
        name=item.get("name", ""),
        email=item.get("email", ""),
        created_at=item.get("created_at", ""),
        disabled=bool(item.get("disabled")),
        last_login=item.get("last_login", "") or "",
    )


def list_users() -> list[User]:
    ensure_admin()
    return [_to_user(item) for item in _raw_users()]


def get_user(user_id: str) -> User | None:
    row = db.one("SELECT * FROM users WHERE id = ?", (user_id,))
    return _to_user(row) if row else None


def find_user(username: str) -> User | None:
    username = (username or "").strip()
    if not username:
        return None
    row = db.one("SELECT * FROM users WHERE LOWER(username) = ?", (username.lower(),))
    return _to_user(row) if row else None


def user_count() -> int:
    return int(db.scalar("SELECT COUNT(*) AS n FROM users", (), 0) or 0)


def create_user(
    username: str,
    password: str,
    role: str = ROLE_USER,
    name: str = "",
    email: str = "",
) -> User:
    username = (username or "").strip()
    if not username:
        raise AuthError("用户名不能为空。")
    if len(username) < 3:
        raise AuthError("用户名至少 3 个字符。")
    if role not in ROLE_RANK:
        raise AuthError(f"未知角色：{role}")
    if len(password or "") < 6:
        raise AuthError("密码至少 6 位。")

    with _LOCK:
        if find_user(username) is not None:
            raise AuthError(f"用户名「{username}」已被占用。")
        entry = {
            "id": f"u-{uuid.uuid4().hex[:8]}",
            "username": username,
            "name": (name or username).strip(),
            "email": (email or "").strip(),
            "role": role,
            "password": _hash_password(password),
            "created_at": _now(),
            "disabled": 0,
            "last_login": "",
        }
        db.upsert("users", "id", entry)
    return _to_user(entry)


def set_password(user_id: str, password: str) -> None:
    if len(password or "") < 6:
        raise AuthError("密码至少 6 位。")
    if get_user(user_id) is None:
        raise AuthError("用户不存在。")
    db.execute(
        "UPDATE users SET password = ? WHERE id = ?",
        (_hash_password(password), user_id),
    )


def set_role(user_id: str, role: str) -> None:
    if role not in ROLE_RANK:
        raise AuthError(f"未知角色：{role}")
    with _LOCK:
        target = db.one("SELECT * FROM users WHERE id = ?", (user_id,))
        if target is None:
            raise AuthError("用户不存在。")
        if target.get("role") == ROLE_ADMIN and role != ROLE_ADMIN:
            admins = int(
                db.scalar("SELECT COUNT(*) AS n FROM users WHERE role = ?", (ROLE_ADMIN,), 0) or 0
            )
            if admins <= 1:
                raise AuthError("至少要保留一个管理员。")
        db.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))


def set_disabled(user_id: str, disabled: bool) -> None:
    with _LOCK:
        target = db.one("SELECT * FROM users WHERE id = ?", (user_id,))
        if target is None:
            raise AuthError("用户不存在。")
        if disabled and target.get("role") == ROLE_ADMIN:
            admins = int(
                db.scalar("SELECT COUNT(*) AS n FROM users WHERE role = ?", (ROLE_ADMIN,), 0) or 0
            )
            if admins <= 1:
                raise AuthError("不能禁用唯一的管理员。")
        db.execute(
            "UPDATE users SET disabled = ? WHERE id = ?", (1 if disabled else 0, user_id)
        )
    if disabled:
        _drop_sessions_of(user_id)


def delete_user(user_id: str) -> None:
    with _LOCK:
        target = db.one("SELECT * FROM users WHERE id = ?", (user_id,))
        if target is None:
            raise AuthError("用户不存在。")
        if target.get("role") == ROLE_ADMIN:
            admins = int(
                db.scalar("SELECT COUNT(*) AS n FROM users WHERE role = ?", (ROLE_ADMIN,), 0) or 0
            )
            if admins <= 1:
                raise AuthError("不能删除唯一的管理员。")
        db.execute("DELETE FROM users WHERE id = ?", (user_id,))
    _drop_sessions_of(user_id)


# ---------------------------- 登录与会话 ----------------------------


def login(username: str, password: str, ip: str = "") -> tuple[User, str]:
    """校验账号密码，成功返回 (用户, 会话 token)。

    防爆破：同一用户名连续失败 LOGIN_MAX_FAILS 次后，
    锁定 LOGIN_LOCK_MINUTES 分钟（期间连正确密码也进不来）。
    """
    ensure_admin()
    _assert_not_locked(username)
    user = find_user(username)
    if user is None:
        _record_fail(username)
        raise AuthError("用户名或密码不正确。")
    if user.disabled:
        raise AuthError("账号已被禁用，请联系管理员。")

    stored = str(db.scalar("SELECT password FROM users WHERE id = ?", (user.id,), "") or "")
    if not _verify_password(password or "", stored):
        _record_fail(username)
        raise AuthError("用户名或密码不正确。")

    _clear_fails(username)
    token = _new_session(user.id, ip=ip)
    user.last_login = _now()
    db.execute("UPDATE users SET last_login = ? WHERE id = ?", (user.last_login, user.id))
    return user, token


# ---------------------------- 防爆破 ----------------------------


def _attempt_key(username: str) -> str:
    return f"login:{(username or '').strip().lower()}"


def _assert_not_locked(username: str) -> None:
    row = db.one("SELECT * FROM login_attempts WHERE key = ?", (_attempt_key(username),))
    if not row:
        return
    until = int(row.get("until") or 0)
    if until > time.time():
        minutes = max(1, round((until - time.time()) / 60))
        raise AuthError(f"尝试次数过多，请约 {minutes} 分钟后再试。")


def _record_fail(username: str) -> None:
    key = _attempt_key(username)
    now = int(time.time())
    row = db.one("SELECT * FROM login_attempts WHERE key = ?", (key,))
    fails = int((row or {}).get("fails") or 0) + 1
    until = 0
    if fails >= LOGIN_MAX_FAILS:
        until = now + LOGIN_LOCK_MINUTES * 60
    db.upsert("login_attempts", "key", {"key": key, "fails": fails, "until": until})


def _clear_fails(username: str) -> None:
    try:
        db.execute("DELETE FROM login_attempts WHERE key = ?", (_attempt_key(username),))
    except Exception:
        pass


def login_lock_stats() -> dict:
    """管理后台用：当前有多少账号处于锁定。"""
    try:
        rows = db.query(
            "SELECT * FROM login_attempts WHERE until > ?", (int(time.time()),)
        )
        return {"locked": len(rows), "max_fails": LOGIN_MAX_FAILS,
                "lock_minutes": LOGIN_LOCK_MINUTES}
    except Exception:
        return {"locked": 0, "max_fails": LOGIN_MAX_FAILS, "lock_minutes": LOGIN_LOCK_MINUTES}


# ---------------------------- 会话 ----------------------------


def _token_digest(token: str) -> str:
    """会话令牌只存哈希：库被拖走也换不来一个有效会话。"""
    return hashlib.sha256(("myrag-session:" + token).encode("utf-8")).hexdigest()


def _new_session(user_id: str, ip: str = "") -> str:
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    db.upsert(
        "sessions",
        "token",
        {
            "token": _token_digest(token),
            "user_id": user_id,
            "created_at": now,
            "expires_at": now + SESSION_DAYS * 86400,
            "ip": ip,
        },
    )
    _purge_sessions()
    return token


def resolve_session(token: str, *, renew: bool = False) -> User | None:
    """token → 用户。过期或用户被删返回 None。

    ``renew=True`` 只给「保持登录」的本机自动恢复用：每次成功打开都把有效期
    往后顺延，用户不必每周重新输一次密码；普通 URL 会话不自动续期。
    """
    if not token:
        return None
    digest = _token_digest(token)
    row = db.one("SELECT * FROM sessions WHERE token = ?", (digest,))
    if row is None:
        # 旧版本明文落库的会话：还能用，顺手升级成哈希
        row = db.one("SELECT * FROM sessions WHERE token = ?", (token,))
        if row is not None:
            db.execute(
                "UPDATE sessions SET token = ? WHERE token = ?", (digest, token)
            )
    if not row:
        return None
    if int(row.get("expires_at", 0) or 0) < time.time():
        _drop_session(token)
        return None
    user = get_user(row.get("user_id", ""))
    if user is None or user.disabled:
        return None
    if renew:
        db.execute(
            "UPDATE sessions SET expires_at = ? WHERE token = ?",
            (int(time.time()) + SESSION_DAYS * 86400, digest),
        )
    return user


def drop_session(token: str) -> None:
    _drop_session(token)


def _drop_session(token: str) -> None:
    # 新行存哈希，旧行存明文，两个都删
    db.execute(
        "DELETE FROM sessions WHERE token IN (?, ?)",
        (_token_digest(token), token),
    )


# ---------------------------- 本机保持登录 ----------------------------


def save_remembered_session(token: str, username: str = "") -> None:
    """记住会话令牌与用户名；**绝不写密码**。

    文件是 bearer credential，按 0600 落盘（Windows 上继承用户目录 ACL），
    和「把带 token 的 URL 存成书签」风险同级，且退出登录会立刻删除。
    """
    AUTH_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "token": str(token or ""),
        "username": str(username or ""),
        "saved_at": int(time.time()),
    }
    tmp = REMEMBER_FILE.with_name(REMEMBER_FILE.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(REMEMBER_FILE)
    try:
        os.chmod(REMEMBER_FILE, 0o600)
    except OSError:
        pass


def load_remembered_session() -> dict:
    """读取本机记住的登录信息；文件损坏或不存在时返回空字典。"""
    try:
        data = json.loads(REMEMBER_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        "token": str(data.get("token") or ""),
        "username": str(data.get("username") or ""),
    }


def clear_remembered_session(*, keep_username: bool = False) -> None:
    """退出登录时清除；``keep_username`` 只用于「不保持登录但记住用户名」。"""
    if keep_username:
        saved = load_remembered_session()
        if saved.get("username"):
            save_remembered_session("", saved["username"])
        return
    try:
        REMEMBER_FILE.unlink()
    except FileNotFoundError:
        pass


def _drop_sessions_of(user_id: str) -> None:
    db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))


def _purge_sessions() -> None:
    db.execute("DELETE FROM sessions WHERE expires_at <= ?", (int(time.time()),))


def session_count() -> int:
    return int(db.scalar("SELECT COUNT(*) AS n FROM sessions", (), 0) or 0)


# ---------------------------- 首次启动 ----------------------------


def ensure_admin() -> None:
    """没有用户时创建管理员。密码优先取环境变量，否则随机并写到文件。"""
    global _initialized
    if _initialized:
        return
    with _LOCK:
        if _initialized:
            return
        if user_count() == 0:
            password = ADMIN_PASSWORD or secrets.token_urlsafe(9)
            entry = {
                "id": f"u-{uuid.uuid4().hex[:8]}",
                "username": ADMIN_USERNAME,
                "name": "管理员",
                "email": "",
                "role": ROLE_ADMIN,
                "password": _hash_password(password),
                "created_at": _now(),
                "disabled": 0,
                "last_login": "",
            }
            db.upsert("users", "id", entry)
            if not ADMIN_PASSWORD:
                note = AUTH_USERS.parent / "initial_admin.txt"
                note.parent.mkdir(parents=True, exist_ok=True)
                note.write_text(
                    "首次启动生成的初始管理员（登录后请立即修改密码，然后删除本文件）：\n"
                    f"用户名：{ADMIN_USERNAME}\n密码：{password}\n",
                    encoding="utf-8",
                )
        _initialized = True


def stats() -> dict:
    row = db.one(
        "SELECT COUNT(*) AS total,"
        " SUM(CASE WHEN role = 'admin' THEN 1 ELSE 0 END) AS admin,"
        " SUM(CASE WHEN role = 'user' THEN 1 ELSE 0 END) AS user_n,"
        " SUM(CASE WHEN role = 'guest' THEN 1 ELSE 0 END) AS guest,"
        " SUM(CASE WHEN disabled = 1 THEN 1 ELSE 0 END) AS disabled_n"
        " FROM users"
    ) or {}
    return {
        "total": int(row.get("total") or 0),
        "admin": int(row.get("admin") or 0),
        "user": int(row.get("user_n") or 0),
        "guest": int(row.get("guest") or 0),
        "disabled": int(row.get("disabled_n") or 0),
        "sessions": session_count(),
        "db": db.info(),
    }


if AUTH_ENABLED:
    ensure_admin()
