"""答案质量反馈：点赞点踩、标记问题、提交正确答案。

落盘为 JSONL（data/feedback/feedback.jsonl），与审计日志同一套模式：
追加写 + 超限轮转（.1 保留一份）。

这些反馈的直接用途是喂给评估体系：点踩并附了「正确答案」的记录可以
一键导出成评估数据集，让 `eval.py` 把这类问题纳入回归测试 —— 用户
点出的每一个问题，都变成一条不会悄悄退化的用例。
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

from src.config import (
    EVAL_DATASET_DIR,
    FEEDBACK_DIR,
    FEEDBACK_FILE,
    FEEDBACK_MAX_BYTES,
)

REASONS = ["答案错误", "引用不准确", "答非所问", "内容过时", "其他"]

_BAD = {"bad"}
_GOOD = {"good"}


def _rotate() -> None:
    if FEEDBACK_FILE.exists() and FEEDBACK_FILE.stat().st_size > FEEDBACK_MAX_BYTES:
        backup = FEEDBACK_FILE.with_suffix(".jsonl.1")
        try:
            backup.unlink(missing_ok=True)
            FEEDBACK_FILE.replace(backup)
        except OSError:
            pass


def record(
    rating: str,
    question: str,
    answer: str = "",
    sources: list[dict] | None = None,
    reasons: list[str] | None = None,
    correct_answer: str = "",
    comment: str = "",
    kb_id: str = "",
    user: str = "",
    mode: str = "问答",
) -> dict:
    """记录一条反馈。rating: good / bad。"""
    rating = str(rating or "").strip().lower()
    if rating not in _GOOD | _BAD:
        raise ValueError("rating 只能是 good 或 bad。")

    entry = {
        "id": f"fb-{uuid.uuid4().hex[:8]}",
        "ts": time.time(),
        "rating": rating,
        "question": (question or "").strip()[:500],
        "answer": (answer or "").strip()[:2000],
        # 引用只留元信息：文本本身可能很长，且界面上随时能看到
        "sources": [
            {
                "source": item.get("source", ""),
                "page": item.get("page", 0),
            }
            for item in (sources or [])
        ][:10],
        "reasons": [str(x).strip() for x in (reasons or []) if str(x).strip()][:5],
        "correct_answer": (correct_answer or "").strip()[:2000],
        "comment": (comment or "").strip()[:500],
        "kb_id": kb_id,
        "user": user,
        "mode": mode,
    }

    FEEDBACK_DIR.mkdir(parents=True, exist_ok=True)
    _rotate()
    with FEEDBACK_FILE.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def _iter_all() -> list[dict]:
    if not FEEDBACK_FILE.exists():
        return []
    items = []
    try:
        with FEEDBACK_FILE.open(encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    items.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    return items


def list_recent(limit: int = 50, rating: str | None = None) -> list[dict]:
    items = _iter_all()
    if rating:
        items = [x for x in items if x.get("rating") == rating]
    return items[-limit:][::-1]


def summary() -> dict:
    """给管理后台的汇总：好/坏比例、常见问题类型。"""
    items = _iter_all()
    good = sum(1 for x in items if x.get("rating") == "good")
    bad = sum(1 for x in items if x.get("rating") == "bad")
    reasons: dict[str, int] = {}
    corrected = 0
    for item in items:
        if item.get("rating") == "bad":
            for reason in item.get("reasons") or []:
                reasons[reason] = reasons.get(reason, 0) + 1
            if item.get("correct_answer"):
                corrected += 1
    return {
        "total": len(items),
        "good": good,
        "bad": bad,
        "bad_rate": (bad / len(items)) if items else 0.0,
        "reasons": reasons,
        "corrected": corrected,
    }


def export_eval_dataset(name: str = "feedback") -> Path:
    """把「点踩 + 用户给了正确答案」的反馈导出成评估数据集。

    返回数据集路径；没有可导出的记录时抛 ValueError。
    """
    items = [
        x
        for x in _iter_all()
        if x.get("rating") == "bad" and x.get("correct_answer")
    ]
    if not items:
        raise ValueError("还没有「点踩并附正确答案」的记录，暂时没有可导出的用例。")

    # 去重：同一个问题只留最新一条
    by_question: dict[str, dict] = {}
    for item in items:
        by_question[item.get("question", "")] = item

    dataset = {
        "name": name,
        "created": time.strftime("%Y-%m-%d %H:%M"),
        "samples": [
            {
                "id": item["id"],
                "question": item.get("question", ""),
                "reference_answer": item.get("correct_answer", ""),
                "relevant_sources": [s["source"] for s in item.get("sources") or []],
            }
            for item in by_question.values()
        ],
    }

    EVAL_DATASET_DIR.mkdir(parents=True, exist_ok=True)
    path = EVAL_DATASET_DIR / f"{name}.json"
    path.write_text(
        json.dumps(dataset, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return path


def path() -> Path:
    return FEEDBACK_FILE
