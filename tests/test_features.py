"""八大产品功能的自检：标签 / 会话 / 反馈 / 预览 / 统计 / 工作流 / 任务重试。

和其他测试一样跑在临时数据目录上，不碰真实知识库：

    .venv/Scripts/python.exe tests/test_features.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="myrag-features-")
os.environ["MYRAG_DATA_DIR"] = _TMP
os.environ["AUTH_ENABLED"] = "true"
os.environ["ADMIN_PASSWORD"] = "admin123"
os.environ["JOBS_ENABLED"] = "false"
os.environ["TELEMETRY_ENABLED"] = "true"
os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""

from src import auth, chats, feedback, kb, preview, workflows  # noqa: E402
from src import ingest  # noqa: E402
from src import jobs  # noqa: E402
from src.config import FEEDBACK_FILE  # noqa: E402

passed, failed = 0, 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed, failed
    if condition:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


def _write_registry(entries: list[dict]) -> None:
    path = kb.kb_paths()["registry"]
    path.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")


# ---------------------------- 8. 文档标签 ----------------------------


def test_tags() -> None:
    print("[1] 文档标签与检索范围")
    _write_registry(
        [
            {"id": "doc1", "name": "手册.pdf", "tags": ["产品", "v2"], "type": "pdf"},
            {"id": "doc2", "name": "faq.txt", "tags": ["产品"], "type": "text"},
            {"id": "doc3", "name": "合同.docx", "tags": [], "type": "word"},
        ]
    )
    check("全部标签带计数", ingest.all_tags() == {"产品": 2, "v2": 1}, str(ingest.all_tags()))
    check("按标签找文档", set(ingest.document_ids_by_tags(["产品"])) == {"doc1", "doc2"})
    check("按标签找文档（多标签并集）",
          set(ingest.document_ids_by_tags(["产品", "v2"])) == {"doc1", "doc2"})
    check("空标签返回空", ingest.document_ids_by_tags([]) == [])

    ingest.set_document_tags("doc3", ["合同", "2026"])
    check("设置标签", ingest.all_tags().get("合同") == 1)
    check("替换式更新", ingest.all_tags().get("产品") == 2)
    try:
        ingest.set_document_tags("no-such", ["x"])
        check("改不存在的文档报错", False)
    except KeyError:
        check("改不存在的文档报错", True)
    try:
        ingest.set_document_tags("doc3", [f"t{i}" for i in range(11)])
        check("超 10 个标签拒绝", False)
    except ValueError:
        check("超 10 个标签拒绝", True)
    # 旧版登记表条目没有 tags 字段：读侧必须补 [],否则界面筛选会 KeyError。
    # 旧断言只验 list_documents() 返回 list，几乎恒真，发现不了这个回归。
    rows = ingest.list_documents()
    _write_registry([{"id": "legacy", "name": "旧版.txt", "type": "text"}, *rows])
    legacy = next((d for d in ingest.list_documents() if d["id"] == "legacy"), None)
    check("登记表兼容旧字段（读侧补 tags）",
          legacy is not None and legacy.get("tags") == [], str(legacy))


# ---------------------------- 3. 对话历史 ----------------------------


def test_chats() -> None:
    print("[2] 对话历史管理")
    user = "u-test"
    conv = chats.create_conversation(user, "default")  # 不给标题：让首条提问成为标题
    check("创建会话", conv["id"].startswith("c-"))

    messages = [
        {"role": "user", "content": "第一条提问，比较长的话会被截断成标题", "ts": 1.0},
        {"role": "assistant", "content": "回答", "sources": [], "ts": 1.1},
    ]
    chats.save_conversation(user, "default", conv["id"], messages)
    loaded = chats.get_conversation(user, "default", conv["id"])
    check("保存并读回", len(loaded["messages"]) == 2)
    check("首条提问成为标题", "第一条提问" in loaded["title"], loaded["title"])

    conv2 = chats.create_conversation(user, "default")
    chats.save_conversation(user, "default", conv2["id"], [
        {"role": "user", "content": "搜索关键词 XYZ", "ts": 2.0},
    ])
    items = chats.list_conversations(user, "default")
    check("按库列出会话", len(items) == 2, str(len(items)))

    hits = chats.search_conversations(user, "default", "XYZ")
    check("搜索命中消息内容", len(hits) == 1 and hits[0]["id"] == conv2["id"])

    chats.rename_conversation(user, "default", conv["id"], "新名字")
    check("重命名", chats.get_conversation(user, "default", conv["id"])["title"] == "新名字")

    chats.toggle_star(user, "default", conv["id"])
    items = chats.list_conversations(user, "default")
    check("收藏排前面", items[0]["id"] == conv["id"] and items[0]["starred"])

    # 不同知识库的会话互不可见
    chats.create_conversation(user, "other-kb")
    check("按库隔离", len(chats.list_conversations(user, "other-kb")) == 1)
    check("别的库看不到", all(i["id"] != conv["id"] for i in chats.list_conversations(user, "other-kb")))

    chats.delete_conversation(user, "default", conv2["id"])
    check("删除", chats.get_conversation(user, "default", conv2["id"]) is None)
    stat = chats.stats(user)
    check("统计", stat["conversations"] >= 1 and stat["messages"] >= 2)


# ---------------------------- 4. 答案反馈 ----------------------------


def test_feedback() -> None:
    print("[3] 答案质量反馈")
    feedback.record(
        rating="good", question="Q1", answer="A1",
        kb_id="default", user="u1",
    )
    feedback.record(
        rating="bad", question="Q2", answer="A2", reasons=["答案错误", "引用不准确"],
        correct_answer="正确答案", kb_id="default", user="u1",
    )
    feedback.record(
        rating="bad", question="Q2", answer="A2v2", reasons=["答非所问"],
        correct_answer="正确答案2", kb_id="default", user="u1",
    )
    check("文件存在", FEEDBACK_FILE.exists())
    summary = feedback.summary()
    check("好/坏统计", summary["good"] == 1 and summary["bad"] == 2, str(summary))
    check("原因统计", summary["reasons"].get("答案错误") == 1)
    check("附正确答案计数", summary["corrected"] == 2)

    recent = feedback.list_recent(2)
    check("最近记录倒序", len(recent) == 2 and recent[0]["question"] == "Q2")

    path = feedback.export_eval_dataset("unit_feedback")
    data = json.loads(path.read_text(encoding="utf-8"))
    check("导出评估数据集", len(data["samples"]) == 1, str(len(data["samples"])))
    check("去重后保留最新", data["samples"][0]["reference_answer"] == "正确答案2")
    check("引用转 relevant_sources", isinstance(data["samples"][0]["relevant_sources"], list))

    try:
        feedback.record(rating="meh", question="x")
        check("非法评价拒绝", False)
    except ValueError:
        check("非法评价拒绝", True)


# ---------------------------- 1. 文档预览与引用定位 ----------------------------


def test_preview() -> None:
    print("[4] 文档在线预览与引用定位")
    blocks = [
        {"text": "第一页开头。", "page": 1, "section": ""},
        {"text": "SC-55 的分辨率是 3840×2160。", "page": 1, "section": "参数"},
        {"text": "第二页内容。", "page": 2, "section": ""},
    ]
    check("整块命中", preview.locate_blocks(blocks, "SC-55 的分辨率是 3840×2160。") == 1)
    check("规范化后命中", preview.locate_blocks(blocks, "SC-55 的分辨率 是3840×2160。") == 1)
    check("跨块命中（前缀滑动窗口）",
          preview.locate_blocks(blocks, "第一页开头。 SC-55") in {0, 1})
    check("找不到返回 -1", preview.locate_blocks(blocks, "完全不相关的话") == -1)

    # 建一个真实的 txt 文档走完整预览
    upload = kb.kb_paths()["uploads"]
    upload.mkdir(parents=True, exist_ok=True)
    target = upload / "abc_test_doc.txt"
    target.write_text("第一段：保修政策两年。\n\n第二段：SC-55 支持壁挂。\n", encoding="utf-8")
    _write_registry(
        [{"id": "abc", "name": "test_doc.txt", "path": str(target), "type": "text", "tags": []}]
    )
    data = preview.build_preview("test_doc.txt", page=0, chunk_text="SC-55 支持壁挂")
    check("按文件名找文档", data["document"]["id"] == "abc")
    check("定位到命中块", any(b.get("matched") for b in data["blocks"]))
    check("带前后文", len(data["blocks"]) >= 1)
    check("高亮文本", "壁挂" in data["highlight"])

    missing = preview.build_preview("不存在.pdf")
    check("文档不存在有错误提示", "找不到这份文档" in missing["error"], missing["error"])
    orphan = preview.build_preview("test_doc.txt")
    orphan["document"]["path"] = str(upload / "gone.txt")
    data2 = preview.build_preview("test_doc.txt")
    check("文本预览 kind", data2["kind"] == "text")


# ---------------------------- 7. 工作流 ----------------------------


def test_workflows() -> None:
    print("[5] Agent 工作流")
    check("模板变量 input", workflows.render_template("分析：{input}", {"input": "数据"}) == "分析：数据")
    check("模板变量 step 引用",
          workflows.render_template("{step:总结} -> {prev}", {"step:总结": "S1", "prev": "P"}) == "S1 -> P")
    check("未知变量原样保留", workflows.render_template("{foo}", {}) == "{foo}")

    check("条件 empty", workflows.condition_met("empty", "") and not workflows.condition_met("empty", "x"))
    check("条件 nonempty", workflows.condition_met("nonempty", "x") and not workflows.condition_met("nonempty", " "))
    check("条件 contains", workflows.condition_met("contains:错误", "有错误码") and not workflows.condition_met("contains:错误", "正常"))
    check("条件 not_contains", workflows.condition_met("not_contains:错误", "正常"))
    check("未知条件照常执行", workflows.condition_met("xxx", ""))

    try:
        workflows.save_workflow({"name": "", "steps": []})
        check("空名拒绝", False)
    except workflows.WorkflowError:
        check("空名拒绝", True)
    try:
        workflows.save_workflow({"name": "x", "steps": [{"name": "a", "type": "llm", "prompt": ""}]})
        check("缺提示词拒绝", False)
    except workflows.WorkflowError:
        check("缺提示词拒绝", True)
    try:
        workflows.save_workflow({"name": "x", "steps": [
            {"name": "a", "type": "llm", "prompt": "p"}, {"name": "a", "type": "llm", "prompt": "p"}
        ]})
        check("步骤重名拒绝", False)
    except workflows.WorkflowError:
        check("步骤重名拒绝", True)

    wf = workflows.save_workflow({
        "name": "单元测试链",
        "steps": [
            {"name": "第一步", "type": "llm", "prompt": "处理：{input}"},
            {"name": "第二步", "type": "llm", "prompt": "翻译：{prev}", "when": "contains:OK"},
        ],
    })
    check("保存返回 id", wf.id.startswith("wf-"))
    check("列表可见", any(i["id"] == wf.id for i in workflows.list_workflows()))

    # 打桩模型流：验证执行引擎的事件流与条件跳过
    import src.rag as ragmod

    def fake_stream(messages):
        text = messages[0]["content"]
        for chunk in [text[:2], text[2:]]:
            yield chunk

    original = ragmod.stream_completion
    ragmod.stream_completion = fake_stream
    try:
        events = list(workflows.run_workflow(wf, "数据", ctx={}))
    finally:
        ragmod.stream_completion = original

    kinds = [e["type"] for e in events]
    check("步骤启动事件", "step_start" in kinds)
    # 第一步输出「处理：数据」不含 OK → 第二步被跳过
    check("条件不满足跳过", "step_skipped" in kinds, str(kinds))
    check("最后产出 done", kinds[-1] == "done")
    done = events[-1]
    check("输出是第一步的结果", done["output"].startswith("处理"), done["output"])

    # 条件满足时两步都执行（继续用打桩的模型流，别真的调远端）
    ragmod.stream_completion = fake_stream
    try:
        events2 = list(workflows.run_workflow(wf, "OK 输入", ctx={}))
    finally:
        ragmod.stream_completion = original
    kinds2 = [e["type"] for e in events2]
    check("条件满足全部执行", "step_skipped" not in kinds2 and "step_done" in kinds2, str(kinds2))
    check("链式变量传递", events2[-1]["output"].startswith("翻译"), events2[-1]["output"])

    workflows.delete_workflow(wf.id)
    check("删除工作流", not any(i["id"] == wf.id for i in workflows.list_workflows()))


# ---------------------------- 2. 任务重试 ----------------------------


def test_jobs_retry() -> None:
    print("[6] 任务失败与重试")
    bad = jobs.submit("no_such_kind", {"files": [["a.txt", b"x"]]}, kb_id="", title="坏任务")
    check("未知类型标失败", bad.get("status") == "failed", str(bad.get("status")))
    check("失败保留载荷", jobs._payload_path(bad["id"]).exists())
    check("失败留有原因", bool(bad.get("detail")))

    retried = jobs.retry(bad["id"])
    check("重试重新入队并执行", retried.get("status") == "failed", str(retried.get("status")))

    # 失败任务可反复重试：两个分支都写 True 的旧写法是恒真断言，发现不了回归。
    try:
        again = jobs.retry(bad["id"])
        check("失败任务可重复重试", again.get("status") in ("queued", "failed"),
              str(again.get("status")))
    except ValueError as exc:
        check("失败任务可重复重试", False, str(exc))

    good = jobs.submit("ingest_batch", {"files": []}, kb_id="", title="空批次")
    check("成功任务删载荷", not jobs._payload_path(good["id"]).exists())
    try:
        jobs.retry(good["id"])
        check("成功任务不可重试", False)
    except ValueError:
        check("成功任务不可重试", True)
    try:
        jobs.retry("j-nope")
        check("不存在的任务报错", False)
    except KeyError:
        check("不存在的任务报错", True)


# ---------------------------- 5. 数据统计 ----------------------------


def test_stats() -> None:
    print("[7] 知识库数据统计")
    from src import stats as statsmod
    from src import telemetry

    telemetry.record("qa", "deepseek-chat", prompt_tokens=10, completion_tokens=5,
                      latency_ms=100, ttft_ms=50, ok=True)
    from src import oplog

    oplog.log("query", target="问一个问题", ok=True, detail="2 条引用")

    _write_registry(
        [{"id": "s1", "name": "a.pdf", "tags": [], "type": "pdf", "indexed_at": "2026-11-17 10:00"}]
    )
    data = statsmod.kb_stats("default", days=1)
    check("文档计数", data["documents"] == 1)
    check("存储字节可读", data["storage_bytes"] >= 0)
    usage = data["usage"]
    check("每日提问聚合", usage["questions"] >= 1, str(usage["daily"]))
    check("Token 统计", usage["tokens"] >= 15)
    check("检索成功率统计", usage["retrieval_success_rate"] is not None and usage["retrieval_success_rate"] > 0,
          str(usage["retrieval_success_rate"]))


def main() -> int:
    auth.set_current_user(auth.SYSTEM)
    test_tags()
    test_chats()
    test_feedback()
    test_preview()
    test_workflows()
    test_jobs_retry()
    test_stats()
    print(f"\n通过 {passed} 项，失败 {failed} 项")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
