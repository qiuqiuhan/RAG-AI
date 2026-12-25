"""涉密外发策略：谁能看到哪一级、哪些内容不许出门。

这是清单里「对涉密数据进行隔离，不发送给外部模型」的落点，也是整个
安全链上唯一真正能拦住数据出门的地方。三道闸，各管一件事：

1. **密级上限（看得到吗）**
   检索时把 `max_level` 夹到「登录角色的可见密级」以下。
   问句里写「密级:机密」只能在这个上限内收窄，不能放宽——否则任何人
   只要在问题里打上「密级:机密」四个字，就能把机密文档召回到自己屏幕上。
   这个夹取放在 retriever 的治理过滤之前，界面 / HTTP / Agent / 脚本
   走的是同一处。

2. **外发闸门（能不能出门）**
   命中片段的最高密级如果超过 `EGRESS_MAX_LEVEL`（默认 internal），
   而当前模型是**外部 API**（DeepSeek / 任意公网 OpenAI 兼容端点），
   就直接拒答并说清原因，绝不把内容拼进 prompt 送出去。
   内网本地模型（Ollama / 起在内网的回环或私有地址）不受这一道限制——
   数据没出网，卡它只会把功能卡死。

3. **出站脱敏（出门前先擦干净）**
   外部模型方向上，把片段里的手机号 / 身份证 / 银行卡 / 邮箱替换成掩码，
   见 `src/pii.py`。库内原文不动。

判定"外部 vs 本地"**不靠模型名字猜**：看档案里显式声明的 `local`，
再看 `kind` 是不是本地推理框架，最后看 `base_url` 的主机是不是回环/私有地址。
三条都不成立时按「外部」处理——安全默认要往严的一边倒。
"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlparse

from src.config import (
    CLEARANCE_BY_ROLE,
    EGRESS_GUARD_ENABLED,
    EGRESS_MAX_LEVEL,
    LEVEL_ORDER,
    PII_MASK_ENABLED,
)

# 中文密级词 → 规范值（标签里写「机密」也要能认出来）
_LEVEL_WORDS = {
    "公开": "public",
    "public": "public",
    "内部": "internal",
    "internal": "internal",
    "秘密": "secret",
    "机密": "secret",
    "secret": "secret",
    "绝密": "confidential",
    "机密级": "confidential",
    "confidential": "confidential",
}

# 本地推理框架的 kind：这些端点即使主机名不是回环，也视为内网
_LOCAL_KINDS = {"ollama", "local", "vllm", "lmstudio", "llamacpp", "xinference", "tgi"}

_LEVEL_LABEL = {
    "public": "公开",
    "internal": "内部",
    "secret": "机密",
    "confidential": "绝密",
}


def rank(level: str | None) -> int:
    """密级高低。认不出的按 internal 处理（未标注的旧数据不会被一刀切掉）。"""
    value = _LEVEL_WORDS.get(str(level or "").strip().lower(), str(level or "").strip().lower())
    return LEVEL_ORDER.index(value) if value in LEVEL_ORDER else LEVEL_ORDER.index("internal")


def normalize(level: str | None) -> str:
    value = _LEVEL_WORDS.get(str(level or "").strip().lower(), str(level or "").strip().lower())
    return value if value in LEVEL_ORDER else "internal"


def label(level: str | None) -> str:
    return _LEVEL_LABEL.get(normalize(level), normalize(level))


# ---------------------------------------------------------------- 第一道闸


def _role_map() -> dict[str, str]:
    """角色 → 密级上限。默认读 config，管理端在 settings 里改过就以 DB 为准。"""
    mapping = dict(CLEARANCE_BY_ROLE)
    try:
        from src import db

        stored = db.get_setting("clearance_by_role", None)
        if isinstance(stored, dict):
            for role, level in stored.items():
                if str(role) in mapping and str(level).strip().lower() in LEVEL_ORDER:
                    mapping[str(role)] = str(level).strip().lower()
    except Exception:
        pass
    return mapping


def clearance_of(user=None) -> str:
    """当前用户能看到多高的密级。取不到用户时按本地管理员（最高）处理。"""
    if user is None:
        try:
            from src import auth

            user = auth.current_user()
        except Exception:
            user = None
    role = str(getattr(user, "role", "") or "admin").strip().lower()
    return _role_map().get(role, "internal")


def effective_max_level(requested: str | None, clearance: str | None = None) -> str | None:
    """问句要的密级上限与用户权限取更严的那个。

    只收窄、不放宽：用户说「只要公开的」就按公开过滤；说「要绝密的」
    在权限不够时仍然按他自己的上限过滤，而不是报错——报错反而暴露了
    「库里存在更高密级内容」这件事。
    """
    limit = normalize(clearance) if clearance else None
    want = normalize(requested) if requested else None
    if not want:
        return limit
    if not limit:
        return want
    return want if rank(want) <= rank(limit) else limit


def clamp_filters(filters: dict | None, clearance: str | None = None) -> dict:
    """把过滤条件里的 max_level 夹到用户权限以内（就地返回新 dict）。"""
    out = dict(filters or {})
    current = clearance if clearance is not None else clearance_of()
    out["max_level"] = effective_max_level(out.get("max_level"), current)
    return out


# ---------------------------------------------------------------- 模型位置


def model_profile(profile: dict | None = None) -> dict:
    if profile is not None:
        return profile
    try:
        from src import models

        return models.profile()
    except Exception:
        return {}


def _host_is_private(base_url: str) -> bool:
    host = (urlparse(base_url).hostname or "").strip().lower()
    if not host:
        return False
    if host in {"localhost", "127.0.0.1", "::1", "0.0.0.0"} or host.endswith(
        (".local", ".internal", ".lan")
    ):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return addr.is_private or addr.is_loopback or addr.is_link_local


def is_local_profile(profile: dict | None = None) -> bool:
    """当前是不是内网/本机模型。判不准时返回 False（按外部处理，从严）。"""
    item = model_profile(profile)
    if not isinstance(item, dict) or not item:
        return False
    if item.get("local") is True:
        return True
    kind = str(item.get("kind") or "").strip().lower()
    if kind in _LOCAL_KINDS:
        return True
    return _host_is_private(str(item.get("base_url") or ""))


def model_label(profile: dict | None = None) -> str:
    item = model_profile(profile)
    return str(item.get("label") or item.get("model") or item.get("id") or "当前模型")


# ---------------------------------------------------------------- 第二道闸


def level_of_hit(hit: dict) -> str:
    meta = hit.get("metadata") or {}
    return normalize(meta.get("level") or hit.get("level") or "")


def highest_level(hits: list[dict]) -> str:
    level = "public"
    for hit in hits or []:
        current = level_of_hit(hit)
        if rank(current) > rank(level):
            level = current
    return level


def egress_block(hits: list[dict], profile: dict | None = None) -> dict | None:
    """命中内容里有超密级片段、且当前模型在外部时，返回拦截报告；否则 None。

    返回的字段都是给界面直接渲染和给日志留证用的：哪一级、几段、哪些文档、
    当前是哪个模型。**不含片段正文**——拦截报告本身也不该成为泄露渠道。
    """
    if not EGRESS_GUARD_ENABLED or not hits:
        return None
    item = model_profile(profile)
    if is_local_profile(item):
        return None

    limit = rank(EGRESS_MAX_LEVEL)
    blocked = [hit for hit in hits if rank(level_of_hit(hit)) > limit]
    if not blocked:
        return None

    docs: list[str] = []
    for hit in blocked:
        name = str((hit.get("metadata") or {}).get("source") or "").strip()
        if name and name not in docs:
            docs.append(name)

    top = highest_level(blocked)
    return {
        "level": top,
        "level_label": label(top),
        "max_level": normalize(EGRESS_MAX_LEVEL),
        "max_level_label": label(EGRESS_MAX_LEVEL),
        "count": len(blocked),
        "documents": docs[:5],
        "model": model_label(item),
        "local": False,
    }


def blocked_message(info: dict) -> str:
    """拒答文案：说清「为什么」，并给一条能走通的路。"""
    docs = "、".join(f"《{name}》" for name in (info.get("documents") or [])[:3])
    more = " 等" if len(info.get("documents") or []) > 3 else ""
    return (
        f"检索命中了 {info.get('count', 0)} 段{info.get('level_label', '涉密')}级资料"
        f"{('（' + docs + more + '）') if docs else ''}，"
        f"当前模型「{info.get('model', '外部模型')}」是外部接口，按涉密外发策略已阻止发送。\n\n"
        "可以这样处理：\n"
        "1. 在「系统设置 → 模型」里切换到内网本地模型后重新提问；\n"
        "2. 或把问题限定在公开/内部级文档范围内再问；\n"
        "3. 需要走外部模型时，请先把这段内容做脱密处理再入库。"
    )


# ---------------------------------------------------------------- 第三道闸


def mask_for_egress(text: str, profile: dict | None = None) -> tuple[str, dict]:
    """出站前的个人信息打码。本地模型直接放行（数据没出网）。

    返回 (文本, {"total": n, "counts": {...}})；没命中时原样返回，
    调用方可以用 `masked is text` 判断要不要拷贝。
    """
    if not text:
        return text or "", {"total": 0, "counts": {}}
    if not PII_MASK_ENABLED or is_local_profile(profile):
        return text, {"total": 0, "counts": {}}

    from src import pii

    result = pii.mask(str(text))
    return result.text, {"total": result.total, "counts": result.counts, "summary": result.summary()}