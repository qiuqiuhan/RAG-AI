"""数据浏览：把各数据源的「内容清单」读出来给界面看。

和 ``sync`` 的分工：

* ``browse`` —— **只读**。列出某个源里有哪些文件 / 邮件 / 表行，以及每一条
  是否已经进过知识库（比对 ``store`` 里记的指纹）。不写库、不改库、不改状态。
* ``sync_item`` —— 用户点了某一条的「同步」才真的取内容并入库。

界面「数据浏览」页：左边一排源按钮（``list_sources``），右边列条目
（``items``），顶部「同步本页」走原来的 ``integrations.sync`` 批量链路。
"""

from __future__ import annotations

import time

from src.integrations import store

# 浏览结果缓存：90 秒内同一个源重复打开不再去云端拉一遍
CACHE_TTL = 90.0
_CACHE: dict[str, tuple[float, dict]] = {}

# 浏览结果的两种形态：item 列表（文件/邮件）、table 表格（数据库/接口）
MODE_ITEMS = "items"
MODE_TABLE = "table"

# 哪些源按条目浏览。database / rest 的「条目」是查询结果行，语义不同，单独走表格
_ITEM_SOURCES = ("feishu_docs", "wecom_drive", "dingtalk_drive", "confluence", "git_repo", "email")

# 状态文案，前端直接显示
_STATUS_TEXT = {
    "synced": "已入库",
    "new": "未入库",
    "changed": "有更新",
    "unsupported": "格式不支持",
}


def _label(name: str) -> str:
    return str((store.CATALOG.get(name) or {}).get("name") or name)


def _tracked(name: str) -> dict[str, dict]:
    """已由同步流程登记过的条目（id → 状态行）。只读状态文件，不动它。"""
    sources = (store.read_state().get("sources") or {}).get(name) or {}
    return dict(sources.get("items") or {})


def list_sources() -> list[dict]:
    """左侧按钮列表：只列「能拉内容」的源，IM 问答入口不是内容源，不放这里。"""
    from src.integrations import db_source, email_source, sources

    out: list[dict] = []
    run = sources.status()
    for name in _ITEM_SOURCES:
        configured = bool(store.configured(name))
        row = run.get(name) or {}
        out.append(
            {
                "id": name,
                "name": _label(name),
                "mode": MODE_ITEMS,
                "configured": configured,
                "tracked": int(row.get("tracked") or 0),
                "last_sync": row.get("last_sync") or "",
                "ok": row.get("ok"),
                "detail": row.get("detail") or "",
                "hint": "" if configured else f"缺 {'、'.join(row.get('required') or [])}",
            }
        )

    # 数据库 / 接口：行级语义，用表格展示，同步按「一批」走
    from src.integrations import rest_source

    for name, status_row in (("database", db_source.status()), ("rest", rest_source.status())):
        out.append(
            {
                "id": name,
                "name": _label(name),
                "mode": MODE_TABLE,
                "configured": bool(store.configured(name)),
                "tracked": len(_tracked(name)),
                "last_sync": str((store.state_of(name) or {}).get("last_sync") or ""),
                "ok": (status_row or {}).get("ok"),
                "detail": str((status_row or {}).get("detail") or ""),
                "hint": "" if store.configured(name) else "未配置",
            }
        )
    # email 的 tracked 用邮件自己的运行态补一下
    for row in out:
        if row["id"] == "email":
            row["last_sync"] = row["last_sync"] or str((store.state_of("email") or {}).get("last_sync") or "")
            if not row["ok"]:
                row["detail"] = str((store.state_of("email") or {}).get("detail") or "")
    return out


def items(name: str, limit: int = 50, refresh: bool = False) -> dict:
    """列某个源的条目。只读：不写库、不写状态、不改邮件已读标记。

    结果在进程内缓 90 秒：在几个源之间来回点、刷新页面都不会重新去拉云端
    （邮件一次连接 + 50 次取头并不便宜）。点「刷新」传 ``refresh=True`` 强制重拉。
    """
    cap = max(1, min(int(limit or 50), 200))
    key = f"{name}:{cap}"
    now = time.time()
    if not refresh:
        hit = _CACHE.get(key)
        if hit and now - hit[0] < CACHE_TTL:
            cached = dict(hit[1])
            cached["cached"] = True
            return cached

    if name in _ITEM_SOURCES and name != "email":
        result = _content_items(name, cap)
    elif name == "email":
        result = _email_items(cap)
    elif name == "database":
        result = _database_rows(cap)
    elif name == "rest":
        result = _rest_rows(cap)
    else:
        return {"ok": False, "error": f"{_label(name)} 不是可浏览的数据源"}

    if result.get("ok"):
        _CACHE[key] = (now, result)
    else:
        _CACHE.pop(key, None)
    return result


def clear_cache(name: str = "") -> None:
    """同步之后把缓存丢掉，下次打开看到的是新状态。"""
    if not name:
        _CACHE.clear()
        return
    for key in [key for key in _CACHE if key.startswith(f"{name}:")]:
        _CACHE.pop(key, None)


def email_message(uid: str, refresh: bool = False) -> dict:
    """预览一封邮件的正文（只读，不入库、不改已读）。"""
    from src.integrations import email_source

    return email_source.read_message(uid, refresh=refresh)


def _content_items(name: str, cap: int) -> dict:
    """飞书云文档 / 企微微盘 / 钉盘 / Confluence / Git：列文件清单。"""
    from src.integrations import sources

    source = sources.get(name)
    if source is None:
        return {"ok": False, "error": f"未知的内容源：{name}"}
    if not source.configured():
        return {
            "ok": False,
            "error": f"{source.label} 尚未配置：缺 {'、'.join(source.missing())}",
            "configured": False,
        }
    try:
        found = source.collect()
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    seen = _tracked(name)
    rows: list[dict] = []
    for item in found:
        accepted = source.accept(item.filename)
        known = seen.get(item.id) or {}
        if not accepted:
            state = "unsupported"
        elif not known:
            state = "new"
        elif known.get("fp") == item.fingerprint():
            state = "synced"
        else:
            state = "changed"
        rows.append(
            {
                "id": item.id,
                "title": item.title or item.filename,
                "name": item.filename,
                "updated": item.updated,
                "size": int(item.size or 0),
                "kind": item.kind,
                "url": item.url,
                # 同步按钮是否可点：格式不支持的不让点，避免点了必然失败
                "syncable": accepted,
                "status": state,
                "status_text": _STATUS_TEXT.get(state, state),
                "document_id": known.get("document_id") or "",
            }
        )
    rows.sort(key=lambda row: str(row["updated"] or ""), reverse=True)
    return {
        "ok": True,
        "id": name,
        "name": _label(name),
        "mode": MODE_ITEMS,
        "total": len(rows),
        "shown": min(len(rows), cap),
        "pending": sum(1 for row in rows if row["status"] in ("new", "changed")),
        "items": rows[:cap],
    }


def _email_items(cap: int) -> dict:
    """邮件：只列信封（主题/发件人/时间），不下正文 —— 这条链路本来就最快。"""
    from src.integrations import email_source

    if not store.configured("email"):
        return {"ok": False, "error": "邮件未配置（需要 host 与 user）", "configured": False}
    result = email_source.list_messages(limit=cap)
    if not result.get("ok"):
        return {"ok": False, "error": result.get("error") or "取信失败"}

    rows: list[dict] = []
    for item in result.get("items") or []:
        uid = str(item.get("uid") or "")
        if not uid:
            continue
        rows.append(
            {
                "id": uid,
                "title": str(item.get("subject") or "(无主题)"),
                "name": "",
                "updated": str(item.get("date") or ""),
                "size": 0,
                "kind": str(item.get("from") or ""),
                "url": "",
                "syncable": True,
                "status": "new",
                "status_text": "未入库",
                "document_id": "",
            }
        )
    scope = "未读" if result.get("only_unread") else "全部"
    return {
        "ok": True,
        "id": "email",
        "name": _label("email"),
        "mode": MODE_ITEMS,
        "total": int(result.get("total") or len(rows)),
        "shown": len(rows),
        "pending": len(rows),
        "items": rows,
        "note": f"{result.get('folder') or 'INBOX'} · 只列{scope}（已入库的会被标记已读，不再出现）",
    }


def _database_rows(cap: int) -> dict:
    from src.integrations import db_source

    result = db_source.preview(limit=cap)
    if not result.get("ok"):
        return {"ok": False, "error": result.get("error") or "查询失败", "configured": store.configured("database")}
    return {
        "ok": True,
        "id": "database",
        "name": _label("database"),
        "mode": MODE_TABLE,
        "total": int(result.get("count") or 0),
        "shown": len(result.get("rows") or []),
        "columns": result.get("columns") or [],
        "rows": result.get("rows") or [],
        "sql": result.get("sql") or "",
        "driver": result.get("driver") or "",
        "note": "只读账号，查询结果就是可入库的条目（每行一条文档）",
    }


def _rest_rows(cap: int) -> dict:
    from src.integrations import rest_source

    result = rest_source.preview(limit=cap)
    if not result.get("ok"):
        return {"ok": False, "error": result.get("error") or "请求失败", "configured": store.configured("rest")}
    records = result.get("records") or []
    columns: list[str] = list(result.get("columns") or [])
    for record in records:
        for key in record:
            if key not in columns:
                columns.append(key)
    return {
        "ok": True,
        "id": "rest",
        "name": _label("rest"),
        "mode": MODE_TABLE,
        "total": int(result.get("count") or len(records)),
        "shown": len(records),
        "columns": columns,
        "rows": records,
        "note": "接口返回的每条记录会拼成一份 JSON 文档入库",
    }


def sync_item(name: str, item_id: str) -> dict:
    """只同步这一条。内容源按 id 精确取，邮件按 uid 取。"""
    from src.integrations import email_source, sources

    item_id = str(item_id or "").strip()
    if not item_id:
        return {"ok": False, "error": "缺少条目 id"}
    if name in sources.names():
        result = sources.sync(name, dry_run=False, limit=1, only_id=item_id)
    elif name == "email":
        result = email_source.pull(dry_run=False, limit=1, only_uid=item_id)
    else:
        return {"ok": False, "error": f"{_label(name)} 不支持按条同步，请用顶部的「同步本页」"}

    # 刚入库的东西状态变了，缓存里那份清单就不准了
    if result.get("ok"):
        clear_cache(name)
    return result