"""智能知识运营自检：缺口 / 冲突 / 过期 / 自动更新 / 重复 / 质量 / 反馈。

    .venv/Scripts/python.exe tests/test_knowledge_ops.py

用临时数据目录跑真实入库（不 mock 向量库），因为这几项能力依赖的正是
「片段元数据 + 登记表 + 版本 + 反馈」这套真实数据形状。
关掉重排与自动摘要：本套件验的是运营判断，不是模型精度。
"""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import date
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="myrag-ops-")
os.environ["MYRAG_DATA_DIR"] = _TMP
os.environ["AUTH_ENABLED"] = "false"
os.environ["JOBS_ENABLED"] = "false"
os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""
os.environ["AUTO_SUMMARY_ENABLED"] = "false"
os.environ["AUTO_GRAPH_ENABLED"] = "false"
os.environ["USE_RERANKER"] = "false"
os.environ["HF_HUB_OFFLINE"] = "1"

from src import feedback, kb, knowledge_ops as ops, oplog  # noqa: E402
from src.ingest import ingest_path, list_documents  # noqa: E402

passed, failed = 0, 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed, failed
    if condition:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


SERVICE = """# SC-55 售后手册

## 保修政策

整机保修 3 年，屏幕面板保修 2 年。报修电话 400-800-1234。

## 响应时效

上门服务承诺 48 小时内到达。
"""

SERVICE_ALT = """# SC-55 售后补充说明

## 保修口径

整机保修 2 年，以购买发票日期为准。

## 响应时效

上门服务承诺 48 小时内到达。
"""

EXPENSE_2022 = """# 2022 年度报销制度（暂行）

## 报销时限

报销单需在费用发生后 30 天内提交，附发票原件。

## 有效期

本制度有效期至 2023-12-31，逾期自动失效。
"""

PURCHASE = """# 采购制度

## 审批金额

采购金额 5 万元以下由部门负责人审批，5 万元以上需要分管副总审批。

## 报销时限

报销单需在费用发生后 60 天内提交。
"""


def _write(name: str, text: str) -> Path:
    path = Path(_TMP) / name
    path.write_text(text, encoding="utf-8")
    return path


def _pin_indexed_at(kb_id: str, day: str = "2026-11-17") -> None:
    """把登记表的导入日期钉在固定值，消除「今天」对过期判断的影响。

    ``indexed_at`` 由入库时的 datetime.now() 生成，若测试用真实今天做基准，
    文档会随着 CI 运行日期变老，几周后就会误入过期清单。这里显式钉住。
    """
    import json

    path = kb.kb_paths(kb_id)["registry"]
    rows = json.loads(path.read_text(encoding="utf-8"))
    for row in rows:
        row["indexed_at"] = f"{day} 10:00"
    path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")


def _setup_kb(name: str) -> str:
    created = kb.create_knowledge_base(name)
    kb.set_active_kb(created["id"])
    return created["id"]


def test_text_helpers() -> None:
    print("\n[文本工具]")
    grams = ops.terms("请问SC-55的保修期是多久")
    check("术语去掉停用片段", "请问" not in grams and "多久" not in grams, str(sorted(grams)))
    check("英文型号保留整体", "sc-55" in grams, str(sorted(grams)))

    phrases = ops._missing_phrases("年假可以跨年吗", "本公司实行标准工时制度。")
    check("缺失短语是完整表达", "年假可以跨年" in phrases or "年假可以跨年吗" in phrases, str(phrases))
    check("缺失短语不出现残片", "假可" not in phrases and "以跨" not in phrases, str(phrases))

    covered = ops._missing_phrases("整机保修几年", "整机保修 3 年")
    check("库里已有的概念不算缺失", "整机保修" not in covered, str(covered))

    left = ops._shingles("报销单需在费用发生后三十天内提交")
    right = ops._shingles("报销单需在费用发生后三十天内提交。")
    check("标点差异不影响相似度", ops._jaccard(left, right) > 0.95)


def test_gaps(kb_id: str) -> None:
    print("\n[知识缺口]")
    oplog.log("query", target="差旅住宿标准是多少", kb_id=kb_id, detail="0 条引用")
    oplog.log("query", target="年假可以跨年吗", kb_id=kb_id, detail="0 条引用")
    oplog.log("query", target="整机保修几年", kb_id=kb_id, detail="3 条引用")

    result = ops.gap_analysis(kb_id)
    topics = " ".join(row["topic"] for row in result["gaps"])
    check("零命中的问题被识别", "差旅" in topics, topics)
    check("覆盖率不足的问题被识别", "年假" in topics, topics)
    check("答得上的问题不误报", "整机保修" not in topics, topics)
    check(
        "缺口带缺失短语",
        any(row["missing"] for row in result["gaps"]),
        str([row["missing"] for row in result["gaps"]]),
    )
    check(
        "缺口带依据",
        all(row["reasons"] for row in result["gaps"]),
        str([row["reasons"] for row in result["gaps"]]),
    )
    check("严重度在 0~1", all(0 <= row["severity"] <= 1 for row in result["gaps"]))
    check("统计了扫描问题数", result["stats"]["scanned_questions"] >= 3, str(result["stats"]))

    # 用户点踩也算缺口信号，即使检索命中了
    feedback.record(
        "bad",
        "SC-55 保修几年",
        "2 年",
        sources=[{"source": "售后手册.md", "page": 1}],
        reasons=["答案错误"],
        correct_answer="整机保修 4 年，以最新公告为准。",
        kb_id=kb_id,
    )
    again = ops.gap_analysis(kb_id)
    bad_rows = [row for row in again["gaps"] if row["bad"]]
    check("点踩问题进入缺口", bool(bad_rows), str([r["topic"] for r in again["gaps"]]))


def test_conflicts(kb_id: str) -> None:
    print("\n[知识冲突]")
    result = ops.conflicts(kb_id)
    attributes = {row["attribute"]: row for row in result["conflicts"]}

    warranty = next((row for key, row in attributes.items() if "保修" in key), None)
    check("发现保修年限冲突", warranty is not None, str(list(attributes)))
    if warranty:
        values = {value["value"] for value in warranty["values"]}
        check("冲突值是 2 与 3", values == {"2", "3"}, str(values))
        check("冲突跨文档", warranty["scope"] == "cross_document", warranty["scope"])
        check("冲突带原文", all(value["quotes"] for value in warranty["values"]), str(warranty["values"]))

    expense = next((row for key, row in attributes.items() if "报销单" in key), None)
    check("发现报销时限冲突", expense is not None, str(list(attributes)))
    if expense:
        check("报销冲突覆盖多份文档", len(expense["documents"]) >= 2, str(expense["documents"]))

    check("没有把年份当冲突", not any("2022" in key or "2023" in key for key in attributes), str(list(attributes)))
    check("冲突统计有断言数", result["stats"]["claims"] > 0, str(result["stats"]))

    # 同一份文档内部自相矛盾也要报
    path = _write(
        "内部矛盾.md",
        "# 服务承诺\n\n响应时间 24 小时。\n\n## 补充\n\n响应时间 72 小时。\n",
    )
    ingest_path(str(path))
    inner = ops.conflicts(kb_id)
    same_doc = [row for row in inner["conflicts"] if row["scope"] == "document"]
    check("识别单文档内部矛盾", bool(same_doc), str([r["attribute"] for r in inner["conflicts"]]))


def test_stale(kb_id: str) -> None:
    print("\n[过期知识]")
    # 固定「今天」与「入库日」：整套判断与 CI 的真实运行日期完全无关。
    fixed_today = date(2026, 11, 18)
    _pin_indexed_at(kb_id, "2026-11-17")
    result = ops.stale_documents(kb_id, today=fixed_today)
    names = [row["name"] for row in result["stale"]]
    check("过期制度被识别", "2022 年度报销制度（暂行）.md" in names, str(names))
    row = next((item for item in result["stale"] if item["name"].startswith("2022")), None)
    check("过期等级为 high", row and row["level"] == "high", str(row))
    check("过期说明含有效期", row and any("有效期" in reason for reason in row["reasons"]), str(row))
    check("过期说明含标题年份", row and any("标题年份" in reason for reason in row["reasons"]), str(row))
    check("新文档不在清单里", "采购制度.md" not in names, str(names))

    # 收紧阈值到 -1 后，昨天入库的文档也应入列；同样用固定基准避免时间漂移。
    aged = ops.stale_documents(kb_id, days=-1, today=fixed_today)
    check("阈值收紧后新文档入列", "采购制度.md" in [x["name"] for x in aged["stale"]],
          str([x["name"] for x in aged["stale"]]))

    future = ops.stale_documents(kb_id, today=date(2021, 1, 1))
    check("有效期未到时不报过期", all(
        not any("有效期已过" in reason for reason in item["reasons"]) for item in future["stale"]
    ), str(future["stale"]))


def test_inbox(kb_id: str) -> None:
    print("\n[自动更新]")
    base = ops.inbox_dir(kb_id)
    (base / "新制度.md").write_text("# 差旅制度\n\n一线城市住宿上限 600 元/晚。\n", encoding="utf-8")
    (base / "售后手册.md").write_text(SERVICE.replace("3 年", "4 年"), encoding="utf-8")
    (base / "采购制度.md").write_text(PURCHASE, encoding="utf-8")

    plan = ops.scan_inbox(kb_id)
    check("识别新增文件", [x["name"] for x in plan["new"]] == ["新制度.md"], str(plan["new"]))
    check("识别内容变更", [x["name"] for x in plan["changed"]] == ["售后手册.md"], str(plan["changed"]))
    check("内容一致的不重复导入", [x["name"] for x in plan["same"]] == ["采购制度.md"], str(plan["same"]))

    before = len(list_documents(kb_id))
    dry = ops.sync_inbox(kb_id, dry_run=True)
    check("dry_run 不动库", len(list_documents(kb_id)) == before, str(dry["applied"]))
    check("dry_run 返回待办数", dry["plan"]["pending"] == 2, str(dry["plan"]["pending"]))

    applied = ops.sync_inbox(kb_id, dry_run=False)
    check("同步导入两个文件", len(applied["applied"]) == 2, str(applied))
    check("同步没有失败", not applied["failed"], str(applied["failed"]))
    names = {doc["name"] for doc in list_documents(kb_id)}
    check("新文档已入库", "新制度.md" in names, str(names))
    merged = next(doc for doc in list_documents(kb_id) if doc["name"] == "售后手册.md")
    from src.versions import doc_key_for

    check("更新的是同一份逻辑文档", merged["doc_key"] == doc_key_for("售后手册.md"), merged["doc_key"])
    check("已处理文件移入 .done", not (base / "新制度.md").exists() and (base / ".done").exists())

    from src import versions

    history = versions.list_versions(kb_id, doc_key=merged["doc_key"])
    check("更新产生了新版本", len(history) >= 2, str(len(history)))


def test_duplicates(kb_id: str) -> None:
    print("\n[重复知识]")
    path = _write("采购制度-副本.md", PURCHASE + "\n## 附则\n\n本制度由财务部负责解释。\n")
    ingest_path(str(path))

    result = ops.duplicates(kb_id)
    pairs = result["documents"]
    check("识别近似重复", bool(pairs), str(result["stats"]))
    top = pairs[0] if pairs else None
    names = {top["a"]["name"], top["b"]["name"]} if top else set()
    check("重复对指向正确的两份文档", names == {"采购制度.md", "采购制度-副本.md"}, str(names))
    check("相似度达到阈值", top and top["similarity"] >= 0.85, str(top))
    check("包含度高于 Jaccard（因为多了一节）", top and top["containment"] > top["jaccard"], str(top))

    unrelated = [row for row in pairs if "售后手册.md" in {row["a"]["name"], row["b"]["name"]}]
    check("不同主题不误报", not unrelated, str([(r["a"]["name"], r["b"]["name"]) for r in pairs]))

    target = next(doc for doc in list_documents(kb_id) if doc["name"] == "采购制度-副本.md")
    dry = ops.remove_duplicate(kb_id, target["id"], dry_run=True)
    check("删除前先给计划", dry["dry_run"] is True and dry["name"] == "采购制度-副本.md", str(dry))
    check("dry_run 没删", any(doc["id"] == target["id"] for doc in list_documents(kb_id)))

    done = ops.remove_duplicate(kb_id, target["id"], dry_run=False)
    check("确认后删除", done.get("deleted") is True, str(done))
    check("文档已移除", all(doc["id"] != target["id"] for doc in list_documents(kb_id)))

    missing = False
    try:
        ops.remove_duplicate(kb_id, "nope", dry_run=True)
    except KeyError:
        missing = True
    check("删除不存在的文档要报错", missing)


def test_quality(kb_id: str) -> None:
    print("\n[质量评分]")
    result = ops.quality_scores(kb_id)
    check("每份文档都有分数", len(result["documents"]) == len(list_documents(kb_id)),
          str(result["stats"]))
    check("平均分在 0~100", 0 <= result["stats"]["average"] <= 100, str(result["stats"]))
    row = result["documents"][0]
    check("六个维度齐全", set(row["dimensions"]) == {
        "completeness", "structure", "retrievability", "freshness", "richness", "trust"
    }, str(set(row["dimensions"])))
    check("各维度在 0~100", all(0 <= d["score"] <= 100 for d in row["dimensions"].values()),
          str({k: v["score"] for k, v in row["dimensions"].items()}))
    check("给出短板建议", bool(row["advice"]) and row["weakest"] in row["dimensions"], str(row))
    check("等级映射正确", ops._grade(90) == "A" and ops._grade(75) == "B"
          and ops._grade(60) == "C" and ops._grade(30) == "D")

    # 打标签 + 生成摘要后，丰富度应该上升
    target = next(doc for doc in list_documents(kb_id) if doc["name"] == "采购制度.md")
    before = next(item for item in ops.quality_scores(kb_id)["documents"]
                  if item["document_id"] == target["id"])
    from src import summaries

    summaries.save(kb_id, "document", target["id"], "审批与报销流程说明。", title="采购制度摘要")
    from src.ingest import set_document_tags

    set_document_tags(target["id"], ["制度", "采购"])
    after = next(item for item in ops.quality_scores(kb_id)["documents"]
                 if item["document_id"] == target["id"])
    check("补摘要与标签后分数上升", after["score"] > before["score"],
          f"{before['score']} -> {after['score']}")


def test_feedback_and_report(kb_id: str) -> None:
    print("\n[反馈驱动 + 运营看板]")
    insights = ops.feedback_insights(kb_id)
    check("汇总了反馈", insights["stats"]["total"] >= 1, str(insights["stats"]))
    check("带正确答案的反馈成为草稿", len(insights["drafts"]) >= 1, str(insights["drafts"]))
    check("反馈聚类给出动作", all(topic["action"] for topic in insights["topics"]),
          str(insights["topics"]))

    dry = ops.draft_from_feedback(kb_id, dry_run=True)
    check("草稿先给预览", dry["dry_run"] and dry["preview"].startswith("# 问答补充"), dry["preview"][:40])
    made = ops.draft_from_feedback(kb_id, dry_run=False)
    check("草稿写进 inbox", (ops.inbox_dir(kb_id) / made["name"]).exists(), made["name"])

    empty = False
    other = _setup_kb("空库")
    try:
        ops.draft_from_feedback(other, dry_run=True)
    except ValueError:
        empty = True
    check("没有反馈时明确报错", empty)

    report = ops.report(kb_id, use_cache=False)
    check("健康度在 0~100", 0 <= report["health"] <= 100, str(report["health"]))
    check("计数齐全", set(report["counts"]) >= {
        "documents", "gaps", "conflicts", "stale", "duplicate_documents", "quality_average"
    }, str(set(report["counts"])))
    check("行动清单有优先级", all("priority" in item and "title" in item for item in report["actions"]),
          str(report["actions"][:2]))
    check("行动按优先级排序", [x["priority"] for x in report["actions"]] ==
          sorted(x["priority"] for x in report["actions"]))

    first = ops.report(kb_id)
    second = ops.report(kb_id)
    check("看板有缓存", first is second)
    ops.invalidate(kb_id)
    third = ops.report(kb_id)
    check("失效后重新计算", third is not first)

    empty_report = ops.report(other, use_cache=False)
    check("空库也能出看板", empty_report["counts"]["documents"] == 0
          and empty_report["health"] >= 0, str(empty_report["counts"]))


def test_isolation(kb_id: str) -> None:
    print("\n[跨库隔离]")
    other = kb.create_knowledge_base("别人的库")
    kb.set_active_kb(other["id"])
    path = _write("秘密.md", "# 星火计划\n\n预算 300 万元，代号不可外传。\n")
    ingest_path(str(path))

    mine = ops.report(kb_id, use_cache=False)
    check("本库统计只算自己的文档",
          mine["counts"]["documents"] == len(list_documents(kb_id)), str(mine["counts"]))
    doc_names = {doc["name"] for doc in list_documents(kb_id)}
    check("本库登记表不含他人文档", "秘密.md" not in doc_names, str(doc_names))

    theirs = ops.report(other["id"], use_cache=False)
    check("对方库统计自己的文档", theirs["counts"]["documents"] == 1, str(theirs["counts"]))

    kb.set_active_kb(kb_id)


def test_index_mismatch() -> None:
    print("\n[索引缺失识别]")
    other = _setup_kb("失索引库")
    path = _write("单份制度.md", "# 制度\n\n## 条款\n\n员工每年享有 5 天年假。\n")
    ingest_path(str(path))
    doc = list_documents(other)[0]

    from src.vector_store import delete_document_vectors

    delete_document_vectors(doc["id"], kb_id=other)

    state = ops.index_state(other)
    check("检出登记表与向量库不一致", state["index_empty"] is True, str(state))

    gaps = ops.gap_analysis(other)
    check("索引空时不产出假缺口", gaps["gaps"] == [] and gaps.get("index_empty") is True,
          str(gaps.get("stats")))
    check("说明里指向重建索引", "重建索引" in (gaps.get("message") or ""), str(gaps.get("message")))

    quality = ops.quality_scores(other)
    check("质量分标出索引缺失", quality["stats"]["missing_index"] == 1, str(quality["stats"]))
    row = quality["documents"][0]
    check("建议先修索引", "重建索引" in row["advice"], row["advice"])

    report = ops.report(other, use_cache=False)
    check("看板把重建索引排第一", report["actions"][0]["kind"] == "index",
          str(report["actions"][:2]))
    check("看板计数暴露索引缺失", report["counts"]["index_empty"] is True,
          str(report["counts"]))


def main() -> int:
    kb_id = _setup_kb("运营库")
    for name, text in (
        ("售后手册.md", SERVICE),
        ("售后补充说明.md", SERVICE_ALT),
        ("2022 年度报销制度（暂行）.md", EXPENSE_2022),
        ("采购制度.md", PURCHASE),
    ):
        ingest_path(str(_write(name, text)))

    test_text_helpers()
    test_gaps(kb_id)
    test_conflicts(kb_id)
    test_stale(kb_id)
    test_inbox(kb_id)
    test_duplicates(kb_id)
    test_quality(kb_id)
    test_feedback_and_report(kb_id)
    test_isolation(kb_id)
    test_index_mismatch()

    print(f"\n通过 {passed}，失败 {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
