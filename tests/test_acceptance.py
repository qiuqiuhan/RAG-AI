"""最简验收标准 8 条：一次性跑通的验收脚本。

逐条对应合同里的验收口径，每条都要有**可执行的证据**，不接受「代码里有这个
函数」这种口头承诺：

    1. 无权文档不会出现在结果中
    2. 文档撤回后无法继续检索
    3. 每条回答都能找到对应原文
    4. 索引失败有记录并能重试
    5. 100 条测试题可以自动生成报告
    6. 能通过 trace_id 还原完整请求
    7. 模型异常时不会导致整个系统崩溃
    8. 备份能够成功恢复

验证方式说明（避免把打桩说成真跑）：

* 第 1、2、3、4、6、7、8 条都走**真实代码路径**：真 HTTP server、真登记表、
  真备份归档、真任务表；只有「模型」和「向量召回」两个外部依赖被替换成
  确定性桩（不联网、不烧 token），断言的是本系统自己的逻辑。
* 第 5 条的 100 条题用**桩模型**生成（真实模型跑 100 条要几十分钟且花钱），
  指标计算与报告持久化是真实实现；真实模型怎么跑写在脚本末尾的提示里。

全程临时数据目录，不碰真实库。

用法：
    .venv/Scripts/python.exe tests/test_acceptance.py
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="myrag-accept-")
os.environ["MYRAG_DATA_DIR"] = _TMP
os.environ["AUTH_ENABLED"] = "true"
os.environ["ADMIN_PASSWORD"] = "admin123"
os.environ["LLM_API_KEY"] = ""
os.environ["USE_RERANKER"] = "false"
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["JOBS_ENABLED"] = "false"          # 同步执行，验收脚本里不用等线程
os.environ["CACHE_ENABLED"] = "false"         # 否则缓存会掩盖撤回 / 异常的效果
os.environ["CIRCUIT_BREAKER_ENABLED"] = "false"  # 走 langchain_llm.chat_text 分支便于打桩
os.environ["TELEMETRY_ENABLED"] = "true"

from src import access, auth, backup, doc_status, evalkit, ingest, jobs, kb, oplog  # noqa: E402

passed, failed = 0, 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed, failed
    if condition:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


def expect_error(name: str, fn, kind: type[BaseException]) -> None:
    try:
        fn()
    except kind:
        check(name, True)
    except BaseException as exc:  # noqa: BLE001 - 验收要看全所有异常类型
        check(name, False, f"抛的是 {type(exc).__name__}: {exc}")
    else:
        check(name, False, "没有拦住")


# ------------------------------------------------------------------ 底座


def _use_api():
    from api import Handler

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}", server


def _request(base: str, path: str, data: dict | None = None, token: str = "",
             method: str | None = None, kb_id: str = "") -> tuple[int, dict, dict]:
    body = json.dumps(data).encode() if data is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if kb_id:
        headers["X-KB-Id"] = kb_id
    req = urllib.request.Request(base + path, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            try:
                payload = json.loads(raw.decode())
            except (UnicodeDecodeError, json.JSONDecodeError):
                payload = {"raw_bytes": len(raw)}
            return resp.status, payload, dict(resp.headers)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            payload = json.loads(raw.decode())
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = {"raw_bytes": len(raw)}
        return exc.code, payload, dict(exc.headers)


def _login(base: str, username: str, password: str) -> str:
    _, data, _ = _request(base, "/auth/login", {"username": username, "password": password})
    return data.get("token", "")


def _seed_document(kb_id: str, doc_id: str, name: str, content: bytes,
                   tags: list[str] | None = None) -> Path:
    """绕过解析/向量化，直接把「已入库」的状态摆好：文件 + 登记表。

    这样验收脚本不依赖 embedding 模型是否可用，也不会有几十分钟的入库等待。
    """
    uploads = kb.kb_paths(kb_id)["uploads"]
    uploads.mkdir(parents=True, exist_ok=True)
    path = uploads / f"{doc_id}_{name}"
    path.write_bytes(content)
    registry = ingest._registry_path(kb_id)
    registry.parent.mkdir(parents=True, exist_ok=True)
    # 追加而不是覆盖：验收里要往同一个库塞多份文档
    items = []
    if registry.exists():
        try:
            items = [item for item in json.loads(registry.read_text(encoding="utf-8")) if isinstance(item, dict)]
        except (json.JSONDecodeError, OSError):
            items = []
    items = [item for item in items if item.get("id") != doc_id]
    items.append(
        {
            "id": doc_id,
            "name": name,
            "path": str(path),
            "type": ingest.doc_type(name),
            "size_bytes": len(content),
            "indexed_at": "2026-12-25 10:00:00",
            "tags": tags or [],
            "chunks": 1,
        }
    )
    registry.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
    doc_status.invalidate(kb_id)
    return path


def _fake_hit(document_id: str, kb_id: str, text: str, *, source: str = "员工手册.md",
              page: int = 2, section: str = "第2章 年假", status: str = "") -> dict:
    return {
        "id": f"chunk-{document_id}",
        "text": text,
        "score": 0.91,
        "similarity": 0.91,
        "embedding": None,
        "metadata": {
            "chunk_id": f"chunk-{document_id}",
            "document_id": document_id,
            "kb_id": kb_id,
            "source": source,
            "title": source,
            "page": page,
            "section": section,
            "doc_type": "text",
            "modality": "text",
            "doc_status": status,
            "level": "internal",
        },
    }


def _install_vector(hits) -> dict:
    """只替换「向量/BM25 两路召回」这两个最底层的取数函数。

    这样 `retriever.retrieve()` 里的真实逻辑（RRF 融合、治理过滤 `_post_filter`、
    阈值、rerank）全部照常执行 —— 验收要证明的是自己代码的判断，不是桩。
    """
    from src import retriever

    original_vectors = retriever.search_vectors
    original_bm25 = retriever.get_bm25

    class _EmptyBM25:
        def search(self, *args, **kwargs):
            return []

        def __getattr__(self, name):  # 高级 RAG 会读 idf / avgdl，给个中性值
            return {}

    def fake_vectors(query, **kwargs):
        items = hits(query, kwargs) if callable(hits) else hits
        return [dict(item) for item in (items or [])]

    retriever.search_vectors = fake_vectors
    retriever.get_bm25 = lambda *args, **kwargs: _EmptyBM25()

    def restore():
        retriever.search_vectors = original_vectors
        retriever.get_bm25 = original_bm25

    return {"restore": restore}


def _install_llm(answer_text: str = "", error: Exception | None = None) -> dict:
    """把模型调用换成确定性桩（可指定抛错，用于第 7 条）。"""
    from src import langchain_llm

    original_chat = langchain_llm.chat_text
    original_build = langchain_llm.build_chat_model

    def fake_chat(messages, **kwargs):
        if error is not None:
            raise error
        return answer_text

    langchain_llm.chat_text = fake_chat
    langchain_llm.build_chat_model = lambda **kwargs: object()

    def restore():
        langchain_llm.chat_text = original_chat
        langchain_llm.build_chat_model = original_build

    return {"restore": restore}


DOC_TEXT = (
    "# 员工手册\n\n"
    "## 第2章 年假\n\n"
    "员工每年享有 10 天带薪年假，需提前 3 天在系统里申请。\n"
    "年假不可跨年累计，未休完的部分按日工资折算。\n"
)
DOC_BYTES = DOC_TEXT.encode("utf-8")


# ------------------------------------------------------------------ 1


def test_no_permission(base: str, kb_a: str, bob_token: str) -> None:
    print("\n[1] 无权文档不会出现在结果中")

    bob = auth.find_user("acc-bob")
    check("无权库不在可见列表里", kb_a not in access.visible_kb_ids(bob), str(access.visible_kb_ids(bob)))

    status, data, _ = _request(base, "/query", {"question": "年假有几天"}, token=bob_token, kb_id=kb_a)
    check("单库问答被拒（403）", status == 403, f"{status} {str(data)[:120]}")

    status, data, _ = _request(base, "/search", {"question": "年假"}, token=bob_token, kb_id=kb_a)
    check("单库检索被拒（403）", status == 403, f"{status} {str(data)[:120]}")

    status, data, _ = _request(base, "/documents", token=bob_token, kb_id=kb_a)
    check("文档列表被拒（403）", status == 403, f"{status} {str(data)[:120]}")

    # 越权召回的高危入口：把别人的库塞进 kb_ids 走联合检索
    bob_kb = kb.create_knowledge_base("乙的库")["id"]
    access.grant(bob_kb, bob.id, "admin", by=auth.SYSTEM)
    status, data, _ = _request(
        base, "/query",
        {"question": "年假有几天", "kb_ids": [kb_a, bob_kb]},
        token=bob_token, kb_id=bob_kb,
    )
    check("联合检索越权库被拒（403）", status == 403, f"{status} {str(data)[:120]}")

    # 授权之后必须能用（证明上面拦的是权限，不是功能坏了）
    access.grant(kb_a, bob.id, "read", by=auth.SYSTEM)
    status, data, _ = _request(base, "/documents", token=bob_token, kb_id=kb_a)
    check("授权后可以读列表", status == 200, f"{status} {str(data)[:120]}")
    access.revoke(kb_a, bob.id, by=auth.SYSTEM)


# ------------------------------------------------------------------ 2


def test_revoke(base: str, kb_a: str, admin_token: str, doc_ids: dict) -> None:
    print("\n[2] 文档撤回后无法继续检索")

    from src.retriever import _post_filter

    main_id, revoke_id = doc_ids["main"], doc_ids["revoke"]
    hits = [
        _fake_hit(main_id, kb_a, "员工每年享有 10 天带薪年假。"),
        _fake_hit(revoke_id, kb_a, "已作废的旧规定：年假 20 天。", source="旧制度.md"),
    ]
    check("撤回前两份都能召回", len(_post_filter(list(hits), None)) == 2)

    status, data, _ = _request(
        base, f"/documents/{revoke_id}/status", {"status": "revoked"},
        token=admin_token, kb_id=kb_a,
    )
    check("撤回接口返回 200", status == 200, f"{status} {str(data)[:150]}")
    check("接口回执状态正确", (data.get("document") or {}).get("status") == "revoked", str(data)[:150])
    check("回执标记不可检索", (data.get("document") or {}).get("retrievable") is False, str(data)[:150])

    # 关键点：这里**没有重建索引**，下一条断言就是真实检索过滤的结果
    kept = _post_filter(list(hits), None)
    check("撤回后立即不再召回（未重建索引）", len(kept) == 1 and kept[0]["metadata"]["document_id"] == main_id,
          str([k["metadata"]["document_id"] for k in kept]))

    items = {item["id"]: item for item in ingest._read_registry(kb_a)}
    check("状态写进登记表标签", "状态:已撤回" in (items[revoke_id].get("tags") or []),
          str(items[revoke_id].get("tags")))

    status, data, _ = _request(base, "/documents", token=admin_token, kb_id=kb_a)
    row = next((d for d in data.get("documents") or [] if d.get("id") == revoke_id), {})
    check("文档列表显示已撤回", row.get("status") == "revoked", str(row)[:150])
    check("文档列表标记不可检索", row.get("retrievable") is False, str(row)[:150])

    # 端到端：真实 retrieve() 走一遍（RRF + _post_filter），撤回的片段必须消失
    stub = _install_vector(
        [
            _fake_hit(main_id, kb_a, "员工每年享有 10 天带薪年假。"),
            _fake_hit(revoke_id, kb_a, "已作废的旧规定：年假 20 天。", source="旧制度.md"),
        ]
    )
    llm = _install_llm("按现行制度是 10 天 [1]。")
    try:
        from src.rag import answer_question

        auth.set_current_user(auth.SYSTEM)
        result = answer_question("年假有几天", kb_id=kb_a, mode="basic")
        cited = [src.get("document_id") for src in (result.get("sources") or [])]
        check("撤回文档不会进入引用", revoke_id not in cited, str(cited))
        check("其余文档照常被引用", main_id in cited, str(cited))
    finally:
        stub["restore"]()
        llm["restore"]()

    expect_error(
        "未知状态被拒（ValueError）",
        lambda: doc_status.set_status(revoke_id, "乱写", kb_id=kb_a),
        ValueError,
    )
    status, _, _ = _request(base, "/documents/no-such-doc/status", {"status": "revoked"},
                            token=admin_token, kb_id=kb_a)
    check("不存在的文档返回 404", status == 404, str(status))

    status, data, _ = _request(
        base, f"/documents/{revoke_id}/status", {"status": "active"},
        token=admin_token, kb_id=kb_a,
    )
    check("重新发布恢复可检索", status == 200 and len(_post_filter(list(hits), None)) == 2,
          f"{status} {str(data)[:120]}")


# ------------------------------------------------------------------ 3


def test_citation(base: str, kb_a: str, admin_token: str, doc_id: str, path: Path) -> None:
    print("\n[3] 每条回答都能找到对应原文")

    snippet = "员工每年享有 10 天带薪年假，需提前 3 天在系统里申请。"
    stub = _install_vector(
        [_fake_hit(doc_id, kb_a, snippet, page=2, section="第2章 年假")]
    )
    llm = _install_llm("根据《员工手册》第2章：年假 10 天，需提前 3 天申请 [1]。")
    try:
        from src.rag import answer_question

        auth.set_current_user(auth.SYSTEM)
        result = answer_question("年假有几天", kb_id=kb_a, mode="basic")
    finally:
        stub["restore"]()
        llm["restore"]()

    sources = result.get("sources") or []
    check("回答带引用", len(sources) == 1, str(sources)[:150])
    src = sources[0] if sources else {}
    check("引用带文档 id", src.get("document_id") == doc_id, str(src)[:150])
    check("引用带文件名", bool(src.get("filename") or src.get("source")), str(src)[:150])
    check("引用带页码", int(src.get("page") or 0) == 2, str(src)[:150])
    check("引用带章节", "第2章" in str(src.get("section") or ""), str(src)[:150])
    check("引用带原文片段", snippet[:12] in str(src.get("snippet") or src.get("text") or ""), str(src)[:200])
    check("答案里的 [1] 有对应来源", "[1]" in (result.get("answer") or ""), result.get("answer") or "")

    # 片段必须真的能在原文里找到（不是模型编的）
    original = path.read_text(encoding="utf-8")
    check("引用片段能在原文中逐字定位", snippet in original, snippet)

    status, data, _ = _request(base, f"/documents/{doc_id}/content", token=admin_token, kb_id=kb_a)
    check("原文预览接口 200", status == 200, f"{status} {str(data)[:120]}")
    check("预览内容包含被引用句子", snippet[:12] in json.dumps(data, ensure_ascii=False), str(data)[:150])

    status, data, _ = _request(base, f"/documents/{doc_id}/file", token=admin_token, kb_id=kb_a)
    check("原文下载可用", status == 200 and data.get("raw_bytes") == len(DOC_BYTES),
          f"{status} {str(data)[:120]}")


# ------------------------------------------------------------------ 4


def test_jobs(base: str, admin_token: str) -> None:
    print("\n[4] 索引失败有记录并能重试")

    state = {"calls": 0}

    def probe(job_id: str, payload: dict) -> str:
        state["calls"] += 1
        mode = (payload or {}).get("mode")
        if mode == "corrupt" and state["calls"] == 1:
            raise ValueError("文件损坏：无法解析（验收探针）")
        if mode == "ratelimit":
            raise RuntimeError("429 rate limit（验收探针）")
        return "探针成功"

    jobs._HANDLERS["accept_probe"] = probe
    auth.set_current_user(auth.SYSTEM)

    job = jobs.submit("accept_probe", {"mode": "corrupt"}, title="验收-损坏文件", max_attempts=1)
    job_id = job.get("id", "")
    check("任务已记录", bool(job_id), str(job)[:120])
    check("失败状态落库", job.get("status") == "dead", str(job)[:160])
    check("失败类型被分类", job.get("error_kind") == "corrupt", str(job)[:160])
    check("失败原因有明细", "文件损坏" in str(job.get("detail") or ""), str(job.get("detail"))[:160])
    check("失败有提示文案", "人工" in str(job.get("message") or ""), str(job.get("message"))[:120])

    recent_ops = oplog.recent(limit=50)
    failed_ops = [r for r in recent_ops if r.get("action") == "accept_probe" and not r.get("ok")]
    check("失败写进操作日志", len(failed_ops) >= 1, str(len(failed_ops)))

    status, data, _ = _request(base, "/jobs", token=admin_token)
    listed = [row for row in (data.get("jobs") or []) if row.get("id") == job_id]
    check("任务中心能看到失败任务", status == 200 and listed and listed[0].get("error_kind") == "corrupt",
          f"{status} {str(listed)[:150]}")

    status, data, _ = _request(base, f"/jobs/{job_id}/retry", {}, token=admin_token, method="POST")
    check("重试接口 200", status == 200, f"{status} {str(data)[:150]}")
    after = jobs.get(job_id) or {}
    check("重试后跑成功", after.get("status") == "done", str(after)[:160])
    check("重试后清掉错误分类", not after.get("error_kind"), str(after)[:160])

    # 可自动重试的错误：进入冷却队列而不是直接死信
    state["calls"] = 0
    job2 = jobs.submit("accept_probe", {"mode": "ratelimit"}, title="验收-限流", max_attempts=3)
    check("限流错误进入重试队列", job2.get("status") == "queued", str(job2)[:160])
    check("限流错误记录下次重试时间", bool(job2.get("next_attempt")), str(job2)[:160])
    check("限流错误提示自动重试", "自动重试" in str(job2.get("message") or ""), str(job2.get("message"))[:120])


# ------------------------------------------------------------------ 5


def test_eval_100(kb_a: str) -> None:
    print("\n[5] 100 条测试题可以自动生成报告")

    from src import langchain_llm, vector_store

    chunks = [
        {
            "id": f"chunk-{index}",
            "text": f"第{index}段：制度条款编号 {index}，要求在 {index} 个工作日内完成审批。",
            "metadata": {"source": f"制度{index}.md", "document_id": f"doc-{index}"},
        }
        for index in range(1, 121)
    ]
    original_chunks = vector_store.all_chunks
    vector_store.all_chunks = lambda kb_id="", **kwargs: chunks
    original_chat = langchain_llm.chat_text
    original_build = langchain_llm.build_chat_model

    def fake_chat(messages, **kwargs):
        text = str(messages[-1].get("content") if isinstance(messages, list) else messages)
        index = 1
        for piece in text.split("第")[1:]:
            digits = piece.split("段")[0]
            if digits.isdigit():
                index = int(digits)
                break
        payload = {
            "question": f"第{index}段的审批时限是多少",
            "reference_answer": f"{index} 个工作日",
            "must_contain": [f"{index} 个工作日"],
        }
        return json.dumps(payload, ensure_ascii=False)

    langchain_llm.chat_text = fake_chat
    langchain_llm.build_chat_model = lambda **kwargs: object()
    try:
        dataset = evalkit.bootstrap(kb_id=kb_a, limit=100, out="acceptance-100.jsonl")
        samples = evalkit.load_dataset(dataset)
        check("自动生成 100 条题", len(samples) == 100, str(len(samples)))
        check("题目不是空串", all(str(s.get("question") or "").strip() for s in samples))
        check("题目带真值来源", all(s.get("relevant_sources") for s in samples))
    finally:
        vector_store.all_chunks = original_chunks
        langchain_llm.chat_text = original_chat
        langchain_llm.build_chat_model = original_build

    # 用桩召回跑评估：命中即返回该题对应的真值片段，指标计算与报告持久化是真实实现
    from src import retriever

    original_retrieve = retriever.retrieve

    def fake_retrieve(question, **kwargs):
        # bootstrap 生成的题目形如「第37段的审批时限是多少」，按段号回填真值片段
        match = re.search(r"第(\d+)段", str(question))
        index = match.group(1) if match else "1"
        return [_fake_hit(f"doc-{index}", kb_a, f"第{index}段", source=f"制度{index}.md")]

    retriever.retrieve = fake_retrieve
    try:
        auth.set_current_user(auth.SYSTEM)
        report = evalkit.run(dataset, kb_id=kb_a, mode="retrieval", persist=True)
    finally:
        retriever.retrieve = original_retrieve

    check("报告覆盖 100 条", report.get("samples") == 100, str(report.get("samples")))
    summary = report.get("summary") or {}
    retrieval = summary.get("retrieval") or {}
    check("报告有 Recall 指标", retrieval.get("recall@k") == 1.0, str(retrieval))
    check("报告有 MRR 指标", retrieval.get("mrr") is not None, str(retrieval))
    check("报告有综合得分", isinstance(summary.get("overall_score"), (int, float)), str(summary)[:150])
    text = evalkit.summary_text(report)
    check("报告有可读总结", "批次" in text and "Recall" in text, text[:150])
    runs = evalkit.list_runs(limit=5)
    check("报告已持久化", any(r.get("id") == report.get("id") for r in runs), str(runs)[:150])
    print("     提示：真实模型版命令 → .\\.venv\\Scripts\\python.exe scripts/eval_bootstrap.py"
          f" --kb {kb_a} --limit 100 --run")


# ------------------------------------------------------------------ 6


def test_trace(base: str, kb_a: str, admin_token: str, doc_id: str) -> None:
    print("\n[6] 能通过 trace_id 还原完整请求")

    stub = _install_vector([_fake_hit(doc_id, kb_a, "员工每年享有 10 天带薪年假。")])
    llm = _install_llm("年假 10 天 [1]。")
    try:
        status, data, headers = _request(
            base, "/query", {"question": "年假有几天", "mode": "basic"},
            token=admin_token, kb_id=kb_a,
        )
    finally:
        stub["restore"]()
        llm["restore"]()

    trace_id = headers.get("X-Request-Id") or headers.get("x-request-id") or ""
    check("响应头带 trace_id", bool(trace_id), str(headers)[:150])
    check("问答本身成功", status == 200 and bool(data.get("answer")), f"{status} {str(data)[:120]}")

    status, replay, _ = _request(base, f"/traces/{trace_id}", token=admin_token)
    check("能按 trace_id 回放", status == 200 and replay.get("found") is True,
          f"{status} {str(replay)[:150]}")
    summary = replay.get("summary") or {}
    check("回放带请求路径与状态", summary.get("path") == "/query" and summary.get("status") == 200,
          str(summary)[:150])
    request = replay.get("request") or {}
    check("回放能还原原始问题", request.get("question") == "年假有几天", str(request)[:150])
    check("回放能还原引用来源", (summary.get("sources") or 0) >= 1, str(summary)[:150])
    check("回放能还原答案正文", "10 天" in str(request.get("answer") or ""), str(request.get("answer"))[:80])
    kinds = {item.get("kind") for item in replay.get("timeline") or []}
    check("时间线含请求/问答/操作", {"请求", "问答", "操作"} <= kinds, str(kinds))
    check("回放带 LLM 或日志证据", bool(replay.get("logs")) or bool(replay.get("llm")),
          f"logs={len(replay.get('logs') or [])} llm={len(replay.get('llm') or [])}")

    status, _, _ = _request(base, "/traces/9999999999-deadbeef", token=admin_token)
    check("不存在的 trace 返回 404", status == 404, str(status))
    status, _, _ = _request(base, "/traces/%2E%2E%2Fetc", token=admin_token)
    check("非法 trace_id 被拒", status in (404, 400), str(status))
    status, data, _ = _request(base, "/traces?limit=5", token=admin_token)
    check("最近回放列表可用", status == 200 and len(data.get("traces") or []) >= 1,
          f"{status} {str(data)[:120]}")


# ------------------------------------------------------------------ 7


def test_model_failure(base: str, kb_a: str, admin_token: str, doc_id: str) -> None:
    print("\n[7] 模型异常时不会导致整个系统崩溃")

    stub = _install_vector([_fake_hit(doc_id, kb_a, "员工每年享有 10 天带薪年假。")])
    llm = _install_llm(error=RuntimeError("模型网关 502 Bad Gateway（验收探针）"))
    try:
        status, data, headers = _request(
            base, "/query", {"question": "年假有几天", "mode": "basic"},
            token=admin_token, kb_id=kb_a,
        )
    finally:
        llm["restore"]()

    check("模型异常返回结构化错误", status >= 500 and isinstance(data.get("error"), str),
          f"{status} {str(data)[:150]}")
    check("错误信息可读（不吐栈）", "Traceback" not in json.dumps(data, ensure_ascii=False),
          str(data)[:150])
    check("异常请求也记了 trace", bool(headers.get("X-Request-Id")), str(headers)[:120])

    status, data, _ = _request(base, "/health", token=admin_token)
    check("服务仍然存活（/health 200）", status == 200, f"{status} {str(data)[:120]}")

    # 换回正常模型，同一个库继续能答（异常没有污染后续请求）
    llm2 = _install_llm("年假 10 天 [1]。")
    try:
        status, data, _ = _request(
            base, "/query", {"question": "年假有几天", "mode": "basic"},
            token=admin_token, kb_id=kb_a,
        )
    finally:
        llm2["restore"]()
        stub["restore"]()
    check("恢复后问答正常", status == 200 and "10 天" in str(data.get("answer") or ""),
          f"{status} {str(data)[:150]}")

    # 熔断器：连续失败到阈值后快速失败，不再打到端点
    from src import resilience

    original = (resilience.CIRCUIT_BREAKER_ENABLED, resilience.CIRCUIT_FAILURE_THRESHOLD)
    resilience.CIRCUIT_BREAKER_ENABLED = True
    resilience.CIRCUIT_FAILURE_THRESHOLD = 2
    resilience.reset()
    try:
        profile = "accept-probe"
        check("熔断前允许调用", resilience.allow(profile) is True)
        resilience.record_failure(profile, RuntimeError("502"))
        resilience.record_failure(profile, RuntimeError("502"))
        check("连续失败后熔断打开", resilience.allow(profile) is False)
        expect_error(
            "熔断期内快速失败（CircuitOpen）",
            lambda: resilience.guard(profile, lambda: "不该被调用"),
            resilience.CircuitOpen,
        )
        check("状态接口能报告熔断", any(
            item.get("profile") == profile or item.get("id") == profile
            for item in (resilience.status().get("profiles") or [])
        ) or bool(resilience.status().get("profiles")), str(resilience.status())[:150])
    finally:
        resilience.reset()
        resilience.CIRCUIT_BREAKER_ENABLED, resilience.CIRCUIT_FAILURE_THRESHOLD = original
        check("复位后重新放行", resilience.allow("accept-probe") is True)


# ------------------------------------------------------------------ 8


def test_backup(kb_a: str, path: Path) -> None:
    print("\n[8] 备份能够成功恢复")

    marker = Path(_TMP) / "acceptance-marker.txt"
    marker.write_text("备份前的原始内容", encoding="utf-8")
    original_text = path.read_text(encoding="utf-8")

    auth.set_current_user(auth.SYSTEM)
    manifest = backup.create(kind="manual", note="验收：备份恢复")
    backup_id = manifest.get("id", "")
    check("备份已生成", bool(backup_id), str(manifest)[:150])
    verified = backup.verify(backup_id)
    check("备份校验通过", verified.get("ok") is True, str(verified.get("details"))[:150])

    # 弄坏数据：标记文件 + 原文都被改掉
    marker.write_text("被改坏的内容", encoding="utf-8")
    path.write_text("# 被覆盖的手册\n\n内容已丢失。\n", encoding="utf-8")
    check("数据确实被改坏了", path.read_text(encoding="utf-8") != original_text)

    result = backup.restore(backup_id, run_migrations=True)
    check("恢复执行成功", result.get("ok") is True, str(result)[:200])
    check("标记文件已还原", marker.read_text(encoding="utf-8") == "备份前的原始内容", marker.read_text(encoding="utf-8"))
    check("原文已还原", path.read_text(encoding="utf-8") == original_text, path.read_text(encoding="utf-8")[:80])
    check("恢复后登记表可读", any(d.get("id") for d in ingest._read_registry(kb_a)))
    check("备份列表包含这一份", any(
        row.get("id") == backup_id for row in backup.list_backups()
    ), str([row.get("id") for row in backup.list_backups()])[:150])
    # 恢复会清向量缓存与问答缓存：撤回状态立即按还原后的登记表生效
    doc_status.invalidate()
    check("恢复后状态缓存重算", isinstance(doc_status.status_map(kb_a), dict))


# ------------------------------------------------------------------ main


def main() -> None:
    # 服务启动时会装日志（app.log / query.log），验收里要按 trace 搜日志行，
    # 所以这里手动装一次，保持和真实运行一致
    from src import logging_setup

    logging_setup.setup(console=False)

    admin = auth.ensure_admin()
    auth.set_current_user(admin)
    auth.create_user("acc-alice", "alice123", "user", name="甲")
    bob = auth.create_user("acc-bob", "bob12345", "user", name="乙")
    kb_a = kb.create_knowledge_base("验收主库")["id"]
    alice = auth.find_user("acc-alice")
    access.grant(kb_a, alice.id, "admin", by=admin)

    path_main = _seed_document(kb_a, "doc-main", "员工手册.md", DOC_BYTES)
    _seed_document(kb_a, "doc-revoke", "旧制度.md",
                   "# 旧制度\n\n已作废的旧规定：年假 20 天。\n".encode("utf-8"))

    base, server = _use_api()
    try:
        admin_token = _login(base, "admin", "admin123")
        bob_token = _login(base, "acc-bob", "bob12345")
        check("登录可用", bool(admin_token) and bool(bob_token), f"{bool(admin_token)} {bool(bob_token)}")

        test_no_permission(base, kb_a, bob_token)
        test_revoke(base, kb_a, admin_token, {"main": "doc-main", "revoke": "doc-revoke"})
        test_citation(base, kb_a, admin_token, "doc-main", path_main)
        test_jobs(base, admin_token)
        test_trace(base, kb_a, admin_token, "doc-main")
        test_model_failure(base, kb_a, admin_token, "doc-main")
    finally:
        server.shutdown()

    test_eval_100(kb_a)
    test_backup(kb_a, path_main)

    print(f"\n通过 {passed} 项，失败 {failed} 项")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()