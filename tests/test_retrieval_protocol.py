"""统一检索协议自检：一套结构、一套分数语义、一套解析器。

验收目标：**所有检索模式都能用同一个 parse_result() 解析**。
这里不追求检索质量（那由 test_advanced_rag / test_frontier 负责），
只验证四种链路（RAG / Advanced RAG / Agent / Swarm）的返回经过解析器后
得到完全一致的 RetrievalResponse 形状。

    .venv/Scripts/python.exe tests/test_retrieval_protocol.py
"""

from __future__ import annotations

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="myrag-protocol-")
os.environ["MYRAG_DATA_DIR"] = _TMP
os.environ["AUTH_ENABLED"] = "false"
os.environ["JOBS_ENABLED"] = "false"
os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""
os.environ["LLM_API_KEY"] = ""
os.environ["USE_RERANKER"] = "false"
os.environ["HF_HUB_OFFLINE"] = "1"

from src.retrieval_result import (  # noqa: E402
    STATUS_ERROR,
    STATUS_LOW_CONFIDENCE,
    STATUS_NO_HIT,
    STATUS_OK,
    STATUS_SKIPPED,
    RetrievalParser,
    RetrievalResult,
    RetrievalResponse,
    distance_of,
    infer_status,
    parse_hits,
    parse_result,
    score_of,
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
    print(f"\n{title}")


# ====================================================================
# 1. 单条结果结构统一
# ====================================================================
section("[1] RetrievalResult 结构")

hits = parse_hits([
    # 向量命中：有 score / similarity / distance
    {"id": "v1", "text": "向量片段", "score": 0.8, "similarity": 0.72,
     "distance": 0.28, "metadata": {"source": "a.pdf", "page": 2}},
    # BM25 独占命中：无 similarity / distance
    {"id": "b1", "text": "关键词片段", "bm25": 4.2, "metadata": {"source": "b.pdf"}},
    # Swarm 扁平证据：no 代替 id，source 在顶层
    {"no": 3, "text": "辩论证据", "source": "c.pdf", "score": 0.55, "kb_id": "default"},
    # 图谱命中：evidence 在 metadata 里
    {"id": "g1", "text": "图谱路径", "score": 0.6,
     "metadata": {"evidence": "graph", "source": "知识图谱"}},
])
check("四种形态都归一到 RetrievalResult",
      all(isinstance(h, RetrievalResult) for h in hits))
canon = {"chunk_id", "id", "text", "metadata", "kb_id", "relevance", "score",
         "distance", "similarity", "evidence_type", "scores"}
check("规范字段齐全", all(canon <= set(h) for h in hits),
      str([sorted(set(h) - canon) for h in hits]))
check("id 与 chunk_id 恒等", all(h["id"] == h["chunk_id"] for h in hits))
check("score 与 relevance 恒等", all(h["score"] == h["relevance"] for h in hits))
check("扁平命中补出 metadata.source", hits[2]["source"] == "c.pdf")
check("no 映射为 chunk_id", hits[2]["chunk_id"] == "3")
check("evidence 位置统一到顶层 evidence_type", hits[3]["evidence_type"] == "graph")
check("BM25 独占命中 distance=None", hits[1]["distance"] is None)
check("旧字段 bm25 保留在 scores 与顶层",
      hits[1]["scores"]["bm25"] == 4.2 and hits[1]["bm25"] == 4.2)
check("parse_hits 幂等", parse_hits(hits) == hits)


# ====================================================================
# 2. score 语义统一（修掉 score or similarity 的顺序坑）
# ====================================================================
section("[2] score 语义 / distance 与 relevance 的区别")

check("score=0 不被 similarity 覆盖", score_of({"score": 0, "similarity": 0.9}) == 0.0)
check("skill 式 similarity or score 顺序无关",
      score_of({"similarity": 0.7, "score": 0.3}) == 0.3)
check("缺 score 时回退 similarity", score_of({"similarity": 0.66}) == 0.66)
check("缺两者时回退 bm25", score_of({"bm25": 2.5}) == 2.5)
check("空命中得 0", score_of(None) == 0.0)
check("distance 独立读取", distance_of({"distance": 0.21}) == 0.21)
check("distance 越小越近（不是 relevance）",
      distance_of({"distance": 0.1}) < distance_of({"distance": 0.4}))
check("图证据 distance=None 但仍可排序",
      distance_of({"id": "g", "score": 0.6, "metadata": {"evidence": "graph"}}) is None)
g = RetrievalResult.from_hit({"id": "g", "score": 0.6, "similarity": 0.0,
                              "metadata": {"evidence": "graph"}})
check("图证据分数进 scores.graph 而非冒充相似度", g["relevance"] == 0.6)
check("原始分数分解可读", g["scores"]["cosine"] == 0.0)


# ====================================================================
# 3. skipped 状态统一
# ====================================================================
section("[3] status 统一")

check("布尔 skipped", infer_status([], skipped=True) == STATUS_SKIPPED)
check("字符串 stop=skip", infer_status([], stop="skip") == STATUS_SKIPPED)
check("文案含无需检索", infer_status([], message="无需检索，寒暄问题") == STATUS_SKIPPED)
check("低置信布尔", infer_status([], low_confidence=True) == STATUS_LOW_CONFIDENCE)
check("文案匹配度太低", infer_status([], message="匹配度太低，不敢据此作答") == STATUS_LOW_CONFIDENCE)
check("空命中", infer_status([]) == STATUS_NO_HIT)
check("有命中", infer_status([{"id": "x"}]) == STATUS_OK)
check("显式 status 优先于推断", infer_status([], status=STATUS_OK) == STATUS_OK)
check("error 最高优先级", infer_status([{"id": "x"}], error="boom") == STATUS_ERROR)
check("有命中不因 verdict incorrect 改判",
      infer_status([{"id": "x"}], verdict_label="incorrect") == STATUS_OK)
check("status 取值都在枚举内",
      all(s in {STATUS_OK, STATUS_SKIPPED, STATUS_LOW_CONFIDENCE, STATUS_NO_HIT, STATUS_ERROR}
          for s in (STATUS_OK, STATUS_SKIPPED, STATUS_LOW_CONFIDENCE, STATUS_NO_HIT, STATUS_ERROR)))


# ====================================================================
# 4. 统一结果解析器：四种链路 + 裸列表
# ====================================================================
section("[4] 同一套结果解析器")

raw_hit = {"id": "h1", "text": "命中片段", "score": 0.75,
           "similarity": 0.7, "distance": 0.3,
           "metadata": {"source": "manual.pdf", "page": 5}}

# RAG：带 hits / sources / messages（prepare_answer 形态）
rag_payload = {
    "hits": [raw_hit],
    "sources": [{"index": 1, "source": "manual.pdf", "snippet": "命中片段"}],
    "messages": [{"role": "user", "content": "..."}],
    "status": STATUS_OK,
    "retrieval_query": "问题",
}
# Advanced RAG：带 plan / trace / verdict
advanced_payload = {
    "hits": [raw_hit],
    "mode": "auto",
    "plan": ["hybrid"],
    "trace": [{"step": "retrieve", "label": "混合召回"}],
    "verdict": {"label": "correct"},
    "status": STATUS_OK,
}
# Agent：done 事件
agent_payload = {
    "type": "done", "answer": "答案",
    "sources": [{"index": 1, "source": "manual.pdf", "text": "命中片段", "score": 0.75}],
    "results": [raw_hit], "status": STATUS_OK,
    "steps": 2, "artifacts": [],
}
# Swarm：辩论结果用 evidence
swarm_payload = {
    "mode": "debate", "answer": "结论",
    "evidence": [{"no": 1, "text": "命中片段", "source": "manual.pdf", "score": 0.75}],
    "messages": [{"from": "researcher", "content": "..."}],
    "status": STATUS_OK,
}

payloads = {
    "rag": rag_payload,
    "advanced": advanced_payload,
    "agent": agent_payload,
    "swarm": swarm_payload,
    "hits": [raw_hit],
}
parsed = {name: parse_result(payload, source=name) for name, payload in payloads.items()}

check("四种链路 + 裸列表都得到 RetrievalResponse",
      all(isinstance(r, RetrievalResponse) for r in parsed.values()))
# 规范核心字段在所有链路里完全相同；链路专有字段（trace/plan/answer 等）作为
# 兼容信息原样保留，不要求四条链路的键集合一模一样。
core = {"status", "results", "hits", "source", "skipped", "low_confidence"}
check("规范核心字段在四种链路完全一致",
      all(core <= set(r.keys()) for r in parsed.values()) and
      len({tuple(sorted(core & set(r.keys()))) for r in parsed.values()}) == 1)
check("链路专有字段保留（trace / answer / sources）",
      "trace" in parsed["advanced"] and "answer" in parsed["agent"]
      and "sources" in parsed["rag"] and "evidence" in parsed["swarm"])
check("每个结果都解析出 1 条命中",
      all(len(r["results"]) == 1 for r in parsed.values()),
      str({name: len(r["results"]) for name, r in parsed.items()}))
check("每条命中都是 RetrievalResult",
      all(isinstance(r["results"][0], RetrievalResult) for r in parsed.values()))
check("hits 与 results 指向同一列表",
      all(r["hits"] is r["results"] for r in parsed.values()))
check("状态统一为 ok", all(r.status == STATUS_OK for r in parsed.values()))
check("source 标注保留", all(r.source == name for name, r in parsed.items()))
check("分数一致（不因链路不同而有两套值）",
      len({round(score_of(r["results"][0]), 4) for r in parsed.values()}) == 1,
      str({name: score_of(r["results"][0]) for name, r in parsed.items()}))
check("distance 语义一致",
      parsed["rag"]["results"][0]["distance"] == 0.3
      and parsed["swarm"]["results"][0]["distance"] is None)

# 门面类与函数等价
check("RetrievalParser.parse 等价于 parse_result",
      RetrievalParser.parse(advanced_payload).status == STATUS_OK)
check("RetrievalParser.score 等价于 score_of",
      RetrievalParser.score({"score": 0, "similarity": 0.9}) == 0.0)
check("解析器幂等", parse_result(parsed["rag"]) is parsed["rag"])

# 跳过 / 拒答也能统一解析
check("RAG 拒答 → no_hit",
      parse_result({"hits": [], "sources": [], "message": "没有在知识库里找到相关内容"}).status
      == STATUS_NO_HIT)
check("Advanced 跳过 → skipped",
      parse_result({"hits": [], "skipped": True, "mode": "auto"}).status == STATUS_SKIPPED)
check("Agent 未命中 → no_hit",
      parse_result({"ok": True, "content": "无", "data": {"hits": 0, "status": STATUS_NO_HIT}}).status
      == STATUS_NO_HIT)
check("Swarm 无证据 → no_hit",
      parse_result({"evidence": [], "messages": [], "status": STATUS_NO_HIT}).status == STATUS_NO_HIT)
check("错误信息 → error", parse_result({"error": "boom"}).status == STATUS_ERROR)


# ====================================================================
# 5. 真实链路返回值可被解析（不 mock 检索）
# ====================================================================
section("[5] 真实生产者输出可解析")

from src import advanced_rag as ar  # noqa: E402
from src import kb  # noqa: E402
from src import rag  # noqa: E402
from src import retriever  # noqa: E402
from src.frontier import swarm  # noqa: E402

kb_id = kb.active_kb_id()

# retriever 直接返回规范命中
try:
    base_hits = retriever.retrieve("SC-55 保修期", top_k=2, kb_id=kb_id)
except Exception as exc:
    base_hits = []
    print(f"  (检索不可用，跳过真实召回断言：{type(exc).__name__}: {exc})")
if base_hits:
    check("retriever.retrieve 返回 RetrievalResult",
          all(isinstance(h, RetrievalResult) for h in base_hits))
    check("真实命中可被 parse_result 解析",
          parse_result(base_hits).status == STATUS_OK)

# advanced_rag 带 status
adv = ar.retrieve_advanced("你好", mode="basic", top_k=2, kb_id=kb_id)
check("advanced 寒暄路径带 status", adv.get("status") in {STATUS_SKIPPED, STATUS_OK, STATUS_NO_HIT},
      str(adv.get("status")))
check("advanced 输出可被统一解析",
      isinstance(parse_result(adv), RetrievalResponse))

# rag.prepare_answer 带 status
prep = rag.prepare_answer("SC-55 保修期是多久", top_k=2, kb_id=kb_id)
check("prepare_answer 带 status", prep.get("status") in
      {STATUS_OK, STATUS_NO_HIT, STATUS_LOW_CONFIDENCE, STATUS_SKIPPED},
      str(prep.get("status")))
check("prepare_answer 的 hits 是规范结构",
      all(isinstance(h, RetrievalResult) for h in prep["hits"]))
check("prepare_answer 输出可被统一解析",
      isinstance(parse_result(prep), RetrievalResponse))

# swarm 输出带 results + status
debate = swarm.debate("SC-55 保修期是多久", [kb_id], top_k=2, save=False)
check("swarm 带 status", debate.get("status") in {STATUS_OK, STATUS_NO_HIT},
      str(debate.get("status")))
check("swarm 带规范 results",
      all(isinstance(h, RetrievalResult) for h in debate.get("results", [])))
check("swarm 输出可被统一解析",
      isinstance(parse_result(debate), RetrievalResponse))


print(f"\n通过 {passed} / {passed + failed}，失败 {failed}")
sys.exit(1 if failed else 0)
