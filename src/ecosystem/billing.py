"""商业化订阅与计费：套餐 → 订阅 → 计量 → 账单 → 配额。

计费原则：**数字全部由代码算**。模型在生态模块里最多改措辞，不参与定价、
不估算用量、不决定超限与否。账单是「估算 + 线下结算」，不接支付网关 ——
接支付就要处理退款、对账、PCI 与密钥托管，那不是这个本地平台该假装拥有的能力。

另一个克制：`ECOSYSTEM_ENFORCE_QUOTA` 默认 false。装了生态模块不该突然让老账号
被新套餐拦住；先跑一段时间计量与账单，确认数字对了，再打开强制配额。
"""

from __future__ import annotations

from src import auth, oplog, usage as usagestore
from src.config import ECOSYSTEM_ENABLED, ECOSYSTEM_ENFORCE_QUOTA
from src.ecosystem import store, tenant as tenantstore

# 0 = 不限（企业版走商务议价）
PLANS: dict[str, dict] = {
    "free": {
        "id": "free",
        "name": "免费版",
        "price": 0.0,
        "requests": 1000,
        "tokens": 500_000,
        "kbs": 1,
        "members": 3,
        "apps": 1,
        "seats_included": 3,
        "features": ["单知识库", "基础问答", "社区支持"],
    },
    "pro": {
        "id": "pro",
        "name": "专业版",
        "price": 199.0,
        "requests": 20_000,
        "tokens": 5_000_000,
        "kbs": 10,
        "members": 20,
        "apps": 10,
        "seats_included": 5,
        "features": ["10 个知识库", "高级 RAG", "插件市场", "API 与 Webhook"],
    },
    "team": {
        "id": "team",
        "name": "团队版",
        "price": 699.0,
        "requests": 100_000,
        "tokens": 20_000_000,
        "kbs": 50,
        "members": 100,
        "apps": 50,
        "seats_included": 20,
        "features": ["多租户", "审批与审计", "Agent 模板", "成本分摊账单"],
    },
    "enterprise": {
        "id": "enterprise",
        "name": "企业版",
        "price": 0.0,
        "requests": 0,
        "tokens": 0,
        "kbs": 0,
        "members": 0,
        "apps": 0,
        "seats_included": 0,
        "features": ["不限额度", "私有化部署", "专属支持", "商务议价"],
    },
}

# 超额单价。数字写在这里而不是提示词里，账单才能复算。
_UNIT_PRICE = {
    "request": 0.002,
    "token_per_k": 0.01,
    "kb": 30.0,
    "app": 50.0,
    "seat": 39.0,
}


def _require_enabled() -> None:
    if not ECOSYSTEM_ENABLED:
        raise PermissionError("平台生态已关闭（ECOSYSTEM_ENABLED=false）。")


def _actor(user=None):
    who = user or auth.current_user()
    if not who or getattr(who, "is_guest", False):
        raise PermissionError("游客不能操作订阅。")
    return who


def plans() -> list[dict]:
    return [
        {
            **plan,
            "price_label": "商务议价" if plan["id"] == "enterprise" else f"¥{plan['price']:.0f}/月",
        }
        for plan in PLANS.values()
    ]


def plan(plan_id: str) -> dict:
    row = PLANS.get(str(plan_id or "").strip().lower())
    if not row:
        raise ValueError(f"未知套餐「{plan_id}」。可选：{', '.join(PLANS)}")
    return row


def current(tenant_id: str) -> dict:
    row = store.get("subscription", tenant_id)
    if row:
        return row
    base = PLANS["free"]
    return {
        "id": "",
        "tenant_id": tenant_id,
        "plan": base["id"],
        "plan_name": base["name"],
        "status": "default",
        "months": 1,
        "started_text": "",
        "renewal_text": "",
        "changed_by": "",
        "limits": _limits(base["id"]),
    }


def _limits(plan_id: str) -> dict:
    source = PLANS.get(plan_id, PLANS["free"])
    return {
        key: int(source.get(key) or 0)
        for key in ("requests", "tokens", "kbs", "members", "apps", "seats_included")
    }


def subscribe(tenant_id: str, plan_id: str, months: int = 1, user=None) -> dict:
    """变更订阅。租户所有者/管理员或平台管理员可以操作。"""
    _require_enabled()
    who = _actor(user)
    tenantstore.assert_member(tenant_id, who, level="admin")
    chosen = plan(plan_id)
    count = max(1, min(36, int(months or 1)))
    from datetime import date, timedelta

    start = date.today()
    renewal = start + timedelta(days=30 * count)
    row = store.save(
        "subscription",
        {
            "id": tenant_id,
            "tenant_id": tenant_id,
            "plan": chosen["id"],
            "plan_name": chosen["name"],
            "status": "active",
            "months": count,
            "price": float(chosen["price"]),
            "started_text": start.isoformat(),
            "renewal_text": renewal.isoformat(),
            "changed_by": who.id,
            "limits": _limits(chosen["id"]),
        },
    )
    oplog.log("eco_subscription_change", target=tenant_id, user=who, detail=chosen["id"])
    store.log_event("subscription_change", tenant_id=tenant_id, plan=chosen["id"], user_id=who.id)
    return row


def cancel(tenant_id: str, user=None) -> dict:
    """降级到免费版而不是删除记录，历史账单还要能追溯到这家租户。"""
    return subscribe(tenant_id, "free", months=1, user=user)


def metered(tenant_id: str, period: str = "month") -> dict:
    """汇总租户用量。用 SYSTEM 取数：计量是内部动作，不该要求调用者也是成员。"""
    usage = tenantstore.usage(tenant_id, period=period, user=auth.SYSTEM)
    rows = store.list_all("app", limit=2000, tenant_id=tenant_id)
    return {
        **usage,
        "apps": len(rows),
        "period": period,
    }


def check_limit(tenant_id: str, kind: str, amount: int = 1) -> str:
    """返回空串表示放行，否则返回可直接展示给用户的原因。"""
    sub = current(tenant_id)
    limits = sub.get("limits") or _limits(sub.get("plan", "free"))
    measure = metered(tenant_id)
    mapping = {
        "kb": ("kbs", "知识库", measure.get("kbs", 0)),
        "member": ("members", "成员", measure.get("members", 0)),
        "app": ("apps", "应用", measure.get("apps", 0)),
        "request": ("requests", "API 请求", measure.get("api_requests", 0)),
        "token": ("tokens", "Token", measure.get("tokens", 0)),
    }
    key, label, used = mapping.get(kind, (None, "", 0))
    if key is None:
        return ""
    limit = int(limits.get(key) or 0)
    if limit == 0:
        return ""
    if int(used) + int(amount) > limit:
        return f"当前套餐（{sub.get('plan_name', '')}）的{label}额度为 {limit}，已用 {used}。"
    return ""


def invoice(tenant_id: str, period: str = "month", *, save: bool = False, user=None) -> dict:
    """账单预览或存档。金额逐项由代码计算，方便用户拿计算器复算。"""
    sub = current(tenant_id)
    chosen = plan(sub.get("plan", "free"))
    limits = _limits(chosen["id"])
    measure = metered(tenant_id, period)
    members = int(measure.get("members") or 0)
    lines: list[dict] = [
        {
            "item": f"套餐月费 · {chosen['name']}",
            "qty": int(sub.get("months") or 1),
            "unit": float(chosen["price"]),
            "amount": round(float(chosen["price"]) * int(sub.get("months") or 1), 2),
        }
    ]

    def overage(item: str, used: int, limit: int, unit: float, qty: int | None = None):
        extra = max(0, int(used) - int(limit))
        if extra <= 0:
            return
        amount = extra * unit * (qty if qty is not None else 1)
        lines.append(
            {
                "item": item,
                "qty": extra,
                "unit": round(unit * (qty if qty is not None else 1), 4),
                "amount": round(amount, 2),
            }
        )

    included = int(limits.get("seats_included") or 0)
    if chosen["id"] != "enterprise" and included:
        overage("超额席位", members, included, _UNIT_PRICE["seat"])
    overage("超额知识库", measure.get("kbs", 0), limits["kbs"], _UNIT_PRICE["kb"])
    overage("超额 API 请求", measure.get("api_requests", 0), limits["requests"], _UNIT_PRICE["request"])
    overage(
        "超额 Token（每千）",
        int(measure.get("tokens", 0)) // 1000,
        limits["tokens"] // 1000,
        _UNIT_PRICE["token_per_k"],
    )
    overage("超额应用", measure.get("apps", 0), limits["apps"], _UNIT_PRICE["app"])

    amount = round(sum(float(line["amount"]) for line in lines), 2)
    row = {
        "id": store.new_id("invoice"),
        "tenant_id": tenant_id,
        "period": period,
        "plan": chosen["id"],
        "plan_name": chosen["name"],
        "status": "estimated",
        "currency": "CNY",
        "amount": amount,
        "lines": lines,
        "metered": {
            "members": members,
            "kbs": measure.get("kbs", 0),
            "api_requests": measure.get("api_requests", 0),
            "tokens": measure.get("tokens", 0),
            "apps": measure.get("apps", 0),
        },
        "note": "估算账单，不含税；本平台不接支付网关，请线下结算后标记已支付。",
        "paid_at": "",
    }
    if save:
        who = _actor(user)
        if not who.is_admin and tenantstore._role_of(
            tenantstore.get(tenant_id) or {}, who.id
        ) not in ("owner", "admin"):
            raise PermissionError("只有租户管理员能存档账单。")
        row = store.save("invoice", row)
        oplog.log("eco_invoice_create", target=row["id"], user=who)
    return row


def invoices(tenant_id: str = "", limit: int = 100) -> list[dict]:
    return store.list_all(
        "invoice", limit=limit, **({"tenant_id": tenant_id} if tenant_id else {})
    )


def mark_paid(invoice_id: str, user=None) -> dict:
    who = _actor(user)
    if not who.is_admin:
        raise PermissionError("标记已支付需要管理员权限。")
    row = store.get("invoice", invoice_id)
    if not row:
        raise KeyError(f"找不到账单 {invoice_id}")
    row["status"] = "paid"
    row["paid_at"] = store.now_text()
    row["paid_by"] = who.id
    row = store.save("invoice", row)
    oplog.log("eco_invoice_paid", target=invoice_id, user=who)
    return row


def apply_quotas(tenant_id: str, user=None) -> dict:
    """把套餐额度写进既有的 usage_quotas，让老配额机制真正生效。

    默认只给预览不写库（ECOSYSTEM_ENFORCE_QUOTA=false）。打开开关后才会拦请求，
    且每个成员按「租户额度 ÷ 人数」分，避免一个人吃满全租户的额度。
    """
    who = _actor(user)
    tenantstore.assert_member(tenant_id, who, level="admin")
    sub = current(tenant_id)
    limits = sub.get("limits") or _limits(sub.get("plan", "free"))
    tenant = tenantstore.get(tenant_id) or {}
    ids = [str(item.get("user_id") or "") for item in tenant.get("members") or []]
    seats = max(1, len(ids))
    per_user = {
        "requests_limit": int(limits.get("requests", 0)) // seats if limits.get("requests") else 0,
        "tokens_limit": int(limits.get("tokens", 0)) // seats if limits.get("tokens") else 0,
        "cost_limit": 0.0,
        "enabled": True,
    }
    preview = {
        "tenant_id": tenant_id,
        "plan": sub.get("plan", "free"),
        "enforced": bool(ECOSYSTEM_ENFORCE_QUOTA),
        "members": len(ids),
        "per_user": per_user,
        "applied": 0,
    }
    if not ECOSYSTEM_ENFORCE_QUOTA:
        preview["reason"] = "ECOSYSTEM_ENFORCE_QUOTA=false，当前只预览不写配额。"
        return preview
    for user_id in ids:
        usagestore.set_quota(user_id, **per_user)
        preview["applied"] += 1
    oplog.log("eco_quota_apply", target=tenant_id, user=who, detail=f"{preview['applied']} 人")
    return preview


def overview() -> dict:
    subs = store.list_all("subscription", limit=1000)
    bills = store.list_all("invoice", limit=1000)
    return {
        "subscriptions": len(subs),
        "by_plan": {
            plan_id: len([row for row in subs if row.get("plan") == plan_id])
            for plan_id in PLANS
        },
        "invoices": len(bills),
        "estimated_total": round(sum(float(row.get("amount") or 0) for row in bills), 2),
        "unpaid": len([row for row in bills if row.get("status") != "paid"]),
        "quota_enforced": bool(ECOSYSTEM_ENFORCE_QUOTA),
    }


def status() -> dict:
    return {**overview(), "enabled": bool(ECOSYSTEM_ENABLED)}
