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
    # ---- 内容源：把企业系统里的文档「拉进来」，而不是只当问答出口 ----
    "feishu_docs": {
        "name": "飞书云文档",
        "kind": "pull",
        "summary": "遍历云空间/知识库，自动导出 docx/xlsx 后入库",
        "fields": [
            "app_id", "app_secret", "folder_token", "wiki_space_id",
            "kb_id", "tags", "max_items", "remove_missing",
        ],
        "env": "INTEGRATIONS_FEISHU_DOCS",
        "secret_fields": ["app_secret"],
    },
    "wecom_drive": {
        "name": "企业微信微盘",
        "kind": "pull",
        "summary": "递归遍历微盘空间，把文件拉进知识库",
        "fields": ["corp_id", "corp_secret", "space_id", "kb_id", "tags", "max_items", "remove_missing"],
        "env": "INTEGRATIONS_WECOM_DRIVE",
        "secret_fields": ["corp_secret"],
    },
    "dingtalk_drive": {
        "name": "钉钉钉盘",
        "kind": "pull",
        "summary": "平铺拉取钉盘空间内的文件并入知识库",
        "fields": [
            "app_key", "app_secret", "space_id", "union_id",
            "kb_id", "tags", "max_items", "remove_missing",
        ],
        "env": "INTEGRATIONS_DINGTALK_DRIVE",
        "secret_fields": ["app_secret"],
    },
    "confluence": {
        "name": "Confluence / Wiki",
        "kind": "pull",
        "summary": "按空间或 CQL 拉取页面正文（含附件）入库",
        "fields": [
            "base_url", "space_key", "username", "token", "cql", "content_type",
            "include_attachments", "kb_id", "tags", "max_items", "remove_missing",
        ],
        "env": "INTEGRATIONS_CONFLUENCE",
        "secret_fields": ["token"],
    },
    "git_repo": {
        "name": "Git 仓库文档",
        "kind": "pull",
        "summary": "拉取仓库内 Markdown/Office 文档，按原路径入库",
        "fields": [
            "provider", "repo", "ref", "path", "token", "host",
            "kb_id", "tags", "max_items", "remove_missing",
        ],
        "env": "INTEGRATIONS_GIT_REPO",
        "secret_fields": ["token"],
    },
    "email": {
        "name": "邮件知识接入",
        "kind": "pull",
        "summary": "IMAP 拉取邮件正文与附件，自动入库",
        "fields": [
            "host",
            "port",
            "user",
            "password",
            "client_id",
            "tenant_id",
            "client_secret",
            "refresh_token",
            "folder",
            "only_unread",
            "kb_id",
            "tags",
        ],
        "env": "INTEGRATIONS_EMAIL",
        "secret_fields": ["password", "client_secret", "refresh_token"],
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

# 配置界面用的字段元信息：中文名、占位符、说明、控件类型。
# 表单是按这里渲染的，所以「加一个字段」只要在这张表里补一行，界面自动出现。
FIELD_META: dict[str, dict[str, dict]] = {
    "feishu_docs": {
        "app_id": {"label": "App ID", "placeholder": "cli_a1b2c3d4e5", "help": "飞书开放平台 → 企业自建应用 → 凭证与基础信息"},
        "app_secret": {"label": "App Secret", "placeholder": "应用的 App Secret"},
        "folder_token": {
            "label": "云空间文件夹",
            "placeholder": "留空 = 应用根目录",
            "help": "浏览器地址里 folder/ 后面那串；填了就递归拉这个目录",
        },
        "wiki_space_id": {"label": "知识库 space_id", "placeholder": "可选，如 7xxxxxxx", "help": "填了就递归拉知识库节点（需要 wiki:wiki:readonly 权限）"},
    },
    "wecom_drive": {
        "corp_id": {"label": "企业 ID", "placeholder": "ww1234567890abcdef", "help": "我的企业 → 企业信息 → 企业 ID"},
        "corp_secret": {"label": "微盘应用 Secret", "placeholder": "微盘应用的 Secret", "help": "用「微盘」这个应用的 Secret，不是群机器人的"},
        "space_id": {"label": "空间 space_id", "placeholder": "s.1970325124443322.6655978cZs", "help": "管理后台 → 协同 → 微盘 → 空间内容管理，地址里的 space_id"},
    },
    "dingtalk_drive": {
        "app_key": {"label": "AppKey", "placeholder": "dingxxxxxx", "help": "钉钉开放平台 → 企业内部应用"},
        "app_secret": {"label": "AppSecret", "placeholder": "应用的 AppSecret"},
        "space_id": {"label": "钉盘空间 spaceId", "placeholder": "钉盘空间 id", "help": "注意是钉盘空间，不是群文件"},
        "union_id": {"label": "操作人 unionId", "placeholder": "钉盘接口按人鉴权，必填", "help": "缺这个会 403：接口要代替某个员工访问钉盘"},
    },
    "confluence": {
        "base_url": {"label": "站点地址", "placeholder": "https://wiki.corp.com/confluence", "help": "站点根路径，不要带 /rest"},
        "space_key": {"label": "空间 key", "placeholder": "ENG", "help": "留空则必须填下面的 CQL"},
        "username": {"label": "登录邮箱", "placeholder": "云版填邮箱；Server/DC 留空", "help": "留空自动改用 Bearer + 个人访问令牌"},
        "token": {"label": "API Token / PAT", "placeholder": "云版：API Token；DC：个人访问令牌"},
        "cql": {"label": "CQL 过滤", "placeholder": "space=ENG AND label=public", "help": "填了就用 CQL 圈定范围，忽略空间 key"},
        "content_type": {"label": "内容类型", "placeholder": "page", "help": "page 页面 / blogpost 博客"},
        "include_attachments": {"label": "连附件一起拉", "type": "bool", "help": "页面挂的 PDF / Word 也入库"},
    },
    "git_repo": {
        "provider": {"label": "平台", "type": "select", "options": ["github", "gitlab"]},
        "repo": {"label": "仓库", "placeholder": "owner/name 或 group/sub/project"},
        "ref": {"label": "分支", "placeholder": "main", "help": "带斜杠的分支会先解析成 commit sha"},
        "path": {"label": "只拉子目录", "placeholder": "docs", "help": "留空 = 全仓库"},
        "token": {"label": "访问令牌", "placeholder": "GitHub: Contents 只读；GitLab: read_repository"},
        "host": {"label": "自建实例地址", "placeholder": "留空用官方 API", "help": "GitHub Enterprise / 私有 GitLab 的 API 地址"},
    },
    "email": {
        "host": {"label": "IMAP 服务器", "placeholder": "imap.exmail.qq.com", "help": "只读拉取，不会发信、不会改邮箱里的任何状态"},
        "port": {"label": "端口", "placeholder": "993", "help": "993 = SSL（推荐）；143 = STARTTLS"},
        "user": {"label": "账号", "placeholder": "you@company.com"},
        "password": {"label": "密码 / 授权码", "placeholder": "邮箱的客户端授权码，不是登录密码"},
        "client_id": {
            "label": "OAuth2 client_id",
            "placeholder": "可选，Outlook 必须走 OAuth2",
            "help": "微软已关闭 Outlook 的密码登录；要用 Outlook 就填这四项，QQ/163 用授权码即可留空",
        },
        "tenant_id": {"label": "OAuth2 tenant", "placeholder": "common", "help": "企业租户 id；个人账号填 common"},
        "client_secret": {"label": "OAuth2 client_secret", "placeholder": "Azure 应用注册里的机密值"},
        "refresh_token": {"label": "OAuth2 refresh_token", "placeholder": "授权一次拿到的刷新令牌"},
        "folder": {"label": "邮件文件夹", "placeholder": "INBOX", "help": "想拉已发送就填 Sent，多个用主界面里逐个加"},
        "only_unread": {"label": "只拉未读", "type": "bool", "help": "关掉就是全量（首次会慢）"},
    },
    "database": {
        "driver": {"label": "数据库类型", "type": "select", "options": ["sqlite", "mysql", "postgres", "mssql"]},
        "dsn": {"label": "连接串", "placeholder": "mysql://user:pass@host:3306/db", "help": "只读账号；MySQL 会话强制 READ ONLY，SQL Server 永不提交"},
        "query": {"label": "查询语句", "placeholder": "select id, title, content from docs", "help": "一行一篇文档；写操作会被拦下来"},
        "key_column": {"label": "主键列", "placeholder": "id", "help": "用来判断这份文档是同一份，做增量"},
        "watermark_column": {"label": "增量列", "placeholder": "updated_at", "help": "留空则每次全量比对，不会漏但会慢"},
        "name_prefix": {"label": "文档名前缀", "placeholder": "数据库"},
    },
    "rest": {
        "url": {"label": "接口地址", "placeholder": "https://api.corp.com/docs"},
        "method": {"label": "请求方法", "type": "select", "options": ["GET", "POST"]},
        "headers": {"label": "请求头", "type": "json", "placeholder": "{\"Authorization\": \"Bearer xxx\"}"},
        "json_path": {"label": "列表所在路径", "placeholder": "data.items", "help": "返回体里数组的位置，留空表示返回体本身就是数组"},
        "key_field": {"label": "唯一字段", "placeholder": "id", "help": "做增量去重用"},
        "title_field": {"label": "标题字段", "placeholder": "title"},
        "body_fields": {"label": "正文字段", "type": "list", "placeholder": "content, summary", "help": "多个字段按顺序拼成正文"},
        "name_prefix": {"label": "文档名前缀", "placeholder": "业务系统"},
    },
}

# 各源共用字段的中文名
_SHARED_LABELS = {
    "kb_id": "写入知识库",
    "tags": "来源标签",
    "max_items": "单次同步上限",
    "remove_missing": "源端删除后同步删除",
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
        # 微软已关闭 IMAP 密码登录，Outlook 只能用 OAuth2；其它邮箱留空即可
        "client_id": "",
        "tenant_id": "common",
        "client_secret": "",
        "refresh_token": "",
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
    # 内容源默认值：`max_items` 是单次同步上限（命中增量过滤后的剩余额度），
    # `remove_missing` 打开后，源端删掉的文件会在下次同步时从知识库里删掉对应文档
    "feishu_docs": {
        "app_id": "",
        "app_secret": "",
        "folder_token": "",
        "wiki_space_id": "",
        "kb_id": "",
        "tags": ["飞书"],
        "max_items": 50,
        "remove_missing": False,
    },
    "wecom_drive": {
        "corp_id": "",
        "corp_secret": "",
        "space_id": "",
        "kb_id": "",
        "tags": ["微盘"],
        "max_items": 50,
        "remove_missing": False,
    },
    "dingtalk_drive": {
        "app_key": "",
        "app_secret": "",
        "space_id": "",
        "union_id": "",
        "kb_id": "",
        "tags": ["钉盘"],
        "max_items": 50,
        "remove_missing": False,
    },
    "confluence": {
        "base_url": "",
        "space_key": "",
        "username": "",
        "token": "",
        "cql": "",
        "content_type": "page",
        "include_attachments": False,
        "kb_id": "",
        "tags": ["Wiki"],
        "max_items": 50,
        "remove_missing": False,
    },
    "git_repo": {
        "provider": "github",
        "repo": "",
        "ref": "main",
        "path": "",
        "token": "",
        "host": "",
        "kb_id": "",
        "tags": ["Git"],
        "max_items": 50,
        "remove_missing": False,
    },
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


def field_meta(name: str) -> dict[str, dict]:
    """某个集成项的字段元信息（按 CATALOG.fields 的顺序）。

    控件类型推断顺序：FIELD_META 显式声明 > DEFAULT_CONFIG 默认值的类型 > 文本。
    这样以后加字段，界面不用跟着改。
    """
    declared = dict(FIELD_META.get(name) or {})
    defaults = DEFAULT_CONFIG.get(name) or {}
    fields = (CATALOG.get(name) or {}).get("fields") or []

    out: dict[str, dict] = {}
    for field in fields:
        row = dict(declared.get(field) or {})
        row.setdefault("label", _SHARED_LABELS.get(field) or field)
        if "type" not in row:
            default = defaults.get(field)
            if isinstance(default, bool):
                row["type"] = "bool"
            elif isinstance(default, (int, float)):
                row["type"] = "number"
            elif isinstance(default, (list, tuple)):
                row["type"] = "list"
            elif isinstance(default, dict):
                row["type"] = "json"
            else:
                row["type"] = "text"
        row.setdefault("secret", _is_secret_field(field))
        out[field] = row
    return out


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

# 名字里带 token 但不是密钥：飞书的目录/知识库标识、Git 的仓库路径。
# 打码后用户没法核对自己配的是哪个目录，反而更容易配错。
_PLAIN_FIELDS = {"folder_token", "wiki_space_id", "repo", "space_id"}


def _is_secret_field(key: str) -> bool:
    lowered = str(key).lower()
    if lowered in _PLAIN_FIELDS:
        return False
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
        "feishu_docs": ("app_id", "app_secret"),
        "wecom_drive": ("corp_id", "corp_secret", "space_id"),
        "dingtalk_drive": ("app_key", "app_secret", "space_id", "union_id"),
        "confluence": ("base_url", "token"),
        "git_repo": ("repo",),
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
