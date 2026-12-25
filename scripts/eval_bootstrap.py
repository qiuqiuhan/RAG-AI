"""从知识库自动出题并跑评估，把报告打到终端。

为什么单独给一个脚本而不是只留函数：
「100 条测试题自动生成报告」是验收口径，验收要能**一条命令跑出来**，
不能让验收人先写一段 Python 才能验证。

用法：

    # 1) 只出题：从库里抽 100 个片段让模型出 100 道题，存成草稿数据集
    python scripts/eval_bootstrap.py --kb kb-4d704231 --limit 100

    # 2) 出题 + 跑评估（默认 both：检索指标 + 答案指标，最慢也最全）
    python scripts/eval_bootstrap.py --kb kb-4d704231 --limit 100 --run

    # 3) 只跑已有数据集（不重新出题），只看召回指标，最快
    python scripts/eval_bootstrap.py --dataset data/eval/datasets/draft-kb-4d704231.jsonl --run --mode retrieval

注意：出题与答案评估都要调真实模型，100 条大致是「几分钟 + 有 token 费用」的量级；
只想快速看召回时用 `--mode retrieval`（只走向量/BM25，不调模型生成答案）。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import evalkit  # noqa: E402


def _progress(label: str):
    def inner(index: int, total: int, sample: dict) -> None:
        question = str((sample or {}).get("question") or "")[:40]
        print(f"  [{label}] {index}/{total} {question}", flush=True)

    return inner


def main() -> int:
    parser = argparse.ArgumentParser(description="自动出题 + 评估报告")
    parser.add_argument("--kb", default="", help="知识库 id，空则用当前选中的库")
    parser.add_argument("--limit", type=int, default=100, help="出多少道题（默认 100）")
    parser.add_argument("--dataset", default="", help="已有数据集路径；给了就不再出题")
    parser.add_argument("--run", action="store_true", help="出题/加载后立刻跑评估")
    parser.add_argument("--mode", default="both", choices=["retrieval", "rag", "both"],
                        help="评估模式：retrieval 只算召回，rag 只算答案，both 都算")
    parser.add_argument("--top-k", type=int, default=5, help="评估时的 top_k（默认 5）")
    parser.add_argument("--out", default="", help="数据集输出路径（默认 draft-<kb>.jsonl）")
    args = parser.parse_args()

    dataset = args.dataset
    try:
        if not dataset:
            print(f"开始出题：limit={args.limit} kb={args.kb or '(当前库)'}")
            dataset = str(evalkit.bootstrap(kb_id=args.kb, limit=max(1, args.limit), out=args.out or None))
            samples = evalkit.load_dataset(dataset)
            print(f"已生成 {len(samples)} 条 → {dataset}")
        else:
            samples = evalkit.load_dataset(dataset)
            print(f"载入 {len(samples)} 条 → {dataset}")
    except Exception as exc:  # noqa: BLE001 - 命令行要把原因原样打出来
        print(f"准备数据集失败：{type(exc).__name__}: {exc}")
        return 1

    if not args.run:
        print("没加 --run，只出题。要跑评估加 --run。")
        return 0

    print(f"开始评估：mode={args.mode} top_k={args.top_k}")
    try:
        report = evalkit.run(
            dataset,
            kb_id=args.kb,
            mode=args.mode,
            top_k=args.top_k,
            persist=True,
            progress=_progress("eval"),
        )
    except Exception as exc:  # noqa: BLE001
        print(f"评估失败：{type(exc).__name__}: {exc}")
        return 1

    print("\n" + evalkit.summary_text(report))
    print(f"\n批次 id：{report.get('id')}（报告已落库，界面「评估」页可查）")
    print(f"数据集：{dataset}")
    for item in report.get("items") or []:
        error = item.get("retrieval_error") or (item.get("answer") or {}).get("error")
        if error:
            print(f"  失败样例 {item.get('id')}: {error}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())