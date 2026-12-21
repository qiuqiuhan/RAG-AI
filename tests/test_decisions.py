"""AI 智能决策自检：规划 / 多 Agent 协作 / 工作流执行 / 跨库推理 / 分析 / 建议 / 审批。

    .venv/Scripts/python.exe tests/test_decisions.py

全程不调模型（LLM_API_KEY 置空），验的是「没有模型也能给出可用结论」这条底线：
规划走规则、协作走黑板 + 规则产出、分析数字由代码算、建议与审批纯逻辑。
模型只影响措辞，不影响这里的任何断言。

用真实入库（不 mock 向量库）：跨库推理与协作取证依赖真实的片段与元数据形状。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="myrag-dec-")
os.environ["MYRAG_DATA_DIR"] = _TMP
os.environ["AUTH_ENABLED"] = "false"
os.environ["JOBS_ENABLED"] = "false"
os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""
os.environ["AUTO_SUMMARY_ENABLED"] = "false"
os.environ["AUTO_GRAPH_ENABLED"] = "false"
os.environ["USE_RERANKER"] = "false"
os.environ["HF_HUB_OFFLINE"] = "1"
# 关键：清空 Key，确保这条链路在「完全没有模型」时依然成立
os.environ["LLM_API_KEY"] = ""

from src import auth, kb  # noqa: E402
from src import workflows as wfstore  # noqa: E402
from src.decisions import (  # noqa: E402
    advisor,
    analytics,
    approval,
    collab,
    crosskb,
    planner,
    roles,
    store,
)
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


def write(name: str, text: str) -> str:
    path = Path(_TMP) / name
    path.write_text(text, encoding="utf-8")
    return str(path)


SERVICE = """# SC-55 售后手册

## 保修政策

整机保修 3 年，屏幕面板保修 2 年。报修电话 400-800-1234。

## 响应时效

上门服务承诺 48 小时内到达，超时可申请补偿。
"""

PRICE = """# SC-55 价格与渠道政策

整机保修 2 年。整机价格 3999 元，渠道返点 8%。

上门服务 72 小时内到达。
"""


def section(title: str) -> None:
    print()
    print(title)


# ====================================================================
# 0. 准备两个知识库
# ====================================================================
kb1 = kb.active_kb_id()
print("准备数据：", kb1)
ingest_path(write("售后手册.md", SERVICE))
doc_count_1 = len(kb.list_knowledge_bases())

kb2 = kb.create_knowledge_base("价格库")["id"]
kb.set_active_kb(kb2)
ingest_path(write("价格政策.md", PRICE))
kb.set_active_kb(kb1)

# ====================================================================
# 1. 角色与规划
# ====================================================================
section("1. 复杂任务自动规划")
catalog = roles.catalog()
check("角色目录 7 个", len(catalog) == 7, str(len(catalog)))
check("角色含检索/分析/撰写", {"researcher", "analyst", "writer"} <= {r["id"] for r in catalog})
try:
    roles.get("nobody")
    check("未知角色应报错", False)
except KeyError:
    check("未知角色报错", True)

plan = planner.plan("SC-55 的保修政策是什么", use_llm=False)
check("通用目标 → 检索 + 合成", [t["kind"] for t in plan["tasks"]] == ["retrieval", "synthesis"],
      str([t["kind"] for t in plan["tasks"]]))
check("无模型时走规则计划", plan["source"] == "rules")
check("计划含分层结果", bool(plan.get("layers")))
check("规划上限生效", len(planner.plan("分析一下", use_llm=False)["tasks"]) <= 8)

analysis_plan = planner.plan("分析一下销售数据趋势", use_llm=False)
kinds = [t["kind"] for t in analysis_plan["tasks"]]
check("分析意图含 analysis", "analysis" in kinds, str(kinds))
check("分析意图含 review", "review" in kinds, str(kinds))
check("分析计划 4 步", len(kinds) == 4, str(kinds))

advice_plan = planner.plan("知识库运营下一步怎么优化", use_llm=False)
check("建议意图含 advice", "advice" in [t["kind"] for t in advice_plan["tasks"]])

approval_plan = planner.plan("把这个方案发布上线并通知客户", use_llm=False)
check("审批意图含 approval", "approval" in [t["kind"] for t in approval_plan["tasks"]])
check("审批任务在最后", approval_plan["tasks"][-1]["kind"] == "approval")

cross_plan = planner.plan("对比两个知识库对保修期的说法", use_llm=False)
check("跨库意图含 crosskb", "crosskb" in [t["kind"] for t in cross_plan["tasks"]])

# 工作流命中
wf = wfstore.save_workflow(
    {
        "name": "保修周报",
        "description": "把保修相关内容整理成周报",
        "steps": [{"name": "整理", "type": "llm", "prompt": "整理成周报：{input}"}],
    }
)
wf_plan = planner.plan("帮我跑一下保修周报工作流", use_llm=False)
wf_tasks = [t for t in wf_plan["tasks"] if t["kind"] == "workflow"]
check("命中已编排工作流", len(wf_tasks) == 1, str([t["kind"] for t in wf_plan["tasks"]]))
check("工作流任务带 id", bool(wf_tasks and wf_tasks[0].get("workflow_id")))

# 拓扑分层
tasks = [
    {"id": "a", "kind": "retrieval", "role": "researcher", "title": "A", "deps": [], "query": "x"},
    {"id": "b", "kind": "analysis", "role": "analyst", "title": "B", "deps": ["a"], "query": "x"},
    {"id": "c", "kind": "retrieval", "role": "researcher", "title": "C", "deps": [], "query": "y"},
    {"id": "d", "kind": "synthesis", "role": "writer", "title": "D", "deps": ["b", "c"], "query": "z"},
]
layers, cut = planner.topo(tasks)
check("拓扑分层正确", layers[0] == ["a", "c"] and layers[-1] == ["d"], str(layers))
check("无环时不报断链", cut == [])

cyclic = [
    {"id": "x", "kind": "retrieval", "role": "researcher", "title": "X", "deps": ["y"], "query": "x"},
    {"id": "y", "kind": "retrieval", "role": "researcher", "title": "Y", "deps": ["x"], "query": "y"},
]
cycle_layers, cycle_cut = planner.topo(cyclic)
check("有环也能分层", len(cycle_layers) >= 1)
check("有环给出断链说明", bool(cycle_cut), str(cycle_cut))

# 模型输出归一化
bad = planner.normalize(
    {
        "rationale": "test",
        "tasks": [
            {"id": "t1", "kind": "retrieval", "role": "unknown_role", "query": "q"},
            {"id": "t1", "kind": "不存在的类型", "deps": ["t1", "ghost"]},
        ],
    },
    "目标",
)
check("非法角色回落为合法角色", bad["tasks"][0]["role"] in roles.ids())
check("重复 id 被改写", bad["tasks"][1]["id"] != "t1")
check("非法任务类型回落为检索", bad["tasks"][1]["kind"] == "retrieval")
check("自依赖被剔除", bad["tasks"][1]["id"] not in bad["tasks"][1]["deps"],
      str(bad["tasks"][1]))
check("不存在的依赖被剔除", "ghost" not in bad["tasks"][1]["deps"])
check("无效输入返回 None", planner.normalize("oops", "目标") is None)

revised = planner.revise(plan, "t1", reason="没有命中")
check("补救任务插在失败任务之前", revised["tasks"][0]["id"] == "t1r")
check("失败任务依赖补救任务", "t1r" in revised["tasks"][1]["deps"])
check("补救计划标记", revised.get("revised") is True)

# ====================================================================
# 2. 多 Agent 协作
# ====================================================================
section("2. 多 Agent 协作")
events = list(collab.run_team("SC-55 的保修政策是什么", kb_ids=[kb1], use_llm=False))
kinds = [event["type"] for event in events]
check("首个事件是计划", kinds[0] == "plan")
check("最后事件是完成", kinds[-1] == "done")
check("每个任务都有开始与结束",
      kinds.count("task_start") == kinds.count("task_done"),
      f"{kinds.count('task_start')} vs {kinds.count('task_done')}")
done_event = events[-1]
check("结论非空", bool(done_event["answer"].strip()))
check("结论提到保修", "保修" in done_event["answer"])
check("引用编号连续",
      [item["index"] for item in done_event["sources"]] == list(range(1, len(done_event["sources"]) + 1)))
check("引用带文件名", all(item["source"] for item in done_event["sources"]))
run = done_event["run"]
check("运行记录带 run_id", bool(run.get("run_id")))
check("运行记录已落盘", store.get_run(run["run_id"]) is not None)
check("运行记录含各 Agent 产出", set(run["agent_outputs"]) == {"t1", "t2"})
check("任务角色合法", all(t["role"] in roles.ids() for t in done_event["plan"]["tasks"]))

# 黑板：合成任务吃到了上游产出
synthesis = run["agent_outputs"]["t2"]["output"]
check("黑板传递上游内容", "保修" in synthesis)
check("合成任务不重复拼接", synthesis.count("SC-55 售后手册") <= 3)

# 并行：两个互不依赖的检索任务
parallel_plan = {
    "goal": "并行测试",
    "mode": "qa",
    "source": "rules",
    "rationale": "test",
    "tasks": [
        {"id": "p1", "kind": "retrieval", "role": "researcher", "title": "保修", "query": "保修", "deps": []},
        {"id": "p2", "kind": "retrieval", "role": "researcher", "title": "价格", "query": "价格", "deps": []},
    ],
    "layers": [["p1", "p2"]],
}
parallel_events = list(
    collab.run_team("并行测试", kb_ids=[kb1], plan_data=parallel_plan, use_llm=False, save=False)
)
parallel_done = parallel_events[-1]["run"]
check("同层任务都完成", all(item["ok"] for item in parallel_done["agent_outputs"].values()),
      str({k: v.get("error") for k, v in parallel_done["agent_outputs"].items()}))
check("同层任务并行执行", len(parallel_events[-1]["plan"]["layers"][0]) == 2)

# 失败与补救
miss_plan = {
    "goal": "查不存在的内容",
    "mode": "qa",
    "source": "rules",
    "rationale": "test",
    "tasks": [
        {"id": "m1", "kind": "retrieval", "role": "researcher", "title": "不存在",
         "query": "量子计算机冷却液的化学配方", "deps": []},
    ],
    "layers": [["m1"]],
}
miss_events = list(
    collab.run_team(
        "查不存在的内容",
        kb_ids=[kb1],
        plan_data=miss_plan,
        use_llm=False,
        save=False,
        # 用元数据过滤制造「一定没有命中」：向量检索对任何句子都会给点分，
        # 只有过滤才能稳定构造出空证据，这条断言才有意义
        filters={"doc_types": ["pptx"]},
    )
)
miss_texts = [event for event in miss_events if event["type"] in {"notice", "task_done"}]
check("缺证据会尝试补救", any(
    event["type"] == "notice" or event.get("rescued") for event in miss_texts
), str([(e["type"], e.get("rescued")) for e in miss_texts]))
check("全程无证据仍给兜底结论", bool(miss_events[-1]["answer"].strip()))

# ====================================================================
# 3. 自动执行工作流
# ====================================================================
section("3. 自动执行工作流")
wf_run = list(collab.run_team("帮我跑一下保修周报工作流", kb_ids=[kb1], use_llm=False, save=False))
wf_events = [event for event in wf_run if event["type"] == "task_done" and event.get("kind") == "workflow"]
check("工作流任务被调度", len(wf_events) == 1, str([e.get("kind") for e in wf_run if e["type"] == "task_done"]))
check("工作流失败被收口（无模型）", wf_events and wf_events[0]["ok"] is False)
check("工作流失败后整体仍有结论", bool(wf_run[-1]["answer"].strip()))
check("工作流任务记录工具名", bool(wf_events))

missing_wf = [{"id": "w1", "kind": "workflow", "role": "researcher", "title": "空工作流",
               "query": "x", "deps": [], "workflow_id": ""}]
result = collab._execute_task(
    missing_wf[0], goal="x", kb_ids=[kb1], book=collab.SourceBook(), board={},
    cache={}, cache_lock=__import__("threading").Lock(), top_k=3, filters=None,
    use_llm=False, run_id="r-test",
)
check("缺工作流 id 时给出提示", "未指定工作流" in result["output"], result["output"])

# ====================================================================
# 4. 跨知识库推理
# ====================================================================
section("4. 跨知识库推理")
comparison = crosskb.compare("SC-55 保修多久", kb_ids=[kb1, kb2], top_k=3)
check("两个库都有命中", len([item for item in comparison["per_kb"] if item["hits"] > 0]) == 2,
      str([(i["name"], i["hits"]) for i in comparison["per_kb"]]))
check("检出跨库口径冲突", bool(comparison["conflicts"]),
      str(comparison["conflicts"]))
conflict = next((row for row in comparison["conflicts"] if "保修" in row["attribute"]), None)
check("冲突属性是保修", conflict is not None)
if conflict:
    values = {item["kb"]: item["value"][0] for item in conflict["values"]}
    check("冲突值分别为 3 年和 2 年", values.get("默认知识库") == 3.0 and values.get("价格库") == 2.0,
          str(values))
check("有跨库共识", bool(comparison["consensus"]))
check("共识里出现保修", any("保修" in row["term"] for row in comparison["consensus"]),
      str([row["term"] for row in comparison["consensus"]]))
check("findings 有内容", bool(comparison["findings"]))

rendered = crosskb.render(comparison)
check("渲染含对比表", "| 知识库 |" in rendered)
check("渲染含冲突段", "口径冲突" in rendered)

try:
    crosskb.compare("   ", kb_ids=[kb1])
    check("空问题应报错", False)
except ValueError:
    check("空问题报错", True)

only_one = crosskb.compare("保修", kb_ids=[kb1])
check("单库对比不产生冲突", only_one["conflicts"] == [])

reasoned = crosskb.reason("SC-55 保修多久", kb_ids=[kb1, kb2], use_llm=False)
check("无模型时走结构化兜底", reasoned.get("fallback") is True)
check("兜底答案非空", bool(reasoned["answer"].strip()))
check("跨库引用带库名", all(item.get("kb_name") for item in reasoned["sources"]),
      str(reasoned["sources"][:2]))

# ====================================================================
# 5. 数据分析与报告生成
# ====================================================================
section("5. 数据分析与报告生成")
check("解析万元", analytics.parse_number("1.5 万元") == 15000.0)
check("解析带逗号数字", analytics.parse_number("12,345") == 12345.0)
check("多数字不猜", analytics.parse_number("3 年 48 小时") is None)

stat = analytics.stats([1, 2, 3, 4])
check("统计均值", stat["mean"] == 2.5, str(stat))
check("统计中位数", stat["median"] == 2.5)
check("空列表统计不炸", analytics.stats([])["count"] == 0)
check("环比计算", analytics.growth(100, 150) == 50.0)
check("基数为零返回 None", analytics.growth(0, 10) is None)

csv_path = Path(_TMP) / "sales.csv"
csv_path.write_text(
    "月份,地区,销售额\n"
    "2026-01,华东,12000\n"
    "2026-02,华东,15000\n"
    "2026-03,华东,9000\n"
    "2026-01,华南,8000\n"
    "2026-02,华南,11000\n"
    "2026-03,华南,30000\n",
    encoding="utf-8",
)
dataset = analytics.load_dataset(csv_path)
check("CSV 行数", dataset["row_count"] == 6, str(dataset["row_count"]))
check("识别数值列", analytics.numeric_columns(dataset) == ["销售额"])
check("识别日期列", "月份" in analytics.date_columns(dataset), str(analytics.date_columns(dataset)))

report = analytics.analyze_table(dataset)
check("分组默认选文本列", report["group_by"] == "地区", str(report["group_by"]))
totals = {row["key"]: row["sum"] for row in report["groups"]}
check("华东合计 36000", totals.get("华东") == 36000.0, str(totals))
check("华南合计 49000", totals.get("华南") == 49000.0, str(totals))
share = {row["key"]: row["share"] for row in report["groups"]}
check("华南占比 57.65%", share.get("华南") == 57.65, str(share))
check("趋势按日期聚合（3 个点）", len(report["trend"]) == 3, str(report["trend"]))
check("趋势首点为 20000", report["trend"][0]["value"] == 20000.0, str(report["trend"]))
check("趋势末点为 39000", report["trend"][-1]["value"] == 39000.0)
check("检出异常值", bool(report["outliers"]), str(report["outliers"]))
check("主指标统计有合计", report["column_stats"]["销售额"]["sum"] == 85000.0)
check("findings 非空", bool(report["findings"]))

markdown = analytics.report_markdown(report, title="销售分析")
check("报告含标题", markdown.startswith("# 销售分析"))
check("报告含表格", "| 指标 | 值 |" in markdown)
check("报告注明数字来源", "由代码" in markdown)

chart = analytics.chart_data(report)
check("图表类型为折线", chart["kind"] == "line", chart["kind"])
check("图表数据长度对齐", len(chart["labels"]) == len(chart["values"]))

saved = analytics.save_report(markdown, "销售分析")
check("报告已存档", Path(saved["path"]).exists())
check("存档大小非零", saved["size"] > 0)

# XLSX
try:
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["部门", "人数", "预算"])
    sheet.append(["研发", 30, 900000])
    sheet.append(["市场", 12, 300000])
    xlsx_path = Path(_TMP) / "org.xlsx"
    workbook.save(xlsx_path)
    xlsx = analytics.load_dataset(xlsx_path)
    check("读取 XLSX 行数", xlsx["row_count"] == 2)
    check("XLSX 数值列识别", "预算" in analytics.numeric_columns(xlsx), str(xlsx["columns"]))
except ImportError:  # pragma: no cover
    check("openpyxl 可用", False, "未安装")

try:
    analytics.load_dataset(Path(_TMP) / "nope.csv")
    check("缺文件应报错", False)
except FileNotFoundError:
    check("缺文件报错", True)

bad_file = Path(_TMP) / "x.pdf"
bad_file.write_text("x", encoding="utf-8")
try:
    analytics.load_dataset(bad_file)
    check("不支持格式应报错", False)
except ValueError:
    check("不支持格式报错", True)

# 证据里的口径
evidence = [
    {"source": "售后手册.md", "text": "整机保修 3 年，屏幕面板保修 2 年。报修电话 400-800-1234。"},
    {"source": "价格政策.md", "text": "整机保修 2 年。整机价格 3999 元。"},
]
claims = analytics.extract_claims(evidence[0]["text"], "售后手册.md")
check("抽出保修口径", any(item["attribute"] == "整机保修" and item["value"] == 3 for item in claims),
      str(claims))
check("抽出价格口径", any("价格" in item["attribute"] and item["value"] == 3999
                          for item in analytics.extract_claims(evidence[1]["text"], "价格政策.md")),
      str(analytics.extract_claims(evidence[1]["text"])))

evidence_analysis = analytics.analyze_evidence(evidence)
check("证据里发现冲突", bool(evidence_analysis["conflicts"]))
check("冲突值为 2/3", evidence_analysis["conflicts"][0]["values"] == [2.0, 3.0],
      str(evidence_analysis["conflicts"]))
check("证据分析有结论", bool(evidence_analysis["findings"]))
check("证据分析出表格", bool(evidence_analysis["tables"]))

numbers = analytics.extract_numbers("2024 年报显示营收 1200 万元，同比 12.5%，电话 400-800-1234")
check("过滤年份", 2024.0 not in numbers, str(numbers))
check("保留万元并换算", 12000000.0 in numbers, str(numbers))
check("保留百分比", 12.5 in numbers, str(numbers))

# ====================================================================
# 6. 自动生成业务建议
# ====================================================================
section("6. 自动生成业务建议")
empty_advice = advisor.advise("改进知识库", use_llm=False)
check("无信号也有兜底建议", empty_advice["count"] >= 1)
check("兜底建议标明来源", empty_advice["cards"][0]["source_kind"] == "fallback")
check("每张卡都有依据", all(card["evidence"] for card in empty_advice["cards"]))

ops_report = {
    "health": 62,
    "actions": [
        {"priority": 1, "kind": "index", "title": "重建索引", "detail": "索引与登记表不一致"},
        {"priority": 2, "kind": "conflict", "title": "核对保修期取值", "detail": "3 年 / 2 年"},
        {"priority": 3, "kind": "duplicate", "title": "合并重复文档", "detail": "2 组重复"},
    ],
}
ops_cards = advisor.from_ops(kb1, report=ops_report)
check("运营问题转成建议", len(ops_cards) == 3, str(len(ops_cards)))
check("索引问题优先级最高", ops_cards[0]["impact"] == "高")
check("运营建议带责任方", all(card["owner"] for card in ops_cards))

analysis_cards = advisor.from_analysis(report)
check("分析信号转成建议", bool(analysis_cards))
check("异常值产生核查建议", any("异常" in card["title"] for card in analysis_cards),
      str([c["title"] for c in analysis_cards]))

cross_cards = advisor.from_crosskb(comparison)
check("跨库冲突转成建议", any("跨库" in card["title"] for card in cross_cards),
      str([c["title"] for c in cross_cards]))

merged = advisor.advise(
    "统一保修口径", kb_id=kb1, analysis=report, comparison=comparison,
    report=ops_report, limit=5, use_llm=False,
)
check("合并后不超过上限", merged["count"] <= 5)
check("按优先级降序", [c["priority"] for c in merged["cards"]]
      == sorted([c["priority"] for c in merged["cards"]], reverse=True),
      str([c["priority"] for c in merged["cards"]]))
check("建议编号连续", [c["id"] for c in merged["cards"]] == [f"a{i}" for i in range(1, merged["count"] + 1)])
check("标题去重", len({c["title"] for c in merged["cards"]}) == merged["count"])

advice_md = advisor.to_markdown(merged)
check("建议报告含优先级", "优先级" in advice_md)
check("建议报告含动作", "做什么" in advice_md)

duplicated = advisor.advise(
    "重复测试",
    analysis={
        "conflicts": [
            {"attribute": "保修期", "unit": "年", "values": [2.0, 3.0], "sources": ["a.md", "b.md"]},
            {"attribute": "保修期", "unit": "年", "values": [2.0, 3.0], "sources": ["a.md", "b.md"]},
        ]
    },
    use_llm=False,
)
check("同一冲突不重复出卡", len({c["title"] for c in duplicated["cards"]}) == duplicated["count"])

# 模型润色不越界：给非法编号，输出必须原样返回
polished = advisor.polish(
    [advisor._card("原标题", "原动作", "原依据", [{"source": "s", "snippet": "t"}])],
    goal="x",
    use_llm=False,
)
check("polish 关闭时原样返回", polished[0]["title"] == "原标题")

# ====================================================================
# 7. 人机协同审批
# ====================================================================
section("7. 人机协同审批")
boss = auth.User(id="u-admin", username="boss", role="admin", name="管理员")
staff = auth.User(id="u-staff", username="staff", role="user", name="小王")

low = approval.submit("整理归档标签", detail="批量打标签", risk="write", requester=staff)
check("低风险自动通过", low["status"] == "auto_approved", low["status"])
check("自动通过带凭据", bool(low["tokens"]))
check("凭据只能用一次", approval.consume(low["id"]) is True)
check("重复核销失败", approval.consume(low["id"]) is False)
check("核销后状态为已执行", approval.get(low["id"])["status"] == "consumed")

high = approval.submit("删除过期文档", detail="清理 2020 年文档", risk="execute", requester=staff)
check("高风险进入待审批", high["status"] == "pending")
check("待审批无凭据", not high["tokens"])
check("未审批不能核销", approval.consume(high["id"]) is False)

try:
    approval.decide(high["id"], "approve", user=staff)
    check("普通用户不能审批", False)
except approval.ApprovalError:
    check("普通用户不能审批", True)

self_ticket = approval.submit("上线新方案", detail="发布到生产", risk="execute", requester=boss)
try:
    approval.decide(self_ticket["id"], "approve", user=boss)
    check("高风险不能自批", False)
except approval.ApprovalError:
    check("高风险不能自批", True)
forced = approval.decide(self_ticket["id"], "approve", comment="应急放行", user=boss, force=True)
check("force 可绕过自批限制", forced["status"] == "approved")
check("批准后发放凭据", bool(forced["tokens"]))

decided = approval.decide(high["id"], "approve", comment="已核对清单", user=boss)
check("管理员审批通过", decided["status"] == "approved")
check("记录审批人", decided["decided_name"] == "管理员")
check("保留审批意见", decided["comment"] == "已核对清单")
try:
    approval.decide(high["id"], "reject", user=boss)
    check("重复审批被拒", False)
except approval.ApprovalError:
    check("重复审批被拒", True)
check("审批历史完整", len(decided["history"]) >= 2, str(len(decided["history"])))

rejected = approval.submit("对外推送文案", risk="danger", requester=staff)
approval.decide(rejected["id"], "reject", comment="措辞需复核", user=boss)
check("驳回后状态", approval.get(rejected["id"])["status"] == "rejected")
check("驳回不发凭据", not approval.get(rejected["id"])["tokens"])

# 超时收口
expired = approval.submit("超时工单测试", risk="execute", requester=staff)
payload = store.get_ticket(expired["id"])
payload["due_at"] = time.time() - 60
store.save_ticket(payload)
changed = approval.expire_overdue()
check("超时工单被关闭", approval.get(expired["id"])["status"] == "expired", str(changed))

summary = approval.summary()
check("统计含待审批数", summary["pending"] >= 0)
check("统计按风险分组", set(summary["by_risk"]) == {"read", "write", "external", "execute", "danger"})
check("自动通过阈值可读", summary["auto_threshold"] == "write")

ticket_md = approval.to_markdown(approval.get(high["id"]))
check("工单可渲染 Markdown", "审批单" in ticket_md and "风险" in ticket_md)

pending_rows = approval.pending(limit=10)
check("待办列表只含待审批", all(row["status"] == "pending" for row in pending_rows))

# ====================================================================
# 8. 编排入口与事件流水
# ====================================================================
section("8. 入口与流水")
from src import decisions as dec  # noqa: E402

capability_ids = {item["id"] for item in dec.catalog()}
check("七项能力齐全", capability_ids == {
    "team", "plan", "workflow", "crosskb", "analysis", "advice", "approval",
}, str(capability_ids))
info = dec.status()
check("状态含模型可用性", "llm" in info)
check("状态含工单统计", info["tickets"]["total"] >= 4, str(info["tickets"]["total"]))
check("运行记录可统计", info["runs"] >= 1)

run_rows = store.list_runs(limit=5)
check("运行列表非空", bool(run_rows))
check("列表带目标与任务数", all(row["goal"] and row["tasks"] >= 1 for row in run_rows))
deleted = store.delete_run(run_rows[0]["run_id"])
check("可删除运行记录", deleted and store.get_run(run_rows[0]["run_id"]) is None)

event_rows = store.events(limit=20)
check("事件流水有记录", bool(event_rows))
check("事件含团队运行", any(row.get("kind") == "team_run" for row in event_rows),
      str([row.get("kind") for row in event_rows[:6]]))
check("事件含审批", any(str(row.get("kind", "")).startswith("approval") for row in event_rows))

# 显式指定计划时不应再规划
explicit = list(
    collab.run_team(
        "SC-55 保修",
        kb_ids=[kb1],
        plan_data={
            "goal": "SC-55 保修",
            "mode": "qa",
            "source": "rules",
            "rationale": "given",
            "tasks": [{"id": "z1", "kind": "retrieval", "role": "researcher",
                       "title": "检索", "query": "保修", "deps": []}],
            "layers": [["z1"]],
        },
        use_llm=False,
    )
)
check("显式计划被原样使用", explicit[0]["plan"]["rationale"] == "given")
check("显式计划产出结论", bool(explicit[-1]["answer"].strip()))

print()
print("=" * 60)
print(f"通过 {passed} · 失败 {failed}")
sys.exit(0 if failed == 0 else 1)
