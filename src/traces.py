"""链路回放：给一个 trace_id，把这次请求的前因后果拼回一条时间线。

为什么单独有这个模块：

`tracing.py` 只负责「发号」，日志里虽然打了 `trace=%s`，但要人工 grep 四个
地方（请求流水、操作日志、LLM 调用、应用日志）才能还原一次请求；出了问题
（答错、慢、被拦）时没法一键回答「这次到底发生了什么」。

这里做三件事：

1. **记请求体**：问答这类接口的 question / answer / 引用来源落到
   `data/logs/requests.jsonl`，和 trace_id 绑定（按大小轮转，写入失败静默）。
2. **聚合回捞**：`find(trace_id)` 把 api_call_logs（sqlite）、oplog（JSONL）、
   telemetry（JSONL）、应用日志行四路数据按 trace 过滤后合并。
3. **给一条时间线**：四路数据的时间戳统一成 epoch 排序，直接看出「先检索、
   再调模型、再返回」的耗时，以及中途哪一步失败。

设计约束：任何一步失败都不能影响接口本身，所以全部 try/except 兜住；
没开 trace（本地脚本）时返回 found=False，不报错。
"""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime
from pathlib import Path

from src import api_usage, log_viewer, oplog, telemetry
from src.config import LOG_DIR

REQUEST_LOG = Path(LOG_DIR) / "requests.jsonl"
_MAX_BYTES = 4 * 1024 * 1024  # 单文件 4MB 后轮转到 requests.jsonl.1
_MAX_ANSWER = 4000            # 答案正文只留前 4000 字，回放够用又不撑爆磁盘
_LOCK = threading.Lock()
_TRACE_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z\-_.]{3,63}$")


def _rotate(path: Path) -> None:
    try:
        if path.exists() and path.stat().st_size > _MAX_BYTES:
            backup = path.with_suffix(path.suffix + ".1")
            if backup.exists():
                backup.unlink()
            path.rename(backup)
    except OSError:
        pass


def valid(trace_id: str) -> bool:
    """trace_id 只接受 4-64 位的字母数字与 -_. ，避免把任意字符串拼进文件路径。"""
    return bool(_TRACE_RE.match(str(trace_id or "").strip()))


def record(
    trace_id: str,
    *,
    path: str = "",
    question: str = "",
    answer: str = "",
    kb_id: str = "",
    kb_ids: list[str] | None = None,
    sources: list[dict] | None = None,
    status: str = "",
    extra: dict | None = None,
) -> None:
    """把一次请求的关键内容写进 requests.jsonl。失败静默，不影响业务。"""
    trace = str(trace_id or "").strip()
    if not trace:
        return
    try:
        row = {
            "trace": trace,
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "epoch": time.time(),
            "path": str(path or "")[:120],
            "kb_id": str(kb_id or ""),
            "kb_ids": [str(x) for x in (kb_ids or []) if str(x)],
            "question": str(question or "")[:2000],
            "answer": str(answer or "")[:_MAX_ANSWER],
            "answer_chars": len(str(answer or "")),
            "status": str(status or ""),
            "sources": [
                {
                    "document_id": str((src or {}).get("document_id") or ""),
                    "filename": str((src or {}).get("filename") or (src or {}).get("source") or ""),
                    "page": (src or {}).get("page") or 0,
                    "section": str((src or {}).get("section") or ""),
                    "score": (src or {}).get("score"),
                }
                for src in (sources or [])
            ][:30],
            "extra": extra or {},
        }
        REQUEST_LOG.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK:
            _rotate(REQUEST_LOG)
            with REQUEST_LOG.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


def requests(trace_id: str, limit: int = 20) -> list[dict]:
    """该 trace 下的请求体记录（一般只有一条，重试时可能多条）。"""
    trace = str(trace_id or "").strip()
    if not trace or not REQUEST_LOG.exists():
        return []
    rows: list[dict] = []
    for path in (REQUEST_LOG.with_suffix(REQUEST_LOG.suffix + ".1"), REQUEST_LOG):
        if not path.exists():
            continue
        try:
            with path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if str(item.get("trace") or "") == trace:
                        rows.append(item)
        except OSError:
            continue
    return rows[-limit:]


def recent(limit: int = 20) -> list[dict]:
    """最近的请求体记录（新的在前），给「最近请求」面板用。"""
    if not REQUEST_LOG.exists():
        return []
    rows: list[dict] = []
    try:
        with REQUEST_LOG.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []
    return list(reversed(rows[-limit:]))


def _ts_to_epoch(value) -> float:
    text = str(value or "").strip()
    if not text:
        return 0.0
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt).timestamp()
        except ValueError:
            continue
    return 0.0


def find(trace_id: str, *, log_limit: int = 200) -> dict:
    """按 trace_id 还原一次请求：请求流水 + 请求体 + 操作 + 模型调用 + 日志行。"""
    trace = str(trace_id or "").strip()
    if not valid(trace):
        return {
            "trace_id": trace,
            "found": False,
            "error": "trace_id 格式不对（4-64 位字母数字与 -_.）。",
            "timeline": [],
        }

    try:
        calls = api_usage.recent(limit=50, trace=trace)
    except Exception:
        calls = []
    try:
        ops = list(reversed(oplog.recent(limit=500, trace=trace)))
    except Exception:
        ops = []
    try:
        llm = list(reversed(telemetry.recent(limit=500, trace=trace)))
    except Exception:
        llm = []
    try:
        bodies = requests(trace)
    except Exception:
        bodies = []
    try:
        # 应用日志里只有少数关键路径打了 trace=xxx（检索、拦截、外发闸门）
        logs = log_viewer.search(trace, limit=log_limit)
    except Exception:
        logs = []

    timeline: list[dict] = []
    for row in calls:
        timeline.append(
            {
                "epoch": float(row.get("epoch") or 0),
                "ts": row.get("ts") or "",
                "kind": "请求",
                "title": f"{row.get('method') or ''} {row.get('path') or ''}".strip(),
                "detail": f"{row.get('status')} · {row.get('latency_ms')}ms · {row.get('user_id') or '-'}",
            }
        )
    for row in bodies:
        timeline.append(
            {
                "epoch": float(row.get("epoch") or 0),
                "ts": row.get("ts") or "",
                "kind": "问答",
                "title": (row.get("question") or "")[:80],
                "detail": f"答案 {row.get('answer_chars')} 字 · 引用 {len(row.get('sources') or [])} 段"
                + (f" · {row.get('status')}" if row.get("status") else ""),
            }
        )
    for row in ops:
        timeline.append(
            {
                "epoch": _ts_to_epoch(row.get("ts")),
                "ts": row.get("ts") or "",
                "kind": "操作",
                "title": row.get("action_label") or row.get("action") or "",
                "detail": (row.get("detail") or "")[:200]
                + (f" · {row.get('ms')}ms" if row.get("ms") is not None else "")
                + ("" if row.get("ok", True) else " · 失败"),
            }
        )
    for row in llm:
        timeline.append(
            {
                "epoch": float(row.get("epoch") or 0),
                "ts": datetime.fromtimestamp(float(row.get("epoch") or 0)).strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
                if row.get("epoch")
                else "",
                "kind": "模型",
                "title": f"{row.get('kind') or ''} {row.get('model') or ''}".strip(),
                "detail": f"{row.get('total_tokens') or 0} tokens · {row.get('latency_ms') or 0}ms"
                + ("" if row.get("ok", True) else f" · 失败 {row.get('error') or ''}"),
            }
        )
    for row in logs:
        timeline.append(
            {
                "epoch": _ts_to_epoch(row.get("ts")),
                "ts": row.get("ts") or "",
                "kind": "日志",
                "title": row.get("logger") or "app",
                "detail": (row.get("message") or "")[:300],
            }
        )

    # 时间戳缺失（0）的排最后，其余按时间正序读起来最自然
    timeline.sort(key=lambda item: (item["epoch"] or float("inf"), item["kind"]))

    errors = [item for item in timeline if "失败" in (item.get("detail") or "")]
    tokens = sum(int(row.get("total_tokens") or 0) for row in llm)
    cost = round(sum(float(row.get("cost") or 0) for row in llm), 6)
    request = bodies[-1] if bodies else None
    call = calls[0] if calls else {}
    summary = {
        "path": call.get("path") or (request or {}).get("path") or "",
        "method": call.get("method") or "",
        "status": call.get("status"),
        "latency_ms": call.get("latency_ms"),
        "user_id": call.get("user_id") or "",
        "kb_id": call.get("kb_id") or (request or {}).get("kb_id") or "",
        "question": (request or {}).get("question") or "",
        "answer_chars": (request or {}).get("answer_chars") or 0,
        "sources": len((request or {}).get("sources") or []),
        "operations": len(ops),
        "llm_calls": len(llm),
        "tokens": tokens,
        "cost": cost,
        "errors": len(errors),
    }
    return {
        "trace_id": trace,
        "found": bool(calls or bodies or ops or llm or logs),
        "summary": summary,
        "request": request,
        "requests": bodies,
        "api": calls,
        "operations": ops,
        "llm": llm,
        "logs": logs,
        "timeline": timeline,
    }