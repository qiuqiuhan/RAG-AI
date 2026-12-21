"""第一阶段：安全与数据隔离治理自检。

覆盖六项修复 + 并发串库验收：
    1. 缓存键带 user_id，两个用户不共享答案
    2. 撤权后缓存命中前仍会 assert_read（不能靠 TTL 继续读）
    3. /stats 当前库要过 ACL
    4. MCP 无 --user 拒绝启动；绑定账号后越权库被拦
    5. IM 发送者未映射用访客（读不到私有库），映射后按账号权限
    6. 请求级 kb 绑定让并发写不同库不串；备份恢复清空向量缓存

全程临时数据目录 + 本地 HTTP server，不连外网、不污染真实库。

用法：
    .venv/Scripts/python.exe tests/test_security_isolation.py
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="myrag-sec-")
os.environ["MYRAG_DATA_DIR"] = _TMP
os.environ["AUTH_ENABLED"] = "true"
os.environ["ADMIN_PASSWORD"] = "admin123"
os.environ["LLM_API_KEY"] = ""
os.environ["USE_RERANKER"] = "false"
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["JOBS_ENABLED"] = "false"
os.environ["CACHE_ENABLED"] = "true"

from src import access, auth, backup, cache, db, kb, vector_store  # noqa: E402
from src.config import SESSION_DAYS  # noqa: E402
from src.ingest import ingest_path  # noqa: E402

passed, failed = 0, 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed, failed
    if condition:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


def expect_denied(name: str, fn) -> None:
    try:
        fn()
    except PermissionError:
        check(name, True)
    except Exception as exc:
        check(name, False, f"抛的是 {type(exc).__name__}: {exc}")
    else:
        check(name, False, "没有拦住")


def _make_doc(name: str, text: str) -> str:
    path = Path(_TMP) / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def _use_api() -> tuple:
    """起一个本地 API server，返回 (base_url, server)。"""
    from api import Handler

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}", server


def _request(base: str, path: str, data: dict | None = None, token: str = "",
             method: str | None = None, kb_id: str = "") -> tuple[int, dict]:
    body = json.dumps(data).encode() if data is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if kb_id:
        headers["X-KB-Id"] = kb_id
    req = urllib.request.Request(base + path, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def main() -> None:
    admin = auth.ensure_admin()
    auth.set_current_user(admin)

    # 两个用户 + 两个私有库：alice 拥有 A，bob 拥有 B
    alice = auth.create_user("sec-alice", "alice123", "user", name="甲")
    bob = auth.create_user("sec-bob", "bob12345", "user", name="乙")
    kb_a = kb.create_knowledge_base("甲库")["id"]
    kb_b = kb.create_knowledge_base("乙库")["id"]
    access.grant(kb_a, alice.id, "admin", by=admin)
    access.grant(kb_b, bob.id, "admin", by=admin)
    doc_a = _make_doc("a.md", "# 甲库\n\n甲公司的专属保修是 3 年。\n")
    doc_b = _make_doc("b.md", "# 乙库\n\n乙公司的专属保修是 7 年。\n")
    # 库是 admin 建的，用 admin 身份写两个库的文档
    ingest_path(doc_a, kb_id=kb_a)
    ingest_path(doc_b, kb_id=kb_b)

    print("\n[1. 缓存键 user_id 隔离]")
    cache.clear()
    q = "专属保修几年"
    params = {"top_k": 4, "min_score": None, "filters": None, "mode": "auto"}
    cache.put(kb_a, q, "甲的答案", [], params=params, model="m", user_id=alice.id)
    check("同库同问不同用户不共享缓存",
          cache.get(kb_a, q, params, "m", user_id=bob.id) is None)
    hit = cache.get(kb_a, q, params, "m", user_id=alice.id)
    check("本人命中自己的缓存", hit is not None and hit["answer"] == "甲的答案")
    # 老调用方不传 user_id：键里是空串，也不该命中别人的
    check("无 user_id 不命中他人缓存", cache.get(kb_a, q, params, "m") is None)

    print("\n[2. 撤权后缓存命中前 assert_read]")
    base, server = _use_api()
    try:
        # alice 建会话 token
        _, login = _request(base, "/auth/login", {"username": "sec-alice", "password": "alice123"})
        token = login.get("token", "")
        check("登录拿到 token", bool(token), str(login)[:80])
        # 写入一条 alice 的缓存（直接写，模拟之前查过）；模型名要对齐 API
        from src import models as modelstore
        cache.put(kb_a, "缓存问题", "旧答案", [{"source": "a.md"}],
                  params=params, model=modelstore.current_model_name(), user_id=alice.id)
        status, data = _request(base, "/query", {"question": "缓存问题"}, token=token, kb_id=kb_a)
        check("命中缓存返回 200", status == 200 and data.get("cached") is True,
              f"{status} {str(data)[:100]}")
        # 撤掉 alice 对 A 库的权限，缓存还在 TTL 内
        access.revoke(kb_a, alice.id, by=admin)
        status, data = _request(base, "/query", {"question": "缓存问题"}, token=token, kb_id=kb_a)
        check("撤权后缓存命中被拦截", status == 403, f"{status} {str(data)[:100]}")
    finally:
        server.shutdown()

    print("\n[3. /stats 当前库 ACL]")
    base, server = _use_api()
    try:
        _, login = _request(base, "/auth/login", {"username": "sec-bob", "password": "bob12345"})
        token = login.get("token", "")
        # bob 用 X-KB-Id 指向 alice 的私有库拿 stats
        status, data = _request(base, "/stats", token=token, kb_id=kb_a)
        check("无权限库 /stats 被拒", status in (401, 403), f"{status} {str(data)[:100]}")
    finally:
        server.shutdown()

    print("\n[4. MCP 身份]")
    auth.set_current_user(admin)
    denied = subprocess.run(
        [sys.executable, "-m", "src.integrations.mcp_server", "--kb", kb_a],
        input="", capture_output=True, text=True, encoding="utf-8", cwd=ROOT, timeout=60,
    )
    check("MCP 无服务账号拒绝启动", denied.returncode == 2 and "--user" in denied.stderr,
          f"rc={denied.returncode} err={denied.stderr[:100]}")
    # bob 绑定的 MCP 进程查 alice 的库要被拒
    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "search_knowledge", "arguments": {"query": "保修", "kb_id": kb_a}}}
    proc = subprocess.run(
        [sys.executable, "-m", "src.integrations.mcp_server", "--user", bob.username],
        input=json.dumps(req, ensure_ascii=False) + "\n",
        capture_output=True, text=True, encoding="utf-8", cwd=ROOT, timeout=120,
    )
    lines = [x for x in proc.stdout.splitlines() if x.strip()]
    result = json.loads(lines[0]) if lines else {}
    is_err = (result.get("result") or {}).get("isError")
    check("MCP 越权库被 ACL 拦截", is_err is True, str(result)[:140])

    print("\n[5. IM Webhook 身份映射]")
    from src.integrations import chatops, store

    auth.set_current_user(admin)
    store.update("feishu", {"verification_token": "sec-vt", "kb_id": kb_a,
                            "webhook": "https://example.com/hook"})
    payload = {
        "schema": "2.0",
        "header": {"event_id": "sec-ev-1", "event_type": "im.message.receive_v1", "token": "sec-vt"},
        "event": {"sender": {"sender_id": {"open_id": "ou-stranger"}},
                  "message": {"chat_id": "oc", "content": json.dumps({"text": "保修"})}},
    }
    body = json.dumps(payload).encode()
    original_send = chatops.send
    calls: list[str] = []
    chatops.send = lambda *a, **k: calls.append(a[1] if len(a) > 1 else "") or {"sent": True}
    try:
        result = chatops.handle("feishu", {}, {}, body)
        reply = calls[-1] if calls else ""
        check("未映射发送者按访客处理", "无权" in reply or "no_access" in str(result),
              f"{reply[:80]} {str(result.get('body'))[:80]}")
        # 映射成 alice（已被撤权），仍读不到
        store.update("feishu", {"user_map": {"ou-stranger": alice.username}})
        calls.clear()
        payload["header"]["event_id"] = "sec-ev-2"
        chatops.handle("feishu", {}, {}, json.dumps(payload).encode())
        reply2 = calls[-1] if calls else ""
        check("映射用户被撤权后仍拦住", "无权" in reply2, reply2[:80])
    finally:
        chatops.send = original_send

    print("\n[6. 并发不串库]")
    auth.set_current_user(admin)
    # 给 admin 两个库都授权（admin 本来就全库），用请求级绑定并发写
    doc_x = _make_doc("x.md", "线程甲的专属内容 alphaunique\n")
    doc_y = _make_doc("y.md", "线程乙的专属内容 betaunique\n")
    errors: list[str] = []

    def writer(kb_id: str, path: str) -> None:
        try:
            token = kb.bind_request_kb(kb_id)
            try:
                ingest_path(path, kb_id=kb_id)
                # 立刻读回：命中数应来自本库
                from src.ingest import list_documents
                names = {d["name"] for d in list_documents(kb_id)}
                if Path(path).name not in names:
                    errors.append(f"{kb_id} 登记缺失 {names}")
            finally:
                kb.reset_request_kb(token)
        except Exception as exc:
            errors.append(f"{kb_id}: {type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=writer, args=(kb_a, doc_x)),
               threading.Thread(target=writer, args=(kb_b, doc_y))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check("并发写不同库无串库/报错", not errors, str(errors)[:160])

    # 请求级绑定结束干净：线程结束后主线程的绑定未被污染
    check("请求级绑定不泄漏到主线程", kb.request_kb_id() == "", kb.request_kb_id())

    print("\n[7. 备份恢复清缓存]")
    c1 = vector_store.get_client()
    token = kb.bind_request_kb(kb_a)
    vector_store.get_collection(kb_id=kb_a)  # 触发句柄缓存
    kb.reset_request_kb(token)
    check("恢复前有集合缓存", bool(vector_store._collections))
    cleared = vector_store.drop_all_cache()
    check("drop_all_cache 清空集合句柄", cleared >= 1 and not vector_store._collections,
          f"cleared={cleared}")
    check("drop_all_cache 释放客户端", vector_store._client is None)
    # backup.restore 里调用的是 drop_all_cache（无参可调用）
    check("backup 恢复走无参清缓存", "drop_all_cache()" in Path(
        ROOT, "src", "backup.py").read_text(encoding="utf-8"))

    print("\n[8. 本机保持登录]")
    user, token = auth.login("admin", "admin123", ip="remember")
    auth.save_remembered_session(token, user.username)
    raw = auth.REMEMBER_FILE.read_text(encoding="utf-8")
    check("只保存令牌不保存密码", token in raw and "admin123" not in raw, raw[:120])
    check("令牌文件权限最小化",
          os.name != "posix" or (auth.REMEMBER_FILE.stat().st_mode & 0o077) == 0)
    saved = auth.load_remembered_session()
    check("重新打开能读回令牌与用户名",
          saved.get("token") == token and saved.get("username") == user.username)
    check("持久化令牌可解析为本人",
          (auth.resolve_session(token) or auth.SYSTEM).username == user.username)

    # 自动恢复要顺延有效期，否则每 SESSION_DAYS 又要重新输密码
    digest = auth._token_digest(token)
    db.execute("UPDATE sessions SET expires_at = ? WHERE token = ?",
               (int(time.time()) + 60, digest))
    auth.resolve_session(token, renew=True)
    renewed = int(db.scalar("SELECT expires_at FROM sessions WHERE token = ?",
                            (digest,), 0) or 0)
    check("自动登录顺延会话有效期",
          renewed > int(time.time()) + (SESSION_DAYS - 1) * 86400, str(renewed))

    auth.clear_remembered_session(keep_username=True)
    left = auth.load_remembered_session()
    check("取消保持登录只留用户名",
          left.get("username") == user.username and not left.get("token"), str(left))
    auth.save_remembered_session("expired-token", user.username)
    check("失效令牌解析失败", auth.resolve_session("expired-token") is None)
    auth.clear_remembered_session()
    check("退出后本机令牌文件删除", not auth.REMEMBER_FILE.exists())

    app_src = Path(ROOT, "app.py").read_text(encoding="utf-8")
    check("登录页提供保持登录选项", "在此设备保持登录" in app_src)
    check("启动门自动恢复并续期", "resolve_session(token, renew=True)" in app_src)
    check("退出登录清除本地令牌", "auth.clear_remembered_session()" in app_src)

    print(f"\n通过 {passed} 项，失败 {failed} 项")
    return None if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
