"""Agentic RAG：把「要不要查、查哪个库、要不要再查、要不要调工具」显式化。

老的 ``advanced_rag._agentic`` 已经会多轮检索，但决策过程散落在 trace 文字里，
外部拿不到结构化判断，也无法回放。这里补一层决策记录：每一步都写清
``decision``（选了什么、为什么选、放弃了什么），再按决策真执行。

刻意保持规则驱动：模型可用时只用来润色「为什么」的文字，不让它决定查不查库。
原因和 GraphRAG 一样 —— 自主决策一旦不可解释，出了问题就没法定位。
"""

from __future__ import annotations

import re
import time

from src import access, query_rewrite, retriever
from src.advanced_rag import assess
from src.config import (
    FRONTIER_AGENTIC_CONFIDENCE,
    FRONTIER_AGENTIC_ROUNDS,
)
from src.retrieval_result import infer_status, parse_hits

from . import store

_CHATTER_RE = re.compile(
    r"^(你好|您好|hi|hello|hey|谢谢|多谢|再见|拜拜|你是谁|你叫什么(名字)?|"
    r"能做什么|有什么功能|帮助|help|\?|？|嗯|好的)$",
    re.I,
)
_TOOL_HINTS = [
    (re.compile(r"导出|生成.{0,3}报告|写报告|保存报告"), "docx_write", "write"),
    (re.compile(r"生成表格|创建表格|写入表格|做表格"), "excel_write", "write"),
    (re.compile(r"发通知|发送邮件|推送消息"), "notify", "external"),
    (re.compile(r"运行脚本|执行命令|执行代码"), "python_exec", "execute"),
]
_STOPPED = {
    "skip": "问题不需要检索，直接回答",
    "enough": "证据判定为充分，停止检索",
    "rounds": "达到自主检索轮数上限，停止以免噪声累积",
    "no_progress": "新一轮没有带来新候选，停止",
    "no_kb": "没有可见的知识库，无法检索",
}


def _grams(text: str) -> set[str]:
    text = "".join(str(text or "").lower().split())
    return {text[i:i + 2] for i in range(len(text) - 1)} or ({text} if text else set())


def _cover(query: str, target: str) -> float:
    grams = _grams(query)
    if not grams:
        return 0.0
    other = _grams(target)
    return round(len(grams & other) / len(grams), 3)


def choose_kbs(question: str, kb_ids: list[str] | None = None, limit: int = 3) -> dict:
    """选库：只用当前用户可见的库，按问句实词对库名/说明的覆盖率排序。

    这里刻意不做「全库都查」：库多的时候联合检索会把真正相关的片段稀释掉，
    而且用户也关心「你到底翻了哪几个库」。
    """
    visible = access.visible_kbs()
    if kb_ids:
        allowed = {str(item.get("id") or "") for item in visible}
        candidates = [item for item in visible if str(item.get("id")) in set(kb_ids)]
        rejected = [str(kid) for kid in kb_ids if str(kid) not in allowed]
    else:
        candidates = visible
        rejected = []

    scored: list[dict] = []
    for item in candidates:
        kid = str(item.get("id") or "")
        label = " ".join(
            str(item.get(key) or "")
            for key in ("name", "description", "tags")
        )
        if isinstance(item.get("tags"), list):
            label += " " + " ".join(str(tag) for tag in item["tags"])
        score = _cover(question, label)
        scored.append({"kb_id": kid, "name": str(item.get("name") or kid), "score": score})
    scored.sort(key=lambda row: (-row["score"], row["name"]))

    cap = max(1, int(limit))
    selected = [row["kb_id"] for row in scored[:cap] if row["score"] > 0]
    if not selected and scored:
        # 覆盖率全为 0 时不能返回空：用户显式指定的库即使名字不相关也得查
        selected = [scored[0]["kb_id"]]
    return {
        "selected": selected,
        "rejected": rejected,
        "scores": scored[:10],
        "defaulted": not any(row["score"] > 0 for row in scored),
    }


def _tool_intent(question: str) -> dict:
    for pattern, tool, risk in _TOOL_HINTS:
        if pattern.search(question):
            return {
                "needed": True,
                "tool": tool,
                "risk": risk,
                "why": f"问题里出现需要调用工具的动作意图（{tool}）",
                # 写/外部/执行类工具必须人工确认，decide 只提建议不代执行
                "auto_run": risk == "read",
            }
    return {"needed": False, "tool": "", "risk": "", "why": "不需要额外工具，检索片段即可支撑回答", "auto_run": False}


def decide(question: str, kb_ids: list[str] | None = None, history: list[dict] | None = None) -> dict:
    """产出一次完整的自主决策，不执行任何检索。"""
    started = time.perf_counter()
    question = str(question or "").strip()
    chatter = bool(_CHATTER_RE.match(question)) or len(question) < 3
    kbs = choose_kbs(question, kb_ids)
    tool = _tool_intent(question)
    followup = bool(history) and query_rewrite.is_followup(question, history)

    if chatter:
        strategy, need_retrieve = "skip", False
    elif len(kbs["selected"]) > 1:
        strategy, need_retrieve = "union", True
    elif kbs["selected"]:
        strategy, need_retrieve = "single", True
    else:
        strategy, need_retrieve = "none", False

    trace = [
        {
            "step": "need_retrieve",
            "label": "是否需要检索",
            "decision": "否" if not need_retrieve else "是",
            "detail": "寒暄或元问题，直接回答" if chatter else "问题需要知识库证据支撑",
        },
        {
            "step": "select_kb",
            "label": "选择知识库",
            "decision": ",".join(kbs["selected"]) or "无",
            "detail": (
                f"按问句覆盖率排序，选出 {len(kbs['selected'])} 个库"
                + ("；名字都不相关，取第一个可见库兜底" if kbs["defaulted"] else "")
                + (f"；拒绝不可见库 {len(kbs['rejected'])} 个" if kbs["rejected"] else "")
            ),
        },
        {
            "step": "call_tool",
            "label": "是否调用工具",
            "decision": tool["tool"] or "否",
            "detail": tool["why"],
        },
        {
            "step": "plan_rounds",
            "label": "检索策略",
            "decision": strategy,
            "detail": f"追问改写={'是' if followup else '否'}，最多 {FRONTIER_AGENTIC_ROUNDS} 轮",
        },
        {
            "step": "stop_rule",
            "label": "停止条件",
            "decision": "充分或到上限",
            "detail": (
                f"证据充分度 ≥ {FRONTIER_AGENTIC_CONFIDENCE} 即停；"
                "连续两轮无新候选也停"
            ),
        },
    ]
    for item in trace:
        item["ms"] = 0.0
    result = {
        "question": question,
        "need_retrieve": need_retrieve,
        "strategy": strategy,
        "kbs": kbs,
        "tool": tool,
        "followup": followup,
        "max_rounds": FRONTIER_AGENTIC_ROUNDS,
        "confidence_floor": FRONTIER_AGENTIC_CONFIDENCE,
        "need_recheck": False,
        "stop": "",
        "trace": trace,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
    }
    return result


def _next_queries(question: str, verdict: dict, tried: set[str]) -> list[str]:
    """换角度重查：优先问句里被拆开的分句，其次补定义/流程这类常用上下文。"""
    parts = re.split(r"[，,。；;、]|以及|并且|同时|分别|另外|顺便", question)
    candidates = [part.strip() for part in parts if len(part.strip()) >= 4]
    if verdict.get("label") == "ambiguous":
        candidates.append(f"{question} 定义 说明 流程")
    else:
        candidates.append(f"{question} 是什么 怎么规定")
    return [item for item in dict.fromkeys(candidates) if item and item not in tried][:2]


def execute(
    question: str,
    kb_ids: list[str] | None = None,
    *,
    history: list[dict] | None = None,
    top_k: int = 5,
    run_tools: bool = False,
    save: bool = True,
) -> dict:
    """按决策执行自主检索，返回命中与完整决策轨迹。"""
    started = time.perf_counter()
    decision = decide(question, kb_ids, history)
    hits: list[dict] = []
    rounds: list[dict] = []
    verdict: dict = {"label": "incorrect", "coverage": 0.0, "top_score": 0.0}
    tried: set[str] = set()
    stop = "no_kb"

    if not decision["need_retrieve"]:
        stop = "skip"
    elif decision["kbs"]["selected"]:
        pending = [question]
        for index in range(1, decision["max_rounds"] + 1):
            mark = time.perf_counter()
            pending = [item for item in pending if item not in tried][:2]
            if not pending:
                stop = "no_progress"
                break
            tried.update(pending)
            fresh: list[dict] = []
            for item in pending:
                try:
                    fresh.extend(
                        retriever.retrieve(
                            item,
                            top_k=top_k,
                            kb_ids=decision["kbs"]["selected"],
                            min_score=-1,
                        )
                    )
                except Exception as exc:
                    rounds.append(
                        {
                            "round": index,
                            "queries": list(pending),
                            "error": f"{type(exc).__name__}: {exc}",
                            "ms": round((time.perf_counter() - mark) * 1000, 1),
                        }
                    )
            hits.extend(fresh)
            verdict = assess(question, hits)
            confidence = max(
                float(verdict.get("top_score") or 0.0),
                float(verdict.get("coverage") or 0.0),
            )
            rounds.append(
                {
                    "round": index,
                    "queries": list(pending),
                    "new_hits": len(fresh),
                    "total_hits": len(hits),
                    "verdict": verdict.get("label"),
                    "confidence": round(confidence, 3),
                    "ms": round((time.perf_counter() - mark) * 1000, 1),
                }
            )
            decision["trace"].append(
                {
                    "step": f"retrieve-{index}",
                    "label": f"第 {index} 轮检索",
                    "decision": verdict.get("label"),
                    "detail": f"查 {len(pending)} 句，新增 {len(fresh)} 条，充分度 {confidence:.2f}",
                    "ms": round((time.perf_counter() - mark) * 1000, 1),
                }
            )
            if verdict.get("label") == "correct" and confidence >= decision["confidence_floor"]:
                stop = "enough"
                break
            if index >= decision["max_rounds"]:
                stop = "rounds"
                break
            upcoming = _next_queries(question, verdict, tried)
            decision["need_recheck"] = bool(upcoming)
            if not upcoming:
                stop = "no_progress"
                break
            decision["trace"].append(
                {
                    "step": f"recheck-{index}",
                    "label": "是否再次检索",
                    "decision": "是",
                    "detail": "证据不够充分，换角度重查：" + " / ".join(upcoming),
                    "ms": 0.0,
                }
            )
            pending = upcoming

    decision["stop"] = stop
    decision["trace"].append(
        {
            "step": "stop",
            "label": "终止原因",
            "decision": stop,
            "detail": _STOPPED.get(stop, stop),
            "ms": 0.0,
        }
    )

    tool_result = None
    if run_tools and decision["tool"]["needed"] and decision["tool"]["auto_run"]:
        from src.agent import registry

        try:
            result = registry.call(decision["tool"]["tool"], None, {})
            tool_result = {"ok": bool(result.ok), "error": str(result.error or "")[:200]}
        except Exception as exc:
            tool_result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    elif decision["tool"]["needed"] and not decision["tool"]["auto_run"]:
        tool_result = {"ok": False, "error": "该工具需要人工确认，本次未执行"}

    # 同一片段可能被多轮召回，保留首次出现即可
    seen: set[str] = set()
    unique: list[dict] = []
    for hit in hits:
        key = str(hit.get("id") or hit.get("text") or "")
        if key in seen:
            continue
        seen.add(key)
        unique.append(hit)

    hits = parse_hits(unique[: top_k * 3])
    result = {
        "question": question,
        "decision": decision,
        "hits": hits,
        "results": hits,
        "status": infer_status(
            hits,
            stop=stop,
            verdict_label=str(verdict.get("label") or "") if isinstance(verdict, dict) else "",
        ),
        "verdict": verdict,
        "rounds": rounds,
        "tool_result": tool_result,
        "stop": stop,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
    }
    if save:
        return store.save_run("agentic", result)
    return result
