"""邮件知识接入：IMAP 拉取正文与附件，走标准入库。

适用场景是「制度、通知、合同都以邮件发过来」的企业。默认只取未见邮件，
入库成功后打 \\Seen 标记，所以重复点同步不会重复入库；正文与附件都会进库，
正文单独成一篇 Markdown（保留主题/发件人/时间，检索时能对上「谁在什么时候发的」）。

只用标准库 `imaplib` + `email`：这类集成不该再引入一个邮件 SDK。
"""

from __future__ import annotations

import email
import imaplib
import json
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from email.header import decode_header
from email.message import Message
from email.utils import parsedate_to_datetime
from html import unescape as html_unescape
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

# 正文预览缓存：同一封 5 分钟内再点不重复取信
_MESSAGE_TTL = 300.0
_MESSAGE_CACHE: dict[str, tuple[float, dict]] = {}

# HTML → 文本时这些标签要留住信息：
# 发票、验证码、下载链接全在 <a> 里，粗暴去掉标签等于把内容也删了
_A_TAG = re.compile(r"<a\b[^>]*?href\s*=\s*[\"']?([^\"'>\s]+)[\"']?[^>]*>(.*?)</a\s*>", re.I | re.S)
_IMG_TAG = re.compile(r"<img\b[^>]*?src\s*=\s*[\"']?([^\"'>\s]+)[\"']?[^>]*>", re.I)
_SCRIPT_TAG = re.compile(r"<(script|style)\b[^>]*>.*?</\1\s*>", re.I | re.S)
_BLOCK_TAG = re.compile(r"<\s*br\s*/?>|</\s*(p|div|tr|li|h[1-6]|table)\s*>", re.I)
_URL_IN_TEXT = re.compile(r"https?://[^\s<>\"'）)】]+", re.I)

# 「IMAP 服务器」这一格最常被填成邮箱地址本身，按域名猜一个正确的服务器名，
# 猜不出来就原样用（用户可能填的是自建域名，不能硬改）。
_HOST_BY_DOMAIN = {
    "outlook.com": "outlook.office365.com",
    "hotmail.com": "outlook.office365.com",
    "live.com": "outlook.office365.com",
    "msn.com": "outlook.office365.com",
    "qq.com": "imap.qq.com",
    "foxmail.com": "imap.qq.com",
    "exmail.qq.com": "imap.exmail.qq.com",
    "163.com": "imap.163.com",
    "126.com": "imap.126.com",
    "yeah.net": "imap.yeah.net",
    "sina.com": "imap.sina.com",
    "sohu.com": "imap.sohu.com",
    "aliyun.com": "imap.aliyun.com",
    "gmail.com": "imap.gmail.com",
}


def normalize_host(raw: str) -> str:
    """把各种写法收敛成主机名：邮箱地址 / 带协议 / 带端口 / 带空格。"""
    host = str(raw or "").strip()
    if not host:
        return ""
    if "@" in host:
        domain = host.rsplit("@", 1)[-1].strip().lower()
        return _HOST_BY_DOMAIN.get(domain, host)
    if "://" in host:
        host = host.split("://", 1)[-1]
    host = host.split("/", 1)[0].strip()
    if host.count(":") == 1:  # host:port
        host = host.split(":", 1)[0]
    return host


def _explain(exc: Exception, host: str, oauth: bool) -> str:
    """把 IMAP/网络的原始异常翻译成人能照着改的一句话。"""
    text = str(exc)
    lowered = text.lower()
    if "basic authentication is disabled" in lowered:
        return (
            "微软已关闭密码登录（Basic authentication is disabled）：Outlook / Hotmail 的 IMAP "
            "只能用 OAuth2。两条路——① 换个支持授权码的邮箱（QQ 企业邮箱 / 163 / 自建域名，填授权码即可）；"
            "② 留在这里，填下面的 OAuth2 四项（client_id / tenant / client_secret / refresh_token）"
        )
    if "authenticate failed" in lowered or "login failed" in lowered or "invalid credentials" in lowered:
        if oauth:
            return f"OAuth2 换 token 或 XOAUTH2 认证被拒：{text}。检查 client_secret / refresh_token 是否过期"
        return (
            f"账号或密码被服务器拒绝：{text}。QQ/163 这类邮箱要填「客户端授权码」而不是网页登录密码，"
            "并先在邮箱设置里开启 IMAP 服务"
        )
    if "getaddrinfo" in lowered or "name or service not known" in lowered or "nodename" in lowered:
        return (
            f"域名解析不了（{host}）：这一格要填 IMAP 服务器地址，不是邮箱账号。"
            "Outlook 填 outlook.office365.com；QQ 填 imap.qq.com；163 填 imap.163.com；企业邮箱一般是 imap.<你的域名>"
        )
    if "timed out" in lowered or "timeout" in lowered:
        return f"连接 {host} 超时：端口可能被防火墙拦了，993 是 SSL、143 是 STARTTLS"
    if "ssleof" in lowered or "unexpected_eof" in lowered or "eof occurred" in lowered:
        return (
            f"{host} 主动断开了连接（SSL EOF）。QQ / 163 邮箱在短时间多次连接后会这样，"
            "等 10 秒再点一次；一直这样的话把「单次上限」调小（比如 10）"
        )
    if "certificate" in lowered:
        return f"证书校验失败：{text}。自建服务器如果是自签证书，需要把 CA 加入系统信任"
    return f"{type(exc).__name__}: {text}"


def _ms_access_token(cfg: dict) -> str:
    """用 refresh_token 换一个 IMAP 用的 access token（Microsoft OAuth2）。"""
    tenant = str(cfg.get("tenant_id") or "common").strip() or "common"
    form = {
        "client_id": str(cfg.get("client_id") or "").strip(),
        "refresh_token": store.secret("email", "refresh_token"),
        "grant_type": "refresh_token",
        "scope": "https://outlook.office.com/IMAP.AccessAsUser.All offline_access",
    }
    # 公共客户端（设备码授权注册的那种）没有 client_secret：这一项必须整条不带，
    # 传空串会被 AAD 判成「secret 不匹配」直接拒
    secret = store.secret("email", "client_secret")
    if secret:
        form["client_secret"] = secret
    data = urllib.parse.urlencode(form).encode()
    req = urllib.request.Request(
        f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {"error_description": raw[:300]}
    token = payload.get("access_token")
    if not token:
        raise ValueError(
            "换 token 失败："
            f"{payload.get('error_description') or payload}"
            "（refresh_token 有效期约 90 天，过期就要重新授权一次）"
        )
    return token


def _fix_raw_bytes(text: str) -> str:
    """修国产邮箱常见的乱码：非 ASCII 邮件头被当成 ASCII 读进来（surrogate）或按 latin-1 解过。
    先按 surrogateescape 还原成原始字节，再依次试 utf-8 / gb18030。"""
    if not text:
        return text
    raw = None
    if any("\udc80" <= ch <= "\udcff" for ch in text):
        try:
            raw = text.encode("ascii", "surrogateescape")
        except Exception:
            raw = None
    elif any(0x80 <= ord(ch) <= 0xFF for ch in text) and not any("\u4e00" <= ch <= "\u9fff" for ch in text):
        # 已经是 UTF-8/GBK 的话上面这个判断会跳过；只有纯 latin-1 高位字符才尝试还原
        try:
            raw = text.encode("latin-1")
        except Exception:
            raw = None
    if raw is None:
        return text
    for enc in ("utf-8", "gb18030"):
        try:
            fixed = raw.decode(enc)
        except Exception:
            continue
        if "\ufffd" not in fixed:
            return fixed
    return text


def _decode(value) -> str:
    if not value:
        return ""
    # 有些邮件（尤其国内营销邮件）头是 8bit 原始字节，解析器会给出 Header 对象而不是 str，
    # 直接喂给 decode_header 会得到一串乱码，所以先统一成字符串再走修复
    if not isinstance(value, str):
        value = str(value)
    parts: list[str] = []
    try:
        for text, charset in decode_header(value):
            if isinstance(text, bytes):
                parts.append(text.decode(charset or "utf-8", "replace"))
            else:
                parts.append(text)
    except Exception:
        return _fix_raw_bytes(str(value))
    fixed = _fix_raw_bytes("".join(parts))
    return fixed.replace("\r", " ").replace("\n", " ").strip() or _fix_raw_bytes(str(value)).strip()


def _html_to_text(markup: str) -> str:
    """HTML 转纯文本，但**留住链接地址**。

    以前这里是 ``_HTML_TAG.sub(" ", html)`` 一把梭，结果「查看电子发票文件」这类
    邮件只剩几个字，真正的下载地址没了 —— 用户看不到发票文件就是这个原因。
    现在 ``<a href>`` 转成「文字 地址」，``<br>/<p>`` 转换行，``&nbsp;`` 还原。
    """
    text = _SCRIPT_TAG.sub(" ", markup or "")

    def _anchor(match: re.Match) -> str:
        href = html_unescape((match.group(1) or "").strip())   # 邮件里的 ​&amp; 要还原，否则地址打不开
        label = html_unescape(_HTML_TAG.sub(" ", match.group(2) or "")).strip()
        label = re.sub(r"\s+", " ", label)
        if href.lower().startswith(("http://", "https://")):
            if not label:
                return href
            return label if href in label else f"{label} {href}"
        return label or href

    text = _A_TAG.sub(_anchor, text)
    # 图片不塞地址（大多是追踪像素或装饰图），真要看图走预览里的「图片」区
    text = _IMG_TAG.sub(" ", text)
    text = _BLOCK_TAG.sub("\n", text)
    text = _HTML_TAG.sub(" ", text)
    text = html_unescape(text)
    text = text.replace("\u00a0", " ").replace("\r\n", "\n")
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _body_and_html(message: Message) -> tuple[str, str]:
    """返回 (可直接展示的正文字本, 原始 HTML)。HTML 留着给预览提链接和图片。"""
    plain = ""
    markup = ""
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
            elif ctype == "text/html" and not markup:
                markup = text
    else:
        try:
            raw = message.get_payload(decode=True) or b""
            charset = message.get_content_charset() or "utf-8"
            text = raw.decode(charset, "replace")
        except Exception:
            text = ""
        if message.get_content_type() == "text/html":
            markup = text
        else:
            plain = text

    body = plain.strip() or _html_to_text(markup)
    body = re.sub(r"\n{3,}", "\n\n", body.replace("\r\n", "\n")).strip()
    return body[:_MAX_BODY], markup


def _body_text(message: Message) -> str:
    """取正文：优先 text/plain，没有就把 HTML 转成保留链接的文本。"""
    return _body_and_html(message)[0]


# 邮件里真正有用的链接长这样；退订、隐私政策之类的全是噪音
_LINK_WANTED = (
    "发票", "下载", "查看", "详情", "文件", "附件", "验证", "收据", "凭证", "订单", "支付",
    "invoice", "receipt", "download", "view", "file", "verify", "order", "billing",
)
_LINK_NOISE = (
    "退订", "取消订阅", "unsubscribe", "隐私", "条款", "帮助中心", "联系我们", "反馈",
    "网页版", "举报", "打开浏览器", "web version", "privacy", "terms",
)


def _preview_links(markup: str, body: str) -> list[dict]:
    """这封邮件里真正值得点的链接（发票、验证码、下载按钮）。

    京东这类营销邮件会挂十几个指向同一个跳转域名的 ``<a>``，
    所以先按「文字像不像正经入口」排序，再按 host+path 去重，
    否则界面上会列出十几条一模一样的地址。
    """
    cand: list[tuple[str, str]] = []

    def _push(url: str, label: str = "") -> None:
        url = html_unescape((url or "").strip()).rstrip(".,;)）】")
        if not url.lower().startswith(("http://", "https://")):
            return
        text = re.sub(r"\s+", " ", html_unescape(label or "")).strip()
        low = text.lower()
        if any(word in low for word in _LINK_NOISE):
            return
        cand.append((text, url))

    if markup:
        for match in _A_TAG.finditer(markup):
            _push(match.group(1), _HTML_TAG.sub(" ", match.group(2) or ""))
    for match in _URL_IN_TEXT.finditer(body or ""):
        _push(match.group(0), "")

    def _rank(item: tuple[str, str]) -> int:
        text = item[0].lower()
        if any(word in text for word in _LINK_WANTED):
            return 0
        return 1 if item[0] else 2

    found: list[dict] = []
    seen: set[str] = set()
    for text, url in sorted(cand, key=_rank):
        try:
            parts = urllib.parse.urlsplit(url)
            key = f"{parts.scheme}://{parts.netloc}{parts.path}"
        except Exception:
            key = url
        if key in seen:
            continue
        seen.add(key)
        found.append({"url": url, "text": text or _short_url(url)})
        if len(found) >= 8:
            break
    return found


def _preview_images(markup: str) -> list[str]:
    """正文里的远程图片（发票图、二维码常在这），cid: 内嵌的跳过。

    只认真正的图片扩展名：营销邮件爱用 ``<img src="https://tr.xx.com/jump/open?...">``
    这种 1×1 打点图，收进来只会变成一排灰方块。
    """
    out: list[str] = []
    for match in _IMG_TAG.finditer(markup or ""):
        src = html_unescape((match.group(1) or "").strip())
        if not src.lower().startswith(("http://", "https://")):
            continue
        if not re.search(r"\.(png|jpe?g|gif|webp|bmp)\b", src, re.I):
            continue
        if src in out:
            continue
        out.append(src)
        if len(out) >= 6:
            break
    return out


def _short_url(url: str, limit: int = 48) -> str:
    clean = url.split("://", 1)[-1]
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


def read_message(uid: str, refresh: bool = False) -> dict:
    """读**一封**邮件的正文给界面预览。

    只读：``readonly=True`` 打开文件夹、用 ``BODY.PEEK[]`` 取信，
    连「已读」标记都不会变，也不入库。同一封 5 分钟内再点直接给缓存。
    """
    uid = str(uid or "").strip()
    if not uid:
        return {"ok": False, "error": "缺少邮件 uid"}

    now = time.time()
    hit = _MESSAGE_CACHE.get(uid)
    if hit and not refresh and now - hit[0] < _MESSAGE_TTL:
        cached = dict(hit[1])
        cached["cached"] = True
        return cached

    cfg = store.section("email")
    if not store.configured("email"):
        return {"ok": False, "error": "邮件未配置（需要 host 与 user）"}
    folder = str(cfg.get("folder") or "INBOX")

    client = None
    raw = b""
    error = ""
    for attempt in range(2):
        try:
            client = _connect(cfg)
            status, _ = client.select(folder, readonly=True)
            if status != "OK":
                try:
                    client.logout()
                except Exception:
                    pass
                client = None
                return {"ok": False, "error": f"打不开邮件文件夹 {folder}"}
            status, data = client.uid("FETCH", uid, "(BODY.PEEK[])")
            for item in data or []:
                if isinstance(item, tuple) and len(item) >= 2 and item[1]:
                    raw = item[1]
                    break
            error = "" if raw else f"取不到这封信（uid={uid}）"
            break
        except Exception as exc:
            error = str(exc) if isinstance(exc, (RuntimeError, ValueError)) else f"{type(exc).__name__}: {exc}"
            if client is not None:
                try:
                    client.logout()
                except Exception:
                    pass
                client = None
            retryable = any(k in error.lower() for k in ("ssleof", "unexpected_eof", "eof occurred", "timed out"))
            if attempt == 0 and retryable:
                time.sleep(1.2)
                continue
            break

    if client is not None:
        try:
            client.logout()
        except Exception:
            pass

    if not raw:
        return {"ok": False, "error": error or "读取邮件失败"}

    message = email.message_from_bytes(raw)
    body, markup = _body_and_html(message)
    try:
        when = parsedate_to_datetime(message.get("Date") or "").strftime("%Y-%m-%d %H:%M")
    except Exception:
        when = ""
    preview_limit = 8000
    result = {
        "ok": True,
        "uid": uid,
        "folder": folder,
        "subject": subject_of(message, raw, uid) or "(无主题)",
        "from": _decode(message.get("From")),
        "to": _decode(message.get("To")),
        "date": when,
        "body": body[:preview_limit],
        "body_chars": len(body),
        "truncated": len(body) > preview_limit,
        # 发票、验证码、下载按钮都在链接里，单独给一份，界面才点得动
        "links": _preview_links(markup, body),
        "images": _preview_images(markup),
        "attachments": _attachment_list(message),
    }
    _MESSAGE_CACHE[uid] = (now, result)
    return result


def _attachment_list(message: Message, limit: int = 20) -> list[dict]:
    """只列附件名与大小，不解码内容 —— 预览用它就够了。"""
    found: list[dict] = []
    for part in message.walk():
        if len(found) >= limit:
            break
        filename = _decode(part.get_filename())
        if not filename:
            continue
        try:
            size = len(part.get_payload(decode=True) or b"")
        except Exception:
            size = 0
        found.append({"name": filename, "size": size})
    return found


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


def count_and_sample(client, only_unread: bool = True, limit: int = 3) -> tuple[int, list[dict]]:
    """数一数这次同步会拿到几封，并取最后几封的主题当样本（只读，不改标记）。"""
    criterion = "UNSEEN" if only_unread else "ALL"
    status, data = client.uid("search", None, criterion)
    if status != "OK":
        return 0, []
    uids = [item.decode() for item in (data[0] or b"").split()]
    sample: list[dict] = []
    for uid in uids[-max(1, int(limit)):]:
        fetched = _fetch(client, uid)
        if fetched is None:
            continue
        message, raw = fetched
        try:
            when = parsedate_to_datetime(message.get("Date") or "").strftime("%Y-%m-%d %H:%M")
        except Exception:
            when = ""
        sample.append({"title": subject_of(message, raw, uid), "updated": when})
    return len(uids), sample


def _connect(cfg: dict):
    raw_host = store.secret("email", "host") or str(cfg.get("host") or "").strip()
    host = normalize_host(raw_host)
    user = str(cfg.get("user") or "").strip()
    password = store.secret("email", "password")
    port = int(cfg.get("port") or 993)
    if not host or not user:
        raise ValueError("邮件未配置 host / user")

    client_id = str(cfg.get("client_id") or "").strip()
    oauth = bool(client_id and store.secret("email", "refresh_token"))
    if not oauth and not password:
        raise ValueError("缺少邮件密码：设 INTEGRATIONS_EMAIL_PASSWORD 或在配置里填授权码")

    # 993 走隐式 SSL，其它端口（143 等）走 STARTTLS
    if port == 993:
        client = imaplib.IMAP4_SSL(host, port, timeout=20)
    else:
        client = imaplib.IMAP4(host, port, timeout=20)
        client.starttls(ssl_context=ssl.create_default_context())

    try:
        if oauth:
            token = _ms_access_token(cfg)
            auth = f"user={user}\x01auth=Bearer {token}\x01\x01".encode()
            client.authenticate("XOAUTH2", lambda _challenge: auth)
        else:
            client.login(user, password)
    except Exception as exc:
        try:
            client.logout()
        except Exception:
            pass
        raise RuntimeError(_explain(exc, host, oauth)) from exc
    return client


def _uid_list(client, only_unread: bool, limit: int) -> list[str]:
    criterion = "UNSEEN" if only_unread else "ALL"
    status, data = client.uid("search", None, criterion)
    if status != "OK":
        return []
    ids = (data[0] or b"").split()
    # IMAP 按 UID 升序返回；取最新的 N 封
    return [item.decode() for item in ids[-max(1, int(limit)):]]


def _fetch(client, uid: str) -> tuple[Message, bytes] | None:
    """取一封信：返回 (解析后的 Message, 原始字节)。

    原始字节要留着 —— 国内不少营销邮件把主题写成 8bit GBK，解析器读成 str 时
    已经把非 ASCII 字节替换成 U+FFFD 了，只能回到原始头里重新解一次。
    """
    status, data = client.uid("FETCH", uid, "(RFC822)")
    if status != "OK" or not data:
        return None
    for item in data:
        if isinstance(item, tuple) and len(item) >= 2 and item[1]:
            raw = item[1]
            return email.message_from_bytes(raw), raw
    return None


def _raw_header(raw: bytes, name: str) -> bytes:
    """从原始字节里取某个头（含折行续行），不做任何字符集假设。"""
    head = raw.split(b"\r\n\r\n", 1)[0]
    if b"\n\n" in head:
        head = head.split(b"\n\n", 1)[0]
    lines = head.replace(b"\r\n", b"\n").split(b"\n")
    key = name.lower().encode() + b":"
    collected: list[bytes] = []
    grabbing = False
    for line in lines:
        if grabbing and line[:1] in (b" ", b"\t"):
            collected.append(line.strip())
            continue
        grabbing = line.lower().startswith(key)
        if grabbing:
            collected.append(line[len(key):].strip())
    return b" ".join(collected)


def subject_of(message: Message, raw: bytes = b"", uid: str = "") -> str:
    """主题：先按原始字节试 utf-8 / gb18030，再退回标准解码。"""
    data = _raw_header(raw, "Subject") if raw else b""
    if data:
        try:
            ascii_text = data.decode("ascii")
        except UnicodeDecodeError:
            ascii_text = ""
        if ascii_text:  # 纯 ASCII：要么是明文，要么是 =?..?= 编码字
            text = _decode(ascii_text)
            if text:
                return text
        else:
            for enc in ("utf-8", "gb18030"):
                try:
                    decoded = data.decode(enc)
                except Exception:
                    continue
                if "\ufffd" not in decoded:
                    return decoded.replace("\r", " ").replace("\n", " ").strip()
    text = _decode(message.get("Subject"))
    return text or f"无主题-{uid}" if uid else text


def list_messages(limit: int = 50, only_unread: bool | None = None) -> dict:
    """只列「信封」：主题 / 发件人 / 时间，**不下载正文**。

    和 ``pull(dry_run=True)`` 的差别：那条路为了算正文字数和附件名要把整封信
    （含附件）拉下来，50 封要十几二十秒；这里只要 ``BODY.PEEK[HEADER]``，
    一封信几十毫秒。数据浏览页刷新列表走这条。

    ``readonly=True`` 打开文件夹：连「已读」标记都不会被服务器顺手改掉。
    """
    cfg = store.section("email")
    if not store.configured("email"):
        return {"ok": False, "error": "邮件未配置（需要 host 与 user，密码建议放环境变量）"}

    cap = max(1, min(int(limit or 50), 200))
    unread = bool(cfg.get("only_unread", True)) if only_unread is None else bool(only_unread)
    folder = str(cfg.get("folder") or "INBOX")

    client = None
    uids: list[str] = []
    total = 0
    error = ""
    for attempt in range(2):
        try:
            client = _connect(cfg)
            status, _ = client.select(folder, readonly=True)
            if status != "OK":
                return {"ok": False, "error": f"打不开邮件文件夹 {folder}"}
            total, uids = _search_uids(client, unread, cap)
            error = ""
            break
        except Exception as exc:
            error = str(exc) if isinstance(exc, (RuntimeError, ValueError)) else f"{type(exc).__name__}: {exc}"
            if client is not None:
                try:
                    client.logout()
                except Exception:
                    pass
                client = None
            retryable = any(k in error.lower() for k in ("ssleof", "unexpected_eof", "eof occurred", "timed out"))
            if attempt == 0 and retryable:
                time.sleep(1.2)
                continue
            break
    if client is None:
        return {"ok": False, "error": error or "邮件服务器连接失败"}

    rows: list[dict] = []
    done: set[str] = set()
    try:
        # 一次 FETCH 把 N 封的头全要回来（显式请求 UID，响应里才带得回来）。
        # 50 封 50 次往返 ≈ 5 秒，一次往返 ≈ 1 秒，差别就是这么来的。
        if uids:
            try:
                status, data = client.uid(
                    "FETCH",
                    ",".join(uids),
                    "(UID BODY.PEEK[HEADER.FIELDS (SUBJECT FROM DATE)])",
                )
            except Exception:
                status, data = "NO", []
            if status == "OK" and data:
                for item in data:
                    if not (isinstance(item, tuple) and len(item) >= 2 and item[1]):
                        continue
                    head = item[0]
                    head_text = (
                        head.decode("utf-8", "replace")
                        if isinstance(head, (bytes, bytearray))
                        else str(head or "")
                    )
                    match = re.search(r"UID\s+(\d+)", head_text)
                    raw = item[1] or b""
                    if not match or not raw:
                        continue
                    uid = match.group(1)
                    row = _envelope(uid, raw)
                    rows.append(row)
                    done.add(uid)

        # 批量没覆盖到的（服务器不认多 UID、个别信取头失败）逐封补，最多补 10 封
        for uid in [item for item in uids if item not in done][:10]:
            try:
                status, data = client.uid(
                    "FETCH", uid, "(BODY.PEEK[HEADER.FIELDS (SUBJECT FROM DATE)])"
                )
            except Exception:
                continue
            if status != "OK" or not data:
                continue
            for item in data:
                if isinstance(item, tuple) and len(item) >= 2 and item[1]:
                    rows.append(_envelope(uid, item[1]))
                    break
    finally:
        try:
            client.logout()
        except Exception:
            pass

    # 新的在上：用户扫列表时先看最近的
    rows.sort(key=lambda row: str(row.get("date") or ""), reverse=True)
    return {
        "ok": True,
        "folder": folder,
        "only_unread": unread,
        "total": total,
        "shown": len(rows),
        "items": rows,
    }


def _envelope(uid: str, raw: bytes) -> dict:
    """一封邮件的「信封」：主题 / 发件人 / 时间。不解正文、不碰附件。"""
    message = email.message_from_bytes(raw)
    try:
        when = parsedate_to_datetime(message.get("Date") or "").strftime("%Y-%m-%d %H:%M")
    except Exception:
        when = ""
    return {
        "uid": uid,
        "subject": subject_of(message, raw) or "(无主题)",
        "from": _decode(message.get("From")),
        "date": when,
    }


def _search_uids(client, only_unread: bool, limit: int) -> tuple[int, list[str]]:
    """返回 (总封数, 最新 N 封的 uid)。"""
    criterion = "UNSEEN" if only_unread else "ALL"
    status, data = client.uid("search", None, criterion)
    if status != "OK":
        return 0, []
    flat = (data[0] or b"").split()
    return len(flat), [item.decode() for item in flat[-max(1, int(limit)):]]


def pull(dry_run: bool = True, limit: int | None = None, only_uid: str = "") -> dict:
    """拉取邮件并入库。``dry_run=True`` 只列清单，不连接写库。

    ``only_uid`` 指定时只处理这一封（界面上单条同步用），不再按未读取列表。
    """
    cfg = store.section("email")
    if not store.configured("email"):
        return {"ok": False, "error": "邮件未配置（需要 host 与 user，密码建议放环境变量）"}

    cap = max(1, int(limit or INTEGRATIONS_SYNC_MAX))
    only_unread = bool(cfg.get("only_unread", True))
    folder = str(cfg.get("folder") or "INBOX")
    tags = [str(t) for t in (cfg.get("tags") or []) if str(t).strip()]
    kb_id = str(cfg.get("kb_id") or "").strip()

    # QQ / 163 这类服务器会偶发 SSL 断连（尤其连着几次请求之后），
    # 第一次失败隔 2 秒重连一次，别让用户看到一次抖动就以为配置错了
    client = None
    uids: list[str] = []
    error = ""
    for attempt in range(2):
        try:
            client = _connect(cfg)
            status, _ = client.select(folder)
            if status != "OK":
                return {"ok": False, "error": f"打不开邮件文件夹 {folder}"}
            uids = [only_uid] if only_uid else _uid_list(client, only_unread, cap)
            error = ""
            break
        except Exception as exc:
            error = str(exc) if isinstance(exc, (RuntimeError, ValueError)) else f"{type(exc).__name__}: {exc}"
            if client is not None:
                try:
                    client.logout()
                except Exception:
                    pass
                client = None
            retryable = any(k in error.lower() for k in ("ssleof", "unexpected_eof", "eof occurred", "timed out"))
            if attempt == 0 and retryable:
                import time as _time

                _time.sleep(2)
                continue
            break
    if client is None:
        return {"ok": False, "error": error or "邮件服务器连接失败"}

    items: list[dict] = []
    failures: list[dict] = []
    try:
        for uid in uids:
            fetched = _fetch(client, uid)
            if fetched is None:
                failures.append({"uid": uid, "error": "取信失败"})
                continue
            message, raw = fetched
            subject = subject_of(message, raw, uid) or f"无主题-{uid}"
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
                # 单个附件解析失败（加密、损坏、格式不认识）不能拖垮整封邮件，
                # 更不能让同一批里后面的邮件都不入库
                try:
                    written.append(
                        sink.write_document(
                            f"邮件附件/{sink.safe_name(name)}",
                            payload,
                            kb_id=kb_id,
                            tags=tags,
                            source="email",
                        )
                    )
                except Exception as exc:
                    failures.append({
                        "uid": uid,
                        "error": f"附件 {name} 入库失败：{type(exc).__name__}: {exc}",
                    })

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
