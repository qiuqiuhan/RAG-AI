"""高级 RAG 自检：八种架构各自的行为 + 组合编排 + 跨库隔离。

    .venv/Scripts/python.exe tests/test_advanced_rag.py

刻意关掉重排（USE_RERANKER=false）：本套件验的是「编排逻辑」，
不是重排模型的精度；关掉还能把整套跑进十几秒内。
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="myrag-adv-")
os.environ["MYRAG_DATA_DIR"] = _TMP
os.environ["AUTH_ENABLED"] = "false"
os.environ["JOBS_ENABLED"] = "false"
os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""
os.environ["AUTO_SUMMARY_ENABLED"] = "false"
os.environ["AUTO_GRAPH_ENABLED"] = "false"
# 重排不是本套件的测试对象，关掉省 5 秒启动 + 避免阈值尺度差异
os.environ["USE_RERANKER"] = "false"
os.environ["HF_HUB_OFFLINE"] = "1"

from src import advanced_rag as ar, kb, kg, skills  # noqa: E402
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


DOC_SC55 = """# SC-55 使用手册

## 产品规格

SC-55 是 55 英寸 4K 商用显示屏，分辨率 3840x2160，亮度 500 尼特，
接口包括 HDMI 2.0 两个、DisplayPort 1.2 一个、USB-C 一个。

## 保修政策

整机保修 3 年，屏幕面板保修 2 年。保修期内非人为损坏免费维修，
人为损坏按成本价收取配件费用。

## 安装方式

支持壁挂和落地支架两种安装方式，壁挂孔距 400x400 毫米。
"""

DOC_RULES = """# 采购与报销制度

## 采购流程

采购申请由需求部门发起，金额 5 万元以下由部门负责人审批，5 万元以上需要
分管副总审批。采购合同必须由法务部门会签。

## 报销流程

报销单需在费用发生后 30 天内提交，附发票原件。财务部在收到后 5 个工作日内完成审核。
"""

DOC_ORG = """# 组织架构说明

## 汇报关系

技术部由张伟负责，张伟向 CTO 李娜汇报。产品部由王芳负责，王芳向 CEO 陈明汇报。
"""

DOC_SECRET = """# 机密文档

## 星火计划

星火计划的预算为 8800 万元，代号 HORIZON-9，仅限董事会成员查阅。
"""


def make_kb(name: str) -> str:
    created = kb.create_knowledge_base(name)
    kb.set_active_kb(created["id"])
    return created["id"]


def ingest(kb_id: str, filename: str, body: str) -> None:
    kb.set_active_kb(kb_id)
    path = Path(_TMP) / f"{kb_id}_{filename}"
    path.write_text(body, encoding="utf-8")
    ingest_path(str(path))


def test_classify_and_plan() -> None:
    print("[1] 问题分类与执行计划")
    cases = {
        "你好": "chat",
        "总结一下这几份制度": "overview",
        "SC-55 的保修期是多久": "fact",
        "采购流程和报销流程分别是什么": "multi_hop",
        "A 和 B 有什么区别": "multi_hop",
        "谁向谁汇报": "graph",
        "接口的示意图长什么样": "visual",
    }
    for question, expected in cases.items():
        got = ar.classify(question)["intent"]
        check(f"分类「{question}」→ {expected}", got == expected, f"实际 {got}")

    plan, _info = ar.plan_for("SC-55 保修期", "basic")
    check("basic 计划只有 hybrid（回归基线）", plan == ["hybrid"], str(plan))

    plan, info = ar.plan_for("总结一下这些制度", "auto")
    check("总览类走分层检索", "hierarchical" in plan, str(plan))
    check("总览类意图正确", info["intent"] == "overview", str(info))

    plan, _ = ar.plan_for("谁向谁汇报", "graph")
    check("graph 模式包含图谱与混合召回", {"graph", "hybrid"} <= set(plan), str(plan))

    plan, _ = ar.plan_for("你好", "self_rag")
    check("Self-RAG 对寒暄跳过检索", plan == ["skip"], str(plan))

    for mode in ar.MODE_LABELS:
        plan, _ = ar.plan_for("SC-55 接口有哪些", mode)
        check(f"模式 {mode} 能生成非空计划", bool(plan), str(mode))


def test_assess() -> None:
    print("[2] CRAG 质量判定")
    good = [{"similarity": 0.72, "score": 0.72, "rerank_score": 0.4, "text": "SC-55 整机保修 3 年，屏幕面板保修 2 年"}]
    check("高相似 + 关键词覆盖 → correct", ar.assess("SC-55 保修期多久", good)["label"] == "correct")
    check("空结果 → incorrect", ar.assess("随便问问", [])["label"] == "incorrect")

    mid = [{"similarity": 0.38, "score": 0.38, "rerank_score": 0.3, "text": "整机保修 3 年"}]
    check("中间地带 → ambiguous", ar.assess("公司年会在哪里办", mid)["label"] == "ambiguous")

    bad = [{"similarity": 0.21, "score": 0.21, "rerank_score": 0.0, "text": "红烧肉的做法"}]
    check("低相似且无覆盖 → incorrect", ar.assess("公司年会在哪里办", bad)["label"] == "incorrect")

    graph_hit = {"id": "kg::1", "similarity": 0.0, "score": 0.6, "evidence": "graph", "text": "A —汇报→ B"}
    assess_mixed = ar.assess("SC-55 保修期多久", [graph_hit, *good])
    check("图谱证据不参与打分", assess_mixed["label"] == "correct", str(assess_mixed))

    kept = ar.select_evidence(
        [
            {"similarity": 0.6, "text": "a"},
            {"similarity": 0.2, "text": "b"},
            {"similarity": 0.1, "text": "c", "bm25": 2.4},
        ]
    )
    check("保留条数 = 余弦达标 + BM25 达标", len(kept) == 2, str([item["text"] for item in kept]))


def _hit(
    hit_id: str,
    text: str,
    score: float,
    *,
    doc: str = "doc-1",
    index: int | None = None,
    span: str = "",
    kb_id: str = "kb-1",
) -> dict:
    meta: dict = {"document_id": doc}
    if index is not None:
        meta["chunk_index"] = index
    if span:
        meta["parent_span"] = span
        meta["parent_expanded"] = True
    return {"id": hit_id, "text": text, "score": score, "kb_id": kb_id, "metadata": meta}


def test_dedupe() -> None:
    """去重只能收敛「同一份证据」，标题块不能被正文吃掉。

    历史问题：短片段只要是已保留长片段的子串就整条丢掉，
    「SC-55 使用手册」(10 字)、「保修政策」(4 字) 被 70 字正文吃掉，
    top_k=4 只回 1 条。
    """
    print("[3] 去重口径")
    body = "【SC-55 使用手册 > 保修政策】 整机保修 3 年，屏幕面板保修 2 年。保修期内非人为损坏免费维修，人为损坏按成本价收取配件费用。"
    title_doc = "SC-55 使用手册"
    title_sec = "保修政策"

    hits = [
        _hit("a", body, 0.70, index=4),
        _hit("b", title_sec, 0.63, index=3),
        _hit("c", title_doc, 0.56, index=0),
    ]
    kept = ar.dedupe(hits, 4)
    check("标题块不被正文子串吃掉", len(kept) == 3, str([h["text"][:12] for h in kept]))
    check("去重不改变分数顺序", [h["id"] for h in kept] == ["a", "b", "c"])

    # 同一文档：短块覆盖度低（14%）→ 不是重复；覆盖度高（80%）→ 是同一段
    low = _hit("d", "整机保修 3 年", 0.5, index=8)
    check("短片段覆盖度低时不合并", len(ar.dedupe([_hit("a", body, 0.7, index=4), low], 4)) == 2)

    long_text = (
        "整机保修 3 年，屏幕面板保修 2 年；保修期内非人为损坏免费维修，"
        "人为损坏按成本价收取配件费用；延保服务最长可加购到 5 年，"
        "需在购机后 30 天内办理，逾期不再受理。"
    )
    # 没有定位信息时（图谱 / 多模态补充证据、老索引条目）只能按文本判：
    # 覆盖度 ≥60% 视为同一段，低于 40 字的一律保留
    cover = _hit("e", long_text[: len(long_text) * 8 // 10], 0.5)
    check("无定位时覆盖度 ≥60% 合并",
          len(ar.dedupe([_hit("f", long_text, 0.7), cover], 4)) == 1)
    # 有定位时以位置为准：不同 chunk 就是不同证据，即便文本八成相同也各自保留
    check("定位不同时不按文本相似合并",
          len(ar.dedupe([
              _hit("f", long_text, 0.7, index=4),
              _hit("e", long_text[: len(long_text) * 8 // 10], 0.5, index=9),
          ], 4)) == 2)

    # 父窗口 vs 子块：位置区间互相包含 → 同一段原文，留更完整的
    child = _hit("g", "整机保修 3 年，屏幕面板保修 2 年。", 0.66, index=5)
    parent = _hit("h", "SC-55 使用手册 " + child["text"] + "保修期内非人为损坏免费维修。", 0.64, span="4-6")
    merged = ar.dedupe([child, parent], 4)
    check("父窗口吃掉被它包含的子块", len(merged) == 1, str([h["id"] for h in merged]))
    check("合并后保留更完整的父窗口", merged[0]["id"] == "h", str(merged[0]["id"]))

    # 区间只是相邻、互不包含时不能合并：否则会丢掉后一个窗口独有的内容
    left = _hit("i", "左窗口内容", 0.6, span="3-5")
    right = _hit("j", "右窗口内容", 0.5, span="5-7")
    check("相邻窗口不合并", len(ar.dedupe([left, right], 4)) == 2)

    # 一字不差的正文只留一份，不管来自哪个文档
    same_a = _hit("k", "整机保修 3 年，屏幕面板保修 2 年。", 0.6, doc="doc-1", index=5)
    same_b = _hit("l", "整机保修 3 年，屏幕面板保修 2 年。", 0.55, doc="doc-2", index=2)
    check("完全相同的文本合并", len(ar.dedupe([same_a, same_b], 4)) == 1)

    # 不同文档之间的短片段子串关系不构成重复
    other_doc = _hit("m", "SC-55", 0.5, doc="doc-2", index=1)
    check("跨文档短片段保留", len(ar.dedupe([_hit("n", body, 0.7, index=4), other_doc], 4)) == 2)

    # 上限：再干净的结果也不能超过 top_k
    many = [_hit(f"x{i}", f"第 {i} 段完全不同的内容，用来验证截断。", 0.9 - i * 0.01, index=i) for i in range(8)]
    check("结果截到 top_k", len(ar.dedupe(many, 4)) == 4)


def test_parent_child() -> None:
    print("[4] 父子文档检索")
    kb_id = make_kb("父子库")
    ingest(kb_id, "sc55.md", DOC_SC55)

    hits = ar._hybrid(
        "SC-55 保修政策",
        top_k=3,
        document_ids=None,
        filters=None,
        kb_id=kb_id,
        kb_ids=None,
        min_score=None,
    )
    check("能召回片段", bool(hits), str(len(hits)))
    if not hits:
        return

    target = next(
        (hit for hit in hits if "保修" in str(hit.get("text"))), hits[0]
    )
    expanded, count = ar.expand_parent([target], window=1, max_chars=1200)
    check("发生扩窗", count == 1, str(count))
    check("父窗口文本更长", len(expanded[0]["text"]) > len(target["text"]))
    check("父窗口保留命中原文", str(target["text"])[:30] in expanded[0]["text"])
    check("记录父窗口跨度", bool(expanded[0]["metadata"].get("parent_span")))

    tight, _ = ar.expand_parent([target], window=1, max_chars=len(target["text"]) + 5)
    check("严格上限时不超预算", len(tight[0]["text"]) <= len(target["text"]) + 5, str(len(tight[0]["text"])))

    no_index = {"id": "x", "text": "abc", "metadata": {}, "score": 0.5}
    same, count = ar.expand_parent([no_index])
    check("缺少定位信息时原样返回", count == 0 and same[0]["id"] == "x")

    # 总预算：三条相同命中共享一份预算，扩到预算耗尽就停（避免 prompt 被撑爆）
    # 预算按「单次扩窗实际增量」推算：第一次扩完只剩不足一次增量的余量，
    # 后面两条就扩不动了。写死倍数会随分块粒度漂移（分块变粗后本就扩不动）。
    growth = len(expanded[0]["text"]) - len(target["text"])
    many = [target, {**target, "id": "b"}, {**target, "id": "c"}]
    budgeted, count = ar.expand_parent(
        many, window=1, max_chars=1200, total_budget=len(target["text"]) + growth + 10
    )
    check("总预算限制扩展条数", 0 < count < 3, str(count))
    check("超预算的片段保持原样", len(budgeted) == 3, str(len(budgeted)))
    check("超预算的那两条文本没被改写",
          all(item["text"] == target["text"] for item in budgeted[count:]),
          str([len(item["text"]) for item in budgeted]))


def test_hierarchical() -> None:
    print("[5] 分层检索")
    kb_id = kb.active_kb_id()
    ingest(kb_id, "rules.md", DOC_RULES)
    ingest(kb_id, "org.md", DOC_ORG)

    scope, detail = ar.hierarchical_scope("采购审批流程", [kb_id])
    check("粗排选中制度文档", bool(scope), str(scope))
    check("粗排有可读明细", bool(detail) and bool(detail[0].get("name")), str(detail))

    filled, _ = ar.hierarchical_scope("总结全部制度", [kb_id], fill=True)
    check("总览模式补齐文档", len(filled) > len(scope), f"{len(filled)} vs {len(scope)}")

    result = ar.retrieve_advanced("采购合同需要谁审批", mode="hierarchical", top_k=3, kb_id=kb_id)
    check("分层检索有结果", bool(result["hits"]), str(result["verdict"]))
    sources = {(hit.get("metadata") or {}).get("source") or "" for hit in result["hits"]}
    check("结果限于选中文档", all(name.endswith("rules.md") for name in sources), str(sources))

    names = [item["label"] for item in result["trace"]]
    check("trace 记录分层步骤", "分层检索 · 文档粗排" in names, str(names))


def test_graph() -> None:
    print("[6] GraphRAG")
    kb_id = kb.active_kb_id()
    ingest(kb_id, "org2.md", DOC_ORG)

    # 不花钱建图：把模型抽取打成异常，走 kg 的兜底（文档名 + 章节）
    _original = skills.answer_skill
    skills.answer_skill = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no llm"))
    try:
        stats = kg.build()
    finally:
        skills.answer_skill = _original
    check("图谱建成", stats["entities"] > 0, str(stats))

    matched = kg.match_entities(kb_id, "汇报关系是怎么样的")
    check("能从问句认出实体", bool(matched), str([item["name"] for item in matched]))

    graph = ar.graph_expand("谁向谁汇报", [kb_id])
    check("拿到三元组证据", bool(graph["triples"]), str(graph["triples"]))
    check("拿到关联文档", bool(graph["doc_ids"]), str(graph["doc_ids"]))

    result = ar.retrieve_advanced("谁向谁汇报", mode="graph", top_k=3, kb_id=kb_id)
    kinds = [hit.get("evidence") for hit in result["hits"]]
    check("图谱证据进入结果", "graph" in kinds, str(kinds))
    check("图谱证据排在最前", result["hits"] and result["hits"][0].get("evidence") == "graph")

    empty = ar.graph_expand("完全无关的问题", [kb_id])
    check("无关问题不硬凑关系", not empty["triples"], str(empty["triples"]))


def test_multimodal() -> None:
    print("[7] 多模态融合")
    fake_chunks = {
        0: {"text": "接口见下表", "metadata": {"modality": "text", "page": 3, "chunk_index": 0, "document_id": "d1", "source": "s.pdf"}},
        1: {"text": "| 接口 | 数量 |\n| --- | --- |\n| HDMI | 2 |", "metadata": {"modality": "table", "page": 3, "chunk_index": 1, "document_id": "d1", "source": "s.pdf"}},
        2: {"text": "别的内容", "metadata": {"modality": "text", "page": 9, "chunk_index": 2, "document_id": "d1", "source": "s.pdf"}},
    }
    original = ar._doc_chunks
    ar._doc_chunks = lambda kb_id, doc_id: fake_chunks if doc_id == "d1" else {}
    try:
        hits = [{"id": "d1_0", "text": "接口见下表", "score": 0.8, "similarity": 0.8,
                 "metadata": {"modality": "text", "page": 3, "chunk_index": 0,
                              "document_id": "d1", "source": "s.pdf"}, "kb_id": "k"}]
        fused, added = ar.multimodal_fusion(hits, top_k=2)
    finally:
        ar._doc_chunks = original

    check("补充同页表格证据", added == 1, str(added))
    check("补充内容来自表格", any("HDMI" in hit["text"] for hit in fused))
    check("不带入其他页的内容", all("别的内容" not in hit["text"] for hit in fused))
    check("补充证据分数略低", fused[-1]["score"] < fused[0]["score"])

    no_page = [{"id": "x_0", "text": "t", "score": 0.5, "metadata": {"page": 0, "document_id": "x"}, "kb_id": "k"}]
    _fused, added0 = ar.multimodal_fusion(no_page)
    check("无页码时不猜同页", added0 == 0)


def test_agentic() -> None:
    print("[8] Agentic 检索")
    check("复合问句能拆子问题", len(ar._subqueries("采购流程以及报销流程分别是什么")) >= 2,
          str(ar._subqueries("采购流程以及报销流程分别是什么")))
    check("单句不硬拆", ar._subqueries("SC-55 保修多久") == [])

    kb_id = kb.active_kb_id()
    result = ar.retrieve_advanced("采购审批流程是什么", mode="agentic", top_k=3, kb_id=kb_id)
    steps = [item["step"] for item in result["trace"] if str(item["step"]).startswith("agentic")]
    check("至少跑一轮", len(steps) >= 1, str(steps))
    check("轮数受上限约束", len(steps) <= ar.AGENTIC_MAX_STEPS, str(steps))
    check("有召回结果", bool(result["hits"]), str(result["verdict"]))

    merged = ar.merge_hits([
        [{"id": "a", "score": 0.5, "text": "1"}, {"id": "b", "score": 0.3, "text": "2"}],
        [{"id": "a", "score": 0.7, "text": "1"}],
    ])
    check("合并去重取最高分", len(merged) == 2 and merged[0]["score"] == 0.7, str(merged))


def test_self_rag() -> None:
    print("[9] Self-RAG")
    check("寒暄不需要检索", ar.needs_retrieval("你好") is False)
    check("业务问题需要检索", ar.needs_retrieval("SC-55 保修几年") is True)

    sources = [{"text": "整机保修 3 年，屏幕面板保修 2 年。"}]
    good = ar.reflect_answer("SC-55 保修几年", "SC-55 整机保修 3 年，屏幕面板保修 2 年 [1]。", sources)
    check("有据答案判通过", good["verdict"] == "pass", str(good))
    check("复述问句里的型号不算编造", all("SC-55" not in item for item in good["signals"]), str(good["signals"]))

    wrong = ar.reflect_answer("SC-55 保修几年", "SC-55 整机保修 5 年，并支持卫星通话 [1]。", sources)
    check("编造内容判不通过", wrong["verdict"] in {"revise", "reject"}, str(wrong))
    check("抓到数值不一致", any("5年" in item for item in wrong["signals"]), str(wrong["signals"]))

    refuse = ar.reflect_answer("有分红吗", "知识库中没有找到相关内容。", sources)
    check("正确拒答不判幻觉", refuse["verdict"] == "pass", str(refuse))


def test_pipeline_and_isolation() -> None:
    print("[10] 编排与隔离")
    kb_id = kb.active_kb_id()

    basic = ar.retrieve_advanced("SC-55 保修期是多久", mode="basic", top_k=3, kb_id=kb_id)
    auto = ar.retrieve_advanced("SC-55 保修期是多久", mode="auto", top_k=3, kb_id=kb_id)
    check("basic 不做父窗口扩展", all(not (h.get("metadata") or {}).get("parent_expanded") for h in basic["hits"]))
    check("auto 至少有一条扩窗", any((h.get("metadata") or {}).get("parent_expanded") for h in auto["hits"]) or not auto["hits"])
    check("auto 有完整 trace", bool(auto["trace"]) and all("label" in t for t in auto["trace"]))

    # 回归基线：basic 必须与改造前的 retrieve() 完全一致
    from src.retriever import retrieve

    legacy = [hit["id"] for hit in retrieve("SC-55 保修期是多久", top_k=3, kb_id=kb_id)]
    check("basic 与 retrieve() 结果逐条一致",
          [hit["id"] for hit in basic["hits"]] == legacy,
          f"{[hit['id'] for hit in basic['hits']]} vs {legacy}")

    unrelated = ar.retrieve_advanced("今天天气怎么样", mode="crag", top_k=3, kb_id=kb_id)
    check("不相关问题被拒答", not unrelated["hits"], str(unrelated["hits"]))
    check("标记低置信", unrelated["low_confidence"] is True, str(unrelated["verdict"]))

    secret_kb = make_kb("机密库")
    ingest(secret_kb, "secret.md", DOC_SECRET)
    kb.set_active_kb(kb_id)

    leak = ar.retrieve_advanced("星火计划预算多少", mode="auto", top_k=3, kb_id=kb_id)
    sources = {(hit.get("metadata") or {}).get("source") or "" for hit in leak["hits"]}
    check("不跨库泄漏", not any(name.endswith("secret.md") for name in sources), str(sources))

    own = ar.retrieve_advanced("星火计划预算多少", mode="auto", top_k=3, kb_id=secret_kb)
    check("本库能查到", any(
        (hit.get("metadata") or {}).get("source", "").endswith("secret.md")
        for hit in own["hits"]
    ), str(own["verdict"]))

    union = ar.retrieve_advanced("星火计划预算多少", mode="auto", top_k=4, kb_ids=[kb_id, secret_kb])
    union_sources = {(hit.get("metadata") or {}).get("source") or "" for hit in union["hits"]}
    check("联合检索跨库召回", any(name.endswith("secret.md") for name in union_sources), str(union_sources))

    check("模式别名回落", ar.normalize_mode("不存在的模式") == ar.normalize_mode(""))
    check("describe 暴露全部能力", len(ar.describe()["modes"]) == 10)


def main() -> int:
    test_classify_and_plan()
    test_assess()
    test_dedupe()
    test_parent_child()
    test_hierarchical()
    test_graph()
    test_multimodal()
    test_agentic()
    test_self_rag()
    test_pipeline_and_isolation()

    print(f"\n通过 {passed}，失败 {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

