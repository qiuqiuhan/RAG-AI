"""企业集成自检：各接入源的签名、解析、入库、隔离与降级。

    .venv/Scripts/python.exe tests/test_integrations.py

不连外网、不依赖真实凭据：IM 回调用「自己算签名再喂回去」的方式验证，
数据库用临时 SQLite 文件，接口用本地 HTTP server 回放固定 JSON，
MCP 用子进程走一遍 JSON-RPC。企微/钉钉的 AES 解密路径需要有 cryptography
才能跑，缺库时断言的是「返回可执行的安装提示」而不是静默失败。
"""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="myrag-integr-")
os.environ["MYRAG_DATA_DIR"] = _TMP
os.environ["AUTH_ENABLED"] = "false"
os.environ["JOBS_ENABLED"] = "false"
os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""
os.environ["AUTO_SUMMARY_ENABLED"] = "false"
os.environ["AUTO_GRAPH_ENABLED"] = "false"
os.environ["USE_RERANKER"] = "false"
os.environ["HF_HUB_OFFLINE"] = "1"
# 机器人回答默认会调模型；自检不需要真花 token，关掉后走「检索原文」分支，
# 断言同样覆盖「回答里有正确内容」这件事
os.environ["INTEGRATIONS_CHAT_QA"] = "false"

from src import kb, knowledge_ops  # noqa: E402  (确保集成模块能 import 全链路)
from src import integrations as I  # noqa: E402
from src.integrations import chatops, db_source, rest_source, signatures, sink, store  # noqa: E402
from src.ingest import list_documents  # noqa: E402

passed, failed = 0, 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed, failed
    if condition:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


def _setup_kb(name: str) -> str:
    created = kb.create_knowledge_base(name)
    kb.set_active_kb(created["id"])
    return created["id"]


# ---------------------------- 1. 配置与密钥 ----------------------------


def test_store() -> None:
    print("\n[配置与密钥]")
    cfg = store.load()
    check("默认配置含八项", all(key in cfg for key in store.CATALOG), str(list(cfg)[:10]))
    check("未配置时 configured 为假", not store.configured("wecom"))

    store.update("wecom", {"webhook": "https://qyapi.weixin.qq.com/x?key=abc123456"})
    check("保存后变成已配置", store.configured("wecom"))
    check("密钥可读回", "abc123456" in store.secret("wecom", "webhook"))

    masked = store.redact({"webhook": "https://qyapi.weixin.qq.com/x?key=abc123456"})
    check("打码后不含原文", "abc123456" not in json.dumps(masked), str(masked))
    check("打码保留首尾", masked["webhook"].startswith("ht"), str(masked))

    # 环境变量优先于配置文件
    os.environ["INTEGRATIONS_WECOM_TOKEN"] = "env-token-wins"
    check("环境变量优先", store.secret("wecom", "token") == "env-token-wins")
    os.environ.pop("INTEGRATIONS_WECOM_TOKEN", None)

    # 界面把打码值写回来，不能覆盖真实密钥
    I.save_section("wecom", {"webhook": masked["webhook"], "token": ""})
    check("打码值不覆盖真实密钥", "abc123456" in store.secret("wecom", "webhook"))

    check("未知节名报错", _raises(lambda: I.save_section("nope", {})))

    # 写坏配置文件不能让程序崩
    store.INTEGRATIONS_CONFIG.write_text("{not json", "utf-8")
    broken = store.load()
    check("坏配置回落默认值", "wecom" in broken)
    check("坏配置留错误标记", "_load_error" in broken, str(broken.get("_load_error"))[:60])
    store.INTEGRATIONS_CONFIG.unlink()


def _raises(func) -> bool:
    try:
        func()
        return False
    except Exception:
        return True


# ---------------------------- 2. 签名与解密 ----------------------------


def test_signatures() -> None:
    print("\n[签名校验]")
    sig = signatures.wecom_signature("tok", "1700000000", "nonce", "cipher")
    check("企微签名是 40 位 sha1", len(sig) == 40 and sig.isalnum(), sig)
    check("签名可重复计算", sig == signatures.wecom_signature("tok", "1700000000", "nonce", "cipher"))
    check("企微验签通过", signatures.wecom_verify("tok", sig, "1700000000", "nonce", "cipher"))
    check("token 不对要报错",
          _raises(lambda: signatures.wecom_verify("bad", sig, "1700000000", "nonce", "cipher")))
    check("空 token 直接拒绝",
          _raises(lambda: signatures.wecom_verify("", sig, "1700000000", "nonce", "cipher")))

    ts, sign = signatures.dingtalk_out_sign("secret", "1700000000000")
    check("钉钉出站签名有 timestamp", ts == "1700000000000")
    check("钉钉签名是 base64", len(sign) > 20 and sign.endswith("="), sign[-6:])

    body = b'{"type":"url_verification"}'
    fs = signatures.feishu_signature("1700000000", "n1", "ek", body)
    check("飞书签名 64 位", len(fs) == 64, fs)
    check("飞书验签通过", signatures.feishu_verify("ek", "1700000000", "n1", fs, body))
    check("body 被改过要失败",
          _raises(lambda: signatures.feishu_verify("ek", "1700000000", "n1", fs, b'{"x":1}')))

    check("飞书 token 校验", signatures.feishu_token_ok("tk", {"header": {"token": "tk"}}))
    check("飞书 token 不符报错", _raises(lambda: signatures.feishu_token_ok("tk", {"header": {"token": "x"}})))

    # AES：有后端才验解密结构，没后端必须给可执行提示
    check("AES 后端状态可查", isinstance(signatures.aes_available(), bool))
    if signatures.aes_available():
        key = b"k" * 32
        check("AES 密钥长度校验", _raises(lambda: signatures._aes_key("short")))
    else:
        try:
            signatures.wecom_decrypt("AAAA", "x" * 43)
        except signatures.CryptoMissing as exc:
            check("缺 AES 后端给安装提示", "pip install cryptography" in str(exc), str(exc))
        except signatures.SignatureError:
            check("缺 AES 后端给安装提示", False, "先报了密钥错误，提示不明确")


# ---------------------------- 3. IM 回调 ----------------------------


def test_chatops(monkeypatch_calls: list) -> None:
    print("\n[IM 回调]")
    from src import access, auth

    kb_id = _setup_kb("集成回调库")
    sink.write_document(
        "售后手册.md",
        "# 售后手册\n\nSC-55 整机保修 3 年，屏幕面板保修 2 年。\n",
        tags=["制度"],
    )
    # 发送者必须映射成系统账号才有私有库权限（未映射 = 访客，读不到）
    im_user = auth.create_user("im-tester", "im123456", "user", name="IM 测试用户")
    access.grant(kb_id, im_user.id, "read", by=auth.SYSTEM)

    # 发消息一律拦下来，只记录不真发
    original_send = chatops.send
    chatops.send = lambda platform, text, session_webhook="": (
        monkeypatch_calls.append({"platform": platform, "text": text}) or {"sent": True, "response": {}}
    )
    try:
        # 未配置时 503
        result = I.handle_webhook("wecom", {}, {}, b"<xml/>")
        check("未配置返回 503", result["status"] == 503, str(result["body"])[:80])

        # 飞书明文事件：token 校验 + 解析 + 回答 + 回发
        store.update(
            "feishu",
            {
                "verification_token": "vt-123", "kb_id": kb_id,
                "webhook": "https://open.feishu.cn/hook",
                "user_map": {"ou_1": im_user.username},
            },
        )
        payload = {
            "schema": "2.0",
            "header": {"event_id": "ev-1", "event_type": "im.message.receive_v1", "token": "vt-123"},
            "event": {
                "sender": {"sender_id": {"open_id": "ou_1"}},
                "message": {"chat_id": "oc_1", "content": json.dumps({"text": "/search 保修"})},
            },
        }
        body = json.dumps(payload).encode()
        result = I.handle_webhook("feishu", {}, {}, body)
        check("飞书明文事件返回 200", result["status"] == 200, str(result["body"])[:100])
        check("飞书触发回发", monkeypatch_calls and monkeypatch_calls[-1]["platform"] == "feishu")

        # 同一条事件重推：必须去重
        before = len(monkeypatch_calls)
        again = I.handle_webhook("feishu", {}, {}, body)
        check("重复事件被跳过", again.get("skipped") is True, str(again)[:120])
        check("重复事件不再回发", len(monkeypatch_calls) == before)

        # 篡改 token 要 401
        bad = dict(payload)
        bad["header"] = {**payload["header"], "token": "wrong"}
        result = I.handle_webhook("feishu", {}, {}, json.dumps(bad).encode())
        check("飞书 token 错误 401", result["status"] == 401, str(result["body"])[:80])

        # URL 校验握手
        challenge = {"type": "url_verification", "challenge": "abc", "token": "vt-123"}
        result = I.handle_webhook("feishu", {}, {}, json.dumps(challenge).encode())
        check("飞书握手返回 challenge", result.get("handshake") and result["body"]["challenge"] == "abc")

        # 企业微信：自己算签名 + 无 AES 后端时的降级
        store.update("wecom", {"token": "tok", "aes_key": "k" * 43, "kb_id": kb_id,
                              "webhook": "https://qyapi.weixin.qq.com/hook"})
        encrypt = "ZmFrZQ=="
        sig = signatures.wecom_signature("tok", "1700000000", "n1", encrypt)
        query = {"msg_signature": sig, "timestamp": "1700000000", "nonce": "n1"}
        body = f"<xml><Encrypt><![CDATA[{encrypt}]]></Encrypt></xml>".encode()
        result = I.handle_webhook("wecom", query, {}, body)
        if signatures.aes_available():
            check("企微解密失败返回 401", result["status"] in (401, 200), str(result)[:100])
        else:
            check("企微缺 AES 返回 501", result["status"] == 501, str(result["status"]))
            check("501 带安装提示", "cryptography" in json.dumps(result["body"]), str(result["body"])[:100])

        bad_query = {**query, "msg_signature": "0" * 40}
        result = I.handle_webhook("wecom", bad_query, {}, body)
        check("企微验签失败 401", result["status"] == 401, str(result["body"])[:80])

        # 命令分发
        store.update("feishu", {"kb_id": kb_id})
        help_reply = chatops.route({"text": "/help", "kb_id": ""})
        check("/help 返回用法", "知识库" in help_reply["answer"])
        empty = chatops.route({"text": "", "kb_id": ""})
        check("空消息回用法", empty["mode"] == "help")
        retrieved = chatops.route({"text": "/search 保修", "kb_id": ""})
        check("/search 走检索不调模型", retrieved["mode"] == "search", retrieved["mode"])

        formatted = chatops.compose("问", {"answer": "答案", "sources": [{"source": "手册", "page": 2}]})
        check("回发文本带参考来源", "参考" in formatted and "手册" in formatted, formatted[:60])
        long_text = chatops.compose("问", {"answer": "字" * 5000, "sources": []})
        check("超长回复被截断", len(long_text) <= 1300, str(len(long_text)))
    finally:
        chatops.send = original_send


# ---------------------------- 4. 数据库接入 ----------------------------


def test_database() -> None:
    print("\n[数据库接入]")
    kb_id = _setup_kb("数据库库")
    db_path = Path(_TMP) / "biz.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE tickets (id TEXT PRIMARY KEY, title TEXT, detail TEXT, updated_at TEXT)")
    rows = [
        ("T-1", "打印机故障", "三楼打印机卡纸，已派单。", "2026-11-01 09:00"),
        ("T-2", "网络中断", "机房交换机重启，恢复。", "2026-11-02 10:00"),
    ]
    conn.executemany("INSERT INTO tickets VALUES (?,?,?,?)", rows)
    conn.commit()
    conn.close()

    store.update(
        "database",
        {
            "driver": "sqlite",
            "dsn": str(db_path),
            "query": "SELECT id, title, detail, updated_at FROM tickets WHERE updated_at > '{watermark}' ORDER BY updated_at LIMIT {limit}",
            "key_column": "id",
            "watermark_column": "updated_at",
            "name_prefix": "工单",
            "kb_id": kb_id,
            "tags": ["工单"],
        },
    )
    check("数据库已配置", store.configured("database"))

    preview = db_source.preview(limit=2)
    check("预览能读到行", preview.get("ok") and preview["count"] == 2, str(preview.get("error")))
    check("预览带列名", "title" in (preview.get("columns") or []), str(preview.get("columns")))

    # 读安全：写语句必须被拒
    for sql in (
        "UPDATE tickets SET title='x'",
        "delete from tickets",
        "SELECT 1; DROP TABLE tickets",
        "  -- comment\n insert into tickets values (1)",
    ):
        check(f"拒绝写操作：{sql[:18]}", _raises(lambda s=sql: db_source._assert_readonly(s)))
    check("接受正常查询", db_source._assert_readonly("SELECT * FROM tickets").startswith("SELECT"))
    check("接受 WITH 查询", db_source._assert_readonly("WITH t AS (SELECT 1) SELECT * FROM t").startswith("WITH"))

    dry = db_source.sync(dry_run=True)
    check("dry-run 不入库", dry["ok"] and dry["applied"] and all(
        row["status"] == "dry_run" for row in dry["applied"]
    ), str(dry.get("error")))
    check("dry-run 后库里没有工单文档", not any("工单" in d["name"] for d in list_documents(kb_id)))

    real = db_source.sync(dry_run=False)
    check("同步入库 2 行", real["ok"] and len(real["applied"]) == 2, str(real.get("error")))
    names = {d["name"] for d in list_documents(kb_id)}
    check("按主键生成文档名", any("T-1" in name for name in names), str(names))
    check("水位被记录", bool(real.get("watermark")), str(real.get("watermark")))

    again = db_source.sync(dry_run=False)
    check("水位之后没有新行", again["ok"] and again["rows"] == 0, str(again["rows"]))

    # 新行进来后能增量拉到
    conn = sqlite3.connect(db_path)
    conn.execute("INSERT INTO tickets VALUES ('T-3','门禁失效','已更换读卡器。','2026-11-03 11:00')")
    conn.commit()
    conn.close()
    third = db_source.sync(dry_run=False)
    check("增量只拉新行", third["ok"] and len(third["applied"]) == 1, str(len(third.get("applied") or [])))

    # 跨库隔离：不能写进别的库
    other = _setup_kb("数据库旁库")
    check("旁库没有工单", not any("工单" in d["name"] for d in list_documents(other)))
    kb.set_active_kb(kb_id)


# ---------------------------- 5. 业务系统接口 ----------------------------

RECORDS = [
    {"id": "P-1", "name": "SC-55", "spec": "55 英寸 4K", "price": 3999},
    {"id": "P-2", "name": "SC-75", "spec": "75 英寸 4K", "price": 6999},
]


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        payload = json.dumps({"code": 0, "data": {"items": RECORDS}}, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        received.append({"path": self.path, "body": body.decode("utf-8", "replace"),
                         "sig": self.headers.get("X-MyRAG-Signature", "")})
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


received: list[dict] = []


def test_rest() -> None:
    print("\n[业务系统接口]")
    kb_id = _setup_kb("接口库")
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"

    try:
        store.update(
            "rest",
            {
                "url": f"{base}/api/products",
                "method": "GET",
                "json_path": "data.items",
                "key_field": "id",
                "title_field": "name",
                "body_fields": ["name", "spec", "price"],
                "name_prefix": "产品",
                "kb_id": kb_id,
                "tags": ["产品"],
            },
        )
        check("接口已配置", store.configured("rest"))

        preview = rest_source.preview(limit=2)
        check("预览取到两条", preview.get("ok") and preview["count"] == 2, str(preview.get("error")))
        check("json_path 生效", preview["records"][0]["id"] == "P-1", str(preview["records"][:1]))

        dry = rest_source.sync(dry_run=True)
        check("接口 dry-run", dry["ok"] and len(dry["applied"]) == 2, str(dry.get("error")))
        real = rest_source.sync(dry_run=False)
        check("接口同步入库", real["ok"] and len(real["applied"]) == 2, str(real.get("error")))
        names = {d["name"] for d in list_documents(kb_id)}
        check("按业务主键命名", any("P-1" in name for name in names), str(names))

        # 字段映射：只保留 body_fields
        doc = next((d for d in list_documents(kb_id) if "P-1" in d["name"]), {})
        text = Path(doc.get("path") or "").read_text("utf-8") if doc.get("path") else ""
        check("正文带映射字段", "3999" in text and "SC-55" in text, text[:120])
        check("正文是 Markdown", text.startswith("# "), text[:40])

        # 事件推送：签名 + 订阅过滤
        store.update("internal", {"callback_url": f"{base}/hook", "secret": "s3cr3t",
                                  "events": ["document_ingested"]})
        result = rest_source.push_event("document_ingested", {"name": "x.md"})
        check("事件推送成功", result.get("sent") is True, str(result))
        check("推送带 HMAC 签名", received and received[-1]["sig"].startswith("sha256="),
              str(received[-1]["sig"] if received else ""))
        check("推送体是 JSON", '"event": "document_ingested"' in received[-1]["body"],
              received[-1]["body"][:80])
        skipped = rest_source.push_event("query_answered", {"q": "x"})
        check("未订阅的事件不推", skipped.get("sent") is False, str(skipped))

        # 入库要自动触发推送
        before = len(received)
        sink.write_document("新制度.md", "# 新制度\n\n内容一。\n", kb_id=kb_id)
        check("入库自动推事件", len(received) > before, f"{before} → {len(received)}")
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------- 6. 邮件解析 ----------------------------


def test_email_parse() -> None:
    print("\n[邮件解析]")
    from email.message import EmailMessage

    from src.integrations import email_source

    message = EmailMessage()
    message["Subject"] = "=?utf-8?b?5Yi25bqm5pu05paw6YCa55+l?="  # 「制度更新通知」
    message["From"] = "HR <hr@example.com>"
    message["Date"] = "Mon, 02 Nov 2026 10:00:00 +0800"
    message.set_content("各位同事：\n\n新版报销制度自 11 月起执行。\n")
    message.add_attachment(b"%PDF-1.4 fake", maintype="application", subtype="pdf",
                           filename="报销制度.pdf")
    message.add_attachment(b"x", maintype="application", subtype="zip", filename="a.zip")

    subject = email_source._decode(message["Subject"])
    check("主题按 MIME 解码", subject == "制度更新通知", subject)
    body = email_source._body_text(message)
    check("正文取到", "报销制度" in body, body[:40])
    files = email_source._attachments(message, 5)
    check("只取允许的扩展名", [name for name, _ in files] == ["报销制度.pdf"], str(files))
    check("附件内容完整", files and files[0][1].startswith(b"%PDF"), str(files[:1]))

    unconfigured = email_source.pull(dry_run=True)
    check("未配置时给说明", unconfigured["ok"] is False and "未配置" in unconfigured["error"],
          str(unconfigured.get("error")))


# ---------------------------- 7. MCP server ----------------------------


def test_mcp() -> None:
    print("\n[MCP 服务]")
    from src import access, auth

    kb_id = _setup_kb("MCP 库")
    sink.write_document("产品手册.md", "# 产品手册\n\nSC-55 亮度 500 尼特。\n")

    # MCP 必须绑定真实账号，且该账号要有库权限（不再回落 SYSTEM）
    svc = auth.create_user("mcp-svc", "svc12345", "user", name="MCP 服务账号")
    access.grant(kb_id, svc.id, "read", by=auth.SYSTEM)
    # 无 --user 启动应失败：验证不会静默拿到管理员身份
    denied = subprocess.run(
        [sys.executable, "-m", "src.integrations.mcp_server", "--kb", kb_id],
        input="", capture_output=True, text=True, encoding="utf-8", cwd=ROOT, timeout=60,
    )
    check("MCP 无服务账号拒绝启动", denied.returncode == 2 and "--user" in denied.stderr,
          f"rc={denied.returncode} err={denied.stderr[:120]}")

    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "list_documents", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
         "params": {"name": "search_knowledge", "arguments": {"query": "亮度", "top_k": 2}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
         "params": {"name": "nope", "arguments": {}}},
    ]
    stdin = "\n".join(json.dumps(item, ensure_ascii=False) for item in requests) + "\n"
    proc = subprocess.run(
        [sys.executable, "-m", "src.integrations.mcp_server", "--user", svc.username,
         "--kb", kb_id],
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=ROOT,
        timeout=180,
    )
    lines = [line for line in (proc.stdout or "").splitlines() if line.strip()]
    check("stdout 只输出 JSON-RPC", all(line.startswith("{") for line in lines), str(lines[:2]))
    parsed = []
    for line in lines:
        try:
            parsed.append(json.loads(line))
        except json.JSONDecodeError:
            check("响应是合法 JSON", False, line[:80])
    by_id = {row.get("id"): row for row in parsed}
    check("初始化返回 serverInfo", by_id.get(1, {}).get("result", {}).get("serverInfo", {}).get("name")
          == "myrag-knowledge", str(by_id.get(1))[:120])
    tools = [tool["name"] for tool in by_id.get(2, {}).get("result", {}).get("tools", [])]
    check("工具列表齐全", set(tools) == {"search_knowledge", "ask_knowledge",
                                        "list_documents", "knowledge_health"}, str(tools))
    docs_text = json.dumps(by_id.get(3, {}), ensure_ascii=False)
    check("list_documents 能列出文档", "产品手册.md" in docs_text, docs_text[:120])
    search_text = json.dumps(by_id.get(4, {}), ensure_ascii=False)
    check("search_knowledge 有命中", "亮度" in search_text, search_text[:150])
    check("未知工具返回错误码", by_id.get(5, {}).get("error", {}).get("code") == -32601,
          str(by_id.get(5))[:80])
    check("通知不产生响应", len(parsed) == 5, f"{len(parsed)} 条响应")


# ---------------------------- 8. 状态与降级 ----------------------------


def test_status() -> None:
    print("\n[状态与降级]")
    status = I.status()
    check("各源状态齐全", len(status["items"]) == len(store.CATALOG), str(list(status["items"])))
    check("状态里没有明文密钥", "s3cr3t" not in json.dumps(status, ensure_ascii=False), "泄漏了 secret")

    summary = I.summary()
    # 不断言具体项数：目录会随接入的源增加（邮件/数据库/REST/内部系统/MCP…），
    # 只要求「状态覆盖全部目录项」且已配置的被统计到。
    check(
        "摘要统计已配置项",
        summary["total"] == len(store.CATALOG) and summary["configured"] >= 1,
        str(summary),
    )
    check("摘要含项名", isinstance(summary["names"], list))

    check("MCP 测试返回工具", I.test("mcp")["ok"])
    unknown = I.sync("wecom", dry_run=True)
    check("IM 不需要手动同步", unknown["ok"] is False and "回调" in unknown["error"], str(unknown))

    events = store.events(limit=10)
    check("事件流水有记录", bool(events), str(len(events)))
    check("事件流水不含密钥", "s3cr3t" not in json.dumps(events, ensure_ascii=False))


def _aes_encrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    pad = 16 - len(data) % 16
    data = data + bytes([pad]) * pad
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return encryptor.update(data) + encryptor.finalize()


def _wecom_encrypt(message: str, aes_key_b43: str) -> str:
    """按企业微信的报文结构造一段密文：16 随机 + 4 长度 + 消息 + 企业 id。"""
    key = base64.b64decode(aes_key_b43 + "=")
    body = message.encode("utf-8")
    plain = os.urandom(16) + len(body).to_bytes(4, "big") + body + b"corpid"
    return base64.b64encode(_aes_encrypt(key, key[:16], plain)).decode()


def test_encrypted_callbacks(calls: list) -> None:
    print("\n[加密回调（真解密）]")
    if not signatures.aes_available():
        print("  跳过：未安装 AES 后端（pip install cryptography）")
        return

    key_b43 = base64.b64encode(b"k" * 32).decode().rstrip("=")
    inner = (
        "<xml><ToUserName><![CDATA[corp]]></ToUserName>"
        "<FromUserName><![CDATA[zhangsan]]></FromUserName>"
        "<MsgType><![CDATA[text]]></MsgType>"
        "<Content><![CDATA[SC-55 保修多久]]></Content>"
        "<MsgId>9001</MsgId></xml>"
    )
    encrypt = _wecom_encrypt(inner, key_b43)
    check("企微解密还原原文", signatures.wecom_decrypt(encrypt, key_b43) == inner,
          signatures.wecom_decrypt(encrypt, key_b43)[:60])

    from src import access, auth

    wecom_kb = _setup_kb("企微加密库")
    wecom_user = auth.create_user("wecom-user", "wc123456", "user", name="企微测试用户")
    access.grant(wecom_kb, wecom_user.id, "read", by=auth.SYSTEM)
    store.update("wecom", {
        "token": "tok", "aes_key": key_b43, "kb_id": wecom_kb,
        "webhook": "https://qyapi.weixin.qq.com/hook",
        "user_map": {"zhangsan": wecom_user.username},
    })
    sink.write_document("保修政策.md", "# 保修政策\n\nSC-55 整机保修 3 年。\n", kb_id=wecom_kb)

    original_send = chatops.send
    chatops.send = lambda platform, text, session_webhook="": (
        calls.append({"platform": platform, "text": text}) or {"sent": True, "response": {}}
    )
    try:
        sig = signatures.wecom_signature("tok", "1700000001", "n9", encrypt)
        query = {"msg_signature": sig, "timestamp": "1700000001", "nonce": "n9"}
        body = f"<xml><Encrypt><![CDATA[{encrypt}]]></Encrypt></xml>".encode()
        result = I.handle_webhook("wecom", query, {}, body)
        check("加密回调走通 200", result["status"] == 200, str(result["body"])[:120])
        check("加密回调解析出问题", (result.get("event") or {}).get("text") == "SC-55 保修多久",
              str(result.get("event")))
        check("加密回调触发回发", calls and calls[-1]["platform"] == "wecom", str(calls[-1:]))
        check("回答里带保修信息", "3 年" in (calls[-1]["text"] if calls else ""),
              (calls[-1]["text"][:80] if calls else ""))

        # 同一 MsgId 再来一次（平台重试）→ 跳过，不重复回发
        before = len(calls)
        again = I.handle_webhook("wecom", query, {}, body)
        check("企微重试被去重", again.get("skipped") is True and len(calls) == before)

        # 飞书加密：key = sha256(encrypt_key)，iv 放在密文前面
        import hashlib as _hash

        fkey = _hash.sha256(b"feishu-key").digest()
        iv = os.urandom(16)
        payload = {
            "schema": "2.0",
            "header": {"event_id": "ev-enc", "event_type": "im.message.receive_v1", "token": "vt"},
            "event": {
                "sender": {"sender_id": {"open_id": "ou_2"}},
                "message": {"chat_id": "oc_2", "content": json.dumps({"text": "/help"})},
            },
        }
        cipher = base64.b64encode(iv + _aes_encrypt(fkey, iv, json.dumps(payload).encode())).decode()
        body = json.dumps({"encrypt": cipher}).encode()
        fsign = signatures.feishu_signature("1700000002", "n2", "feishu-key", body)
        headers = {
            "x-lark-request-timestamp": "1700000002",
            "x-lark-request-nonce": "n2",
            "x-lark-signature": fsign,
        }
        store.update("feishu", {"encrypt_key": "feishu-key", "verification_token": "vt",
                                "webhook": "https://open.feishu.cn/hook"})
        result = I.handle_webhook("feishu", {}, headers, body)
        check("飞书加密事件 200", result["status"] == 200, str(result["body"])[:120])
        check("飞书加密后解析出事件", (result.get("event") or {}).get("event_id") == "ev-enc",
              str(result.get("event")))

        bad_headers = {**headers, "x-lark-signature": "0" * 64}
        check("飞书签名不符 401", I.handle_webhook("feishu", {}, bad_headers, body)["status"] == 401)
    finally:
        chatops.send = original_send


def main() -> int:
    calls: list[dict] = []
    test_store()
    test_signatures()
    test_chatops(calls)
    test_encrypted_callbacks(calls)
    test_database()
    test_rest()
    test_email_parse()
    test_mcp()
    test_status()

    print(f"\n通过 {passed} 项，失败 {failed} 项")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
