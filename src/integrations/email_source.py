"""邮件知识接入：IMAP 拉取正文与附件，走标准入库。

适用场景是「制度、通知、合同都以邮件发过来」的企业。默认只取未见邮件，
入库成功后打 \\Seen 标记，所以重复点同步不会重复入库；正文与附件都会进库，
正文单独成一篇 Markdown（保留主题/发件人/时间，检索时能对上「谁在什么时候发的」）。

只用标准库 `imaplib` + `email`：这类集成不该再引入一个邮件 SDK。
"""

from __future__ import annotations

import email
import imaplib
import re
from datetime import datetime
from email.header import decode_header
from email.message import Message
from email.utils import parsedate_to_datetime
from pathlib import Path

from src.config import (
    INTEGRATIONS_EMAIL_ATTACH,
    INTEGRATIONS_EMAIL_EXT,
    INTEGRATIONS_RECORD_CHARS,
    INTEGRATIONS_SYNC_MAX,
)
from src.integrations import sink, store

_MAX_BODY = 200_000
_HTML_TAG = re.compile(r"<[^>]+>")


def _decode(value: str | None) -> str:
    if not value:
        return ""
    parts: list[str] = []
    try:
        for text, charset in decode_header(value):
            if isinstance(text, bytes):
                parts.append(text.decode(charset or "utf-8", "replace"))
            else:
                parts.append(text)
    except Exception:
        return str(value)
    return "".join(parts).replace("\r", " ").replace("\n", " ").strip()


def _body_text(message: Message) -> str:
    """取正文：优先 text/plain，没有就把 HTML 去标签。"""
    plain = ""
    html = ""
    if message.is_multipart():
        for part in message.walk():
            if part.get_filename():
                continue
            ctype = part.get_content_type()
            try:
                raw = part.get_payload(decode=True) or b""
                charset = part.get_content_charset() or "utf-8"
                text = raw.decode(charset, "replace")
            except Exception:
                continue
            if ctype == "text/plain" and not plain:
                plain = text
            elif ctype == "text/html" and not html:
                html = text
    else:
        try:
            raw = message.get_payload(decode=True) or b""
            charset = message.get_content_charset() or "utf-8"
            text = raw.decode(charset, "replace")
        except Exception:
            text = ""
        if message.get_content_type() == "text/html":
            html = text
        else:
            plain = text

    body = plain or _HTML_TAG.sub(" ", html)
    body = re.sub(r"\n{3,}", "\n\n", body.replace("\r\n", "\n")).strip()
    return body[:_MAX_BODY]


def _attachments(message: Message, limit: int) -> list[tuple[str, bytes]]:
    found: list[tuple[str, bytes]] = []
    for part in message.walk():
        if len(found) >= limit:
            break
        filename = _decode(part.get_filename())
        if not filename:
            continue
        suffix = Path(filename).suffix.lower()
        if suffix not in INTEGRATIONS_EMAIL_EXT:
            continue
        try:
            payload = part.get_payload(decode=True) or b""
        except Exception:
            continue
        if payload:
            found.append((filename, payload))
    return found


def _connect(cfg: dict):
    host = store.secret("email", "host") or str(cfg.get("host") or "").strip()
    user = str(cfg.get("user") or "").strip()
    password = store.secret("email", "password")
    port = int(cfg.get("port") or 993)
    if not host or not user:
        raise ValueError("邮件未配置 host / user")
    if not password:
        raise ValueError("缺少邮件密码：设 INTEGRATIONS_EMAIL_PASSWORD 或在配置里填写")
    client = imaplib.IMAP4_SSL(host, port)
    client.login(user, password)
    return client


def _uid_list(client, only_unread: bool, limit: int) -> list[str]:
    criterion = "UNSEEN" if only_unread else "ALL"
    status, data = client.uid("search", None, criterion)
    if status != "OK":
        return []
    ids = (data[0] or b"").split()
    # IMAP 按 UID 升序返回；取最新的 N 封
    return [item.decode() for item in ids[-max(1, int(limit)):]]


def _fetch(client, uid: str) -> Message | None:
    status, data = client.uid("FETCH", uid, "(RFC822)")
    if status != "OK" or not data:
        return None
    for item in data:
        if isinstance(item, tuple) and len(item) >= 2 and item[1]:
            return email.message_from_bytes(item[1])
    return None


def pull(dry_run: bool = True, limit: int | None = None) -> dict:
    """拉取邮件并入库。``dry_run=True`` 只列清单，不连接写库。"""
    cfg = store.section("email")
    if not store.configured("email"):
        return {"ok": False, "error": "邮件未配置（需要 host 与 user，密码建议放环境变量）"}

    cap = max(1, int(limit or INTEGRATIONS_SYNC_MAX))
    only_unread = bool(cfg.get("only_unread", True))
    folder = str(cfg.get("folder") or "INBOX")
    tags = [str(t) for t in (cfg.get("tags") or []) if str(t).strip()]
    kb_id = str(cfg.get("kb_id") or "").strip()

    client = None
    try:
        client = _connect(cfg)
        status, _ = client.select(folder)
        if status != "OK":
            return {"ok": False, "error": f"打不开邮件文件夹 {folder}"}
        uids = _uid_list(client, only_unread, cap)
    except Exception as exc:
        if client is not None:
            try:
                client.logout()
            except Exception:
                pass
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    items: list[dict] = []
    failures: list[dict] = []
    try:
        for uid in uids:
            message = _fetch(client, uid)
            if message is None:
                failures.append({"uid": uid, "error": "取信失败"})
                continue
            subject = _decode(message.get("Subject")) or f"无主题-{uid}"
            sender = _decode(message.get("From"))
            try:
                when = parsedate_to_datetime(message.get("Date") or "").strftime("%Y-%m-%d %H:%M")
            except Exception:
                when = datetime.now().strftime("%Y-%m-%d %H:%M")
            body = _body_text(message)
            attach = _attachments(message, INTEGRATIONS_EMAIL_ATTACH)

            plan = {
                "uid": uid,
                "subject": subject,
                "from": sender,
                "date": when,
                "body_chars": len(body),
                "attachments": [name for name, _ in attach],
            }

            if dry_run:
                items.append({**plan, "status": "dry_run"})
                continue

            written: list[dict] = []
            if body:
                header = (
                    f"# {subject}\n\n"
                    f"> 来源：邮件 · 发件人 {sender or '-'} · {when}\n\n"
                )
                doc = header + body[:INTEGRATIONS_RECORD_CHARS]
                written.append(
                    sink.write_document(
                        f"邮件/{when[:10]}_{sink.safe_name(subject, '无主题', 40)}.md",
                        doc,
                        kb_id=kb_id,
                        tags=tags,
                        source="email",
                    )
                )
            for name, payload in attach:
                written.append(
                    sink.write_document(
                        f"邮件附件/{sink.safe_name(name)}",
                        payload,
                        kb_id=kb_id,
                        tags=tags,
                        source="email",
                    )
                )

            if not written:
                items.append({**plan, "status": "empty", "message": "没有正文也没有可入库附件"})
            else:
                items.append({**plan, "status": "ingested", "documents": written})
                # 只有真的写进去了才打已读，否则下次还能重试
                try:
                    client.uid("STORE", uid, "+FLAGS", "(\\Seen)")
                except Exception:
                    pass
    finally:
        try:
            client.logout()
        except Exception:
            pass

    if not dry_run:
        ingested = sum(1 for item in items if item.get("status") == "ingested")
        store.mark_run("email", ok=not failures, detail=f"入库 {ingested} 封")
        store.log_event("email_sync", ok=not failures, detail=f"扫描 {len(uids)}，入库 {ingested}", count=ingested)
    return {
        "ok": True,
        "dry_run": dry_run,
        "folder": folder,
        "scanned": len(uids),
        "ingested": sum(1 for item in items if item.get("status") == "ingested"),
        "items": items,
        "failed": failures,
    }


def status() -> dict:
    cfg = store.section("email")
    return {
        "name": store.CATALOG["email"]["name"],
        "configured": store.configured("email"),
        "host": str(cfg.get("host") or ""),
        "user": str(cfg.get("user") or ""),
        "folder": str(cfg.get("folder") or "INBOX"),
        "only_unread": bool(cfg.get("only_unread", True)),
        "state": store.state_of("email"),
        "recent": store.events(limit=3, kind="email_sync"),
    }
