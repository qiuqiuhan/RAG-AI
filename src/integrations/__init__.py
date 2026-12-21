"""企业集成总入口。

八项能力按「数据往哪走」分三类，界面与接口都按这个结构展示：

* **消息入口**（wecom / dingtalk / feishu）：员工在 IM 里直接问知识库，走 webhook 回调。
* **内容入口**（email / database / rest）：把外部数据源拉进知识库，走标准 ingest。
* **双向**（internal / mcp）：把入库与问答事件推给内部系统；或把知识库本身
  暴露成 MCP server 供外部 agent 调用。

对外只暴露这几个函数，API / CLI / 界面都调它们，避免每个入口各写一套逻辑：

    status()                  八项运行态（密钥已打码）
    test(name)                连通性测试
    sync(name, dry_run)       拉取并入库
    save_section(name, patch) 保存配置
    handle_webhook(...)       IM 回调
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
]


def catalog() -> list[dict]:
    """八项能力清单（顺序固定，界面标签页按这个顺序排）。"""
    order = ["wecom", "dingtalk", "feishu", "email", "database", "rest", "internal", "mcp"]
    rows = []
    for name in order:
        meta = store.CATALOG[name]
        cfg = store.section(name)
        rows.append(
            {
                "id": name,
                "name": meta["name"],
                "kind": meta["kind"],
                "summary": meta["summary"],
                "fields": list(meta["fields"]),
                "env": meta["env"],
                "configured": store.configured(name),
                "config": store.redact({k: cfg.get(k) for k in meta["fields"]}),
            }
        )
    return rows


def status() -> dict:
    """八项运行态。密钥一律打码，接口返回也不会泄漏。"""
    from src.integrations import chatops, db_source, email_source, rest_source

    rows = {
        **{key: value for key, value in chatops.status().items()},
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
            client = email_source._connect(store.section("email"))
            try:
                status, _ = client.select(str(store.section("email").get("folder") or "INBOX"))
            finally:
                client.logout()
            return {"ok": status == "OK", "detail": f"登录成功，目录可选中：{status == 'OK'}"}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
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
    """拉取并入库。只有 email / database / rest 支持；其余返回说明。"""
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
