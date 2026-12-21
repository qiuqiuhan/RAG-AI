"""RAG 自动评估闭环：出题 → 评估 → 诊断 → 建议 → 留痕。

底层 ``evalkit`` 已经能算检索、答案、引用三层指标，也能自动出题。
这里补的是「然后呢」：把一次评估翻译成可执行的技术动作，并把动作记录到补丁台账。
刻意不自动改 ``.env`` 或覆盖现有配置 —— 评估结论受样本影响很大，
让系统自己悄悄改生产参数比不改更危险；默认只出建议，应用要显式调用。
"""

from __future__ import annotations

import json
import time

from src import access, evalkit
from src.config import (
    FRONTIER_DIR,
    FRONTIER_EVAL_MIN_SAMPLES,
    FRONTIER_EVAL_REGRESSION,
)

from . import store

_PATCHES = FRONTIER_DIR / "config_patches.json"


def _num(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def evaluate(kb_id: str, dataset: str = "", limit: int | None = None, mode: str = "both") -> dict:
    """跑一轮评估。dataset 为空时用 evalkit 的示例集。"""
    access.assert_read(kb_id)
    started = time.perf_counter()
    try:
        report = evalkit.run(dataset or None, kb_id=kb_id, mode=mode, limit=limit)
        error = ""
    except Exception as exc:
        report = {}
        error = f"{type(exc).__name__}: {exc}"
    summary = report.get("summary") or {}
    result = {
        "kb_id": kb_id,
        "dataset": report.get("dataset") or dataset,
        "samples": int(report.get("samples") or 0),
        "summary": summary,
        "overall_score": _num(summary.get("overall_score")),
        "eval_id": report.get("id") or "",
        "error": error,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        "enough_samples": int(report.get("samples") or 0) >= FRONTIER_EVAL_MIN_SAMPLES,
    }
    return store.save_run("evaluation", result)


def bootstrap(kb_id: str, limit: int = 10) -> dict:
    """自动出题：从真实片段生成待人工校对的样本集。"""
    access.assert_read(kb_id)
    started = time.perf_counter()
    try:
        path = evalkit.bootstrap(kb_id=kb_id, limit=limit)
        result = {"kb_id": kb_id, "path": str(path), "error": ""}
    except Exception as exc:
        result = {"kb_id": kb_id, "path": "", "error": f"{type(exc).__name__}: {exc}"}
    result["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return store.save_run("eval_bootstrap", result)


def _flatten(report: dict) -> dict[str, float]:
    summary = report.get("summary") if "summary" in report else report
    summary = summary or {}
    out: dict[str, float] = {}
    overall = _num(summary.get("overall_score"))
    if overall is not None:
        out["overall_score"] = overall
    for group, metrics in (
        ("retrieval", summary.get("retrieval") or {}),
        ("answer", summary.get("answer") or {}),
    ):
        for key, value in metrics.items():
            number = _num(value)
            if number is None:
                continue
            out[f"{group}.{key}"] = number
    return out


def trend(limit: int = 20) -> dict:
    """把历史评估拉成趋势序列，给界面画曲线。"""
    runs = [row for row in evalkit.list_runs(limit=limit) if isinstance(row, dict)]
    points: list[dict] = []
    for row in runs:
        metrics = _flatten(row)
        if not metrics:
            continue
        points.append(
            {
                "id": str(row.get("id") or ""),
                "at": row.get("created_at") or "",
                "kb_id": str(row.get("kb_id") or ""),
                "overall_score": metrics.get("overall_score"),
                "recall": metrics.get("retrieval.recall@k"),
                "citation": metrics.get("answer.citation_precision"),
                "faithfulness": metrics.get("answer.faithfulness_score"),
                "p95_ms": metrics.get("answer.p95_ms"),
            }
        )
    points.reverse()
    return {
        "points": points,
        "count": len(points),
        "latest": points[-1] if points else None,
    }


def compare(baseline_id: str, target_id: str = "") -> dict:
    """逐指标对比两批评估，标出超过阈值的回归。"""
    runs = {str(row.get("id")): row for row in evalkit.list_runs(limit=200)}
    baseline = runs.get(baseline_id)
    if not baseline:
        return {"error": f"找不到基线评估 {baseline_id}", "regressions": []}
    if target_id:
        target = runs.get(target_id)
        if not target:
            return {"error": f"找不到目标评估 {target_id}", "regressions": []}
    else:
        ordered = sorted(
            (row for row in runs.values() if row is not baseline),
            key=lambda row: row.get("created") or 0,
        )
        target = ordered[-1] if ordered else None
    if target is None:
        return {"error": "没有可对比的第二批评估", "regressions": []}

    before, after = _flatten(baseline), _flatten(target)
    rows: list[dict] = []
    for metric in sorted(set(before) | set(after)):
        old, new = before.get(metric), after.get(metric)
        if old is None or new is None:
            continue
        delta = round(new - old, 4)
        ratio = round(delta / abs(old), 4) if abs(old) > 1e-9 else 0.0
        rows.append(
            {
                "metric": metric,
                "baseline": old,
                "target": new,
                "delta": delta,
                "ratio": ratio,
                "regression": ratio <= -FRONTIER_EVAL_REGRESSION,
            }
        )
    regressions = [row for row in rows if row["regression"]]
    return {
        "baseline_id": baseline_id,
        "target_id": str(target.get("id") or ""),
        "rows": rows,
        "regressions": regressions,
        "verdict": "regression" if regressions else "stable",
    }


def diagnose(report: dict) -> dict:
    """从评估指标生成改进建议。只按数值规则出建议，不靠模型猜。"""
    metrics = _flatten(report)
    samples = int(report.get("samples") or 0)
    suggestions: list[dict] = []

    def add(metric: str, title: str, detail: str, hint: str, severity: str = "medium") -> None:
        suggestions.append(
            {
                "id": f"fix-{metric.replace('.', '-')}",
                "metric": metric,
                "value": metrics.get(metric),
                "severity": severity,
                "title": title,
                "detail": detail,
                "config_hint": hint,
            }
        )

    if samples < FRONTIER_EVAL_MIN_SAMPLES:
        add(
            "samples",
            "样本量不足，结论不可靠",
            f"本次只有 {samples} 条样本，低于 {FRONTIER_EVAL_MIN_SAMPLES} 条下限。",
            "先运行自动出题并人工校对，再重新评估。",
            "high",
        )
    recall = metrics.get("retrieval.recall@k")
    if recall is not None and recall < 0.6:
        add(
            "retrieval.recall@k",
            "召回不足",
            f"Recall@K = {recall:.2f}，相关片段没进候选集。",
            "提高 TOP_K 或确认 BM25 与向量索引都已构建。",
            "high" if recall < 0.4 else "medium",
        )
    mrr = metrics.get("retrieval.mrr")
    if mrr is not None and mrr < 0.6:
        add(
            "retrieval.mrr",
            "相关片段排位靠后",
            f"MRR = {mrr:.2f}，正确答案往往不在第一条。",
            "检查重排模型是否启用，或复核 chunk 粒度是否过大。",
        )
    citation = metrics.get("answer.citation_precision")
    if citation is not None and citation < 0.7:
        add(
            "answer.citation_precision",
            "引用落点不准",
            f"引用准确率 = {citation:.2f}，答案里的出处没对上真正证据。",
            "检查 answer 的 sources 映射与文件名归一化，避免同名文件串台。",
            "high" if citation < 0.4 else "medium",
        )
    faithful = metrics.get("answer.faithfulness_score")
    if faithful is not None and faithful < 0.7:
        add(
            "answer.faithfulness_score",
            "答案与证据不符",
            f"忠实度 = {faithful:.2f}，存在未被证据支撑的表述。",
            "收紧 SIM_FLOOR / 启用逐句证据校验，让模型只引用命中的片段。",
            "high",
        )
    refusal = metrics.get("answer.refusal_accuracy")
    if refusal is not None and refusal < 0.7:
        add(
            "answer.refusal_accuracy",
            "拒答判定需要校准",
            f"拒答准确率 = {refusal:.2f}。",
            "复核空证据与低置信度判定，不要把「没查到」写成编造答案。",
        )
    p95 = metrics.get("answer.p95_ms")
    if p95 is not None and p95 > 5000:
        add(
            "answer.p95_ms",
            "长尾延迟偏高",
            f"答案 P95 = {p95:.0f}ms。",
            "开启回答缓存、减少 TOP_K，或关闭重排后重新评估。",
            "low",
        )
    if not suggestions and metrics:
        suggestions.append(
            {
                "id": "fix-keep",
                "metric": "overall_score",
                "value": metrics.get("overall_score"),
                "severity": "info",
                "title": "当前指标均在可接受范围",
                "detail": "没有发现需要调整的参数。",
                "config_hint": "保持现有配置，下一批评估继续观察趋势。",
            }
        )
    return {
        "suggestions": suggestions,
        "weakest": min(
            (key for key in metrics if key != "answer.p95_ms"),
            key=lambda key: metrics[key],
            default="",
        ),
        "overall_score": metrics.get("overall_score"),
        "samples": samples,
    }


def _load_patches() -> list[dict]:
    if not _PATCHES.exists():
        return []
    try:
        rows = json.loads(_PATCHES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return rows if isinstance(rows, list) else []


def latest_report() -> dict:
    """拿最近一批完整评估报告。诊断必须看完整结构，不能用趋势点代替。"""
    runs = evalkit.list_runs(limit=1)
    return runs[0] if runs and isinstance(runs[0], dict) else {}


def apply_suggestion(suggestion_id: str, note: str = "") -> dict:
    """把建议记进补丁台账。不直接改生产配置，避免评估噪声改坏线上参数。"""
    latest = latest_report()
    findings = diagnose(latest) if latest else {"suggestions": []}
    item = next(
        (row for row in findings["suggestions"] if row["id"] == suggestion_id),
        None,
    )
    if item is None:
        return {"ok": False, "error": f"找不到建议 {suggestion_id}"}
    patches = _load_patches()
    patch = {
        "id": f"patch-{int(time.time())}-{len(patches) + 1}",
        "suggestion_id": suggestion_id,
        "metric": item["metric"],
        "hint": item["config_hint"],
        "note": note,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "applied": False,
    }
    patches.append(patch)
    _PATCHES.parent.mkdir(parents=True, exist_ok=True)
    tmp = _PATCHES.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(patches, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(_PATCHES)
    store.log_event("evaluation", "patch", {"id": patch["id"], "metric": item["metric"]})
    return {"ok": True, "patch": patch, "message": "已记录到补丁台账，未自动修改配置。"}


def patches() -> list[dict]:
    return _load_patches()


def optimize(kb_id: str, dataset: str = "", limit: int | None = None) -> dict:
    """闭环入口：评估 → 诊断 → 返回建议（应用由人决定）。"""
    result = evaluate(kb_id, dataset, limit=limit)
    findings = diagnose(result)
    findings.update(
        {
            "kb_id": kb_id,
            "eval_id": result.get("eval_id"),
            "error": result.get("error"),
        }
    )
    return store.save_run("eval_optimize", findings)
