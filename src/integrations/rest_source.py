"""第三方业务系统（HTTP 拉取）与企业内部系统（事件推送）。

两个方向共用一份「外部系统」抽象：

* **拉**：GET 一个返回 JSON 列表的接口（工单、产品目录、客户档案…），按字段
  映射成一篇篇文档入库。用 `key_field` 做文档名，所以同一对象更新会覆盖而不是
  新增；用内容哈希兜底，重复同步不会产生重复向量。
* **推**：知识库发生「文档入库」「问答完成」时，POST 到内部系统。带 HMAC 签名，
  对方可以验签防伪造。默认关闭——不配 callback_url 就什么都不发。

字段映射故意做得简单（`title_field` + `body_fields`），因为复杂的转换写在
集成层会变成第二套 ETL；真有复杂需求，应该让对方提供一个已整理好的接口。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time

from src.config import INTEGRATIONS_SYNC_MAX
from src.integrations import sink, store
from src.integrations.http import HttpError, get, post


def _pick(data, path: str):
    """按 `a.b.0.c` 取嵌套值；空 path 返回原对象。"""
    current = data
    for part in [p for p in str(path or "").split(".") if p]:
        if isinstance(current, dict):
            current = current.get(part)
        elif isinstance(current, list) and part.lstrip("-").isdigit():
            index = int(part)
            current = current[index] if -len(current) <= index < len(current) else None
        else:
            return None
    return current


def _as_records(data) -> list[dict]:
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in ("items", "data", "list", "records", "results", "rows"):
            value = data.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
        return [data]
    return []


def _call(cfg: dict, limit: int) -> list[dict]:
    url = store.secret("rest", "url") or str(cfg.get("url") or "")
    if not url:
        raise ValueError("未配置接口地址")
    headers = cfg.get("headers") or {}
    if isinstance(headers, str):
        try:
            headers = json.loads(headers)
        except json.JSONDecodeError:
            headers = {}
    method = str(cfg.get("method") or "GET").upper()
    params = cfg.get("params") if isinstance(cfg.get("params"), dict) else None
    if method == "GET":
        data = get(url, headers=headers, params=params)
    else:
        data = post(url, cfg.get("body") if isinstance(cfg.get("body"), dict) else None,
                    headers=headers, params=params)
    picked = _pick(data, str(cfg.get("json_path") or ""))
    records = _as_records(picked)
    if not records and isinstance(picked, dict):
        records = [picked]
    return records[: max(1, int(limit))]


def preview(limit: int = 3) -> dict:
    cfg = store.section("rest")
    if not store.configured("rest"):
        return {"ok": False, "error": "未配置接口地址（url）"}
    try:
        records = _call(cfg, max(1, limit))
    except (HttpError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
    return {
        "ok": True,
        "count": len(records),
        "columns": list(records[0].keys()) if records else [],
        "records": records,
    }


def sync(dry_run: bool = True, limit: int | None = None) -> dict:
    cfg = store.section("rest")
    if not store.configured("rest"):
        return {"ok": False, "error": "未配置接口地址（url）"}

    cap = max(1, int(limit or INTEGRATIONS_SYNC_MAX))
    try:
        records = _call(cfg, cap)
    except (HttpError, ValueError) as exc:
        store.mark_run("rest", ok=False, detail=str(exc))
        store.log_event("rest_sync", ok=False, detail=str(exc)[:300])
        return {"ok": False, "error": str(exc)}

    key_field = str(cfg.get("key_field") or "id")
    title_field = str(cfg.get("title_field") or "title")
    body_fields = [str(f) for f in (cfg.get("body_fields") or []) if str(f).strip()]
    prefix = str(cfg.get("name_prefix") or "业务系统")
    kb_id = str(cfg.get("kb_id") or "")
    tags = [str(t) for t in (cfg.get("tags") or []) if str(t).strip()]

    applied: list[dict] = []
    failed: list[dict] = []
    for record in records:
        key = str(record.get(key_field) or record.get("id") or "").strip()
        if not key:
            failed.append({"record": str(record)[:120], "error": f"缺少主键字段 {key_field}"})
            continue
        fields = {k: v for k, v in record.items() if k in body_fields} if body_fields else record
        title = str(record.get(title_field) or key)
        try:
            result = sink.write_record(
                key,
                title,
                fields,
                prefix=prefix,
                kb_id=kb_id,
                tags=tags,
                dry_run=dry_run,
                source="rest",
            )
            applied.append({"key": key, "title": title, **result})
        except Exception as exc:
            failed.append({"key": key, "error": f"{type(exc).__name__}: {exc}"})

    if not dry_run:
        store.mark_run("rest", ok=not failed, detail=f"入库 {len(applied)} 条")
        store.log_event("rest_sync", ok=not failed, detail=f"{len(applied)} 条，失败 {len(failed)}")
    return {"ok": True, "dry_run": dry_run, "records": len(records), "applied": applied, "failed": failed}


# ---------------------------- 事件推送（企业内部系统） ----------------------------


def push_event(event: str, payload: dict) -> dict:
    """把事件推给内部系统。未配置、未订阅、失败都只记流水，不抛出。"""
    cfg = store.section("internal")
    url = store.secret("internal", "callback_url")
    if not url:
        return {"sent": False, "reason": "未配置 callback_url"}
    subscribed = cfg.get("events")
    if isinstance(subscribed, list) and subscribed and event not in subscribed:
        return {"sent": False, "reason": f"未订阅事件 {event}"}

    body = json.dumps(
        {"event": event, "ts": int(time.time()), "source": "myrag", "payload": payload},
        ensure_ascii=False,
        sort_keys=True,
    ).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    secret = store.secret("internal", "secret")
    if secret:
        signature = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        headers["X-MyRAG-Signature"] = f"sha256={signature}"
    try:
        # 直接发原始字节，避免二次序列化导致签名对不上
        import urllib.request

        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(request, timeout=6) as resp:
            resp.read()
        store.log_event("internal_push", ok=True, detail=event)
        return {"sent": True}
    except Exception as exc:
        store.log_event("internal_push", ok=False, detail=f"{event} · {type(exc).__name__}: {exc}")
        return {"sent": False, "reason": str(exc)}


def status() -> dict:
    cfg = store.section("rest")
    inner = store.section("internal")
    return {
        "rest": {
            "name": store.CATALOG["rest"]["name"],
            "configured": store.configured("rest"),
            "url": store.mask(store.secret("rest", "url")),
            "state": store.state_of("rest"),
            "recent": store.events(limit=3, kind="rest_sync"),
        },
        "internal": {
            "name": store.CATALOG["internal"]["name"],
            "configured": store.configured("internal"),
            "events": list(inner.get("events") or []),
            "state": store.state_of("internal"),
            "recent": store.events(limit=3, kind="internal_push"),
        },
    }
