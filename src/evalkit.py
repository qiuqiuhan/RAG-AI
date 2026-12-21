"""RAG 自动评估：检索指标 + 答案质量 + 引用准确性。

为什么需要它：RAG 的退化是**静默**的。改一次切片大小、换一个 embedding、
调一下重排阈值，回答看起来还是通顺的中文，但引用可能已经指向别的文档。
没有一批带标准答案的问题，就只能靠用户投诉发现。

三层指标，由便宜到贵：

1. **检索层**（不需要模型，秒级）：Recall@K、MRR、NDCG@K、Hit@1。
   只要标了「这个问题该由哪些文档回答」就能算。
2. **答案层**（需要跑一次生成）：关键词覆盖率、与参考答案的字符二元组相似度、
   引用准确率（`[1]` 指向的片段是否真的相关）、拒答是否正确。
3. **LLM 判分**（可选，额外花 token）：让模型按 1~5 分评「是否回答问题、
   是否忠于资料」，归一化后并入总分。默认关闭。

数据集是 JSONL，一行一个问题：

    {"id": "q1", "question": "SC-55 的分辨率是多少？",
     "reference_answer": "3840×2160", "relevant_sources": ["产品手册.pdf"],
     "must_contain": ["3840", "2160"], "tags": ["参数"]}

`relevant_sources` 用文件名而不是 chunk id：文件名是人能标的，
chunk id 会随切片参数变化，写死它等于把评估集绑死在某一版索引上。
"""

from __future__ import annotations

import json
import math
import re
import statistics
import time
import uuid
from datetime import datetime
from pathlib import Path

from src import db, telemetry
from src.config import EVAL_DATASET_DIR, EVAL_RUN_DIR, TOP_K
from src.retrieval_result import score_of

_CITE = re.compile(r"[\[【]\s*(\d{1,2})\s*[\]】]")
_REFUSAL_WORDS = (
    "没有找到", "没有相关", "未找到", "无法回答", "资料中没有", "知识库中没有",
    "没有提及", "不足以回答",
)


# ---------------------------- 数据集 ----------------------------


def datasets() -> list[dict]:
    """列出可用数据集（.jsonl / .json）。"""
    EVAL_DATASET_DIR.mkdir(parents=True, exist_ok=True)
    items = []
    for path in sorted(EVAL_DATASET_DIR.glob("*.jsonl")) + sorted(
        EVAL_DATASET_DIR.glob("*.json")
    ):
        try:
            count = len(load_dataset(path))
        except Exception:
            count = 0
        items.append(
            {
                "name": path.name,
                "path": str(path),
                "samples": count,
                "size_kb": round(path.stat().st_size / 1024, 1),
            }
        )
    return items


def load_dataset(path: str | Path) -> list[dict]:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"数据集不存在：{path}")
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return []

    if path.suffix == ".json":
        payload = json.loads(text)
        items = payload if isinstance(payload, list) else payload.get("samples") or []
    else:
        items = []
        for line in text.splitlines():
            line = line.strip()
            if line:
                items.append(json.loads(line))

    samples = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        question = str(item.get("question") or "").strip()
        if not question:
            continue
        samples.append(
            {
                "id": str(item.get("id") or f"q{index + 1:03d}"),
                "question": question,
                "reference_answer": str(item.get("reference_answer") or "").strip(),
                "relevant_sources": [
                    str(x).strip() for x in (item.get("relevant_sources") or []) if str(x).strip()
                ],
                "relevant_chunks": [
                    str(x).strip() for x in (item.get("relevant_chunks") or []) if str(x).strip()
                ],
                "must_contain": [
                    str(x).strip() for x in (item.get("must_contain") or []) if str(x).strip()
                ],
                "should_refuse": bool(item.get("should_refuse")),
                "tags": [str(x) for x in (item.get("tags") or [])],
                "kb_id": str(item.get("kb_id") or "").strip(),
                "relevance_grades": {
                    str(key): max(0, min(3, int(value or 0)))
                    for key, value in (item.get("relevance_grades") or {}).items()
                    if isinstance(value, (int, float)) or str(value).isdigit()
                }
                if isinstance(item.get("relevance_grades"), dict)
                else {},
            }
        )
    return samples


def save_dataset(path: str | Path, samples: list[dict]) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for sample in samples:
            handle.write(json.dumps(sample, ensure_ascii=False) + "\n")
    return path


DATASET_TEMPLATE = [
    {
        "id": "q001",
        "question": "把这里换成文档里能直接回答的问题",
        "reference_answer": "标准答案（用于相似度与人工核对）",
        "relevant_sources": ["该问题对应的文件名.pdf"],
        "must_contain": ["必须出现的关键词"],
        "should_refuse": False,
        "tags": ["示例"],
    }
]


def ensure_demo_dataset() -> Path:
    """没有数据集时写一份带占位符的模板，让界面不是空白。"""
    target = EVAL_DATASET_DIR / "demo.jsonl"
    if not target.exists():
        save_dataset(target, DATASET_TEMPLATE)
        (EVAL_DATASET_DIR / "README.md").write_text(
            "# 评估数据集\n\n"
            "一行一个 JSON，字段说明：\n\n"
            "| 字段 | 必填 | 说明 |\n|---|---|---|\n"
            "| question | 是 | 问题原话 |\n"
            "| relevant_sources | 检索评估必填 | 应该命中的文件名列表 |\n"
            "| relevant_chunks | 否 | 精确到片段 id（切片参数变了会失效）|\n"
            "| reference_answer | 否 | 参考答案，用于相似度 |\n"
            "| must_contain | 否 | 答案里必须出现的关键词 |\n"
            "| should_refuse | 否 | true 表示该问题本来就答不了，应拒答 |\n\n"
            "生成草稿：`python eval.py bootstrap --kb default --limit 10`\n",
            encoding="utf-8",
        )
    return target


# ---------------------------- 指标 ----------------------------


def recall_at_k(flags: list[bool], k: int, total_relevant: int) -> float:
    """前 K 条里命中的相关文档数 / 标注的相关文档总数。"""
    if total_relevant <= 0:
        return 0.0
    return min(sum(1 for flag in flags[:k] if flag), total_relevant) / total_relevant


def precision_at_k(flags: list[bool], k: int) -> float:
    top = flags[:k]
    return (sum(1 for flag in top if flag) / len(top)) if top else 0.0


def mrr(flags: list[bool]) -> float:
    """第一个相关结果的名次倒数。"""
    for index, flag in enumerate(flags, start=1):
        if flag:
            return 1.0 / index
    return 0.0


def ndcg_at_k(flags: list[bool], k: int) -> float:
    """二元相关性下的 NDCG@K（gain=1，折损 log2(i+1)）。

    分级相关性请用 `ndcg_graded()`：数据集标了 `relevance_grades` 时走它，
    同一文件里的「直接命中」和「顺带提到」不再被当成一样。
    """
    gains = [1.0 if flag else 0.0 for flag in flags[:k]]
    dcg = sum(gain / math.log2(index + 2) for index, gain in enumerate(gains))
    ideal = [1.0] * min(sum(1 for flag in flags if flag), k)
    idcg = sum(gain / math.log2(index + 2) for index, gain in enumerate(ideal))
    return dcg / idcg if idcg > 0 else 0.0


def ndcg_graded(grades: list[int], k: int) -> float:
    """分级相关性 NDCG@K：gain = 2^grade - 1（0/1/2/3 → 0/1/3/7）。

    标准做法：高相关文档的收益按指数增长，让「直接命中」真正拉开差距。
    """
    head = [max(0, int(grade)) for grade in grades[:k]]
    dcg = sum((2 ** grade - 1) / math.log2(index + 2) for index, grade in enumerate(head))
    ideal = sorted((max(0, int(grade)) for grade in grades), reverse=True)[:k]
    idcg = sum((2 ** grade - 1) / math.log2(index + 2) for index, grade in enumerate(ideal))
    return round(dcg / idcg, 3) if idcg > 0 else 0.0


def relevance_grades(hits: list[dict], sample: dict) -> list[int] | None:
    """读数据集的可选字段 `relevance_grades`：{文件名或 chunk id: 0~3}。

    没标就返回 None，调用方回落到二元 flags，保证老数据集行为不变。
    """
    grades = sample.get("relevance_grades")
    if not isinstance(grades, dict) or not grades:
        return None
    lookup = {str(key): max(0, min(3, int(value or 0))) for key, value in grades.items()}
    result = []
    for hit in hits:
        chunk_id = str(hit.get("id") or "")
        source = str((hit.get("metadata") or {}).get("source") or "")
        best = 0
        for key, value in lookup.items():
            if key == chunk_id or _source_matches(source, key):
                best = max(best, value)
        result.append(best)
    return result


def hit_rate_at_1(flags: list[bool]) -> float:
    return 1.0 if flags and flags[0] else 0.0


def _normalize(text: str) -> str:
    return re.sub(r"\s+", "", str(text or "")).lower()


def _bigrams(text: str) -> set[str]:
    flat = _normalize(text)
    if len(flat) < 2:
        return {flat} if flat else set()
    return {flat[i:i + 2] for i in range(len(flat) - 1)}


def similarity(answer: str, reference: str) -> float | None:
    """字符二元组 Jaccard。不依赖模型，对中文短答案够用。"""
    if not reference:
        return None
    a, b = _bigrams(answer), _bigrams(reference)
    if not a or not b:
        return 0.0
    return round(len(a & b) / len(a | b), 3)


def keyword_coverage(answer: str, keywords: list[str]) -> float | None:
    if not keywords:
        return None
    flat = _normalize(answer)
    hit = sum(1 for word in keywords if _normalize(word) in flat)
    return round(hit / len(keywords), 3)


def is_refusal(answer: str) -> bool:
    return any(word in (answer or "") for word in _REFUSAL_WORDS)


def _source_matches(source: str, expected: str) -> bool:
    """文件名比对：忽略路径分隔符差异，允许一侧是另一侧的后缀。"""
    left = str(source or "").replace("\\", "/").split("/")[-1].strip().lower()
    right = str(expected or "").replace("\\", "/").split("/")[-1].strip().lower()
    if not left or not right:
        return False
    return left == right or left.endswith(right) or right.endswith(left)


def relevance_flags(hits: list[dict], sample: dict) -> list[bool]:
    sources = sample.get("relevant_sources") or []
    chunks = set(sample.get("relevant_chunks") or [])
    flags = []
    for hit in hits:
        chunk_id = str(hit.get("id") or "")
        source = str((hit.get("metadata") or {}).get("source") or "")
        matched = chunk_id in chunks or any(_source_matches(source, item) for item in sources)
        flags.append(bool(matched))
    return flags


def citation_scores(answer: str, sources: list[dict], sample: dict) -> tuple[float | None, bool]:
    """返回 (引用准确率, 是否至少有一条引用命中相关文档)。

    这是**文件级**验证：只检查 `[1]` 指向的文件是不是标注的相关文件。
    要验证「引用是否真的支撑那句话」，用下面的 `citation_sentence_support()`。
    """
    cited = [int(match) for match in _CITE.findall(answer or "")]
    if not cited:
        return None, False
    expected = sample.get("relevant_sources") or []
    correct = 0
    for index in cited:
        if 1 <= index <= len(sources):
            source = str(sources[index - 1].get("source") or "")
            if any(_source_matches(source, item) for item in expected):
                correct += 1
    return round(correct / len(cited), 3), correct > 0


def citation_sentence_support(answer: str, sources: list[dict]) -> dict:
    """句子级引用验证：带 `[1]` 的句子，字面内容是否真的出自被引片段。

    做法：按句切分答案，找出句里的引用编号，把该句与对应 source 的 `text`
    做字符二元组覆盖率对比。命中率越高，说明引用不是「贴错标签」。

    这是启发式（字面重合），不依赖模型；返回 `score`（平均支撑度）、
    `checked`（检查了几句）、`weak`（支撑度 < 0.35 的句子）。
    """
    from src.faithfulness import split_sentences, sentence_grounding

    checked = 0
    total = 0.0
    weak = []
    for sentence in split_sentences(answer or ""):
        indices = [int(match) for match in _CITE.findall(sentence)]
        if not indices:
            continue
        # 去掉引用标记后再比对，避免 `[1]` 本身干扰覆盖率
        clean = _CITE.sub("", sentence)
        best = 0.0
        for index in indices:
            if 1 <= index <= len(sources):
                text = str(sources[index - 1].get("text") or sources[index - 1].get("snippet") or "")
                best = max(best, sentence_grounding(clean, text))
        checked += 1
        total += best
        if best < 0.35:
            weak.append({"text": sentence[:200], "support": round(best, 3)})
    return {
        "score": round(total / checked, 3) if checked else None,
        "checked": checked,
        "weak": weak,
    }


# ---------------------------- 运行 ----------------------------


def _mean(values: list[float]) -> float | None:
    clean = [value for value in values if value is not None]
    return round(sum(clean) / len(clean), 3) if clean else None


def _percentile(values: list[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(ratio * (len(ordered) - 1)))))
    return round(ordered[index], 1)


def _judge_with_llm(question: str, answer: str, sample: dict) -> dict:
    """可选：让模型按 1~5 分评答案。失败返回空结果，不影响整批。"""
    from src import langchain_llm

    prompt = (
        "你在评估一个企业知识库问答系统的回答质量。请按下面标准打 1~5 分：\n"
        "5=完全正确且只依据资料；4=正确但略有冗余；3=部分正确；"
        "2=大部分错误；1=答非所问或编造。\n"
        "只输出一行 JSON：{\"score\": 数字, \"reason\": \"不超过40字\"}\n\n"
        f"问题：{question}\n"
        f"参考资料要点（参考答案）：{sample.get('reference_answer') or '（未提供）'}\n"
        f"系统回答：{answer[:1500]}"
    )
    try:
        text = langchain_llm.chat_text(
            [{"role": "user", "content": prompt}],
            kind="judge",
            timeout=30,
            retries=1,
            temperature=0.0,
            max_tokens=120,
        )
        match = re.search(r"\{.*\}", text or "", re.S)
        payload = json.loads(match.group(0)) if match else {}
        score = float(payload.get("score") or 0)
        return {
            "score": max(0.0, min(1.0, score / 5.0)) if score else None,
            "reason": str(payload.get("reason") or "")[:80],
        }
    except Exception as exc:
        return {"score": None, "reason": f"判分失败：{type(exc).__name__}"}


def run(
    dataset: str | Path,
    kb_id: str = "",
    mode: str = "both",
    top_k: int = TOP_K,
    judge: str = "rule",
    limit: int | None = None,
    persist: bool = True,
    progress=None,
    kb_ids: list[str] | None = None,
) -> dict:
    """跑一批评估。mode: retrieval / rag / both。

    kb_ids 传多个库时走联合检索，用于验证跨库召回效果。
    """
    from src import kb, rag

    samples = load_dataset(dataset)
    if limit:
        samples = samples[:limit]
    if not samples:
        raise ValueError("数据集是空的。")

    kb_id = kb_id or kb.active_kb_id()
    from src import access

    scope = [item for item in (kb_ids or []) if item]
    if scope:
        for target in scope:
            access.assert_read(target)
    else:
        access.assert_read(kb_id)

    mode = (mode or "both").lower()
    if mode not in {"retrieval", "rag", "both"}:
        raise ValueError(f"未知评估模式：{mode}")
    do_retrieval = mode in {"retrieval", "both"}
    do_answer = mode in {"rag", "both"}

    started = time.time()
    items: list[dict] = []

    for index, sample in enumerate(samples, start=1):
        if progress:
            progress(index, len(samples), sample)
        item = {
            "id": sample["id"],
            "question": sample["question"],
            "tags": sample.get("tags") or [],
            "relevant_sources": sample.get("relevant_sources") or [],
        }

        if do_retrieval:
            t0 = time.perf_counter()
            hits = []
            try:
                from src.retriever import retrieve

                # min_score=-1：评估召回上限，不被线上阈值截断
                hits = retrieve(
                    sample["question"],
                    top_k=top_k,
                    min_score=-1,
                    kb_id=kb_id,
                    kb_ids=scope or None,
                )
            except Exception as exc:
                item["retrieval_error"] = f"{type(exc).__name__}: {exc}"[:300]
            flags = relevance_flags(hits, sample)
            grades = relevance_grades(hits, sample)
            total_relevant = len(sample.get("relevant_sources") or []) or len(
                sample.get("relevant_chunks") or []
            )
            item["retrieval"] = {
                "ms": round((time.perf_counter() - t0) * 1000, 1),
                "hits": [
                    {
                        "id": hit.get("id"),
                        "source": (hit.get("metadata") or {}).get("source", ""),
                        "score": round(score_of(hit), 3),
                        "relevant": flag,
                        "grade": grade,
                    }
                    for hit, flag, grade in zip(
                        hits, flags, grades or [0] * len(hits)
                    )
                ],
                "recall": recall_at_k(flags, top_k, total_relevant) if total_relevant else None,
                "mrr": mrr(flags) if total_relevant else None,
                "ndcg": (
                    ndcg_graded(grades, top_k) if grades is not None else ndcg_at_k(flags, top_k)
                )
                if total_relevant
                else None,
                "graded": grades is not None,
                "hit@1": hit_rate_at_1(flags) if total_relevant else None,
                "precision": precision_at_k(flags, top_k) if total_relevant else None,
            }

        if do_answer:
            t0 = time.perf_counter()
            try:
                result = rag.answer_question(
                    sample["question"],
                    top_k=top_k,
                    kb_id=kb_id,
                    kb_ids=scope or None,
                )
                answer = result.get("answer", "")
                sources = result.get("sources") or []
                error = ""
            except Exception as exc:
                answer, sources = "", []
                error = f"{type(exc).__name__}: {exc}"[:300]

            citation_precision, citation_hit = citation_scores(answer, sources, sample)
            citation_support = citation_sentence_support(answer, sources)
            from src import faithfulness

            hallucination = faithfulness.detect_hallucination(answer, sources, sample)
            refusal = is_refusal(answer)
            entry = {
                "ms": round((time.perf_counter() - t0) * 1000, 1),
                "answer": answer[:2000],
                "sources": [item_.get("source") for item_ in sources],
                "citation_precision": citation_precision,
                "citation_hit": citation_hit,
                "citation_support": citation_support.get("score"),
                "citation_weak": citation_support.get("weak") or [],
                "citations": len(_CITE.findall(answer or "")),
                "contains": keyword_coverage(answer, sample.get("must_contain") or []),
                "similarity": similarity(answer, sample.get("reference_answer") or ""),
                "refusal": refusal,
                "refusal_correct": (
                    None if not sample.get("should_refuse") else bool(refusal)
                ),
                "hallucination": {
                    "risk": hallucination["risk"],
                    "score": hallucination["score"],
                    "signals": hallucination["signals"],
                    "groundedness": hallucination["groundedness"]["score"],
                    "number_consistency": hallucination["numbers"]["ratio"],
                },
                "error": error,
            }
            if judge in {"llm", "faithful"}:
                judged = faithfulness.judge_faithfulness(sample["question"], answer, sources)
                entry["faithfulness_score"] = judged.get("score")
                entry["judge_reason"] = judged.get("reason", "")
            if judge == "llm":
                judged = _judge_with_llm(sample["question"], answer, sample)
                entry["judge_score"] = judged.get("score")
                entry["judge_reason"] = judged.get("reason", "")
            items.append({**item, "answer": entry})

        else:
            items.append(item)

    label = "+".join(scope) if len(scope) > 1 else kb_id
    report = _summarize(items, samples, label, mode, top_k, judge, dataset, started)
    if persist:
        _persist(report)
    return report


def _summarize(items, samples, kb_id, mode, top_k, judge, dataset, started) -> dict:
    retrieval_rows = [item["retrieval"] for item in items if item.get("retrieval")]
    answer_rows = [item["answer"] for item in items if item.get("answer")]

    recall = _mean([row["recall"] for row in retrieval_rows])
    mrr_score = _mean([row["mrr"] for row in retrieval_rows])
    ndcg = _mean([row["ndcg"] for row in retrieval_rows])
    hit1 = _mean([row["hit@1"] for row in retrieval_rows])

    contains = _mean([row["contains"] for row in answer_rows])
    citation = _mean([row["citation_precision"] for row in answer_rows])
    citation_hit = _mean([1.0 if row["citation_hit"] else 0.0 for row in answer_rows])
    citation_support = _mean([row.get("citation_support") for row in answer_rows])
    sim = _mean([row["similarity"] for row in answer_rows])
    refusal = _mean([row["refusal_correct"] for row in answer_rows if row["refusal_correct"] is not None])
    judge_score = _mean([row.get("judge_score") for row in answer_rows])
    faithful_score = _mean([row.get("faithfulness_score") for row in answer_rows])
    errors = sum(1 for row in answer_rows if row.get("error"))
    from src import faithfulness

    hallucination = faithfulness.summarize(
        [row["hallucination"] for row in answer_rows if row.get("hallucination")]
    )
    hallucination.pop("evaluated", None)

    retrieval_part = _mean([value for value in (recall, ndcg) if value is not None])
    answer_parts = [
        value
        for value in (
            contains,
            citation if citation is not None else citation_hit,
            sim,
            refusal,
            faithful_score,
            judge_score,
        )
        if value is not None
    ]
    answer_part = round(sum(answer_parts) / len(answer_parts), 3) if answer_parts else None

    weighted = 0.0
    weight = 0.0
    if retrieval_part is not None:
        weighted += retrieval_part * 0.45
        weight += 0.45
    if answer_part is not None:
        weighted += answer_part * 0.55
        weight += 0.55
    overall = round(weighted / weight * 100, 1) if weight else None

    return {
        "id": f"eval-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}",
        "created": time.time(),
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "dataset": str(dataset),
        "kb_id": kb_id,
        "mode": mode,
        "top_k": top_k,
        "judge": judge,
        "samples": len(samples),
        "duration_s": round(time.time() - started, 1),
        "summary": {
            "retrieval": {
                "evaluated": len(retrieval_rows),
                "recall@k": recall,
                "mrr": mrr_score,
                "ndcg@k": ndcg,
                "hit@1": hit1,
                "graded": any(bool(row.get("graded")) for row in retrieval_rows),
                "avg_ms": round(statistics.mean([row["ms"] for row in retrieval_rows]), 1)
                if retrieval_rows
                else 0.0,
            },
            "answer": {
                "evaluated": len(answer_rows),
                "errors": errors,
                "keyword_coverage": contains,
                "citation_precision": citation,
                "citation_hit_rate": citation_hit,
                "citation_sentence_support": citation_support,
                "similarity": sim,
                "refusal_accuracy": refusal,
                "faithfulness_score": faithful_score,
                "judge_score": judge_score,
                "hallucination": hallucination,
                "avg_ms": round(statistics.mean([row["ms"] for row in answer_rows]), 1)
                if answer_rows
                else 0.0,
                "p95_ms": _percentile([row["ms"] for row in answer_rows], 0.95),
            },
            "overall_score": overall,
        },
        "items": items,
    }


def _persist(report: dict) -> None:
    EVAL_RUN_DIR.mkdir(parents=True, exist_ok=True)
    path = EVAL_RUN_DIR / f"{report['id']}.json"
    try:
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass

    try:
        from src import auth

        user = auth.peek_user() or auth.SYSTEM
        detail = json.dumps(report["items"], ensure_ascii=False)
        # 明细太大时不进数据库（完整内容在 runs/<id>.json 里），避免截断出非法 JSON
        if len(detail) > 200000:
            detail = "[]"
        db.upsert(
            "eval_runs",
            "id",
            {
                "id": report["id"],
                "kb_id": report["kb_id"],
                "mode": report["mode"],
                "dataset": Path(report["dataset"]).name,
                "created": report["created"],
                "samples": report["samples"],
                "summary": json.dumps(report["summary"], ensure_ascii=False),
                "detail": detail,
                "user_id": getattr(user, "id", ""),
                "username": getattr(user, "username", ""),
            },
        )
    except Exception:
        pass


def list_runs(limit: int = 20) -> list[dict]:
    rows = db.query(
        "SELECT id, kb_id, mode, dataset, created, samples, summary, username"
        " FROM eval_runs ORDER BY created DESC LIMIT ?",
        (limit,),
    )
    items = []
    for row in rows:
        item = dict(row)
        try:
            item["summary"] = json.loads(item.get("summary") or "{}")
        except ValueError:
            item["summary"] = {}
        item["created_at"] = datetime.fromtimestamp(
            float(item.get("created") or 0)
        ).strftime("%Y-%m-%d %H:%M:%S")
        items.append(item)
    return items


def get_run(run_id: str) -> dict | None:
    path = EVAL_RUN_DIR / f"{run_id}.json"
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            pass
    row = db.one("SELECT * FROM eval_runs WHERE id = ?", (run_id,))
    if not row:
        return None
    item = dict(row)
    for key in ("summary", "detail"):
        try:
            item[key] = json.loads(item.get(key) or "{}")
        except ValueError:
            item[key] = {} if key == "summary" else []
    item["items"] = item.pop("detail", [])
    return item


# ---------------------------- 冷启动：从文档生成草稿题 ----------------------------


def bootstrap(kb_id: str = "", limit: int = 10, out: str | Path | None = None) -> Path:
    """从知识库里抽样片段，让模型出题，生成一份可编辑的草稿评估集。

    真值来源就是被抽中的那个片段所在的文件，所以检索指标可以直接跑；
    答案质量还需要人工补 `reference_answer` 与 `must_contain`。
    """
    from src import kb, models
    from src.vector_store import all_chunks

    resolved = kb_id or kb.active_kb_id()
    chunks = all_chunks(kb_id=resolved)
    if not chunks:
        raise ValueError("这个知识库还没有可用的片段，先上传并建立索引。")

    step = max(1, len(chunks) // max(1, limit))
    picked = chunks[::step][:limit]

    from src import langchain_llm

    # 先探一次模型可用性：配置不全时给出明确错误，而不是每条都静默跳过
    try:
        langchain_llm.build_chat_model(timeout=45, retries=1)
    except Exception as exc:
        raise RuntimeError(f"生成草稿题需要可用的模型：{exc}") from exc

    samples: list[dict] = []
    for index, chunk in enumerate(picked, start=1):
        source = str((chunk.get("metadata") or {}).get("source") or "")
        prompt = (
            "下面是一段企业文档。请基于它出 1 个「必须看这段才能回答」的问题，"
            "并给出参考答案与 2~3 个答案中必须出现的关键词。\n"
            "只输出一行 JSON："
            '{"question":"...","reference_answer":"...","must_contain":["..."]}\n\n'
            f"文档片段：\n{chunk.get('text', '')[:1200]}"
        )
        try:
            text = langchain_llm.chat_text(
                [{"role": "user", "content": prompt}],
                kind="eval_bootstrap",
                timeout=45,
                retries=1,
                temperature=0.2,
                max_tokens=300,
            )
            match = re.search(r"\{.*\}", text or "", re.S)
            payload = json.loads(match.group(0)) if match else {}
            question = str(payload.get("question") or "").strip()
        except Exception:
            continue

        if not question:
            continue
        samples.append(
            {
                "id": f"q{index:03d}",
                "question": question,
                "reference_answer": str(payload.get("reference_answer") or "").strip(),
                "relevant_sources": [source] if source else [],
                "relevant_chunks": [chunk.get("id")] if chunk.get("id") else [],
                "must_contain": [str(x) for x in (payload.get("must_contain") or [])],
                "should_refuse": False,
                "tags": ["自动生成", "待人工校对"],
            }
        )

    if not samples:
        raise RuntimeError("没能生成任何草稿题（模型输出无法解析）。")

    target = Path(out) if out else (EVAL_DATASET_DIR / f"draft-{resolved}.jsonl")
    if not target.is_absolute():
        # 相对路径按「数据集目录」解析，避免受启动目录影响
        target = EVAL_DATASET_DIR / target
    return save_dataset(target, samples)


def summary_text(report: dict) -> str:
    """命令行与界面共用的一段人话总结。"""
    summary = report.get("summary") or {}
    retrieval = summary.get("retrieval") or {}
    answer = summary.get("answer") or {}

    def fmt(value, suffix=""):
        return "—" if value is None else f"{value}{suffix}"

    lines = [
        f"批次 {report.get('id')} · 库 {report.get('kb_id')} · 模式 {report.get('mode')} · "
        f"{report.get('samples')} 条 · 用时 {report.get('duration_s')}s",
    ]
    if retrieval.get("evaluated"):
        lines.append(
            f"检索：Recall@{report.get('top_k')}={fmt(retrieval.get('recall@k'))} "
            f"MRR={fmt(retrieval.get('mrr'))} NDCG={fmt(retrieval.get('ndcg@k'))} "
            f"Hit@1={fmt(retrieval.get('hit@1'))} 平均 {fmt(retrieval.get('avg_ms'), 'ms')}"
        )
    if answer.get("evaluated"):
        lines.append(
            f"答案：关键词覆盖={fmt(answer.get('keyword_coverage'))} "
            f"引用准确率={fmt(answer.get('citation_precision'))} "
            f"引用句支撑={fmt(answer.get('citation_sentence_support'))} "
            f"相似度={fmt(answer.get('similarity'))} "
            f"错误 {answer.get('errors', 0)} 条 平均 {fmt(answer.get('avg_ms'), 'ms')}"
        )
        hallucination = answer.get("hallucination") or {}
        faithful = answer.get("faithfulness_score")
        lines.append(
            f"可信度：证据支撑={fmt(hallucination.get('groundedness'))} "
            f"数字一致={fmt(hallucination.get('number_consistency'))} "
            f"LLM忠实={fmt(faithful)} "
            f"幻觉风险 高{hallucination.get('high_risk', 0)}/"
            f"中{hallucination.get('medium_risk', 0)}/低{hallucination.get('low_risk', 0)}"
        )
    lines.append(f"综合得分：{fmt(summary.get('overall_score'))} / 100")
    return "\n".join(lines)
