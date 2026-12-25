"""企业集成总入口。

集成项按「数据往哪走」分三类，界面与接口都按这个结构展示：

* **消息入口**（wecom / dingtalk / feishu）：员工在 IM 里直接问知识库，走 webhook 回调。
* **内容入口**（feishu_docs / wecom_drive / dingtalk_drive / confluence / git_repo /
  email / database / rest）：把外部数据源**拉进**知识库，走标准 ingest。
* **双向**（internal / mcp）：把入库与问答事件推给内部系统；或把知识库本身
  暴露成 MCP server 供外部 agent 调用。

注意「消息入口」和「内容入口」是两件事：IM 只做问答的话，它就不是数据源。
`feishu_docs` / `wecom_drive` / `dingtalk_drive` 才是真正把飞书文档、微盘文件、
钉盘文件拉进来的通道，它们和 `feishu` / `wecom` / `dingtalk` 是**分开的配置**
（可以只开内容、不开问答，反之亦然）。

对外只暴露这几个函数，API / CLI / 界面都调它们，避免每个入口各写一套逻辑：

    status()                  各集成项运行态（密钥已打码）
    test(name)                连通性测试
    sync(name, dry_run)       拉取并入库
    save_section(name, patch) 保存配置
    handle_webhook(...)       IM 回调

新增一个内容源只要写个 `sources.Source` 子类并登记到 `sources._BUILDERS`，
这里的 catalog / status / test / sync 会自动带上它。
"""

from __future__ import annotations

from datetime import datetime

from src.config import INTEGRATIONS_ENABLED
from src.integrations import store

# 重新导出常用入口，调用方不必知道内部模块划分
from src.integrations.chatops import answer_question, handle as handle_webhook, send_test  # noqa: F401
from src.integrations.signatures import CryptoMissing, SignatureError  # noqa: F401

__all__ = [
    "catalog",
    "status",
    "summary",
    "test",
    "sync",
    "save_section",
    "load_config",
    "handle_webhook",
    "answer_question",
    "send_test",
    "mcp_config_snippet",
    "browse_sources",
    "browse_items",
    "sync_item",
]

# 界面标签页顺序：问答入口 → 企业内容源 → 其他拉取源 → 双向
_ORDER = [
    "wecom",
    "dingtalk",
    "feishu",
    "feishu_docs",
    "wecom_drive",
    "dingtalk_drive",
    "confluence",
    "git_repo",
    "email",
    "database",
    "rest",
    "internal",
    "mcp",
]

# 支持「拉取并入库」的项：内容源 + email/database/rest
_SYNCABLE = frozenset(
    {"feishu_docs", "wecom_drive", "dingtalk_drive", "confluence", "git_repo", "email", "database", "rest"}
)


def catalog() -> list[dict]:
    """各集成项清单（顺序固定，界面标签页按这个顺序排）。"""
    from src.integrations import sources

    rows = []
    for name in _ORDER:
        meta = store.CATALOG[name]
        cfg = store.section(name)
        source = sources.get(name)
        rows.append(
            {
                "id": name,
                "name": meta["name"],
                "kind": meta["kind"],
                "summary": meta["summary"],
                "fields": list(meta["fields"]),
                # 表单渲染靠这张表：中文名、占位符、说明、控件类型
                "field_meta": store.field_meta(name),
                # 哪些字段是必填（界面据此标「必填」红字）
                "required": list(getattr(source, "required", ()) or ()),
                "env": meta["env"],
                "configured": store.configured(name),
                "sync_supported": name in _SYNCABLE,
                "config": store.redact({k: cfg.get(k) for k in meta["fields"]}),
            }
        )
    return rows


def status() -> dict:
    """各集成项运行态。密钥一律打码，接口返回也不会泄漏。"""
    from src.integrations import chatops, db_source, email_source, rest_source, sources

    rows = {
        **{key: value for key, value in chatops.status().items()},
        **sources.status(),
        "email": email_source.status(),
        "database": db_source.status(),
        **rest_source.status(),
        "mcp": _mcp_status(),
    }
    for name, row in rows.items():
        row.setdefault("name", store.CATALOG.get(name, {}).get("name", name))
        row["enabled"] = INTEGRATIONS_ENABLED
    return {
        "enabled": INTEGRATIONS_ENABLED,
        "config_path": store.path_hint(),
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "items": rows,
        "events": store.events(limit=15),
    }


def _mcp_status() -> dict:
    """MCP：本平台作为 server 的暴露状态 + 已接的外部 server 数量。"""
    from src.integrations import mcp_server

    cfg = store.section("mcp")
    clients: dict = {}
    try:
        from src.agent.builtin import mcp as mcp_client

        clients = mcp_client.servers() or {}
    except Exception:
        clients = {}
    return {
        "name": store.CATALOG["mcp"]["name"],
        "configured": True,
        "expose_kb": bool(cfg.get("expose_kb", True)),
        "tools": [tool["name"] for tool in mcp_server.TOOLS],
        "clients": list(clients.keys()),
        "start": "python -m src.integrations.mcp_server --user <服务账号> --kb <kb_id>",
        "state": store.state_of("mcp"),
        "recent": store.events(limit=3, kind="mcp"),
    }


def summary() -> dict:
    """给主界面/`/health` 用的一行摘要：几项已配置、最近有没有失败。"""
    rows = status()["items"]
    configured = [key for key, row in rows.items() if row.get("configured")]
    recent = store.events(limit=20)
    failed = sum(1 for row in recent if not row.get("ok"))
    return {
        "enabled": INTEGRATIONS_ENABLED,
        "total": len(rows),
        "configured": len(configured),
        "names": [store.CATALOG[key]["name"] for key in configured],
        "recent_failures": failed,
    }


def test(name: str) -> dict:
    """连通性测试：不写库，只验证凭据/网络/协议能通。"""
    from src.integrations import sources

    if name in sources.names():
        return sources.test(name)
    if name in {"wecom", "dingtalk", "feishu"}:
        if not store.configured(name):
            return {"ok": False, "error": "尚未配置（至少需要 webhook）"}
        result = send_test(name)
        return {"ok": bool(result.get("sent")), "detail": result}
    if name == "email":
        from src.integrations import email_source

        if not store.configured("email"):
            return {"ok": False, "error": "尚未配置 host / user"}
        try:
            cfg = store.section("email")
            folder = str(cfg.get("folder") or "INBOX")
            only_unread = bool(cfg.get("only_unread", True))
            client = email_source._connect(cfg)
            try:
                status, _ = client.select(folder)
                if status != "OK":
                    return {"ok": False, "error": f"登录成功但打不开邮件文件夹 {folder}"}
                # 只数不取：告诉用户「这次点同步会入库几封」，别再拿 0 当成功
                count, sample = email_source.count_and_sample(client, only_unread=only_unread, limit=3)
            finally:
                client.logout()
            scope = "未读" if only_unread else "全部"
            return {
                "ok": True,
                "count": count,
                "sample": sample,
                "detail": f"登录成功；{folder} 里{scope}邮件 {count} 封",
            }
        except Exception as exc:
            # _connect 已经把人话错误包在 RuntimeError/ValueError 里，别再叠一层类型名
            detail = str(exc) if isinstance(exc, (RuntimeError, ValueError)) else f"{type(exc).__name__}: {exc}"
            return {"ok": False, "error": detail}
    if name == "database":
        from src.integrations import db_source

        result = db_source.preview(limit=1)
        return {"ok": bool(result.get("ok")), "detail": result} if result.get("ok") else {
            "ok": False,
            "error": result.get("error", "连接失败"),
        }
    if name == "rest":
        from src.integrations import rest_source

        result = rest_source.preview(limit=1)
        return {"ok": bool(result.get("ok")), "detail": result} if result.get("ok") else {
            "ok": False,
            "error": result.get("error", "请求失败"),
        }
    if name == "internal":
        from src.integrations import rest_source

        if not store.configured("internal"):
            return {"ok": False, "error": "尚未配置 callback_url"}
        result = rest_source.push_event("integration_test", {"message": "连通性测试"})
        return {"ok": bool(result.get("sent")), "detail": result}
    if name == "mcp":
        from src.integrations import mcp_server

        return {
            "ok": True,
            "detail": {
                "tools": [tool["name"] for tool in mcp_server.TOOLS],
                "start": "python -m src.integrations.mcp_server --user <服务账号> --kb <kb_id>",
            },
        }
    return {"ok": False, "error": f"未知集成项：{name}"}


def sync(name: str, dry_run: bool = True, limit: int | None = None) -> dict:
    """拉取并入库。内容源（飞书文档/微盘/钉盘/Wiki/Git）与 email/database/rest 支持。"""
    from src.integrations import sources

    if name in sources.names():
        return sources.sync(name, dry_run=dry_run, limit=limit)
    if name == "email":
        from src.integrations import email_source

        return email_source.pull(dry_run=dry_run, limit=limit)
    if name == "database":
        from src.integrations import db_source

        return db_source.sync(dry_run=dry_run, limit=limit)
    if name == "rest":
        from src.integrations import rest_source

        return rest_source.sync(dry_run=dry_run, limit=limit)
    return {
        "ok": False,
        "error": f"{store.CATALOG.get(name, {}).get('name', name)} 不需要手动同步"
        + ("（消息由 IM 回调触发）" if name in {"wecom", "dingtalk", "feishu"} else ""),
    }


def browse_sources() -> list[dict]:
    """「数据浏览」页左侧的源清单：只列真正能拉内容的源。"""
    from src.integrations import browse

    return browse.list_sources()


def browse_items(name: str, limit: int = 50, refresh: bool = False) -> dict:
    """列某个源的条目。**只读**：不写知识库、不改数据库、不动状态文件。"""
    from src.integrations import browse

    return browse.items(name, limit=limit, refresh=refresh)


def sync_item(name: str, item_id: str) -> dict:
    """按条同步：用户点了某一条的「同步」才真的取内容入库。"""
    from src.integrations import browse

    return browse.sync_item(name, item_id)


def clear_browse_cache(name: str = "") -> None:
    """批量同步之后把浏览缓存清掉，免得界面还显示旧状态。"""
    from src.integrations import browse

    browse.clear_cache(name)


def email_message(uid: str, refresh: bool = False) -> dict:
    """预览一封邮件的正文（只读）。"""
    from src.integrations import browse

    return browse.email_message(uid, refresh=refresh)


def load_config() -> dict:
    """界面展示用：整份配置（密钥打码）。"""
    raw = store.load()
    return {section: store.redact(raw.get(section) or {}) for section in store.CATALOG}


def save_section(name: str, patch: dict) -> dict:
    """保存某一节。

    界面里显示的密钥是打码值，用户不改就原样提交回来 —— 直接写回会把真实密钥
    覆盖成 `ab****cd`，所以这里两条规则：含 `***` 的跳过；密钥字段的空串
    视为「不修改」。清空密钥请用界面的「清除」按钮或直接改配置文件。
    """
    if name not in store.CATALOG:
        raise KeyError(f"未知的集成项：{name}")
    clean: dict = {}
    for key, value in (patch or {}).items():
        if isinstance(value, str):
            text = value.strip()
            if "***" in text:
                continue
            if not text and store._is_secret_field(key):
                continue
        clean[key] = value
    store.update(name, clean)
    return {"ok": True, "section": name, "configured": store.configured(name)}


def mcp_config_snippet(kb_id: str = "", user: str = "") -> dict:
    """生成客户端侧的 MCP 配置片段，界面直接复制粘贴。

    user 必填：MCP 进程要以某个系统账号的权限运行，不能匿名拿到管理员权限。
    """
    from src.config import BASE_DIR

    args = ["-m", "src.integrations.mcp_server", "--user", user or "<服务账号>"]
    if kb_id:
        args += ["--kb", kb_id]
    return {
        "mcpServers": {
            "myrag": {
                "command": "python",
                "args": args,
                "cwd": str(BASE_DIR),
            }
        }
    }
