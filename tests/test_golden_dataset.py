"""自动化 Golden Dataset 回归测试。

CI 每次跑都会：
1. 校验仓库内 golden 数据集的结构（id 唯一 / 问题非空 / 标注齐全）；
2. 用仓库内固定的小语料重建一个临时知识库（真实入库，不 mock 向量库）；
3. 跑检索评估，断言 recall@k / MRR / hit@1 不低于基线；
4. 用「可控答案」跑答案评估管线，验证关键词覆盖与拒答判定没有回退。

语料与标注都在 tests/golden/ 下，随代码版本管理；改了检索链路导致指标下降，
CI 会立刻失败，不需要真实 LLM Key，也不需要真实业务知识库。

    .venv/Scripts/python.exe tests/test_golden_dataset.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

HERE = Path(__file__).resolve().parent
GOLDEN = HERE / "golden"
DATASET = GOLDEN / "dataset.jsonl"
FIXTURES = GOLDEN / "fixtures"

_TMP = tempfile.mkdtemp(prefix="myrag-golden-")
os.environ["MYRAG_DATA_DIR"] = _TMP
os.environ["AUTH_ENABLED"] = "false"
os.environ["JOBS_ENABLED"] = "false"
os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""
os.environ["USE_RERANKER"] = "false"
os.environ["MIN_RERANK_SCORE"] = "-1"
os.environ["AUTO_SUMMARY_ENABLED"] = "false"
os.environ["AUTO_GRAPH_ENABLED"] = "false"
os.environ["TELEMETRY_ENABLED"] = "false"

from src import evalkit, kb, rag  # noqa: E402
from src.ingest import ingest_path  # noqa: E402

passed, failed = 0, 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global passed, failed
    if ok:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


def test_dataset_schema(samples: list[dict]) -> None:
    print("\n[数据集结构]")
    check("数据集有样本", len(samples) >= 5, str(len(samples)))
    ids = [row["id"] for row in samples]
    check("id 唯一", len(ids) == len(set(ids)), str(ids))
    check("问题非空", all(row["question"].strip() for row in samples))
    check("标注齐全", all(
        isinstance(row["should_refuse"], bool) and isinstance(row["must_contain"], list)
        for row in samples
    ))
    check("有拒答样本", any(row["should_refuse"] for row in samples))
    check("有召回样本", any(row["relevant_sources"] for row in samples))
    check("有标准答案", all(
        row["should_refuse"] or row["reference_answer"] for row in samples
    ))


def build_kb() -> str:
    created = kb.create_knowledge_base("golden")
    kb_id = str(created["id"])
    kb.set_active_kb(kb_id)
    fixtures = sorted(FIXTURES.glob("*.md"))
    for path in fixtures:
        ingest_path(str(path))
    check("固定语料全部入库", len(fixtures) >= 3, str(len(fixtures)))
    return kb_id


def test_retrieval_baseline(kb_id: str) -> None:
    print("\n[检索质量基线]")
    report = evalkit.run(
        DATASET, kb_id=kb_id, mode="retrieval", top_k=5, judge="rule", persist=False
    )
    summary = report["summary"]["retrieval"]
    check("评估覆盖全部样本", summary["evaluated"] == len(evalkit.load_dataset(DATASET)),
          str(summary))
    recall = summary["recall@k"]
    mrr = summary["mrr"]
    hit1 = summary["hit@1"]
    check(f"recall@5 >= 0.85（实际 {recall}）", recall is not None and recall >= 0.85)
    check(f"MRR >= 0.85（实际 {mrr}）", mrr is not None and mrr >= 0.85)
    check(f"hit@1 >= 0.85（实际 {hit1}）", hit1 is not None and hit1 >= 0.85)
    errors = [row for row in report["items"] if row.get("retrieval_error")]
    check("无检索异常", not errors, str(errors[:1]))


def test_answer_pipeline() -> None:
    """用可控答案验证评估管线本身：关键词覆盖与拒答判定不能回退。"""
    print("\n[答案评估管线]")
    samples = evalkit.load_dataset(DATASET)
    by_id = {row["id"]: row for row in samples}
    original = rag.answer_question

    def fake_answer(question, **kwargs):
        # 用问题文本匹配数据集，返回只包含标准答案要点的可控回答
        for row in samples:
            if row["question"] == question and not row["should_refuse"]:
                return {
                    "answer": row["reference_answer"] + " [1]",
                    "sources": [{"source": row["relevant_sources"][0], "text": row["reference_answer"]}],
                    "messages": [],
                }
        return {"answer": "资料中没有相关信息，无法回答。", "sources": [], "messages": []}

    try:
        rag.answer_question = fake_answer
        report = evalkit.run(
            DATASET, kb_id="golden-pipeline", mode="rag", top_k=5,
            judge="rule", persist=False,
        )
    finally:
        rag.answer_question = original

    summary = report["summary"]["answer"]
    check("答案评估覆盖全样本", summary["evaluated"] == len(samples), str(summary))
    check("评估管线无异常", summary["errors"] == 0, str(summary))
    covered = [row for row in report["items"] if not by_id[row["id"]]["should_refuse"]]
    check("关键词覆盖命中标准答案", all(
        row["answer"]["contains"] == 1.0 for row in covered
    ), str([(row["id"], row["answer"]["contains"]) for row in covered]))
    refused = [row for row in report["items"] if by_id[row["id"]]["should_refuse"]]
    check("拒答样本判定正确", all(row["answer"]["refusal_correct"] for row in refused),
          str([row["answer"]["refusal"] for row in refused]))


def main() -> int:
    check("golden 数据集存在", DATASET.exists(), str(DATASET))
    samples = evalkit.load_dataset(DATASET) if DATASET.exists() else []
    test_dataset_schema(samples)
    if not samples:
        print("\n通过 0，失败 1（golden 数据集缺失）")
        return 1
    kb_id = build_kb()
    test_retrieval_baseline(kb_id)
    test_answer_pipeline()
    print(f"\n通过 {passed}，失败 {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
