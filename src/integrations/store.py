"""企业集成的配置、密钥、事件流水与增量水位。

设计上的三条约束：

1. **配置与密钥分开**。`data/integrations.json` 存结构（地址、账号、字段映射），
   密钥优先从环境变量读（`INTEGRATIONS_WECOM_TOKEN` 这种命名）。配置里也能写，
   但 `status()` 一律打码，接口和界面永远看不到明文。
2. **任何读取都不能抛**。集成配置写坏了，主程序（问答、上传）必须照常跑，
   所以读失败一律回落默认值，并把错误留在 `load_error` 里给界面提示。
3. **事件流水可审计**。谁在什么时候推了什么、成功还是失败，落 JSONL，
   按 2MB 轮转；界面只显示最近若干条。
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path

from src.config import INTEGRATIONS_CONFIG, INTEGRATIONS_EVENTS, INTEGRATIONS_STATE

_LOCK = threading.RLock()
_EVENT_MAX_BYTES = 2 * 1024 * 1024

# 八个集成项的元信息：id → 名称、一句话职责、需要的字段、环境变量前缀
CATALOG: dict[str, dict] = {
    "wecom": {
        "name": "企业微信",
        "kind": "im",
        "summary": "群机器人推送 + 智能机器人回调问答",
        "fields": ["webhook", "token", "aes_key", "kb_id"],
        "env": "INTEGRATIONS_WECOM",
        "secret_fields": ["token", "aes_key", "webhook"],
    },
    "dingtalk": {
        "name": "钉钉",
        "kind": "im",
        "summary": "群机器人推送 + 加密回调问答",
        "fields": ["webhook", "secret", "app_secret", "kb_id"],
        "env": "INTEGRATIONS_DINGTALK",
        "secret_fields": ["webhook", "secret", "app_secret"],
    },
    "feishu": {
        "name": "飞书",
        "kind": "im",
        "summary": "自定义机器人推送 + 事件订阅问答",
        "fields": ["webhook", "secret", "verification_token", "encrypt_key", "app_id", "app_secret", "kb_id"],
        "env": "INTEGRATIONS_FEISHU",
        "secret_fields": ["webhook", "secret", "verification_token", "encrypt_key", "app_secret"],
    },
    "email": {
        "name": "邮件知识接入",
        "kind": "pull",
        "summary": "IMAP 拉取邮件正文与附件，自动入库",
        "fields": ["host", "port", "user", "password", "folder", "only_unread", "kb_id", "tags"],
        "env": "INTEGRATIONS_EMAIL",
        "secret_fields": ["password"],
    },
    "database": {
        "name": "数据库实时接入",
        "kind": "pull",
        "summary": "只读 SQL 增量拉取，一行一篇文档",
        "fields": ["driver", "dsn", "query", "key_column", "watermark_column", "name_prefix", "kb_id", "tags"],
        "env": "INTEGRATIONS_DB",
        "secret_fields": ["dsn"],
    },
    "rest": {
        "name": "第三方业务系统",
        "kind": "pull",
        "summary": "HTTP 拉取 JSON 列表，按字段映射成文档",
        "fields": ["url", "method", "headers", "json_path", "key_field", "title_field", "body_fields", "name_prefix", "kb_id", "tags"],
        "env": "INTEGRATIONS_REST",
        "secret_fields": ["url", "headers"],
    },
    "internal": {
        "name": "企业内部系统集成",
        "kind": "both",
        "summary": "入库/问答事件推送到内部系统（HMAC 签名）",
        "fields": ["callback_url", "secret", "events"],
        "env": "INTEGRATIONS_INTERNAL",
        "secret_fields": ["callback_url", "secret"],
    },
    "mcp": {
        "name": "MCP 服务接入",
        "kind": "both",
        "summary": "把知识库暴露成 MCP server；也可接外部 MCP 工具",
        "fields": ["expose_kb", "kb_id", "servers"],
        "env": "INTEGRATIONS_MCP",
        "secret_fields": [],
    },
}

DEFAULT_CONFIG: dict = {
    "_note": "企业集成配置。密钥建议放环境变量（如 INTEGRATIONS_WECOM_TOKEN），写在这里会被打码展示。",
    "wecom": {"webhook": "", "token": "", "aes_key": "", "kb_id": ""},
    "dingtalk": {"webhook": "", "secret": "", "app_secret": "", "kb_id": ""},
    "feishu": {
        "webhook": "",
        "secret": "",
        "verification_token": "",
        "encrypt_key": "",
        "app_id": "",
        "app_secret": "",
        "kb_id": "",
    },
    "email": {
        "host": "",
        "port": 993,
        "user": "",
        "password": "",
        "folder": "INBOX",
        "only_unread": True,
        "kb_id": "",
        "tags": ["邮件"],
    },
    "database": {
        "driver": "sqlite",
        "dsn": "",
        "query": "",
        "key_column": "id",
        "watermark_column": "",
        "name_prefix": "数据库",
        "kb_id": "",
        "tags": ["数据库"],
    },
    "rest": {
        "url": "",
        "method": "GET",
        "headers": {},
        "json_path": "",
        "key_field": "id",
        "title_field": "title",
        "body_fields": [],
        "name_prefix": "业务系统",
        "kb_id": "",
        "tags": ["业务系统"],
    },
    "internal": {
        "callback_url": "",
        "secret": "",
        "events": ["document_ingested", "query_answered"],
    },
    "mcp": {"expose_kb": True, "kb_id": "", "servers": {}},
}


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _deep_merge(base: dict, patch: dict) -> dict:
    result = dict(base)
    for key, value in (patch or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def load() -> dict:
    """读配置。文件不存在、写坏、类型不对都回落默认值，绝不影响主流程。"""
    data: dict = {}
    try:
        if INTEGRATIONS_CONFIG.exists():
            raw = json.loads(INTEGRATIONS_CONFIG.read_text("utf-8"))
            if isinstance(raw, dict):
                data = raw
    except (OSError, json.JSONDecodeError) as exc:
        data = {"_load_error": f"{type(exc).__name__}: {exc}"}
    return _deep_merge(DEFAULT_CONFIG, data)


def save(payload: dict) -> dict:
    """整份覆盖写。写入前做一次 round-trip 校验，避免写坏后所有人都读不到。"""
    if not isinstance(payload, dict):
        raise ValueError("配置必须是 JSON 对象。")
    merged = _deep_merge(DEFAULT_CONFIG, payload)
    merged.pop("_load_error", None)
    text = json.dumps(merged, ensure_ascii=False, indent=2)
    with _LOCK:
        INTEGRATIONS_CONFIG.parent.mkdir(parents=True, exist_ok=True)
        tmp = INTEGRATIONS_CONFIG.with_suffix(".tmp")
        tmp.write_text(text, "utf-8")
        tmp.replace(INTEGRATIONS_CONFIG)
    return merged


def update(section: str, patch: dict) -> dict:
    """只改某一节（界面按标签保存用）。未知节名直接报错，避免写进垃圾键。"""
    if section not in CATALOG:
        raise KeyError(f"未知的集成项：{section}")
    current = load()
    current[section] = _deep_merge(current.get(section) or {}, patch or {})
    return save(current)


def secret(section: str, key: str) -> str:
    """取密钥：环境变量优先，其次配置文件。

    命名规则 `INTEGRATIONS_<SECTION>_<KEY>`，如 `INTEGRATIONS_WECOM_AES_KEY`。
    这样部署时密钥只进环境/密钥管理，配置文件可以放心提交或分享。
    """
    env_key = f"{CATALOG.get(section, {}).get('env', 'INTEGRATIONS')}_{key.upper()}"
    value = os.getenv(env_key, "").strip()
    if value:
        return value
    data = load().get(section) or {}
    return str(data.get(key) or "").strip()


def section(name: str) -> dict:
    return load().get(name) or {}


def mask(value) -> str:
    """打码：只留前 2 后 2，够辨认是哪个账号，又不足以还原。"""
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= 6:
        return "*" * len(text)
    return f"{text[:2]}{'*' * min(8, len(text) - 4)}{text[-2:]}"


def redact(payload: dict) -> dict:
    """把密钥类字段替换成打码值。status() 与接口响应都走这里。"""
    result: dict = {}
    for key, value in (payload or {}).items():
        if isinstance(value, dict):
            result[key] = redact(value)
        elif isinstance(value, (list, tuple)):
            result[key] = list(value)
        else:
            result[key] = mask(value) if _is_secret_field(key) else value
    return result


_SECRET_HINTS = ("token", "secret", "password", "aes_key", "webhook", "dsn", "callback_url")


def _is_secret_field(key: str) -> bool:
    lowered = str(key).lower()
    return any(hint in lowered for hint in _SECRET_HINTS)


def configured(name: str) -> bool:
    """够不够跑起来：必填字段齐了才算。"""
    data = load().get(name) or {}
    required = {
        "wecom": ("webhook",),
        "dingtalk": ("webhook",),
        "feishu": ("webhook",),
        "email": ("host", "user"),
        "database": ("dsn", "query"),
        "rest": ("url",),
        "internal": ("callback_url",),
        "mcp": (),
    }.get(name, ())
    for field in required:
        if not secret(name, field):
            return False
    return True


# ---------------------------- 事件流水 ----------------------------


def log_event(kind: str, ok: bool = True, detail: str = "", **extra) -> None:
    """写一条事件流水。金额级审计不需要，但要能回答「刚才那条为什么没回」。"""
    row = {
        "ts": _now(),
        "kind": kind,
        "ok": bool(ok),
        "detail": str(detail)[:400],
        **{k: v for k, v in extra.items() if v not in (None, "")},
    }
    try:
        with _LOCK:
            INTEGRATIONS_EVENTS.parent.mkdir(parents=True, exist_ok=True)
            try:
                if INTEGRATIONS_EVENTS.stat().st_size > _EVENT_MAX_BYTES:
                    backup = INTEGRATIONS_EVENTS.with_suffix(".1.jsonl")
                    INTEGRATIONS_EVENTS.replace(backup)
            except OSError:
                pass
            with INTEGRATIONS_EVENTS.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


def events(limit: int = 30, kind: str = "") -> list[dict]:
    """最近 N 条事件（倒序）。只读尾部若干 KB，别把整个文件读进内存。"""
    if not INTEGRATIONS_EVENTS.exists():
        return []
    try:
        size = INTEGRATIONS_EVENTS.stat().st_size
        with INTEGRATIONS_EVENTS.open("rb") as fh:
            fh.seek(max(0, size - 128 * 1024))
            lines = fh.read().decode("utf-8", "ignore").splitlines()
    except OSError:
        return []
    rows: list[dict] = []
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if kind and row.get("kind") != kind:
            continue
        rows.append(row)
        if len(rows) >= max(1, int(limit)):
            break
    return rows


# ---------------------------- 增量水位 / 去重 ----------------------------


def read_state() -> dict:
    try:
        if INTEGRATIONS_STATE.exists():
            raw = json.loads(INTEGRATIONS_STATE.read_text("utf-8"))
            return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def patch_state(patch: dict) -> None:
    with _LOCK:
        state = read_state()
        for key, value in (patch or {}).items():
            state[key] = value
        try:
            INTEGRATIONS_STATE.parent.mkdir(parents=True, exist_ok=True)
            INTEGRATIONS_STATE.write_text(
                json.dumps(state, ensure_ascii=False, indent=2), "utf-8"
            )
        except OSError:
            pass


def seen_event(event_id: str, hours: float = 6.0) -> bool:
    """事件去重：返回 True 表示这条已经处理过。

    企业微信/钉钉失败重试会推同一条消息，不做去重用户会收到两三条一样的回答。
    只保留窗口内的 id，避免状态文件无限增长。
    """
    if not event_id:
        return False
    state = read_state()
    seen = state.get("seen_events") or {}
    now = time.time()
    window = max(0.1, float(hours)) * 3600
    fresh = {k: v for k, v in seen.items() if now - float(v or 0) < window}
    if event_id in fresh:
        if len(fresh) != len(seen):
            patch_state({"seen_events": fresh})
        return True
    fresh[event_id] = now
    # 上限保护：极端情况下一天上万条事件，也别让文件涨到几十 MB
    if len(fresh) > 5000:
        fresh = dict(sorted(fresh.items(), key=lambda kv: kv[1], reverse=True)[:4000])
    patch_state({"seen_events": fresh})
    return False


def state_of(name: str) -> dict:
    """某一项的运行态：上次同步时间、成功条数、错误。"""
    return (read_state().get("sections") or {}).get(name) or {}


def mark_run(name: str, ok: bool, detail: str = "", **extra) -> None:
    state = read_state()
    sections = dict(state.get("sections") or {})
    row = dict(sections.get(name) or {})
    row.update({"last_run": _now(), "ok": bool(ok), "detail": str(detail)[:300], **extra})
    sections[name] = row
    patch_state({"sections": sections})


def path_hint() -> str:
    return str(Path(INTEGRATIONS_CONFIG))
