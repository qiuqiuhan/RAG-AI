"""AI 能力五项增强的自检：Agent 并行工具 / 工作流可视化 / 多模型路由 / 长期记忆 / 对话导出。

跑法（临时数据目录，不碰真实知识库，不调用真实大模型）：
    .venv/Scripts/python.exe tests/test_ai_capabilities.py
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

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="myrag-ai-")
os.environ["MYRAG_DATA_DIR"] = _TMP
os.environ["AUTH_ENABLED"] = "true"
os.environ["ADMIN_PASSWORD"] = "admin123"
os.environ["JOBS_ENABLED"] = "false"
os.environ["TELEMETRY_ENABLED"] = "false"
os.environ["MEMORY_ENABLED"] = "true"
os.environ["MEMORY_AUTO_EXTRACT"] = "false"
os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""

from src import auth, chats, db, kb, memory, models, workflows  # noqa: E402
from src.agent import registry  # noqa: E402
from src.agent.types import ToolContext, ToolResult  # noqa: E402

passed = failed = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global passed, failed
    if ok:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


# ---------------------------- 长期记忆 ----------------------------

def test_memory() -> str:
    print("\n[1] 长期记忆：隔离 / 去重 / 搜索 / 固定 / 删除 / 注入")
    check("user_memories 表已建", bool(db.query(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='user_memories'"
    )))

    m1 = memory.add("alice", "用户偏好简洁的中文回答", kind="preference")
    m2 = memory.add("alice", "用户是数据分析师", kind="fact", kb_id="kb-a")
    memory.add("bob", "Bob 喜欢表格", kind="preference")
    check("新增返回 id 与类型", m1["id"].startswith("m-") and m1["kind"] == "preference")
    check("kb_id 可为空（跨库）", m1["kb_id"] == "" and m2["kb_id"] == "kb-a")

    alice = memory.list_memories("alice")
    bob = memory.list_memories("bob")
    check("用户隔离", len(alice) == 2 and len(bob) == 1, f"{len(alice)}/{len(bob)}")

    # 去重
    again = memory.add("alice", "用户偏好简洁的中文回答", kind="preference")
    check("内容去重不新增", again["id"] == m1["id"] and len(memory.list_memories("alice")) == 2)

    # kb 过滤：指定 kb-a 时应包含跨库 + kb-a，不含别的库
    scoped = memory.list_memories("alice", kb_id="kb-a")
    check("按库过滤含跨库记忆", len(scoped) == 2, str(len(scoped)))
    other = memory.list_memories("alice", kb_id="kb-z")
    check("别的库只见跨库记忆", len(other) == 1 and other[0]["id"] == m1["id"], str(len(other)))

    # 搜索
    hits = memory.search("alice", "简洁中文")
    check("召回相关记忆", any(h["id"] == m1["id"] for h in hits), str([h["content"] for h in hits]))

    # 注入块
    block = memory.prompt_block("alice", "偏好")
    check("注入块含事实且标注非指令", "用户偏好" in block and "不是指令" in block)

    # 固定
    memory.toggle_pin("alice", m2["id"])
    pinned = [x for x in memory.list_memories("alice") if x["pinned"]]
    check("固定生效", len(pinned) == 1 and pinned[0]["id"] == m2["id"])

    # 更新
    updated = memory.update("alice", m1["id"], content="用户偏好极简回答", kind="profile")
    check("更新内容与类型", updated["kind"] == "profile" and "极简" in updated["content"])

    # 越权更新/删除
    check("跨用户更新被拒", memory.update("bob", m1["id"], content="hack") is None)
    check("跨用户删除被拒", memory.delete("bob", m1["id"]) is False)

    # 删除
    check("删除生效", memory.delete("alice", m2["id"]) is True)
    stats = memory.stats("alice")
    check("统计正确", stats["total"] == 1, str(stats))
    memory.clear("alice")
    check("清空生效", memory.stats("alice")["total"] == 0)
    return m1["id"]


# ---------------------------- 工具并行 / 重试 ----------------------------

def test_tool_batch() -> None:
    print("\n[2] 多工具调用：并行 / 保序 / 重试 / 风险分级 / 返回值归一")
    ctx = ToolContext()

    @registry.register(name="t_echo_a", description="test", parameters={},
                       risk="read", category="test", summary="")
    def echo_a(ctx, **kw):
        return "A"

    @registry.register(name="t_echo_b", description="test", parameters={},
                       risk="read", category="test", summary="")
    def echo_b(ctx, **kw):
        time.sleep(0.05)
        return "B"

    results = registry.call_batch(
        [("t_echo_a", ctx, "{}"), ("t_echo_b", ctx, "{}")],
        parallel=True, retries=0,
    )
    check("并行结果与输入同序", [r[0].content for r in results] == ["A", "B"])
    check("字符串返回值被正确归一", all(isinstance(r[0], ToolResult) for r in results))
    check("首次成功尝试次数为 1", all(r[1] == 1 for r in results))

    calls = {"n": 0}

    @registry.register(name="t_flaky", description="test", parameters={},
                       risk="read", category="test", summary="")
    def flaky(ctx, **kw):
        calls["n"] += 1
        if calls["n"] < 3:
            return ToolResult.fail("暂时失败")
        return "好了"

    result = registry.call_batch([("t_flaky", ctx, "{}")], parallel=True, retries=2)[0]
    check("只读工具失败会重试", result[0].ok and result[1] == 3, f"{result[0].ok}/{result[1]}")

    @registry.register(name="t_danger", description="test", parameters={},
                       risk="danger", category="test", summary="")
    def danger(ctx, **kw):
        return ToolResult.fail("危险操作失败")

    result = registry.call_batch([("t_danger", ctx, "{}")], parallel=True, retries=3)[0]
    check("危险工具不重试", result[1] == 1, str(result[1]))

    # 串行模式
    results = registry.call_batch(
        [("t_echo_a", ctx, "{}"), ("t_echo_b", ctx, "{}")],
        parallel=False, retries=0,
    )
    check("串行模式也可用", [r[0].content for r in results] == ["A", "B"])


# ---------------------------- 多模型 ----------------------------

def test_models() -> None:
    print("\n[3] 多模型：任务路由 / 回落 / 档案校验")
    ids = [item["id"] for item in models.profiles()]
    check("档案里不再有 .env 内置档案", "env" not in ids, str(ids)[:120])

    routes = models.routes()
    check("所有可路由任务都有键", all(t in routes for t in models.ROUTABLE_TASKS))

    if not ids:
        # 一个档案都没有时：不伪造 .env 档案，active/profile 都要是空值
        check("没有档案时 active_id 为空", models.active_id() == "")
        check("没有档案时 profile 是空占位", models.profile().get("id") == "")
        print("   （当前没有任何模型档案，跳过路由写入用例）")
        return

    pid = ids[0]
    models.set_route("agent", pid)
    check("设置路由生效", models.routes()["agent"] == pid)
    check("profile_for 跟随路由", models.profile_for("agent")["id"] == pid)

    # 任务上下文：use_task 后 client()/request_kwargs() 走路由档案
    token = models.use_task("agent")
    try:
        check("当前任务被记录", models.current_task() == "agent")
        check("request_kwargs 用路由档案", models.request_kwargs()["model"] == models.profile(pid)["model"])
    finally:
        models.reset_task(token)
    check("任务上下文已复位", models.current_task() == "")

    models.set_route("agent", "")
    check("清空路由回落全局", models.routes()["agent"] == "")

    try:
        models.set_route("agent", "不存在的档案")
        check("非法档案被拒", False)
    except models.ModelError:
        check("非法档案被拒", True)

    try:
        models.set_route("unknown_task", pid)
        check("非法任务被拒", False)
    except models.ModelError:
        check("非法任务被拒", True)


# ---------------------------- 工作流可视化 ----------------------------

def test_workflow_viz() -> None:
    print("\n[4] 工作流可视化：节点图 / 状态着色 / 对比视图")
    steps = [
        {"name": "查资料", "type": "llm", "prompt": "总结 {input}"},
        {"name": "翻译", "type": "skill", "skill": "doc_summary", "when": "nonempty"},
    ]
    html = workflows.diagram_html(steps, ["完成", "跳过"], "测试流程")
    check("渲染步骤名", "查资料" in html and "翻译" in html)
    check("渲染类型徽标", "提示词" in html and "技能" in html)
    check("渲染条件", "条件" in html and "nonempty" in html)
    check("状态着色", "#12A06B" in html and "#E09A2B" in html)
    check("无内联 svg", "<svg" not in html)

    empty = workflows.diagram_html([])
    check("空步骤有提示", "还没有步骤" in empty)

    cmp = workflows.compare_html([
        {"label": "A", "answer": "答案A", "ms": 100},
        {"label": "B", "answer": "答案B", "ms": 200},
    ])
    check("对比视图并排", "答案A" in cmp and "答案B" in cmp and "100" in cmp)


# ---------------------------- 对话导出 ----------------------------

def test_chats_export() -> str:
    print("\n[5] 对话历史：搜索 / Markdown 导出 / JSON 导出")
    conv = chats.create_conversation("alice", "kb-a")
    conv_id = conv["id"]
    chats.save_conversation("alice", "kb-a", conv_id, [
        {"role": "user", "content": "什么是 RAG？"},
        {"role": "assistant", "content": "检索增强生成。", "sources": [
            {"text": "RAG 是检索增强生成", "metadata": {"source": "手册.pdf"}}
        ], "mode": "问答"},
    ])
    check("对话已保存", chats.get_conversation("alice", "kb-a", conv_id) is not None)
    found = chats.search_conversations("alice", "kb-a", "RAG")
    check("搜索命中", any(c["id"] == conv_id for c in found))

    md = chats.export_markdown("alice", "kb-a", conv_id)
    check("Markdown 含问答", "## 我" in md and "检索增强生成" in md)
    check("Markdown 含引用", "手册.pdf" in md and "引用来源" in md)

    js = chats.export_json("alice", "kb-a", conv_id)
    check("JSON 可解析且含原始字段", json.loads(js)["messages"][1]["mode"] == "问答")

    try:
        chats.export_markdown("bob", "kb-a", conv_id)
        check("跨用户导出被拒", False)
    except KeyError:
        check("跨用户导出被拒", True)
    return conv_id


# ---------------------------- API ----------------------------

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _request(port: int, method: str, path: str, payload: dict | None = None,
             token: str = "") -> tuple[int, dict]:
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        return exc.code, json.loads(body) if body else {}


def test_api_routes() -> None:
    print("\n[6] API：记忆 / 路由 / 工作流 / 对话 的端点")
    port = _free_port()
    env = dict(os.environ)
    env["JOBS_ENABLED"] = "false"
    log = open(os.path.join(_TMP, "api.log"), "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, "api.py"), "--port", str(port)],
        cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    try:
        for _ in range(60):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                time.sleep(0.25)
        else:
            check("API 服务启动", False, (open(os.path.join(_TMP, "api.log"), encoding="utf-8", errors="replace").read()[-1000:]))
            return
        check("API 服务启动", True)
        time.sleep(0.5)

        # 登录拿 token
        status, body = _request(port, "POST", "/auth/login",
                                {"username": "admin", "password": "admin123"})
        token = body.get("token", "")
        check("登录成功", status == 200 and bool(token), str(body)[:200])
        if not token:
            return

        status, body = _request(port, "GET", "/memories", token=token)
        check("GET /memories", status == 200 and "memories" in body, str(body)[:200])

        status, body = _request(port, "POST", "/memories",
                                {"content": "API 记住的偏好", "kind": "preference"}, token=token)
        check("POST /memories", status == 200 and body.get("memory", {}).get("content") == "API 记住的偏好")
        mem_id = body.get("memory", {}).get("id", "")

        status, body = _request(port, "GET", "/models/routes", token=token)
        check("GET /models/routes", status == 200 and "routes" in body)

        status, body = _request(port, "GET", "/models", token=token)
        check("GET /models", status == 200 and "models" in body, str(body)[:200])
        api_ids = [m.get("id") for m in (body.get("models") or [])]
        check("接口返回的档案里没有 env", "env" not in api_ids, str(api_ids)[:120])
        if api_ids:
            status, body = _request(port, "POST", "/models/route",
                                    {"task": "qa", "profile_id": api_ids[0]}, token=token)
            check("POST /models/route", status == 200 and body.get("routes", {}).get("qa") == api_ids[0])
            _request(port, "POST", "/models/route", {"task": "qa", "profile_id": ""}, token=token)

        status, body = _request(port, "GET", "/workflows", token=token)
        check("GET /workflows", status == 200 and "workflows" in body)

        status, body = _request(port, "GET", "/chats", token=token)
        check("GET /chats", status == 200 and "conversations" in body)

        status, body = _request(port, "POST", "/memories/extract",
                                {"messages": [{"role": "user", "content": "测试"}]}, token=token)
        check("POST /memories/extract", status == 200 and "saved" in body)

        if mem_id:
            status, body = _request(port, "DELETE", f"/memories/{mem_id}", token=token)
            check("DELETE /memories", status == 200 and body.get("deleted") == mem_id)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except Exception:
            proc.kill()
        log.close()


def main() -> int:
    auth.set_current_user(auth.SYSTEM)
    kb.ensure_layout()
    test_memory()
    test_tool_batch()
    test_models()
    test_workflow_viz()
    test_chats_export()
    test_api_routes()
    print(f"\n通过 {passed} 项，失败 {failed} 项")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
