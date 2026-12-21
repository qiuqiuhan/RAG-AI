"""对外发送类工具：邮件、企业微信 / 钉钉群机器人。

风险最高（danger）：消息一旦发出无法撤回。所以默认关闭，
且必须在「工具与权限」里勾选「我了解风险」才生效。

Webhook 只允许发给企业微信 / 钉钉的官方域名，
避免模型被诱导把内部内容 POST 到任意第三方地址。
"""

from __future__ import annotations

import json
import smtplib
import ssl
import urllib.parse
import urllib.request
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr

from src.agent.registry import register
from src.agent.types import RISK_DANGER, ToolContext, ToolResult
from src.config import (
    DINGTALK_WEBHOOK,
    MAIL_FROM,
    SMTP_HOST,
    SMTP_PASSWORD,
    SMTP_PORT,
    SMTP_SSL,
    SMTP_USER,
    WECOM_WEBHOOK,
)

_ALLOWED_WEBHOOK_HOSTS = ("qyapi.weixin.qq.com", "oapi.dingtalk.com")


@register(
    name="email_send",
    description=(
        "发送邮件。只有用户明确要求「发邮件 / 通知某人」时才调用，"
        "调用前必须先把收件人、主题、正文复述给用户确认。发送后不可撤回。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "to": {"type": "string", "description": "收件人邮箱，多个用英文逗号分隔"},
            "subject": {"type": "string", "description": "邮件主题"},
            "body": {"type": "string", "description": "正文纯文本"},
        },
        "required": ["to", "subject", "body"],
    },
    risk=RISK_DANGER,
    category="通知",
    summary="通过 SMTP 发送邮件（不可撤回）",
)
def email_send(ctx: ToolContext, to: str, subject: str, body: str) -> ToolResult:
    if not (SMTP_HOST and SMTP_USER and SMTP_PASSWORD):
        return ToolResult.fail(
            "邮件服务未配置：请在 .env 里填写 SMTP_HOST / SMTP_USER / SMTP_PASSWORD。"
        )

    recipients = [item.strip() for item in to.replace("；", ",").replace(";", ",").split(",") if item.strip()]
    if not recipients:
        return ToolResult.fail("收件人为空。")

    message = MIMEText(body, "plain", "utf-8")
    message["Subject"] = Header(subject, "utf-8")
    message["From"] = formataddr((str(Header("MyRAG AI", "utf-8")), MAIL_FROM or SMTP_USER))
    message["To"] = ", ".join(recipients)

    try:
        if SMTP_SSL:
            server = smtplib.SMTP_SSL(
                SMTP_HOST, SMTP_PORT, timeout=20, context=ssl.create_default_context()
            )
        else:
            server = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20)
            server.starttls(context=ssl.create_default_context())
        with server:
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.sendmail(MAIL_FROM or SMTP_USER, recipients, message.as_string())
    except Exception as exc:
        return ToolResult.fail(f"发送失败：{type(exc).__name__}: {exc}")

    return ToolResult(
        ok=True,
        content=f"邮件已发送给 {', '.join(recipients)}，主题「{subject}」。",
        data={"to": recipients, "subject": subject},
    )


@register(
    name="webhook_send",
    description=(
        "向企业微信或钉钉群机器人推送一条文本消息。"
        "只有用户明确要求「发到群里 / 通知同事」时才调用，发送前需复述内容确认。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "channel": {"type": "string", "enum": ["wecom", "dingtalk"], "description": "渠道"},
            "text": {"type": "string", "description": "消息正文"},
        },
        "required": ["channel", "text"],
    },
    risk=RISK_DANGER,
    category="通知",
    summary="推送消息到企业微信 / 钉钉群机器人",
)
def webhook_send(ctx: ToolContext, channel: str, text: str) -> ToolResult:
    url = WECOM_WEBHOOK if channel == "wecom" else DINGTALK_WEBHOOK
    if not url:
        key = "WECOM_WEBHOOK" if channel == "wecom" else "DINGTALK_WEBHOOK"
        return ToolResult.fail(f"未配置 {key}，无法推送。请在 .env 里填入群机器人 webhook 地址。")

    host = urllib.parse.urlparse(url).hostname or ""
    if not any(host.endswith(allowed) for allowed in _ALLOWED_WEBHOOK_HOSTS):
        return ToolResult.fail(f"webhook 域名 {host} 不在白名单内，已拒绝发送。")

    # 企业微信与钉钉的文本消息格式相同
    payload = {"msgtype": "text", "text": {"content": text[:1800]}}

    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            raw = response.read().decode("utf-8", "ignore")
    except Exception as exc:
        return ToolResult.fail(f"推送失败：{type(exc).__name__}: {exc}")

    if '"errcode":0' not in raw.replace(" ", ""):
        return ToolResult.fail(f"接口返回异常：{raw[:300]}")

    return ToolResult(ok=True, content=f"已推送 {len(text)} 字到 {channel} 群。")
