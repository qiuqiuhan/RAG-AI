"""Outlook / Microsoft 365 邮箱的 OAuth2 一键授权（设备码流程）。

为什么需要它：微软已经关掉 Outlook 个人邮箱的 IMAP 密码登录（服务器直接回
`Basic authentication is disabled`），只剩 OAuth2 一条路。手工取 refresh_token
要在浏览器地址栏里捞 code、再 curl 换 token，很容易出错，所以做成两步：

    1) 在 Azure 建一个「公共客户端」应用（一次性的，约 2 分钟），拿到 client_id；
    2) 跑这个脚本，它会给你一个网址 + 8 位验证码，浏览器里登一次，
       脚本自动把 refresh_token 写进 data/integrations.json 的 email 节。

用法：
    python -m src.integrations.outlook_oauth --client-id <APPLICATION_ID>
    python -m src.integrations.outlook_oauth --client-id xxx --tenant common --user you@outlook.com
    python -m src.integrations.outlook_oauth --verify        # 只验当前配置能不能换到 token

注意：脚本只写 data/integrations.json（配置），不碰数据库、不入库文档。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from src.integrations import store

SCOPE = "https://outlook.office.com/IMAP.AccessAsUser.All offline_access"
_AAD = "https://login.microsoftonline.com"


def _post(url: str, form: dict[str, str], timeout: int = 30) -> dict:
    data = urllib.parse.urlencode(form).encode()
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return json.loads(raw)
        except Exception:
            return {"error": f"HTTP {exc.code}", "error_description": raw[:400]}


def _explain_error(payload: dict) -> str:
    code = str(payload.get("error") or "")
    desc = str(payload.get("error_description") or "").split("\r\n")[0]
    if "AADSTS700016" in desc:
        return (
            "client_id 不存在：确认复制的是 Azure 应用注册里的「应用程序(客户端) ID」，"
            "且应用建在同一个租户下（个人账号用 --tenant common）"
        )
    if code == "invalid_client":
        return (
            "client_id 不对：把 Azure 应用注册里的「应用程序(客户端) ID」整段复制过来，"
            "并确认这个应用在「身份验证」里开启了「允许公共客户端流」"
        )
    if code == "unauthorized_client" or "AADSTS7000218" in desc:
        return "这个应用没开公共客户端流：Azure → 身份验证 → 允许公共客户端流 = 是"
    if "AADSTS65001" in desc or code == "consent_required":
        return "还没授权：重新跑一次脚本，浏览器里点「接受」同意 IMAP 权限"
    if code == "invalid_grant":
        return f"refresh_token 失效（通常 90 天没用就会过期）：{desc}"
    return f"{code or '请求失败'}：{desc or payload}"


def device_code_login(client_id: str, tenant: str = "common", user: str = "") -> dict:
    """走设备码流程拿 refresh_token，成功后写进配置。返回 {ok, ...}。"""
    client_id = (client_id or "").strip()
    if not client_id:
        return {"ok": False, "error": "缺少 --client-id（Azure 应用注册里的应用程序 ID）"}

    base = f"{_AAD}/{tenant or 'common'}/oauth2/v2.0"
    start = _post(f"{base}/devicecode", {"client_id": client_id, "scope": SCOPE})
    if "device_code" not in start:
        return {"ok": False, "error": _explain_error(start)}

    message = str(start.get("message") or "")
    verification_uri = str(start.get("verification_uri") or "https://microsoft.com/devicelogin")
    user_code = str(start.get("user_code") or "")
    interval = max(1, int(start.get("interval") or 5))
    deadline = time.time() + max(60, int(start.get("expires_in") or 900))

    print("\n" + "=" * 62)
    print("在第 1 步的浏览器里做这件事：")
    print(f"  打开  {verification_uri}")
    print(f"  输入  {user_code}")
    print("  然后登录并同意「读取邮件」权限（用的是你自己那个 Outlook 账号）")
    if message:
        print("\n微软原文：" + message.replace("\r\n", " ").strip())
    print("=" * 62 + "\n等待授权…（Ctrl+C 可中止）")

    while time.time() < deadline:
        time.sleep(interval)
        token = _post(
            f"{base}/token",
            {
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "client_id": client_id,
                "device_code": str(start.get("device_code")),
            },
        )
        if token.get("access_token"):
            refresh = str(token.get("refresh_token") or "")
            if not refresh:
                return {"ok": False, "error": "授权成功但没拿到 refresh_token，请重试一次"}
            patch = {"client_id": client_id, "tenant_id": tenant or "common", "refresh_token": refresh}
            if user:
                patch["user"] = user.strip()
            store.update("email", patch)
            print("✅ 授权成功，refresh_token 已写入 data/integrations.json 的 email 节")
            print("   回到「数据源 → 邮件知识接入」点「测试连通」即可")
            return {"ok": True, "client_id": client_id, "tenant": tenant or "common"}

        err = str(token.get("error") or "")
        if err in {"authorization_pending", "slow_down"}:
            if err == "slow_down":
                interval += 2
            continue
        if err == "expired_token":
            return {"ok": False, "error": "验证码过期了，重新跑一次脚本"}
        return {"ok": False, "error": _explain_error(token)}
    return {"ok": False, "error": "等待超时（15 分钟），重新跑一次脚本"}


def verify_config() -> dict:
    """只验当前 email 配置能不能换到 IMAP token，不连邮件服务器。"""
    from src.integrations import email_source

    cfg = store.section("email")
    if not str(cfg.get("client_id") or "").strip():
        return {"ok": False, "error": "email.client_id 还没填，先跑一次授权"}
    try:
        token = email_source._ms_access_token(cfg)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "detail": f"换到 access token（{len(token)} 字符），有效期约 1 小时"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m src.integrations.outlook_oauth",
        description="Outlook 邮箱 OAuth2 设备码授权（微软已禁止 IMAP 密码登录）",
    )
    parser.add_argument("--client-id", default="", help="Azure 应用注册的应用程序(客户端) ID")
    parser.add_argument("--tenant", default="common", help="租户 id，个人账号填 common")
    parser.add_argument("--user", default="", help="可选：顺带把邮箱账号写进配置")
    parser.add_argument("--verify", action="store_true", help="只验证现有配置能否换到 token")
    args = parser.parse_args(argv)

    result = verify_config() if args.verify else device_code_login(args.client_id, args.tenant, args.user)
    if result.get("ok"):
        print(result.get("detail") or "OK")
        return 0
    print("失败：" + str(result.get("error")), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())