"""人机协同审批：把「机器想做的动作」变成「人能点头的工单」。

关键设计取舍：

1. **风险决定要不要人**。read / write 这类可回滚动作自动通过（但仍留单据），
   execute / danger 必须人工点头。全自动等于没有审批，全人工等于没有自动化。
2. **不能自己批自己**。高风险工单要求审批人 ≠ 申请人，否则「协同」就是走过场。
3. **批准不等于执行**。批准只发一张一次性凭据（token），真正执行时校验并销毁，
   避免「批一次、跑十次」。
4. **超时要收口**。没人处理就置为 expired，流程不会永远挂在 pending 上。

工单落 data/decisions/tickets/ap-xxxx.json，历史追加不覆盖，便于事后追责。
"""

from __future__ import annotations

import secrets
import time
from datetime import datetime, timedelta

from src import access, auth, oplog
from src.agent.types import RISK_ORDER
from src.config import (
    DECISIONS_APPROVAL_HOURS,
    DECISIONS_AUTO_APPROVE_RISK,
    DECISIONS_SELF_APPROVE,
)
from src.decisions import store

STATUS_LABEL = {
    "pending": "待审批",
    "approved": "已通过",
    "rejected": "已驳回",
    "changes": "需修改",
    "expired": "已超时",
    "auto_approved": "自动通过",
    "consumed": "已执行",
}

RISK_LABEL = {
    "read": "只读",
    "write": "写文件",
    "external": "访问外网",
    "execute": "执行",
    "danger": "对外发送",
}


class ApprovalError(RuntimeError):
    """审批相关错误，message 直接给用户看。"""


def _risk_rank(risk: str) -> int:
    try:
        return RISK_ORDER.index(str(risk or "read"))
    except ValueError:
        return 0


def auto_threshold() -> str:
    risk = str(DECISIONS_AUTO_APPROVE_RISK or "write").strip().lower()
    return risk if risk in RISK_ORDER else "write"


def should_auto(risk: str) -> bool:
    return _risk_rank(risk) <= _risk_rank(auto_threshold())


def submit(
    title: str,
    detail: str = "",
    risk: str = "write",
    kind: str = "action",
    payload: dict | None = None,
    kb_id: str = "",
    requester: auth.User | None = None,
    approver_role: str = "admin",
    run_id: str = "",
    auto: bool = True,
) -> dict:
    """提交一张工单。低风险自动通过，高风险进入待审批。"""
    name = str(title or "").strip()
    if not name:
        raise ApprovalError("工单标题不能为空。")
    risk = str(risk or "write").strip().lower()
    if risk not in RISK_ORDER:
        risk = "execute"

    who = requester or auth.current_user()
    now = time.time()
    ticket = {
        "id": store.new_id("ap"),
        "kind": str(kind or "action")[:30],
        "title": name[:120],
        "detail": str(detail or "")[:2000],
        "risk": risk,
        "risk_label": RISK_LABEL.get(risk, risk),
        "payload": payload or {},
        "kb_id": kb_id,
        "run_id": run_id,
        "requester": getattr(who, "id", ""),
        "requester_name": getattr(who, "display", "") or getattr(who, "username", ""),
        "approver_role": str(approver_role or "admin"),
        "status": "pending",
        "created": now,
        "created_text": datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M"),
        "due_at": now + DECISIONS_APPROVAL_HOURS * 3600,
        "decided_by": "",
        "decided_name": "",
        "decided_at": 0,
        "comment": "",
        "history": [
            {
                "ts": store.now_text(),
                "actor": getattr(who, "display", "") or "系统",
                "action": "submit",
                "comment": f"提交工单（风险 {RISK_LABEL.get(risk, risk)}）",
            }
        ],
        "tokens": [],
    }

    if auto and should_auto(risk):
        ticket["status"] = "auto_approved"
        ticket["decided_by"] = "system"
        ticket["decided_name"] = "系统自动"
        ticket["decided_at"] = now
        ticket["comment"] = f"风险不高于「{auto_threshold()}」，按策略自动通过"
        ticket["history"].append(
            {
                "ts": store.now_text(),
                "actor": "系统",
                "action": "auto_approve",
                "comment": ticket["comment"],
            }
        )
        ticket["tokens"].append(_new_token(ticket["id"]))

    # 落盘前补齐派生字段：调用方拿到的返回值和后续 get() 读到的必须一致，
    # 否则界面会因为「返回里没有 status_label」而炸（踩过）。
    ticket = _refresh(ticket)
    store.save_ticket(ticket)
    store.log_event(
        "approval_submit",
        ok=True,
        detail=f"{ticket['title']} → {ticket['status']}",
        ticket_id=ticket["id"],
        risk=risk,
        kb_id=kb_id,
    )
    oplog.log(
        "approval_submit",
        target=ticket["title"],
        user=who,
        kb_id=kb_id,
        detail=f"{STATUS_LABEL.get(ticket['status'], ticket['status'])} · {RISK_LABEL.get(risk, risk)}",
    )
    return ticket


def _new_token(ticket_id: str) -> dict:
    return {
        "token": secrets.token_urlsafe(12),
        "ticket_id": ticket_id,
        "issued": time.time(),
        "used": False,
    }


def get(ticket_id: str) -> dict:
    ticket = store.get_ticket(str(ticket_id or ""))
    if ticket is None:
        raise ApprovalError(f"找不到工单「{ticket_id}」。")
    return _refresh(ticket)


def list_all(status: str = "", limit: int = 50) -> list[dict]:
    expire_overdue()
    rows = store.list_tickets(status=status, limit=limit)
    return [_refresh(row) for row in rows]


def pending(limit: int = 20) -> list[dict]:
    expire_overdue()
    return store.list_tickets(status="pending", limit=limit)


def can_decide(user: auth.User | None, ticket: dict) -> bool:
    """审批资格：管理员，或工单指定为库负责人且该用户确实能管理这个库。"""
    who = user or auth.current_user()
    if getattr(who, "is_admin", False):
        return True
    if ticket.get("approver_role") == "owner" and ticket.get("kb_id"):
        try:
            return access.can_manage(who, ticket["kb_id"])
        except Exception:
            return False
    return False


def decide(
    ticket_id: str,
    decision: str,
    comment: str = "",
    user: auth.User | None = None,
    force: bool = False,
) -> dict:
    """approve / reject / changes。force 供命令行/API 管理员绕过自批限制。"""
    action = str(decision or "").strip().lower()
    if action in {"批准", "通过", "ok", "yes"}:
        action = "approve"
    if action in {"驳回", "拒绝", "no"}:
        action = "reject"
    if action not in {"approve", "reject", "changes"}:
        raise ApprovalError("审批动作只能是 approve / reject / changes。")

    ticket = get(ticket_id)
    if ticket["status"] not in {"pending"}:
        raise ApprovalError(
            f"工单当前状态是「{STATUS_LABEL.get(ticket['status'], ticket['status'])}」，不能再审批。"
        )

    who = user or auth.current_user()
    if not can_decide(who, ticket):
        raise ApprovalError("你没有这张工单的审批权限（需要管理员或库负责人）。")
    if (
        not force
        and not DECISIONS_SELF_APPROVE
        and _risk_rank(ticket["risk"]) >= _risk_rank("execute")
        and getattr(who, "id", "") == ticket.get("requester")
    ):
        raise ApprovalError("高风险工单不能由申请人自己批准，请转交其他审批人。")

    status = {"approve": "approved", "reject": "rejected", "changes": "changes"}[action]
    ticket["status"] = status
    ticket["decided_by"] = getattr(who, "id", "")
    ticket["decided_name"] = getattr(who, "display", "") or getattr(who, "username", "")
    ticket["decided_at"] = time.time()
    ticket["comment"] = str(comment or "")[:500]
    ticket["history"].append(
        {
            "ts": store.now_text(),
            "actor": ticket["decided_name"] or "审批人",
            "action": action,
            "comment": ticket["comment"] or STATUS_LABEL.get(status, status),
        }
    )
    if action == "approve":
        ticket["tokens"].append(_new_token(ticket["id"]))

    store.save_ticket(ticket)
    store.log_event(
        "approval_decide",
        ok=True,
        detail=f"{ticket['title']} → {STATUS_LABEL.get(status, status)}",
        ticket_id=ticket["id"],
        actor=ticket["decided_name"],
    )
    oplog.log(
        "approval_decide",
        target=ticket["title"],
        user=who,
        kb_id=ticket.get("kb_id") or "",
        detail=f"{STATUS_LABEL.get(status, status)} {ticket['comment']}"[:200],
    )
    return _refresh(ticket)


def consume(ticket_id: str, token: str = "") -> bool:
    """执行前核销凭据。已通过（含自动通过）才有效，且只能用一次。"""
    ticket = get(ticket_id)
    if ticket["status"] not in {"approved", "auto_approved"}:
        return False
    for item in ticket.get("tokens") or []:
        if item.get("used"):
            continue
        if token and item.get("token") != token:
            continue
        item["used"] = True
        item["used_at"] = time.time()
        ticket["status"] = "consumed"
        ticket["history"].append(
            {
                "ts": store.now_text(),
                "actor": "执行器",
                "action": "consume",
                "comment": "凭据已核销，动作执行",
            }
        )
        store.save_ticket(ticket)
        store.log_event("approval_consume", detail=ticket["title"], ticket_id=ticket["id"])
        return True
    return False


def _refresh(ticket: dict) -> dict:
    """补上派生字段（是否过期、是否可批），不改盘。"""
    due = float(ticket.get("due_at") or 0)
    ticket["overdue"] = bool(
        ticket.get("status") == "pending" and due and due < time.time()
    )
    ticket["status_label"] = STATUS_LABEL.get(ticket.get("status"), ticket.get("status"))
    return ticket


def expire_overdue() -> int:
    """把所有超时的 pending 置为 expired。返回处理条数。"""
    count = 0
    for ticket in store.list_tickets(status="pending", limit=500):
        due = float(ticket.get("due_at") or 0)
        if not due or due >= time.time():
            continue
        ticket["status"] = "expired"
        ticket["history"].append(
            {
                "ts": store.now_text(),
                "actor": "系统",
                "action": "expire",
                "comment": f"超过 {DECISIONS_APPROVAL_HOURS:.0f} 小时未处理，自动关闭",
            }
        )
        store.save_ticket(ticket)
        store.log_event("approval_expire", ok=False, detail=ticket.get("title", ""))
        count += 1
    return count


def summary() -> dict:
    rows = store.list_tickets(limit=500)
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.get("status") or "pending"] = counts.get(row.get("status") or "pending", 0) + 1
    return {
        "total": len(rows),
        "counts": counts,
        "pending": counts.get("pending", 0),
        "by_risk": {
            risk: sum(1 for row in rows if row.get("risk") == risk) for risk in RISK_ORDER
        },
        "auto_threshold": auto_threshold(),
        "hours": DECISIONS_APPROVAL_HOURS,
    }


def to_markdown(ticket: dict) -> str:
    """给外部系统（IM / 邮件 / API）推送审批单用的 Markdown。"""
    lines = [
        f"# 审批单 {ticket.get('id', '')}",
        "",
        f"- 事项：{ticket.get('title', '')}",
        f"- 风险：{ticket.get('risk_label') or RISK_LABEL.get(ticket.get('risk'), '')}",
        f"- 申请人：{ticket.get('requester_name', '')}",
        f"- 状态：{ticket.get('status_label') or STATUS_LABEL.get(ticket.get('status'), '')}",
    ]
    if ticket.get("detail"):
        lines += ["", "## 说明", ticket["detail"]]
    if ticket.get("payload"):
        lines += ["", "## 动作参数", "```json", str(ticket["payload"])[:800], "```"]
    if ticket.get("comment"):
        lines += ["", f"> 审批意见：{ticket['comment']}"]
    return "\n".join(lines)


def due_text(ticket: dict) -> str:
    due = float(ticket.get("due_at") or 0)
    if not due:
        return ""
    return datetime.fromtimestamp(due).strftime("%m-%d %H:%M")


def hours_left(ticket: dict) -> float:
    due = float(ticket.get("due_at") or 0)
    if not due:
        return 0.0
    return round((due - time.time()) / 3600, 1)


def next_due(hours: float = 0.0) -> str:
    moment = datetime.now() + timedelta(hours=hours or DECISIONS_APPROVAL_HOURS)
    return moment.strftime("%Y-%m-%d %H:%M")
