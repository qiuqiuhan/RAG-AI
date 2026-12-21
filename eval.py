"""评估命令行：建数据集、跑检索/答案评估、看历史批次。

    python eval.py init                                  # 生成模板数据集
    python eval.py bootstrap --kb default --limit 10     # 让模型从文档出草稿题
    python eval.py run --dataset data/eval/datasets/demo.jsonl --mode both
    python eval.py runs                                  # 历史批次
    python eval.py show eval-20261117-101500-abcd        # 看某一批的逐条明细
    python eval.py run --assert recall>=0.8,mrr>=0.7     # 质量门槛：不达标退出码非零
    python eval.py gate --baseline <run_id> --max-drop 0.05   # 回归门禁：对比基线批次
"""

from __future__ import annotations

import argparse
import json
import sys

from src import evalkit
from src.config import TOP_K


def _cmd_init(args) -> int:
    path = evalkit.ensure_demo_dataset()
    print(f"数据集模板：{path}")
    print("按 README 填好 question / relevant_sources 后，执行：")
    print(f"  python eval.py run --dataset \"{path}\" --mode both")
    return 0


def _cmd_bootstrap(args) -> int:
    path = evalkit.bootstrap(kb_id=args.kb or "", limit=args.limit, out=args.out)
    samples = evalkit.load_dataset(path)
    print(f"已生成 {len(samples)} 条草稿题：{path}")
    print("提示：草稿的 relevant_sources 已经填好，可以直接跑检索评估；")
    print("      参考答案与 must_contain 建议人工过一遍，否则答案质量指标会偏低。")
    return 0


# 指标简写 → (summary 里的位置, 中文名)。
# recall / ndcg 里的 @K 由代码补上，不用自己写。
_ASSERT_KEYS = {
    "recall": ("retrieval", "recall@k", "Recall@K"),
    "mrr": ("retrieval", "mrr", "MRR"),
    "ndcg": ("retrieval", "ndcg@k", "NDCG@K"),
    "hit": ("retrieval", "hit@1", "Hit@1"),
    "contains": ("answer", "keyword_coverage", "关键词覆盖"),
    "citation": ("answer", "citation_precision", "引用准确率"),
    "cite_support": ("answer", "citation_sentence_support", "引用句支撑"),
    "similarity": ("answer", "similarity", "答案相似度"),
    "grounded": ("answer", "hallucination.groundedness", "证据支撑度"),
    "num_consist": ("answer", "hallucination.number_consistency", "数字一致性"),
    "faithful": ("answer", "faithfulness_score", "LLM 忠实度"),
    "overall": ("", "overall_score", "综合得分"),
}


def _check_assert(report: dict, spec: str) -> list[str]:
    """把 'recall>=0.8,mrr>=0.7' 翻译成逐项检查，返回不达标说明列表。"""
    failures: list[str] = []
    for chunk in spec.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        for op in (">=", ">", "<=", "<"):
            if op in chunk:
                key, _, value = chunk.partition(op)
                break
        else:
            raise ValueError(f"看不懂的门槛条件：{chunk}（示例 recall>=0.8）")
        key = key.strip().lower()
        if key not in _ASSERT_KEYS:
            raise ValueError(
                f"未知指标 {key}，可用：{', '.join(sorted(_ASSERT_KEYS))}"
            )
        threshold = float(value)
        section, field, label = _ASSERT_KEYS[key]
        actual = (report.get("summary") or {}).get(section, report.get("summary") or {})
        for part in field.split("."):
            actual = (actual or {}).get(part) if isinstance(actual, dict) else None
        if actual is None:
            failures.append(f"{label}：本次没有评估出该指标（数据集缺标注？模式没跑？）")
        elif op == ">=" and actual < threshold:
            failures.append(f"{label}={actual} < 门槛 {threshold}")
        elif op == ">" and actual <= threshold:
            failures.append(f"{label}={actual} ≤ 门槛 {threshold}")
        elif op == "<=" and actual > threshold:
            failures.append(f"{label}={actual} > 门槛 {threshold}")
        elif op == "<" and actual >= threshold:
            failures.append(f"{label}={actual} ≥ 门槛 {threshold}")
    return failures


def _cmd_run(args) -> int:
    dataset = args.dataset or str(evalkit.ensure_demo_dataset())
    # --kb 支持逗号分隔多个库：a1b2,c3d4 → 联合检索评估
    scope = [item.strip() for item in str(args.kb or "").split(",") if item.strip()]
    report = evalkit.run(
        dataset,
        kb_id=scope[0] if len(scope) == 1 else "",
        kb_ids=scope if len(scope) > 1 else None,
        mode=args.mode,
        top_k=args.top_k,
        judge=args.judge,
        limit=args.limit,
    )
    print(evalkit.summary_text(report))

    items = report.get("items") or []
    if args.verbose and items:
        print("\n逐条结果：")
        for item in items:
            retrieval = item.get("retrieval") or {}
            answer = item.get("answer") or {}
            print(
                f"  {item['id']}  {item['question'][:48]:<48}"
                f" recall={retrieval.get('recall', '—')}"
                f" mrr={retrieval.get('mrr', '—')}"
                f" contains={answer.get('contains', '—')}"
                f" cite={answer.get('citation_precision', '—')}"
            )

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))

    if getattr(args, "assert_spec", ""):
        failures = _check_assert(report, args.assert_spec)
        if failures:
            print("\n质量门槛未通过：", file=sys.stderr)
            for line in failures:
                print(f"  ✗ {line}", file=sys.stderr)
            return 2
        print(f"\n质量门槛通过：{args.assert_spec}")
    return 0


# 回归门禁对比的指标（越大越好）。带层级前缀，从 summary 里取。
_GATE_METRICS = [
    ("", "overall_score", "综合得分"),
    ("retrieval", "recall@k", "Recall@K"),
    ("retrieval", "mrr", "MRR"),
    ("retrieval", "ndcg@k", "NDCG@K"),
    ("answer", "keyword_coverage", "关键词覆盖"),
    ("answer", "citation_precision", "引用准确率"),
    ("answer", "citation_sentence_support", "引用句支撑"),
    ("answer", "similarity", "答案相似度"),
]


def _metric(report: dict, section: str, field: str):
    summary = report.get("summary") or {}
    node = summary.get(section, summary) if section else summary
    for part in field.split("."):
        node = node.get(part) if isinstance(node, dict) else None
    return node


def _cmd_gate(args) -> int:
    """与基线批次逐项对比，降幅超阈值就退出码 2（CI 回归门禁）。"""
    base = evalkit.get_run(args.baseline)
    if not base:
        print(f"找不到基线批次 {args.baseline}", file=sys.stderr)
        return 1
    target = evalkit.get_run(args.target) if args.target else None
    if not target:
        rows = evalkit.list_runs(limit=1)
        if not rows:
            print("没有可对比的批次。", file=sys.stderr)
            return 1
        target = evalkit.get_run(rows[0]["id"])
    max_drop = float(args.max_drop)
    failures = []
    print(f"基线 {base['id']}  →  当前 {target['id']}（最大允许降幅 {max_drop}）\n")
    print(f"{'指标':<14}{'基线':>9}{'当前':>9}{'变化':>10}  结果")
    for section, field, label in _GATE_METRICS:
        old, new = _metric(base, section, field), _metric(target, section, field)
        if old is None or new is None:
            print(f"{label:<14}{str(old):>9}{str(new):>9}{'—':>10}  跳过")
            continue
        delta = new - old
        ok = delta >= -max_drop
        print(f"{label:<14}{old:>9}{new:>9}{delta:>+10.3f}  {'✓' if ok else '✗ 回退'}")
        if not ok:
            failures.append(f"{label} 下降 {abs(delta):.3f}（超过 {max_drop}）")
    if failures:
        print("\n回归门禁未通过：", file=sys.stderr)
        for line in failures:
            print(f"  ✗ {line}", file=sys.stderr)
        return 2
    print("\n回归门禁通过：没有指标超过允许降幅。")
    return 0


def _cmd_runs(args) -> int:
    rows = evalkit.list_runs(args.limit)
    if not rows:
        print("还没有评估批次。先跑一次：python eval.py run")
        return 0
    print(f"{'批次':<32}{'知识库':<14}{'模式':<11}{'条数':>5}  {'综合分':>7}  创建时间")
    for row in rows:
        summary = row.get("summary") or {}
        print(
            f"{row['id']:<32}{row['kb_id']:<14}{row['mode']:<11}"
            f"{row['samples']:>5}  {str(summary.get('overall_score')):>7}  {row['created_at']}"
        )
    return 0


def _cmd_show(args) -> int:
    report = evalkit.get_run(args.run_id)
    if not report:
        print(f"找不到批次 {args.run_id}")
        return 1
    print(evalkit.summary_text(report))
    print("\n逐条：")
    for item in report.get("items") or []:
        retrieval = item.get("retrieval") or {}
        answer = item.get("answer") or {}
        print(f"\n[{item['id']}] {item['question']}")
        if retrieval:
            hits = retrieval.get("hits") or []
            print(
                f"  检索 {retrieval.get('ms')}ms  recall={retrieval.get('recall')} "
                f"mrr={retrieval.get('mrr')} ndcg={retrieval.get('ndcg')}"
            )
            for hit in hits[:5]:
                mark = "✓" if hit.get("relevant") else " "
                print(f"    {mark} {hit.get('source')}  score={hit.get('score')}")
        if answer:
            print(f"  回答（{answer.get('ms')}ms）：{(answer.get('answer') or '')[:200]}")
            print(
                f"  关键词={answer.get('contains')} 引用准确率={answer.get('citation_precision')} "
                f"相似度={answer.get('similarity')} 拒答={answer.get('refusal')}"
            )
            if answer.get("judge_score") is not None:
                print(f"  LLM 判分={answer.get('judge_score')} {answer.get('judge_reason', '')}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="RAG 检索与答案质量评估")
    sub = parser.add_subparsers(dest="command")

    init = sub.add_parser("init", help="生成数据集模板")
    init.set_defaults(func=_cmd_init)

    boot = sub.add_parser("bootstrap", help="从知识库文档自动生成草稿题")
    boot.add_argument("--kb", default="", help="知识库 id，默认当前库")
    boot.add_argument("--limit", type=int, default=10, help="生成多少条")
    boot.add_argument("--out", default="", help="输出文件名（相对数据集目录）")
    boot.set_defaults(func=_cmd_bootstrap)

    run = sub.add_parser("run", help="跑一批评估")
    run.add_argument("--dataset", default="", help="数据集路径，默认 demo.jsonl")
    run.add_argument("--kb", default="", help="知识库 id，默认当前库；逗号分隔多个库可评估联合检索")
    run.add_argument("--mode", default="both", choices=["retrieval", "rag", "both"])
    run.add_argument("--top-k", type=int, default=TOP_K)
    run.add_argument("--judge", default="rule", choices=["rule", "llm", "faithful"])
    run.add_argument("--limit", type=int, default=0, help="只跑前 N 条（0=全部）")
    run.add_argument("--verbose", "-v", action="store_true")
    run.add_argument("--json", action="store_true", help="额外打印完整 JSON")
    run.add_argument(
        "--assert",
        dest="assert_spec",
        default="",
        metavar="recall>=0.8",
        help=(
            "质量门槛，逗号分隔多个条件（recall/mrr/ndcg/hit/contains/citation/"
            "cite_support/similarity/grounded/num_consist/faithful/overall），"
            "不达标退出码 2，供 CI 与定时任务使用"
        ),
    )
    run.set_defaults(func=_cmd_run)

    runs = sub.add_parser("runs", help="历史批次")
    runs.add_argument("--limit", type=int, default=20)
    runs.set_defaults(func=_cmd_runs)

    gate = sub.add_parser("gate", help="回归门禁：与基线批次对比，降幅超阈值退出码 2")
    gate.add_argument("--baseline", required=True, help="基线批次 id")
    gate.add_argument("--target", default="", help="当前批次 id，默认最近一次")
    gate.add_argument("--max-drop", type=float, default=0.05, help="最大允许降幅（默认 0.05）")
    gate.set_defaults(func=_cmd_gate)

    show = sub.add_parser("show", help="查看某批明细")
    show.add_argument("run_id")
    show.set_defaults(func=_cmd_show)
    return parser


def main(argv: list[str] | None = None) -> int:
    from src.logging_setup import setup

    setup()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    if getattr(args, "limit", None) == 0:
        args.limit = None
    try:
        return args.func(args)
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
