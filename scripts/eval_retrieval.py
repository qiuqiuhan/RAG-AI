"""检索评估：对比「纯向量」与「混合 + 重排」，并扫描合适的重排阈值。

用法：
    .venv/Scripts/python.exe scripts/eval_retrieval.py

把 CASES 换成你自己文档里的真实问题。改切片、换模型、调阈值后重跑，
就能看到是变好还是变差，而不是凭感觉。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import (  # noqa: E402
    EMBEDDING_MODEL,
    MIN_RERANK_SCORE,
    MIN_SIMILARITY,
    RERANK_MODEL,
    TOP_K,
    USE_RERANKER,
)
from src.retriever import retrieve, reranker_status  # noqa: E402
from src.vector_store import count_chunks, index_fingerprint, search_chunks  # noqa: E402


# expect 为 None 表示「知识库里没有答案，应该拒答」
CASES = [
    {"q": "网页播放器支持哪些格式", "expect": "网页播放器"},
    {"q": "采购给的视频文件能直接播吗", "expect": "WMV"},
    {"q": "这台机器的屏幕亮度是多少", "expect": "亮度"},
    {"q": "怎么全屏启动程序", "expect": "fullscreen"},
    {"q": "npm start 是做什么的", "expect": "npm start"},
    {"q": "内存多大", "expect": "4G"},
    {"q": "如何做红烧肉", "expect": None},
    {"q": "公司年假有多少天", "expect": None},
]

GATES = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9]


def is_hit(hits: list[dict], expect: str | None) -> bool:
    """expect=None 时，只有「一条都没留下」才算正确。"""
    if expect is None:
        return not hits
    return any(
        expect.lower() in hit["text"].lower()
        or expect.lower() in str(hit["metadata"].get("source", "")).lower()
        for hit in hits
    )


def main() -> None:
    total = count_chunks()
    print("=" * 74)
    print("检索评估")
    print("=" * 74)
    print(f"嵌入模型  {EMBEDDING_MODEL}")
    print(f"重排模型  {RERANK_MODEL if USE_RERANKER else '（已关闭）'}")
    print(f"索引指纹  {index_fingerprint()}   片段数  {total}")
    print(f"阈值      向量 {MIN_SIMILARITY:.2f} / 重排 {MIN_RERANK_SCORE:.2f}")

    if total == 0:
        print("\n索引为空，请先在界面里上传文档。")
        return

    if USE_RERANKER:
        state, detail = reranker_status()
        if state != "ok":
            print(f"\n注意：{detail}，本次跑的是「向量 + BM25」融合，没有重排。")
            print(f"下载命令：python -c \"from huggingface_hub import snapshot_download; "
                  f"snapshot_download('{RERANK_MODEL}')\"")

    # 重排不可用时，实际生效的是向量相似度阈值，比较时要按真实阈值算
    active_gate = MIN_RERANK_SCORE if (USE_RERANKER and reranker_status()[0] == "ok") else MIN_SIMILARITY
    print(f"实际生效阈值：{active_gate:.2f}")

    print("-" * 74)
    print(f"{'向量':4s}{'混合':4s}{'最高分':>8s}  {'问题'}")
    print("-" * 74)

    rows = []
    vector_pass = 0

    for case in CASES:
        question, expect = case["q"], case["expect"]

        vector_hits = search_chunks(question, top_k=TOP_K)
        all_hits = retrieve(question, top_k=TOP_K, min_score=-1.0)
        gated_hits = [hit for hit in all_hits if hit["score"] >= active_gate]

        vec_ok = is_hit(vector_hits, expect)
        hyb_ok = is_hit(gated_hits, expect)
        vector_pass += 1 if vec_ok else 0

        best = all_hits[0]["score"] if all_hits else 0.0
        rows.append({"expect": expect, "score": best, "hits": all_hits})

        print(f"{'✓' if vec_ok else '✗':4s}{'✓' if hyb_ok else '✗':4s}{best:8.3f}  {question}")

    hybrid_pass = sum(
        1 for row in rows
        if is_hit([h for h in row["hits"] if h["score"] >= active_gate], row["expect"])
    )
    print("-" * 74)
    print(f"通过率   纯向量 {vector_pass}/{len(CASES)}    混合 + 重排 {hybrid_pass}/{len(CASES)}")

    relevant = [row["score"] for row in rows if row["expect"] is not None]
    rejected = [row["score"] for row in rows if row["expect"] is None]
    if relevant:
        print(f"应命中题的最高分：{min(relevant):.3f} ~ {max(relevant):.3f}")
    if rejected:
        print(f"应拒答题的最高分：{max(rejected):.3f}")

    print("-" * 74)
    print("阈值扫描（分数低于阈值即视为不相关）")
    best_gate, best_correct = None, -1
    for gate in GATES:
        correct = sum(
            1 for row in rows
            if is_hit([h for h in row["hits"] if h["score"] >= gate], row["expect"])
        )
        marker = "  ← 当前" if abs(gate - active_gate) < 0.05 else ""
        print(f"  {gate:.1f}  {correct}/{len(CASES)}{marker}")
        if correct > best_correct:
            best_gate, best_correct = gate, correct

    print(f"\n建议阈值：{best_gate:.1f}（{best_correct}/{len(CASES)}）")
    print("样本小时扫描结果不稳定，文档变多后请重跑一次。")


if __name__ == "__main__":
    main()
