"""前沿 RAG 自检：GraphRAG / Agentic / 自动评估 / 多模态 / 多智能体。

    .venv/Scripts/python.exe tests/test_frontier.py

全程 LLM_API_KEY 置空，验的是「没有模型也能给出可用结论」：
图路径靠代码遍历、决策靠规则、评估建议靠数值、多模态靠本地解析、
Agent 观点靠证据编号与加权投票。模型只影响措辞。

用真实入库与真实建图（不 mock 向量库），因为这些能力的边界恰恰在元数据形状上。
"""

from __future__ import annotations

import base64
import io
import json
import math
import os
import struct
import sys
import tempfile
import wave
from pathlib import Path
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="myrag-frontier-")
os.environ["MYRAG_DATA_DIR"] = _TMP
os.environ["AUTH_ENABLED"] = "false"
os.environ["JOBS_ENABLED"] = "false"
os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""
os.environ["AUTO_SUMMARY_ENABLED"] = "false"
os.environ["AUTO_GRAPH_ENABLED"] = "false"
os.environ["USE_RERANKER"] = "false"
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["LLM_API_KEY"] = ""

from src import frontier  # noqa: E402
from src import kb  # noqa: E402
from src import kg  # noqa: E402
from src.ingest import ingest_path  # noqa: E402
from src.frontier import (  # noqa: E402
    agentic,
    evaluation,
    graphrag,
    multimodal,
    store,
    swarm,
)

passed, failed = 0, 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed, failed
    if condition:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


def section(title: str) -> None:
    print()
    print(title)


def write(name: str, text: str) -> str:
    path = Path(_TMP) / name
    path.write_text(text, encoding="utf-8")
    return str(path)


# ====================================================================
# 0. 两个真实知识库 + 真图谱
# ====================================================================
section("0. 准备数据")
SERVICE = """# SC-55 售后手册

## 保修政策

整机保修 3 年，屏幕面板保修 2 年。报修电话 400-800-1234。

## 响应时效

上门服务承诺 48 小时内到达。SC-55 由华东服务中心负责。
"""
PRICE = """# SC-55 价格与渠道政策

## 整机价格

整机价格 3999 元，渠道返点 8%。

## 保修差异

价格政策里整机保修写的是 2 年，上门服务 72 小时内到达。
"""
ingest_path(write("service.md", SERVICE))
kb1 = kb.active_kb_id()
built = kg.build(kb1)
check("图谱构建成功", built["entities"] > 0 and built["relations"] > 0, str(built))
kb2 = kb.create_knowledge_base("价格库")["id"]
kb.set_active_kb(kb2)
ingest_path(write("price.md", PRICE))
kb.set_active_kb(kb1)
check("两个库就绪", kb1 != kb2)

# ====================================================================
# 1. 能力目录与状态
# ====================================================================
section("1. 能力目录")
catalog = frontier.catalog()
check("五项能力", len(catalog) == 5, str(len(catalog)))
check(
    "能力 id 齐全",
    {item["id"] for item in catalog}
    == {"graphrag", "agentic", "evaluation", "multimodal", "swarm"},
)
check("每项都有入口与说明", all(item.get("entry") and item.get("summary") for item in catalog))
info = frontier.status()
check("状态包含五项", info["capabilities"] == 5)
check("状态含多模态能力", isinstance(info.get("media"), dict) and "chart" in info["media"])
check("状态含运行统计", "runs" in info["runs"])
frontier.require_enabled()

# ====================================================================
# 2. GraphRAG
# ====================================================================
section("2. GraphRAG 知识图谱检索")
communities = graphrag.community_detect(kb1)
check("发现社区", len(communities) >= 1, str(communities))
check("社区有可读标签与文档", all(item.get("label") and "documents" in item for item in communities))
graph = kg.get_graph(kb1, limit=100)
seeds = [str(item["name"]) for item in (graph.get("entities") or [])[:2]]
paths = graphrag.multi_hop(kb1, seeds, hops=2)
check("多跳路径非空", len(paths) > 0, str(len(paths)))
check(
    "路径是简单路径（节点不重复）",
    all(len(set(item["nodes"])) == len(item["nodes"]) for item in paths),
)
check("路径带关系类型", all(item["edges"] for item in paths))
check("路径带来源文档", all("documents" in item for item in paths))
check("路径带可信度", all(0 <= item["confidence"] <= 1 for item in paths))
two_hop = [item for item in paths if item["hops"] == 2]
check("存在跨实体二跳路径", len(two_hop) > 0)
text = graphrag.path_text(two_hop[0]) if two_hop else ""
check("路径文本有箭头", "→" in text or "←" in text, text)
# 用「路径里没有重复使用同一条边」判断，而不是数标签子串：
# 「SC-55」是「SC-55 售后手册」的子串，按子串计数会误报。
check("路径不重复使用同一条边",
      all(len(item["used"]) == len(item["edges"]) for item in two_hop) if two_hop else False)

result = graphrag.graph_query("保修政策和上门服务有什么关系", kb1, save=True)
check("图查询返回种子", len(result["seeds"]) > 0)
check("图查询返回证据", len(result["evidence"]) > 0)
check(
    "证据形态与 retriever 一致",
    all({"id", "text", "metadata", "score", "kb_id"} <= set(item) for item in result["evidence"]),
)
check("证据标记为 graph", all(item["metadata"]["evidence"] == "graph" for item in result["evidence"]))
check("结论非空", len(result["reasoning"]["text"]) > 20)
check("结论有置信度", 0 <= result["reasoning"]["confidence"] <= 1)
check("子图非空", bool(result["subgraph"]["entities"]))
check("运行已落盘", store.get_run(result["id"]) is not None)
empty = graphrag.multi_hop(kb1, [])
check("空种子返回空", empty == [])
ghost = graphrag.graph_query("问题", "ghost-kb", save=False)
check("空库返回空路径而不是报错", not ghost["paths"] and not ghost["seeds"])

# ====================================================================
# 3. Agentic RAG
# ====================================================================
section("3. Agentic RAG 自主决策")
plan = agentic.decide("SC-55 整机保修几年", [kb1])
steps = {item["step"] for item in plan["trace"]}
check("记录是否检索", "need_retrieve" in steps)
check("记录选哪个库", "select_kb" in steps and plan["kbs"]["selected"] == [kb1])
check("记录是否调工具", "call_tool" in steps)
check("记录检索策略", "plan_rounds" in steps)
check("记录停止条件", "stop_rule" in steps)
check("普通问题需要检索", plan["need_retrieve"])
skip = agentic.decide("你好", [kb1])
check("寒暄跳过检索", not skip["need_retrieve"] and skip["strategy"] == "skip")
tool_plan = agentic.decide("帮我生成一份报告", [kb1])
check("识别工具意图", tool_plan["tool"]["needed"] and not tool_plan["tool"]["auto_run"])
check("不可见库被拒绝", "ghost-kb" in agentic.choose_kbs("问题", ["ghost-kb"])["rejected"])

run = agentic.execute("SC-55 整机保修几年", [kb1], save=True)
check("自主检索拿到证据", len(run["hits"]) > 0, str(len(run["hits"])))
check("至少一轮", len(run["rounds"]) >= 1)
check("有终止原因", run["stop"] in {"enough", "rounds", "no_progress", "skip", "no_kb"})
trace_steps = {item["step"] for item in run["decision"]["trace"]}
check("轨迹含每轮检索", any(item.startswith("retrieve-") for item in trace_steps))
check("轨迹含终止步骤", "stop" in trace_steps)
check("命中按 id 去重", len({str(h.get("id")) for h in run["hits"]}) == len(run["hits"]))
check("运行已落盘", store.get_run(run["id"]) is not None)
soft = agentic.execute("你叫什么名字", [kb1], save=False)
check("寒暄不产生检索轮次", soft["stop"] == "skip" and not soft["rounds"])

# ====================================================================
# 4. RAG 自动评估闭环
# ====================================================================
section("4. RAG 自动评估闭环")
weak = {
    "samples": 2,
    "summary": {
        "overall_score": 48.0,
        "retrieval": {"recall@k": 0.25, "mrr": 0.35},
        "answer": {
            "citation_precision": 0.2,
            "faithfulness_score": 0.4,
            "refusal_accuracy": 0.95,
            "p95_ms": 8000,
        },
    },
}
findings = evaluation.diagnose(weak)
ids = {item["id"] for item in findings["suggestions"]}
check("样本不足给建议", "fix-samples" in ids, str(ids))
check("召回低给建议", "fix-retrieval-recall@k" in ids)
check("引用差给建议", "fix-answer-citation_precision" in ids)
check("忠实度低给建议", "fix-answer-faithfulness_score" in ids)
check("延迟高给建议", "fix-answer-p95_ms" in ids)
check("拒答好不误报", "fix-answer-refusal_accuracy" not in ids)
check("每条建议可执行", all(item.get("config_hint") for item in findings["suggestions"]))
good = evaluation.diagnose(
    {"samples": 8, "summary": {"overall_score": 90, "retrieval": {"recall@k": 0.9, "mrr": 0.9},
                               "answer": {"citation_precision": 0.95, "faithfulness_score": 0.94}}}
)
check("指标好时不乱提建议", len(good["suggestions"]) == 1 and good["suggestions"][0]["id"] == "fix-keep")

baseline = {
    "id": "eval-base", "created": 1, "kb_id": kb1,
    "summary": {"overall_score": 80, "retrieval": {"recall@k": 0.8}, "answer": {"citation_precision": 0.8}},
}
target = {
    "id": "eval-new", "created": 2, "kb_id": kb1,
    "summary": {"overall_score": 70, "retrieval": {"recall@k": 0.7}, "answer": {"citation_precision": 0.85}},
}
# evalkit.list_runs 返回最新在前，这里照真实形状给，才能验出趋势是时间正序
with patch.object(evaluation.evalkit, "list_runs", return_value=[target, baseline]):
    cmp = evaluation.compare("eval-base", "eval-new")
    trend = evaluation.trend(limit=5)
check("对比逐指标", len(cmp["rows"]) == 3, str(cmp["rows"]))
check("识别回归", cmp["verdict"] == "regression" and len(cmp["regressions"]) == 2)
check("趋势按时间正序", [p["id"] for p in trend["points"]] == ["eval-base", "eval-new"])
weak_run = {
    "id": "eval-weak", "created": 3, "kb_id": kb1,
    "summary": {
        "overall_score": 48,
        "retrieval": {"recall@k": 0.25},
        "answer": {"citation_precision": 0.2},
    },
}
with patch.object(evaluation.evalkit, "list_runs", return_value=[weak_run]):
    patched = evaluation.apply_suggestion("fix-retrieval-recall@k", note="测试记录")
check("建议可记入台账", patched.get("ok") and patched["patch"]["applied"] is False)
check("台账可读", any(row["suggestion_id"] == "fix-retrieval-recall@k" for row in evaluation.patches()))
with patch.object(evaluation.evalkit, "list_runs", return_value=[target]):
    optimized = evaluation.optimize(kb1)
check("闭环入口给出诊断", optimized["kb_id"] == kb1 and "suggestions" in optimized)
check(
    "闭环写入运行记录",
    any(row["kind"] == "eval_optimize" for row in store.list_runs(limit=100)),
)

# ====================================================================
# 5. 多模态 RAG
# ====================================================================
section("5. 多模态 RAG")
caps = multimodal.capabilities()
check("文本与表格恒可用", caps["text"] and caps["table"])
check("图表能力已识别", caps["chart"] in (True, False))
check("视频抽帧能力已识别", caps["video_frames"] in (True, False))

buf = io.BytesIO()
with wave.open(buf, "wb") as handle:
    handle.setnchannels(1)
    handle.setsampwidth(2)
    handle.setframerate(8000)
    handle.writeframes(
        b"".join(struct.pack("<h", int(9000 * math.sin(2 * math.pi * 440 * t / 8000))) for t in range(8000))
    )
audio = multimodal.parse("tone.wav", buf.getvalue(), save=True)
check("音频解析成功", audio["modality"] == "audio" and audio["ok"])
check("音频时长准确", abs(audio["meta"]["duration_s"] - 1.0) < 0.01, str(audio["meta"]))
check("音频采样率正确", audio["meta"]["sample_rate"] == 8000)
check("音频产出文本块", audio["block_count"] >= 1 and "音频文件" in audio["blocks"][0]["text"])
check("未配置 ASR 时明确说明", "未配置" in (audio.get("note") or ""))

from PIL import Image, ImageDraw  # noqa: E402

image = Image.new("RGB", (240, 140), "white")
draw = ImageDraw.Draw(image)
draw.line((20, 15, 20, 120), fill="black")
draw.line((20, 120, 220, 120), fill="black")
draw.rectangle((45, 70, 80, 120), fill="red")
draw.rectangle((100, 40, 135, 120), fill="blue")
png = io.BytesIO()
image.save(png, format="PNG")
shot = multimodal.parse("chart.png", png.getvalue(), save=False)
check("图片解析成功", shot["modality"] == "image" and shot["ok"])
check("图表识别到坐标轴", shot["meta"]["chart"]["has_axes"])
check("图表识别到颜色", shot["meta"]["chart"]["colored_ratio"] > 0.05)
check("图片产出文本块", shot["block_count"] >= 1)

table = multimodal.parse("data.csv", "品类,数值\n保修,3\n响应,48\n".encode("utf-8"), save=False)
check("表格解析成功", table["modality"] == "table" and table["block_count"] > 0)
check("表格保留内容", any("保修" in item["text"] for item in table["blocks"]))
unsupported = multimodal.parse("x.bin", b"abc", save=False)
check("不支持类型明确失败", not unsupported["ok"] and "暂不支持" in unsupported["error"])
doc = multimodal.to_document(table)
check("可转成虚拟文档", doc["name"] == "data.csv" and "保修" in doc["text"])
oversize = multimodal.parse("big.wav", b"x" * (20 * 1024 * 1024 + 1), save=False)
check("超大文件被拒绝", not oversize["ok"] and "上限" in oversize["error"])

# ====================================================================
# 6. Multi-Agent 协作
# ====================================================================
section("6. Multi-Agent 协作")
roles = swarm.roles()
check("四个角色", {item["id"] for item in roles} == {"researcher", "analyst", "reviewer", "judge"})
check("角色有立场与权重", all(item.get("stance") and item.get("weight") for item in roles))
debate = swarm.debate("整机保修 3 年适用于全部机型吗", [kb1], save=True)
check("辩论有消息", len(debate["messages"]) >= 4, str(len(debate["messages"])))
check("资料员先发言", debate["messages"][0]["from"] == "researcher")
check("审核员收到分析员原话", any(
    item["from"] == "reviewer" and "分析员" in item["content"] for item in debate["messages"]
))
check("裁判最后裁决", debate["messages"][-1]["from"] == "judge")
check("裁决枚举正确", debate["verdict"] in {"supported", "disputed", "balanced", "insufficient"})
check("观点挂证据编号", all("evidence_ids" in item for item in debate["messages"]))
check("有证据支撑", len(debate["evidence"]) > 0)
check("裁决有分数", set(debate["scores"]) == {"pro", "con"})
check("辩论已落盘", store.get_run(debate["id"]) is not None)

ballot = swarm.vote("整机保修几年", ["整机保修 3 年", "整机保修 2 年"], [kb1], save=False)
check("投票产生排名", len(ballot["ranking"]) == 2)
check("投票有三张票", len(ballot["ballots"]) == 3)
check("投票有胜出者", ballot["winner"] in {"整机保修 3 年", "整机保修 2 年"})
check("分数降序", ballot["ranking"][0]["score"] >= ballot["ranking"][1]["score"])

with patch("src.decisions.collab.collect_team", return_value={"answer": "流水线答案", "plan": {"a": 1}, "run": {}}):
    piped = swarm.run("问题", [kb1], mode="pipeline", save=False)
check("流水线复用已有协作", piped["answer"] == "流水线答案" and piped["mode"] == "pipeline")

# ====================================================================
# 7. 存储与边界
# ====================================================================
section("7. 存储与边界")
try:
    store.get_run("../evil")
    check("运行编号防穿越", False)
except ValueError:
    check("运行编号防穿越", True)
check("落盘后可读", store.get_run(debate["id"]) is not None)
all_runs = store.list_runs(limit=100)
check("运行流水可列出", len(all_runs) >= 4)
check("按类型过滤", all(row["kind"] == "graphrag" for row in store.list_runs(kind="graphrag")))
check("事件流水非空", len(store.events(50)) > 0)
before = len(store.list_runs(limit=100))
check("删除运行成功", store.delete_run(debate["id"]))
check("删除后数量减少", len(store.list_runs(limit=100)) == before - 1)
check("重复删除返回 False", not store.delete_run(debate["id"]))

print()
print(f"通过 {passed} / {passed + failed}，失败 {failed}")
if failed:
    sys.exit(1)
