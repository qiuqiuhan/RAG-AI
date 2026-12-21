"""测试 / 监控 / 部署层的自检：指标数学、数据层、缓存、任务、遥测。

和另外两组测试一样，跑在临时数据目录上，不碰真实知识库：

    .venv/Scripts/python.exe tests/test_platform_ops.py
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="myrag-ops-")
os.environ["MYRAG_DATA_DIR"] = _TMP
os.environ["AUTH_ENABLED"] = "true"
os.environ["ADMIN_PASSWORD"] = "admin123"
os.environ["CACHE_ENABLED"] = "true"
os.environ["JOBS_ENABLED"] = "false"
os.environ["TELEMETRY_ENABLED"] = "true"
os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""

from src import api_keys, auth, cache, db, evalkit, jobs, kb, oplog, telemetry  # noqa: E402

passed, failed = 0, 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed, failed
    if condition:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


def close(a, b, tol=1e-6) -> bool:
    return a is not None and abs(a - b) <= tol


def test_metrics() -> None:
    print("[1] 检索指标")
    flags = [False, True, False, True]
    # relevant 总数按 3 算：前 4 条里命中 2 条 → 2/3
    check("Recall@K", close(evalkit.recall_at_k(flags, 4, 3), 2 / 3))
    check("MRR 取第一个命中名次", close(evalkit.mrr(flags), 0.5))
    check("MRR 全不中", evalkit.mrr([False, False]) == 0.0)
    check("P@K", close(evalkit.precision_at_k(flags, 4), 0.5))
    check("Hit@1", evalkit.hit_rate_at_1(flags) == 0.0)

    # DCG = 1/log2(3) + 1/log2(5)；IDCG = 1 + 1/log2(3)
    import math

    expected = (1 / math.log2(3) + 1 / math.log2(5)) / (1 + 1 / math.log2(3))
    check("NDCG@K", close(evalkit.ndcg_at_k(flags, 4), expected, 1e-3))
    check("NDCG 相关结果全在前", close(evalkit.ndcg_at_k([True, True], 2), 1.0))

    print("[2] 答案指标")
    sources = [{"source": "手册.pdf"}, {"source": "无关.docx"}]
    sample = {"relevant_sources": ["手册.pdf"]}
    precision, hit = evalkit.citation_scores("结论是这样 [1]，那样 [2]。", sources, sample)
    check("引用准确率 1/2", close(precision, 0.5), str(precision))
    check("至少一条引用命中", hit is True)
    precision, hit = evalkit.citation_scores("没有任何引用", sources, sample)
    check("无引用时 precision 为 None", precision is None and hit is False)
    check("关键词覆盖", close(evalkit.keyword_coverage("支持 3840×2160", ["3840", "2160"]), 1.0))
    check("关键词缺失", close(evalkit.keyword_coverage("支持 1080P", ["3840"]), 0.0))
    check("拒答识别", evalkit.is_refusal("知识库中没有找到相关内容"))
    check("非拒答", not evalkit.is_refusal("分辨率是 3840×2160"))
    check("相似度完全一致", close(evalkit.similarity("支持 4K", "支持 4K"), 1.0))
    check("相似度为空参考", evalkit.similarity("任意", "") is None)
    check(
        "文件名匹配容忍路径",
        evalkit._source_matches("/data/手册.pdf", "手册.pdf"),
    )


def test_dataset() -> None:
    print("[3] 数据集")
    path = evalkit.ensure_demo_dataset()
    check("模板已生成", path.exists())
    samples = evalkit.load_dataset(path)
    check("模板可解析", len(samples) == len(evalkit.DATASET_TEMPLATE))

    mine = evalkit.save_dataset(
        evalkit.EVAL_RUN_DIR.parent / "datasets" / "unit.jsonl",
        [
            {
                "id": "a",
                "question": "设备分辨率？",
                "relevant_sources": ["规格.txt"],
                "must_contain": ["3840"],
                "reference_answer": "3840×2160",
            }
        ],
    )
    loaded = evalkit.load_dataset(mine)
    check("读写往返", loaded[0]["question"] == "设备分辨率？")
    check("relevant_sources 保留", loaded[0]["relevant_sources"] == ["规格.txt"])
    check("数据集出现在列表", any(i["name"] == "unit.jsonl" for i in evalkit.datasets()))


def test_storage() -> None:
    print("[4] 数据层（SQLite / PostgreSQL 同一套接口）")
    info = db.info()
    check("后端可用", info["ok"], str(info))
    check("默认是 SQLite", info["backend"] == "sqlite")

    check("首次启动建了管理员", auth.find_user("admin") is not None)
    alice = auth.create_user("alice", "alice123", role=auth.ROLE_USER, name="Alice")
    check("创建用户", auth.get_user(alice.id).username == "alice")
    check("用户计数", auth.user_count() >= 2)

    user, token = auth.login("alice", "alice123")
    check("登录返回 token", bool(token))
    check("会话可解析", auth.resolve_session(token).id == alice.id)
    auth.drop_session(token)
    check("退出后会话失效", auth.resolve_session(token) is None)
    auth.set_current_user(user)

    entry, plain = api_keys.create_key("测试 Key", alice.id, scopes=["*"], rpm=10)
    check("Key 明文格式", plain.startswith("mrag_") and entry["id"] in plain)
    resolved_user, resolved_key = api_keys.verify(plain)
    check("Key 可验证", resolved_user.id == alice.id and resolved_key["id"] == entry["id"])
    check("Key 计数自增", api_keys.stats()["calls"] >= 1)
    api_keys.revoke(entry["id"])
    try:
        api_keys.verify(plain)
        check("吊销后不可用", False)
    except auth.AuthError:
        check("吊销后不可用", True)

    created = kb.create_knowledge_base("单元测试库")
    check("建库写入数据库", any(i["id"] == created["id"] for i in kb.list_all_knowledge_bases()))
    check("默认私有", created["visibility"] == "private")
    kb.rename_knowledge_base(created["id"], "改名后的库")
    check("改名生效", kb.get_knowledge_base(created["id"])["name"] == "改名后的库")

    auth.set_current_user(auth.SYSTEM)
    db.set_setting("unit_key", {"a": 1})
    check("设置读写", db.get_setting("unit_key") == {"a": 1})


def test_cache() -> None:
    print("[5] 缓存")
    cache.clear()
    cache.put("kb-x", "支持什么格式", "支持 MP4", sources=[{"source": "a.pdf"}])
    hit = cache.get("kb-x", "支持什么格式")
    check("命中", hit is not None and hit["answer"] == "支持 MP4")
    check("带出来源", bool(hit and hit["sources"]))
    check("换库不命中", cache.get("kb-y", "支持什么格式") is None)
    check("空问题不命中", cache.get("kb-x", "  ") is None)
    removed = cache.invalidate("kb-x")
    check("按库失效", removed >= 1, str(removed))
    check("失效后不命中", cache.get("kb-x", "支持什么格式") is None)
    stats = cache.stats()
    check("统计含后端", stats.get("backend") in {"sqlite", "redis"}, str(stats))


def test_jobs() -> None:
    print("[6] 任务队列（同步模式）")
    ok = jobs.submit("ingest_batch", {"files": []}, kb_id="", title="空批次")
    check("提交即执行", ok.get("status") == "done", str(ok.get("status")))
    check("有完成文案", "没有文件" in (ok.get("message") or ""))

    bad = jobs.submit("no_such_kind", {}, title="坏任务")
    check("未知类型标失败", bad.get("status") == "failed")
    check("失败有原因", "未知任务类型" in (bad.get("message") or ""))

    payload = jobs._save_payload("j-unit", {"files": [["a.txt", b"hello"]]}) or jobs._load_payload("j-unit")
    check("载荷字节往返", payload["files"][0][1] == b"hello", str(payload))
    jobs._drop_payload("j-unit")
    check("载荷已清理", not jobs._payload_path("j-unit").exists())
    check("列表可读", len(jobs.list_jobs(5)) >= 1)


def test_telemetry() -> None:
    print("[7] 模型调用监控")
    telemetry.clear()
    check("价格表命中 deepseek-chat", telemetry.price_for("deepseek-chat") is not None)
    check("未知模型不计费", telemetry.price_for("no-such-model") is None)
    check("带日期型号按前缀匹配", telemetry.price_for("gpt-4o-mini-2024-07-18") is not None)
    check("token 估算中文", telemetry.estimate_tokens("你好世界") >= 4)

    telemetry.record(
        "qa", "deepseek-chat", prompt_tokens=1000, completion_tokens=1000,
        latency_ms=500, ttft_ms=120, ok=True,
    )
    telemetry.record(
        "agent", "deepseek-chat", prompt_tokens=500, completion_tokens=100,
        latency_ms=1500, ok=False, error="boom",
    )
    stats = telemetry.stats(1)
    check("调用数", stats["calls"] == 2, str(stats["calls"]))
    check("错误数", stats["errors"] == 1)
    check("token 汇总", stats["tokens"]["total"] == 2600, str(stats["tokens"]))
    # 1500/1e6*2 + 1100/1e6*8 = 0.003 + 0.0088 = 0.0118
    check("费用估算", close(stats["cost"], 0.0118, 1e-4), str(stats["cost"]))
    check("首字延迟统计", stats["ttft_ms"]["avg"] == 120.0)
    check("按类型分组", set(stats["by_kind"]) == {"qa", "agent"})
    check("最近记录倒序", telemetry.recent(5)[0]["kind"] == "agent")


def test_logging_and_vector() -> None:
    print("[8] 日志与向量后端")
    from src.logging_setup import get_logger, paths, setup

    setup()
    get_logger("query").info("单元测试：检索日志")
    get_logger("error").error("单元测试：错误日志")
    files = paths()
    ok = any(
        os.path.exists(path) and os.path.getsize(path) > 0 for path in files.values()
    )
    check("日志落盘", ok, str(files))

    from src.vector_store import backend_info, collection_name

    info = backend_info()
    check("向量后端是 chroma", info["backend"] == "chroma", str(info))
    check("集合名带库前缀", collection_name("kb-demo").startswith("myrag_kb-demo_"))


def test_eval_run() -> None:
    print("[9] 评估批次（空库也能跑通）")
    dataset = evalkit.save_dataset(
        evalkit.EVAL_RUN_DIR.parent / "datasets" / "empty.jsonl",
        [
            {
                "id": "e1",
                "question": "这个库里有内容吗？",
                "relevant_sources": ["不存在的.pdf"],
            }
        ],
    )
    report = evalkit.run(dataset, mode="retrieval", top_k=3)
    check("返回批次 id", report["id"].startswith("eval-"))
    check("检索指标为 0", report["summary"]["retrieval"]["recall@k"] == 0.0, str(report["summary"]))
    check("综合分为 0", report["summary"]["overall_score"] == 0.0)
    runs = evalkit.list_runs(5)
    check("批次入库", any(row["id"] == report["id"] for row in runs))
    loaded = evalkit.get_run(report["id"])
    check("批次可回读", loaded is not None and loaded["id"] == report["id"])
    check("总结文本非空", "综合得分" in evalkit.summary_text(report))


def test_security() -> None:
    """会话令牌哈希落库 + 登录失败锁定。"""
    print("安全加固：")
    user, token = auth.login("admin", "admin123")
    row = db.one("SELECT * FROM sessions LIMIT 1")
    check("令牌不以明文落库", row and row["token"] != token and len(row["token"]) == 64)
    check("哈希令牌可解析", auth.resolve_session(token) is not None)

    # 旧明文行：应自动升级为哈希
    db.execute("UPDATE sessions SET token = ?", (token,))
    check("旧明文会话仍可用", auth.resolve_session(token) is not None)
    row = db.one("SELECT * FROM sessions LIMIT 1")
    check("旧明文会话已升级哈希", row and row["token"] != token)

    for _ in range(auth.LOGIN_MAX_FAILS):
        try:
            auth.login("admin", "wrong-password")
        except auth.AuthError:
            pass
    check("连续失败后账号锁定", auth.login_lock_stats()["locked"] == 1)
    locked_right_pw = False
    try:
        auth.login("admin", "admin123")
    except auth.AuthError:
        locked_right_pw = True
    check("锁定期正确密码也拒绝", locked_right_pw)
    auth._clear_fails("admin")
    check("清锁后可再登录", auth.login("admin", "admin123")[0].id == user.id)


def test_tracing() -> None:
    """链路追踪：trace_id 贯穿遥测 / 操作日志 / Agent 工具线程。"""
    from src import tracing
    from src.agent import registry
    from src.agent.types import ToolContext, ToolResult

    print("链路追踪：")
    check("无链路时为空串", tracing.current() == "")
    trace = tracing.new_trace()
    check("开链路后可读取", tracing.current() == trace and len(trace) >= 8)
    row = telemetry.record("qa", "deepseek", 10, 5, 100.0, ok=True)
    check("遥测记录带链路", row.get("trace") == trace)
    oplog.log("query", target="测试")
    check("操作日志带链路", oplog.recent(1)[0].get("trace") == trace)

    if "trace_echo" not in [t.name for t in registry.all_tools()]:
        @registry.register("trace_echo", "回显链路", parameters={}, risk="read")
        def _echo(ctx, **kwargs):
            return ToolResult(content=tracing.current())

    result = registry.call("trace_echo", ToolContext())
    check("Agent 工具线程池不丢链路", result.ok and result.content == trace)
    tracing.clear()
    check("清链路后归空", tracing.current() == "")


def main() -> int:
    print(f"临时数据目录：{_TMP}\n")
    started = time.time()
    test_metrics()
    test_dataset()
    test_storage()
    test_cache()
    test_jobs()
    test_telemetry()
    test_logging_and_vector()
    test_eval_run()
    test_security()
    test_tracing()
    print(f"\n结果：{passed} 通过，{failed} 失败（{time.time() - started:.1f}s）")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    try:
        code = main()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    raise SystemExit(code)
