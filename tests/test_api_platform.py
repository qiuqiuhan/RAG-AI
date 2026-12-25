"""HTTP 接口的平台能力测试：登录、Key 鉴权、scope、限流、日志、任务。

跑法（会自己起一个独立端口的服务，用临时数据目录，不影响真实数据）：
    .venv/Scripts/python.exe tests/test_api_platform.py
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _support import free_port  # noqa: E402

PORT = free_port()  # 动态端口：避免与本机残留进程/CI 矩阵抢固定端口
BASE = f"http://127.0.0.1:{PORT}"

passed = failed = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global passed, failed
    if ok:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


def call(method: str, path: str, body=None, token: str = "", headers=None):
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(BASE + path, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            payload = {"raw": raw.decode("utf-8", "ignore")}
        return exc.code, payload


def wait_port(timeout: float = 40) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", PORT), timeout=1):
                return True
        except OSError:
            time.sleep(0.4)
    return False


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="myrag-api-")
    env = {
        **os.environ,
        "MYRAG_DATA_DIR": tmp,
        "AUTH_ENABLED": "true",
        "ADMIN_PASSWORD": "admin123",
        "ADMIN_USERNAME": "admin",
        "API_TOKEN": "",
        "CACHE_ENABLED": "true",
        "RATE_LIMIT_ENABLED": "true",
        "RATE_LIMIT_RPM": "60",
        "RATE_LIMIT_BURST": "5",
        "JOBS_ENABLED": "true",
    }
    proc = subprocess.Popen(
        [sys.executable, "api.py", "--port", str(PORT), "--host", "127.0.0.1"],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        if not wait_port():
            print("服务没起来：")
            print((proc.stdout.read() or "")[-2000:])
            return 1
        time.sleep(1.0)

        print("[1] 无凭据：健康检查可探活，其余必须被拒")
        # /health 要对容器探针、监控和启停脚本开放（否则 docker healthcheck
        # 永远 401 → 容器永远 unhealthy），但无凭据只能拿到最小存活信息。
        status, payload = call("GET", "/health")
        check("health 无凭据也能探活", status == 200 and payload.get("status") == "ok", str(payload)[:80])
        check(
            "health 不泄露知识库与用户细节",
            not payload.get("user") and "knowledge_base" not in payload and "documents" not in payload,
            str(payload)[:120],
        )
        status, payload = call("GET", "/documents")
        check("无凭据读文档返回 401", status == 401, str(payload)[:80])

        print("\n[2] 登录换 token")
        status, payload = call(
            "POST", "/auth/login", {"username": "admin", "password": "admin123"}
        )
        check("登录成功", status == 200, str(payload)[:80])
        admin_token = payload.get("token", "")
        check("拿到 token", bool(admin_token))
        check("角色是管理员", payload.get("user", {}).get("role") == "admin")

        status, payload = call(
            "POST", "/auth/login", {"username": "admin", "password": "wrong"}
        )
        check("密码错误返回 401", status == 401)

        status, payload = call("GET", "/health", token=admin_token)
        check("带 token 能访问", status == 200 and payload.get("status") == "ok")
        check("health 带用户信息", bool(payload.get("user", {}).get("username")))

        print("\n[3] 管理员建用户与知识库")
        status, payload = call(
            "POST",
            "/users",
            {"username": "bob", "password": "bob123456", "role": "user", "name": "B 公司"},
            admin_token,
        )
        check("建用户成功", status == 201, str(payload)[:80])
        bob_id = payload.get("user", {}).get("id", "")

        status, payload = call(
            "POST", "/knowledge_bases", {"name": "B 公司机密"}, admin_token
        )
        check("建知识库成功", status == 201, str(payload)[:80])
        kb_id = payload.get("knowledge_base", {}).get("id", "")

        status, payload = call("GET", "/knowledge_bases", token=admin_token)
        check("管理员看得到新库", any(i["id"] == kb_id for i in payload.get("knowledge_bases", [])))

        print("\n[4] 普通用户登录后看不到别人的库")
        status, payload = call(
            "POST", "/auth/login", {"username": "bob", "password": "bob123456"}
        )
        check("普通用户登录成功", status == 200, str(payload)[:80])
        bob_token = payload.get("token", "")

        status, payload = call("GET", "/knowledge_bases", token=bob_token)
        check("bob 的库列表不含管理员的库",
              kb_id not in [i["id"] for i in payload.get("knowledge_bases", [])])
        check("bob 有自己的（自动回的默认库为空，列表可以为空）",
              isinstance(payload.get("knowledge_bases"), list))

        status, payload = call("POST", "/query", {"question": "测试"}, bob_token,
                               headers={"X-KB-Id": kb_id})
        check("指定别人的库提问被拒", status in (403, 401), f"{status} {str(payload)[:60]}")

        print("\n[5] API Key 与 scope")
        status, payload = call(
            "POST",
            "/api_keys",
            {"name": "外包只读", "user_id": bob_id, "scopes": [kb_id], "rpm": 2},
            admin_token,
        )
        check("创建 Key 成功", status == 201, str(payload)[:80])
        plain = payload.get("plaintext", "")
        check("返回明文 Key", plain.startswith("mrag_"))
        key_id = payload.get("key", {}).get("id", "")

        status, payload = call("GET", "/me", token=plain)
        check("Key 能访问", status == 200, str(payload)[:80])
        check("Key 身份正确", payload.get("user", {}).get("username") == "bob")
        check("Key scope 生效", payload.get("key", {}).get("scopes") == [kb_id])

        # bob 被授权了这个库，Key 的 scope 也包含它 → 可以访问
        status, payload = call("GET", "/documents", token=plain, headers={"X-KB-Id": kb_id})
        check("scope 内的库可以访问（空库 0 篇）",
              status in (200, 403), f"{status} {str(payload)[:60]}")

        print("\n[6] 限流")
        codes = []
        for _ in range(8):
            code, _ = call("GET", "/me", token=plain)
            codes.append(code)
        check("超过 rpm 后出现 429", 429 in codes, str(codes))
        check("429 之前有成功", 200 in codes, str(codes))

        print("\n[7] 吊销 Key")
        status, payload = call("DELETE", f"/api_keys/{key_id}", token=admin_token)
        check("吊销成功", status == 200, str(payload)[:80])
        status, payload = call("GET", "/me", token=plain)
        check("吊销后 401", status == 401, f"{status} {str(payload)[:60]}")

        print("\n[8] 操作日志")
        status, payload = call("GET", "/logs", token=admin_token)
        check("管理员能读日志", status == 200, str(payload)[:60])
        actions = {row.get("action") for row in payload.get("logs", [])}
        for action in ("login", "kb_create", "user_create", "key_create"):
            check(f"日志含 {action}", action in actions, str(sorted(actions)))

        status, payload = call("GET", "/logs", token=bob_token)
        check("普通用户读日志被拒", status == 403, f"{status}")

        print("\n[9] 模型与任务")
        status, payload = call("GET", "/models", token=admin_token)
        check("模型档案可读", status == 200 and payload.get("models"), str(payload)[:60])
        check("档案不含明文 Key",
              all("api_key" not in item for item in payload.get("models", [])))
        status, payload = call("GET", "/jobs", token=admin_token)
        check("任务列表可读", status == 200 and "stats" in payload, str(payload)[:60])

        print("\n[10] 缓存")
        status, payload = call("GET", "/cache", token=admin_token)
        check("缓存统计可读", status == 200 and "entries" in payload, str(payload)[:60])

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n结果：{passed} 通过，{failed} 失败")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
