"""联合检索的 HTTP 接口测试：跨库召回 / Key scope 越权拦截 / 单库行为不变。

    .venv/Scripts/python.exe tests/test_union_api.py
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _support import free_port  # noqa: E402

PORT = free_port()  # 动态端口：避免与本机残留进程/CI 矩阵抢固定端口
BASE = f"http://127.0.0.1:{PORT}"
TMP = tempfile.mkdtemp(prefix="myrag-unionapi-")
os.environ["MYRAG_DATA_DIR"] = TMP
os.environ["AUTH_ENABLED"] = "true"
os.environ["ADMIN_PASSWORD"] = "admin123"
os.environ["JOBS_ENABLED"] = "false"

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


def wait_port(timeout: float = 60) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", PORT), timeout=1):
                return True
        except OSError:
            time.sleep(0.5)
    return False


def prepare_data() -> tuple[str, str]:
    from src import auth, kb
    from src.ingest import ingest_path

    auth.set_current_user(auth.SYSTEM)
    ids = []
    for name, fname, body in (
        ("接口A-产品", "a.txt", "产品规格\n\nSC-55 分辨率为 3840×2160，支持壁挂安装。\n"),
        ("接口B-售后", "b.txt", "售后政策\n\nSC-55 整机保修两年，屏幕面板保修三年。\n"),
    ):
        created = kb.create_knowledge_base(name)
        kb.set_active_kb(created["id"])
        path = Path(TMP) / fname
        path.write_text(body, encoding="utf-8")
        ingest_path(str(path))
        ids.append(created["id"])
    return ids[0], ids[1]


def main() -> int:
    kb_a, kb_b = prepare_data()

    env = dict(os.environ)
    proc = subprocess.Popen(
        [sys.executable, "api.py", "--port", str(PORT)],
        cwd=ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        if not wait_port():
            print("服务未启动")
            return 1

        status, payload = call(
            "POST", "/auth/login", {"username": "admin", "password": "admin123"}
        )
        check("管理员登录", status == 200, str(payload)[:80])
        admin = payload.get("token", "")

        print("[1] 单库检索（行为不变）")
        status, payload = call(
            "POST",
            "/search",
            {"question": "SC-55 规格与保修"},
            admin,
            headers={"X-KB-Id": kb_a},
        )
        check("单库检索 200", status == 200, str(payload)[:100])
        hits = payload.get("hits") or []
        check("单库有命中", len(hits) > 0, str(len(hits)))
        check(
            "单库结果不越界",
            all(h.get("kb_id") == kb_a for h in hits),
            str({h.get("kb_id") for h in hits}),
        )

        print("[2] 联合检索")
        status, payload = call(
            "POST",
            "/search",
            {"question": "SC-55 规格与保修", "kb_ids": [kb_a, kb_b]},
            admin,
            headers={"X-KB-Id": kb_a},
        )
        check("联合检索 200", status == 200, str(payload)[:100])
        hits = payload.get("hits") or []
        check("联合有命中", len(hits) > 0, str(len(hits)))
        owners = {h.get("kb_id") for h in hits}
        check("两个库都被召回", owners == {kb_a, kb_b}, str(owners))
        check(
            "响应回显联合范围",
            sorted(payload.get("knowledge_bases") or []) == sorted([kb_a, kb_b]),
            str(payload.get("knowledge_bases")),
        )

        print("[3] Key scope 越权拦截")
        status, payload = call(
            "POST",
            "/api_keys",
            {"name": "只授权A库", "scopes": [kb_a]},
            admin,
        )
        check("创建受限 Key", status == 201, str(payload)[:100])
        limited = payload.get("plaintext", "")

        status, payload = call(
            "POST",
            "/search",
            {"question": "SC-55 规格与保修", "kb_ids": [kb_a, kb_b]},
            limited,
            headers={"X-KB-Id": kb_a},
        )
        check("Key 未授权的库参与联合检索被拒", status == 403, f"{status} {str(payload)[:100]}")

        status, payload = call(
            "POST",
            "/search",
            {"question": "SC-55 规格与保修", "kb_ids": [kb_a]},
            limited,
            headers={"X-KB-Id": kb_a},
        )
        check("Key 授权范围内单库可用", status == 200, f"{status} {str(payload)[:80]}")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()

    print(f"\n通过 {passed} 项，失败 {failed} 项")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
