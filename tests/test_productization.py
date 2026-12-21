"""产品化五项能力的自检：用户角色 / API Key / API 调用统计 / 用户使用量 / 系统日志。

覆盖：
- HTTP 调用流水（归一化 / 记录 / 聚合 / 跳过 health / prune / status 分布）
- 用户使用量聚合（按用户 / 配额增删 / 状态 / 软硬限制 / admin 豁免）
- 功能级 RBAC（默认映射 / 角色能力覆盖 / has 判定 / 恢复默认 / fail-closed）
- 系统日志查看（轮转历史 / 级别筛选 / 关键字搜索 / 级别统计）
- API Key 生命周期（过期 / 续期 / 轮转 / 按 Key 用量）
- HTTP API 路由（鉴权隔离 / 管理员守卫 / 实际落一条流水）

跑法（临时数据目录，不碰真实库）：
    .venv/Scripts/python.exe tests/test_productization.py
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="myrag-prod-")
os.environ["MYRAG_DATA_DIR"] = _TMP
os.environ["AUTH_ENABLED"] = "true"
os.environ["ADMIN_PASSWORD"] = "admin123"
os.environ["JOBS_ENABLED"] = "false"
os.environ["TELEMETRY_ENABLED"] = "true"
os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""

from src import api_keys, api_usage, auth, db, kb, log_viewer, logging_setup, rbac, usage  # noqa: E402

passed = failed = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global passed, failed
    if ok:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_port(port: int, proc) -> bool:
    for _ in range(60):
        if proc.poll() is not None:
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                return True
        except OSError:
            time.sleep(0.2)
    return False


def _request(port, path, token="", method="GET"):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


# ---------------------------- HTTP 调用统计 ----------------------------

def test_api_usage():
    print("\n[HTTP 调用统计]")
    admin = auth.SYSTEM
    api_usage.clear()
    api_usage.record("POST", "/query", 200, 120, user=admin, key={"id": "k-alice"})
    api_usage.record("GET", "/documents/abc123", 404, 15, user=admin)
    api_usage.record("GET", "/health", 200, 2, user=admin)  # 应被跳过
    api_usage.record("POST", "/agent", 500, 3000, user=admin, key={"id": "k-bob"})

    stats = api_usage.stats(hours=1)
    check("流水总量（跳过 health）", stats["total"] == 3, str(stats["total"]))
    check("错误计数", stats["errors"] == 2, str(stats["errors"]))
    check("错误率", abs(stats["error_rate"] - 2 / 3) < 0.01, str(stats["error_rate"]))
    check("P95 延迟落在大值", stats["p95_ms"] >= 3000, str(stats["p95_ms"]))
    check("endpoint 归一化", "/documents/{id}" in stats["by_endpoint"], str(stats["by_endpoint"]))
    check("按 Key 聚合", set(stats["by_key"]) >= {"k-alice", "k-bob"}, str(stats["by_key"]))
    check("状态码分桶", "500" in stats["by_status"] and "400" in stats["by_status"], str(stats["by_status"]))
    check("按用户聚合", stats["by_user"].get("本机", {}).get("calls", 0) >= 1, str(stats["by_user"]))
    rows = api_usage.recent(10)
    check("最近流水倒序", rows[0]["endpoint"] == "/agent", rows[0]["endpoint"])
    check("normalize 带 query", api_usage.normalize("/chats/xyz/export?format=json") == "/chats/{id}/export")
    check("normalize 根路径", api_usage.normalize("/") == "/")
    check("skipped health", api_usage.skipped("/health"))
    check("prune 30 天不误删", api_usage.prune(30) == 0)


# ---------------------------- 用户使用量 / 配额 ----------------------------

def test_usage_quota():
    print("\n[用户使用量与配额]")
    auth.create_user("alice", "pw123456", "user", "Alice")
    auth.create_user("bob", "pw123456", "guest", "Bob")
    alice = auth.find_user("alice")

    # 造一点 llm 流水（usage 从 telemetry 读，这里直接落文件）
    from src import telemetry
    telemetry.record("query", "deepseek-flash", 100, 50, 1200,
                     user_id="alice", username="Alice", kb_id="kb-test")

    by = usage.by_user("month")
    check("按用户聚合含 alice", any(r["user_id"] == "alice" for r in by), str([r["user_id"] for r in by]))
    alice_row = next((r for r in by if r["user_id"] == "alice"), {})
    check("token 聚合", alice_row.get("tokens", 0) >= 150, str(alice_row))
    check("单用户过滤", all(r["user_id"] == "alice" for r in usage.by_user("month", user_id="alice")))
    overview = usage.overview("month")
    check("overview 维度齐全",
          {"users", "api_requests", "tokens", "cost", "warnings", "enforced"} <= set(overview))
    check("user_total", usage.user_total("alice")["tokens"] >= 150)

    # 配额 CRUD
    usage.set_quota("alice", requests_limit=5, tokens_limit=100, cost_limit=1.5, enabled=True)
    q = usage.get_quota("alice")
    check("配额写入", q["requests_limit"] == 5 and q["tokens_limit"] == 100, str(q))
    st = usage.quota_status("alice", "month")
    check("配额状态三个维度", len(st["checks"]) == 3, str(st["checks"]))
    check("token 超限检测", any(c["name"] == "tokens" and c["exceeded"] for c in st["checks"]), str(st["checks"]))
    check("软限制默认放行", usage.check_quota("alice") == "")
    check("admin 豁免", usage.check_quota(auth.SYSTEM.id) == "")
    check("配额列表", any(r["user_id"] == "alice" for r in usage.list_quotas()))
    usage.delete_quota("alice")
    check("配额删除", usage.get_quota("alice")["requests_limit"] == 0)


# ---------------------------- 功能级 RBAC ----------------------------

def test_rbac():
    print("\n[功能级 RBAC]")
    admin = auth.find_user("admin") or auth.SYSTEM
    alice = auth.find_user("alice")
    bob = auth.find_user("bob")

    check("默认角色三种", set(rbac.all_role_caps()) == {"admin", "user", "guest"})
    check("admin 全能力", rbac.has(admin, "admin_users") and rbac.has(admin, "query"))
    check("guest 不能管理", not rbac.has(bob, "admin_users"))
    check("guest 可问答", rbac.has(bob, "query"))
    check("user 可 Agent", rbac.has(alice, "agent"))
    check("user 不能改用户", not rbac.has(alice, "admin_users"))
    check("未知能力拒绝", not rbac.has(admin, "no_such_cap"))
    check("None 用户回落 SYSTEM", rbac.has(None, "admin_users"))

    rbac.set_role_caps("guest", ["query", "memory"])
    check("角色能力覆盖生效", rbac.has(bob, "memory") and not rbac.has(bob, "search"))
    rbac.reset()
    check("恢复默认", rbac.has(bob, "search") and not rbac.has(bob, "memory"))
    check("summary 结构", {"enabled", "caps", "roles"} <= set(rbac.summary()))

    try:
        rbac.set_role_caps("unknown", [])
        check("未知角色拒绝", False)
    except ValueError:
        check("未知角色拒绝", True)


# ---------------------------- 系统日志查看 ----------------------------

def test_log_viewer():
    print("\n[系统日志查看]")
    setup = logging_setup.setup(console=False)
    check("四类文件", set(log_viewer.files()) == {"app", "error", "query", "llm"})
    logger = logging_setup.get_logger("app")
    logger.info("PROD-TEST marker alpha")
    logger.error("PROD-TEST marker beta")

    lines = log_viewer.read("app", limit=100)
    check("能读回日志", len(lines) > 0, str(len(lines)))
    # 行数不足时不能静默跳过：要显式断言「有足够日志可比」。
    check("时间倒序样本充足", len(lines) >= 2, str(len(lines)))
    check("时间倒序", all(lines[i]["ts"] >= lines[i + 1]["ts"] for i in range(len(lines) - 1)))
    check("级别筛选 ERROR", all(r["level"] in ("ERROR", "CRITICAL", "") or r["rank"] >= 40 for r in log_viewer.read("app", level="ERROR", limit=50)))
    kw = log_viewer.read("app", keyword="marker beta", limit=20)
    check("关键字搜索", len(kw) >= 1 and "marker beta" in kw[0]["message"], str(kw[:1]))
    cross = log_viewer.search("PROD-TEST marker", limit=50)
    check("跨文件搜索", len(cross) >= 2, str(len(cross)))
    counts = log_viewer.level_summary("app")
    check("级别统计", counts.get("ERROR", 0) >= 1, str(counts))
    check("轮转文件列表含当前", log_viewer.files()["app"]["count"] >= 1)
    try:
        log_viewer.read("nonexistent")
        check("未知日志拒绝", False)
    except ValueError:
        check("未知日志拒绝", True)


# ---------------------------- API Key 生命周期 ---------------------------

def test_key_lifecycle():
    print("\n[API Key 生命周期]")
    alice = auth.find_user("alice")
    entry, plain = api_keys.create_key("prod", alice.id, expires_at="2099-01-01")
    check("创建带过期", entry["expires_at"] == "2099-01-01")
    check("明文格式", plain.startswith("mrag_k-"))

    old, _ = api_keys.create_key("expired", alice.id, expires_at="2000-01-01")
    check("过期检测", api_keys._expired(old))

    item, new_plain = api_keys.rotate(entry["id"], alice)
    check("轮转换 secret", new_plain != plain)
    check("轮转留 id", item["id"] == entry["id"])
    check("轮转时间写入", bool(item["rotated_at"]))
    # 旧 secret 校验失败
    try:
        api_keys.verify(plain)
        check("旧 Key 失效", False)
    except auth.AuthError:
        check("旧 Key 失效", True)
    # 新 secret 可校验（用轮转返回的明文）
    user, key = api_keys.verify(new_plain)
    check("新 Key 可用", user.id == alice.id and key["id"] == entry["id"])

    api_keys.extend_expiry(entry["id"], "")
    row = db.one("SELECT expires_at FROM api_keys WHERE id=?", (entry["id"],))
    check("续期清空过期", row["expires_at"] == "", str(row))

    api_usage.record("GET", "/query", 200, 40, user=alice, key={"id": entry["id"]})
    u = api_keys.usage_for_key(entry["id"])
    check("按 Key 用量", u["requests"] >= 1, str(u))
    check("按 Key 端点分布", "/query" in u["by_endpoint"], str(u["by_endpoint"]))


# ---------------------------- HTTP API 路由 ------------------------------

def test_api_routes():
    print("\n[HTTP API 路由]")
    port = _free_port()
    env_token = "prod-admin-token"
    env = os.environ.copy()
    env["MYRAG_DATA_DIR"] = _TMP
    env["PYTHONPATH"] = ROOT
    env["API_TOKEN"] = env_token
    proc = subprocess.Popen(
        [sys.executable, "api.py", "--port", str(port)],
        cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        check("API 服务启动", _wait_port(port, proc))
        # 管理员：共享 token 等同 admin
        status, body = _request(port, "/api_usage?hours=1", token=env_token)
        check("admin /api_usage 200", status == 200, f"{status} {body[:120]}")
        check("/api_usage 返回统计", '"total"' in body, body[:120])
        status, body = _request(port, "/system_logs?log=app&limit=20", token=env_token)
        check("admin /system_logs 200", status == 200, f"{status} {body[:120]}")
        check("日志返回行", '"lines"' in body, body[:120])
        status, body = _request(port, "/rbac", token=env_token)
        check("GET /rbac 200", status == 200, f"{status} {body[:120]}")
        check("rbac 返回角色", '"roles"' in body, body[:120])
        status, body = _request(port, "/usage?period=month", token=env_token)
        check("GET /usage 200", status == 200, f"{status} {body[:120]}")
        status, body = _request(port, "/usage/quota?user_id=alice", token=env_token)
        check("GET /usage/quota 200", status == 200, f"{status} {body[:120]}")

        # 普通用户的 API Key：管理类接口应 403，自己的 usage 可见
        alice = auth.find_user("alice")
        _, key_plain = api_keys.create_key("route-test", alice.id)
        status, body = _request(port, "/api_usage", token=key_plain)
        check("非管理员 /api_usage 403", status == 403, f"{status} {body[:120]}")
        status, body = _request(port, "/system_logs", token=key_plain)
        check("非管理员 /system_logs 403", status == 403, f"{status} {body[:120]}")

        # 验证请求流水真的落库了
        count = db.scalar("SELECT COUNT(*) AS n FROM api_call_logs WHERE endpoint='/api_usage'", (), 0)
        check("请求流水落库", int(count) >= 1, str(count))
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def main() -> int:
    auth.set_current_user(auth.SYSTEM)
    kb.ensure_layout()
    test_api_usage()
    test_usage_quota()
    test_rbac()
    test_log_viewer()
    test_key_lifecycle()
    test_api_routes()
    print(f"\n通过 {passed} 项，失败 {failed} 项")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
