"""企业微信 / 钉钉 / 飞书的机器人问答（ChatOps）。

一条消息的完整链路：

    校验签名 → 解密 → 解析成统一事件 → 事件去重 → 生成回答 → 回发 → 记流水

三家的报文格式差异全部收敛在 `_parse_*` 里，`handle()` 之后就是同一套逻辑。

**两个工程上的取舍**：

* 「被动回复」不做。企业微信要求 5 秒内响应，而一次 RAG 问答（检索 + 生成）
  经常超时，超时后平台会重推，用户就收到两三条一样的回答。这里的做法是立刻
  回 `success` 停掉重试，再用群机器人/webhook 主动推送答案。
* 事件 id 去重是必须的，不是优化。三家平台在失败重试时都推同一条消息。
"""

from __future__ import annotations

import json
import time
import xml.etree.ElementTree as ET
from typing import Any

from src.config import (
    INTEGRATIONS_CHAT_QA,
    INTEGRATIONS_DEDUPE_HOURS,
    INTEGRATIONS_ENABLED,
    INTEGRATIONS_REPLY_CHARS,
)
from src.integrations import signatures, sink, store
from src.integrations.http import HttpError, post

HELP_TEXT = (
    "我接的是公司知识库，直接发问题就行。\n"
    "支持的命令：\n"
    "/ask 问题    问答（默认就是这个）\n"
    "/search 关键词   只检索，不调模型\n"
    "/help       看这条说明"
)

_MAX_QUESTION = 500


# ---------------------------- 统一事件 ----------------------------


def _event(
    platform: str,
    event_id: str,
    user: str,
    text: str,
    chat_id: str = "",
    reply_to: str = "",
    extra: dict | None = None,
) -> dict:
    return {
        "platform": platform,
        "event_id": event_id,
        "user": user or "unknown",
        "text": (text or "").strip(),
        "chat_id": chat_id,
        "reply_to": reply_to,
        **(extra or {}),
    }


def _parse_wecom(cfg: dict, query: dict, body: bytes) -> dict:
    """企业微信：query 带 msg_signature/timestamp/nonce，body 里的 Encrypt 要解密。"""
    raw_text = body.decode("utf-8", "replace").strip()
    encrypt = ""
    if raw_text.startswith("<"):
        try:
            root = ET.fromstring(raw_text)
            encrypt = (root.findtext("Encrypt") or "").strip()
        except ET.ParseError as exc:
            raise signatures.SignatureError(f"回调报文不是合法 XML：{exc}") from exc
    else:
        payload = signatures.parse_json(raw_text)
        encrypt = str(payload.get("encrypt") or payload.get("Encrypt") or "").strip()

    if not encrypt:
        raise signatures.SignatureError("回调里没有 Encrypt 字段，企业微信不会发明文事件")

    token = store.secret("wecom", "token")
    aes_key = store.secret("wecom", "aes_key")
    signatures.wecom_verify(
        token,
        query.get("msg_signature", ""),
        query.get("timestamp", ""),
        query.get("nonce", ""),
        encrypt,
    )
    plain = signatures.wecom_decrypt(encrypt, aes_key)
    if plain.strip().startswith("<"):
        root = ET.fromstring(plain)
        fields = {child.tag: (child.text or "").strip() for child in root}
    else:
        fields = signatures.parse_json(plain)

    msg_type = fields.get("MsgType", "text")
    if msg_type != "text":
        return _event(
            "wecom",
            fields.get("MsgId", ""),
            fields.get("FromUserName", ""),
            "",
            extra={"skip_reason": f"暂不处理 {msg_type} 类型消息"},
        )
    return _event(
        "wecom",
        fields.get("MsgId", ""),
        fields.get("FromUserName", ""),
        fields.get("Content", ""),
        chat_id=fields.get("FromUserName", ""),
    )


def _parse_dingtalk(cfg: dict, query: dict, headers: dict, body: bytes) -> dict:
    payload = signatures.parse_json(body.decode("utf-8", "replace"))
    if not payload:
        raise signatures.SignatureError("钉钉回调不是合法 JSON")

    mode = str(cfg.get("verify_mode") or "auto").lower()
    token = store.secret("dingtalk", "token")
    if mode != "none" and token:
        if mode == "token":
            if not _token_query_ok(query, token):
                raise signatures.SignatureError("URL 上的 token 与配置不一致")
        else:
            stamp = headers.get("timestamp") or headers.get("Timestamp") or ""
            sign = headers.get("sign") or headers.get("Sign") or ""
            if stamp and sign:
                signatures.dingtalk_verify(token, stamp, sign)

    encrypt = str(payload.get("encrypt") or "").strip()
    if encrypt:
        plain = signatures.dingtalk_decrypt(encrypt, store.secret("dingtalk", "aes_key"))
        payload = signatures.parse_json(plain)
        if not payload:
            raise signatures.SignatureError("钉钉解密后不是合法 JSON")

    text = ""
    if isinstance(payload.get("text"), dict):
        text = str(payload["text"].get("content") or "")
    elif isinstance(payload.get("content"), str):
        text = payload["content"]
    sender = payload.get("senderStaffId") or payload.get("senderId") or payload.get("userId") or ""
    return _event(
        "dingtalk",
        str(payload.get("msgId") or payload.get("msgid") or ""),
        str(sender),
        text,
        chat_id=str(payload.get("conversationId") or payload.get("conversationTitle") or ""),
        reply_to=str(payload.get("sessionWebhook") or ""),
    )


def _parse_feishu(cfg: dict, headers: dict, body: bytes) -> dict:
    payload = signatures.parse_json(body.decode("utf-8", "replace"))
    if not payload:
        raise signatures.SignatureError("飞书回调不是合法 JSON")

    # URL 校验：飞书要求原样返回 challenge
    if payload.get("type") == "url_verification":
        signatures.feishu_token_ok(store.secret("feishu", "verification_token"), payload)
        return {"challenge": payload.get("challenge", ""), "event_id": "", "handshake": True}

    encrypt = str(payload.get("encrypt") or "").strip()
    encrypt_key = store.secret("feishu", "encrypt_key")
    if encrypt:
        signatures.feishu_verify(
            encrypt_key,
            headers.get("x-lark-request-timestamp", ""),
            headers.get("x-lark-request-nonce", ""),
            headers.get("x-lark-signature", ""),
            body,
        )
        payload = signatures.parse_json(signatures.feishu_decrypt(encrypt, encrypt_key))
        if not payload:
            raise signatures.SignatureError("飞书解密后不是合法 JSON")
    else:
        signatures.feishu_token_ok(store.secret("feishu", "verification_token"), payload)

    header = payload.get("header") or {}
    event = payload.get("event") or {}
    if header.get("event_type") not in {None, "", "im.message.receive_v1"}:
        return _event(
            "feishu",
            str(header.get("event_id") or ""),
            "",
            "",
            extra={"skip_reason": f"忽略事件 {header.get('event_type')}"},
        )

    message = event.get("message") or {}
    content = message.get("content") or "{}"
    text = ""
    try:
        parsed = json.loads(content) if isinstance(content, str) else content
        text = str((parsed or {}).get("text") or "")
    except (json.JSONDecodeError, AttributeError):
        text = ""
    sender = ((event.get("sender") or {}).get("sender_id") or {})
    return _event(
        "feishu",
        str(header.get("event_id") or message.get("message_id") or ""),
        str(sender.get("open_id") or sender.get("user_id") or ""),
        text,
        chat_id=str(message.get("chat_id") or ""),
        reply_to=str(message.get("message_id") or ""),
    )


def _token_query_ok(query: dict, token: str) -> bool:
    import hmac as _hmac

    return _hmac.compare_digest(str(query.get("token", "")), str(token))


# ---------------------------- 身份映射 ----------------------------


def resolve_identity(platform: str, sender: str) -> "object":
    """把 IM 平台发送者映射成系统账号。

    映射写在集成配置的 `user_map` 里（{平台用户 id: 系统用户名}）。
    查不到就用访客身份：访客只读 public 库，绝不能因为「消息来自已验签的
    平台回调」就自动获得管理员权限 —— 验签只证明消息没被篡改，不证明
    发送者在本系统里是谁、有多大权限。
    """
    from src import auth

    mapping = store.section(platform).get("user_map") or {}
    username = ""
    if isinstance(mapping, dict):
        username = str(mapping.get(str(sender)) or "").strip()
    who = auth.find_user(username) if username else None
    return who or auth.ANONYMOUS


# ---------------------------- 回答 ----------------------------


def _format_sources(sources: list[dict], limit: int = 3) -> str:
    lines: list[str] = []
    for index, item in enumerate((sources or [])[:limit], start=1):
        name = str(item.get("source") or "文档")
        page = item.get("page")
        section = str(item.get("section") or "").strip()
        tail = f" · 第 {page} 页" if page else ""
        if section:
            tail += f" · {section[:24]}"
        lines.append(f"{index}. 《{name}》{tail}")
    return "\n".join(lines)


def _retrieval_only(question: str, kb_id: str) -> dict:
    """不调模型时的回答：给最相关的两三段原文，够用且零 token。"""
    from src.retriever import retrieve

    hits = retrieve(question, top_k=3, kb_id=kb_id or None)
    if not hits:
        return {"answer": "知识库里没找到相关内容。换个说法，或确认文档是否已建好索引。", "sources": []}
    blocks = []
    for hit in hits[:2]:
        text = " ".join(str(hit.get("text") or "").split())
        blocks.append(text[:220] + ("…" if len(text) > 220 else ""))
    return {
        "answer": "（未启用模型生成，以下是检索到的原文）\n\n" + "\n\n".join(blocks),
        "sources": [
            {
                "source": (h.get("metadata") or {}).get("source"),
                "page": (h.get("metadata") or {}).get("page"),
                "section": (h.get("metadata") or {}).get("section"),
            }
            for h in hits
        ],
    }


def answer_question(question: str, kb_id: str = "") -> dict:
    """在指定库里回答一个问题，返回 {answer, sources, mode}。"""
    question = (question or "").strip()[:_MAX_QUESTION]
    if not question:
        return {"answer": HELP_TEXT, "sources": [], "mode": "help"}

    resolved = sink.target_kb(kb_id)
    if not resolved:
        return {"answer": "还没有可用的知识库，请先在后台建库并上传文档。", "sources": [], "mode": "no_kb"}

    try:
        from src import access

        access.assert_read(resolved)
    except Exception as exc:
        return {
            "answer": f"当前机器人绑定的知识库无权访问（{type(exc).__name__}），请联系管理员检查授权。",
            "sources": [],
            "mode": "no_access",
        }

    if not INTEGRATIONS_CHAT_QA:
        result = _retrieval_only(question, resolved)
        result["mode"] = "retrieval"
        return result

    try:
        from src.rag import answer_question as rag_answer

        reply = rag_answer(question, top_k=4, kb_id=resolved)
        return {
            "answer": str(reply.get("answer") or "").strip(),
            "sources": reply.get("sources") or [],
            "mode": "llm",
        }
    except Exception as exc:
        # 模型没配好 / 超时：退回检索摘要，至少让用户拿到原文，而不是一句报错
        store.log_event("chat_answer", ok=False, detail=f"{type(exc).__name__}: {exc}")
        fallback = _retrieval_only(question, resolved)
        fallback["mode"] = "retrieval_fallback"
        fallback["note"] = f"模型回答失败（{type(exc).__name__}），已退回检索原文"
        return fallback


def compose(question: str, result: dict) -> str:
    """把回答拼成 IM 友好的纯文本：先结论，再参考来源。"""
    text = str(result.get("answer") or "").strip() or "（没有生成内容）"
    sources = result.get("sources") or []
    if sources:
        text += "\n\n参考：\n" + _format_sources(sources)
    if result.get("note"):
        text = f"{text}\n\n（{result['note']}）"
    limit = max(200, int(INTEGRATIONS_REPLY_CHARS))
    if len(text) > limit:
        text = text[:limit].rstrip() + "\n…（内容较长，已在对话里截断）"
    return text


# ---------------------------- 命令分发 ----------------------------


def route(event: dict) -> dict:
    text = event.get("text") or ""
    lowered = text.lower()
    if not text:
        return {"answer": event.get("skip_reason") or HELP_TEXT, "sources": [], "mode": "help"}
    if lowered in {"/help", "help", "帮助", "?", "？"}:
        return {"answer": HELP_TEXT, "sources": [], "mode": "help"}
    if lowered.startswith("/search"):
        question = text[len("/search") :].strip()
        if not question:
            return {"answer": "用法：/search 关键词", "sources": [], "mode": "help"}
        result = _retrieval_only(question, sink.target_kb())
        result["mode"] = "search"
        return result
    if lowered.startswith("/ask"):
        text = text[len("/ask") :].strip()
    return answer_question(text, event.get("kb_id") or "")


# ---------------------------- 回发 ----------------------------


def _send_wecom(text: str) -> dict:
    url = store.secret("wecom", "webhook")
    if not url:
        return {"sent": False, "reason": "未配置企业微信群机器人 webhook"}
    return post(url, {"msgtype": "text", "text": {"content": text}})


def _send_dingtalk(text: str, session_webhook: str = "") -> dict:
    url = session_webhook or store.secret("dingtalk", "webhook")
    if not url:
        return {"sent": False, "reason": "未配置钉钉机器人 webhook"}
    secret = store.secret("dingtalk", "secret")
    params = {}
    if secret and "sign=" not in url:
        stamp, sign = signatures.dingtalk_out_sign(secret)
        params = {"timestamp": stamp, "sign": sign}
    return post(
        url,
        {"msgtype": "text", "text": {"content": text}},
        params=params or None,
    )


def _send_feishu(text: str) -> dict:
    url = store.secret("feishu", "webhook")
    if not url:
        return {"sent": False, "reason": "未配置飞书自定义机器人 webhook"}
    payload: dict[str, Any] = {"msg_type": "text", "content": {"text": text}}
    secret = store.secret("feishu", "secret")
    if secret:
        stamp = str(int(time.time()))
        payload["timestamp"] = stamp
        payload["sign"] = signatures.feishu_bot_sign(secret, stamp)
    return post(url, payload)


_SENDERS = {"wecom": _send_wecom, "dingtalk": _send_dingtalk, "feishu": _send_feishu}


def send(platform: str, text: str, session_webhook: str = "") -> dict:
    if platform == "dingtalk":
        result = _send_dingtalk(text, session_webhook)
    else:
        sender = _SENDERS.get(platform)
        if not sender:
            return {"sent": False, "reason": f"未知平台 {platform}"}
        result = sender(text)
    # 三家成功都返回 errcode/StatusCode/code = 0，失败会带非零
    ok = True
    for key in ("errcode", "StatusCode", "code"):
        if key in result and str(result.get(key)) not in {"0", "None"}:
            ok = False
    if not ok:
        store.log_event("reply", ok=False, detail=str(result)[:300], platform=platform)
    return {"sent": ok, "response": result}


# ---------------------------- 入口 ----------------------------


def handle(platform: str, query: dict, headers: dict, body: bytes) -> dict:
    """处理一次回调，返回 {status, body, skipped, event}。

    调用方（api.py）只负责把它序列化成 HTTP 响应；业务判断全在这里。
    """
    if not INTEGRATIONS_ENABLED:
        return {"status": 503, "body": {"error": "集成功能已关闭（INTEGRATIONS_ENABLED=false）"}}
    if platform not in {"wecom", "dingtalk", "feishu"}:
        return {"status": 404, "body": {"error": f"不支持的回调平台：{platform}"}}

    cfg = store.section(platform)
    if not store.configured(platform):
        name = store.CATALOG[platform]["name"]
        return {
            "status": 503,
            "body": {
                "error": f"{name}尚未配置完整：至少要填 webhook（否则答案发不回去）与验签用的 token。"
                "请在「企业集成」里填写并保存。"
            },
        }

    started = time.perf_counter()
    try:
        if platform == "wecom":
            event = _parse_wecom(cfg, query, body)
        elif platform == "dingtalk":
            event = _parse_dingtalk(cfg, query, headers, body)
        else:
            event = _parse_feishu(cfg, headers, body)
    except signatures.CryptoMissing as exc:
        store.log_event("callback", ok=False, detail=str(exc), platform=platform)
        return {
            "status": 501,
            "body": {
                "error": str(exc),
                "hint": getattr(signatures.CryptoMissing, "hint", ""),
            },
        }
    except signatures.SignatureError as exc:
        store.log_event("callback", ok=False, detail=f"验签失败：{exc}", platform=platform)
        return {"status": 401, "body": {"error": str(exc)}}

    if event.get("handshake"):
        return {"status": 200, "body": {"challenge": event["challenge"]}, "handshake": True}

    if store.seen_event(event.get("event_id", ""), INTEGRATIONS_DEDUPE_HOURS):
        store.log_event("callback", ok=True, detail="重复事件已跳过", platform=platform)
        return {"status": 200, "body": {"ok": True}, "skipped": True, "event": event}

    # 验签通过只说明消息没被篡改，不等于发送者在本系统里有权限。
    # 先把平台发送者映射成系统账号（未映射 = 访客），再以该身份走问答链路：
    # assert_read 会按这个身份判权，私有库直接拒绝，不会落到 SYSTEM 全库可读。
    from src import auth

    previous_user = auth.peek_user()
    identity = resolve_identity(platform, str(event.get("user") or ""))
    auth.set_current_user(identity)
    try:
        result = route(event)
        reply = compose(event.get("text", ""), result)
        try:
            sent = send(platform, reply, event.get("reply_to", ""))
        except Exception as exc:
            # 回发失败不能把回调变成 500：答案已经生成，平台看到 5xx 会重推同一条，
            # 而事件去重窗口一过又会重复回答。这里如实记录，返回 200 让平台停止重试。
            sent = {"sent": False, "reason": f"{type(exc).__name__}: {exc}"}
            store.log_event("reply", ok=False, detail=str(sent["reason"])[:300], platform=platform)
        elapsed = (time.perf_counter() - started) * 1000

        store.log_event(
            "callback",
            ok=True,
            detail=f"{identity.username} ← {event.get('user') or '-'} · "
                   f"{result.get('mode')} · {len(reply)} 字",
            platform=platform,
            ms=round(elapsed, 1),
            sent=bool(sent.get("sent")),
            question=(event.get("text") or "")[:80],
        )
        sink.record_query(
            event.get("text", ""), result.get("answer", ""), result.get("sources") or [], platform
        )
        # 企业微信/钉钉要求 5 秒内响应，这里立刻回 success 停掉平台重试，
        # 答案已经通过 webhook 主动推过去了
        return {
            "status": 200,
            "body": {"ok": True, "mode": result.get("mode"), "reply_sent": bool(sent.get("sent"))},
            "event": event,
            "reply": reply,
            "sent": sent,
        }
    finally:
        # contextvar 是线程局部的，webhook 线程可能复用；用完一定还原，
        # 免得下一条消息继承上一条发送者的身份。
        auth.set_current_user(previous_user)


def status() -> dict:
    """三项 IM 的运行态：配置是否齐、最近一次回调、webhook 是否配好。"""
    rows: dict[str, dict] = {}
    for name in ("wecom", "dingtalk", "feishu"):
        cfg = store.section(name)
        rows[name] = {
            "name": store.CATALOG[name]["name"],
            "configured": store.configured(name),
            "outbound": bool(store.secret(name, "webhook")),
            "inbound": bool(store.secret(name, "token") or store.secret(name, "verification_token")),
            "path": f"/webhook/{name}",
            "state": store.state_of(name),
            "recent": store.events(limit=3, kind="callback"),
        }
    return rows


def send_test(platform: str) -> dict:
    """从界面点「发测试消息」时用。网络失败要返回原因，不能让界面只看到异常栈。"""
    text = f"【连通性测试】{store.CATALOG.get(platform, {}).get('name', platform)} 已接入知识库问答。\n回复「/help」看用法。"
    try:
        result = send(platform, text)
    except Exception as exc:
        result = {"sent": False, "reason": f"{type(exc).__name__}: {exc}"}
    store.mark_run(platform, ok=bool(result.get("sent")), detail=str(result)[:200])
    store.log_event("test", ok=bool(result.get("sent")), detail=str(result)[:300], platform=platform)
    return result
