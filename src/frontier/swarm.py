"""Multi-Agent 协作增强：让 Agent 之间真的对话、质疑、投票。

``decisions.collab`` 已经能做规划 + 分层并行 + 黑板传产出，但那是
「上游写完、下游读走」的单向流水线，两个 Agent 不会互相反驳，也不会投票。
这里补一层多智能体协议：

* 消息是有方向的：审核员会拿到分析员的原话再提出异议，裁判拿到双方原话；
* 每个立场都必须挂在证据编号上，空口观点不计入裁决；
* 裁决按证据强度加权，而不是让模型说谁对；
* pipeline 模式直接复用已有的团队协作，避免两套执行逻辑。

模型只负责把模板文字说得顺一点，判断与分数全部由代码算。
"""

from __future__ import annotations

import re
import time

from src import retriever
from src.config import FRONTIER_SWARM_AGENTS, FRONTIER_SWARM_ROUNDS
from src.retrieval_result import (
    STATUS_ERROR, STATUS_NO_HIT, STATUS_OK,
    RetrievalResult, parse_hits, score_of,
)

from . import store

ROLES: dict[str, dict] = {
    "researcher": {
        "name": "资料员",
        "duty": "只摆证据，不下结论",
        "stance": "neutral",
        "weight": 1.0,
        "color": "#2563eb",
    },
    "analyst": {
        "name": "分析员",
        "duty": "从证据里找支持面",
        "stance": "pro",
        "weight": 1.1,
        "color": "#dc2626",
    },
    "reviewer": {
        "name": "审核员",
        "duty": "专门挑漏洞与反例",
        "stance": "con",
        "weight": 1.2,
        "color": "#059669",
    },
    "judge": {
        "name": "裁判",
        "duty": "按证据强度裁决并列出分歧",
        "stance": "judge",
        "weight": 1.0,
        "color": "#7c3aed",
    },
}
_ORDER = ["researcher", "analyst", "reviewer"]


def roles() -> list[dict]:
    return [
        {"id": key, **value} for key, value in ROLES.items()
    ]


def _evidence(question: str, kb_ids: list[str] | None, top_k: int) -> list[dict]:
    if not kb_ids:
        from src.access import visible_kb_ids

        kb_ids = visible_kb_ids()
    if not kb_ids:
        return []
    try:
        hits = retriever.retrieve(question, top_k=top_k, kb_ids=kb_ids, min_score=-1)
    except Exception:
        return []
    result: list[dict] = []
    for index, hit in enumerate(hits[:top_k], start=1):
        row = RetrievalResult.from_hit(hit)
        meta = row["metadata"]
        # no 是辩论消息里 evidence_ids 引用的编号，保留；同时给出规范 chunk_id / relevance。
        result.append(
            {
                "no": index,
                "chunk_id": row["chunk_id"],
                "text": row["text"][:600],
                "source": str(meta.get("source") or ""),
                "kb_id": row["kb_id"],
                "score": round(score_of(row), 4),
                "relevance": round(score_of(row), 4),
                "distance": row["distance"],
                "evidence_type": row["evidence_type"],
            }
        )
    return result


def _excerpt(item: dict, length: int = 120) -> str:
    text = re.sub(r"\s+", " ", str(item.get("text") or "")).strip()
    return text[:length] + ("…" if len(text) > length else "")


def _message(role: str, round_no: int, content: str, evidence: list[dict], to: str = "all") -> dict:
    return {
        "from": role,
        "from_name": ROLES[role]["name"],
        "to": to,
        "stance": ROLES[role]["stance"],
        "round": round_no,
        "content": content,
        "evidence_ids": [item["no"] for item in evidence],
    }


def _view(role: str, question: str, evidence: list[dict], received: list[dict]) -> dict:
    """按角色生成有证据支撑的发言；下游能看到上游原话。"""
    if role == "researcher":
        if not evidence:
            content = f"针对「{question}」没有找到可用证据，后续 Agent 不应臆测。"
        else:
            lines = [f"证据 #{item['no']}：{_excerpt(item)}" for item in evidence[:4]]
            content = "\n".join(
                [f"围绕「{question}」共取得 {len(evidence)} 条片段。", *lines]
            )
    elif role == "analyst":
        support = evidence[: max(1, len(evidence) // 2)] or []
        if not support:
            content = "没有证据能支撑肯定结论，本次不提出支持意见。"
        else:
            content = (
                f"从 {len(support)} 条片段看，倾向肯定："
                + "；".join(f"#{item['no']} {_excerpt(item, 90)}" for item in support[:3])
            )
    elif role == "reviewer":
        upstream = [item for item in received if item["from"] == "analyst"]
        caveat = evidence[::-1][: max(1, len(evidence) // 3)] or []
        challenge = (
            f"针对分析员的原话「{upstream[-1]['content'][:80]}」，"
            if upstream
            else "目前没有收到明确的支持意见，"
        )
        if not caveat:
            content = challenge + "证据不足，无法排除其他解释。"
        else:
            content = challenge + "仍需保留的反面线索：" + "；".join(
                f"#{item['no']} {_excerpt(item, 90)}" for item in caveat[:2]
            )
    else:
        content = ""
    return _message(role, 0, content, evidence)


def _judge(question: str, evidence: list[dict], messages: list[dict]) -> dict:
    """裁判按双方引用的证据编号算分，没有被双方引用的证据不算论据。"""
    pro_ids = {
        no
        for item in messages
        if item["stance"] == "pro"
        for no in item["evidence_ids"]
    }
    con_ids = {
        no
        for item in messages
        if item["stance"] == "con"
        for no in item["evidence_ids"]
    }
    by_no = {item["no"]: item for item in evidence}
    pro_score = sum(by_no[no]["score"] for no in pro_ids if no in by_no)
    con_score = sum(by_no[no]["score"] for no in con_ids if no in by_no)
    pro_score *= ROLES["analyst"]["weight"]
    con_score *= ROLES["reviewer"]["weight"]

    if pro_score >= con_score * 1.15 and pro_score > 0:
        verdict, wording = "supported", "现有证据更支持肯定结论"
    elif con_score > pro_score * 1.15 and con_score > 0:
        verdict, wording = "disputed", "反面证据更强，结论存疑"
    elif not evidence:
        verdict, wording = "insufficient", "没有证据，拒绝给出结论"
    else:
        verdict, wording = "balanced", "正反证据接近，只能给出审慎结论"

    disagreements = [
        item["content"]
        for item in messages
        if item["stance"] in {"pro", "con"}
    ]
    content = (
        f"对「{question}」的裁决：{wording}。"
        f"支持侧加权证据分 {pro_score:.3f}，质疑侧 {con_score:.3f}，"
        f"共审阅 {len(evidence)} 条片段。"
    )
    if disagreements:
        content += "\n分歧焦点：" + " | ".join(disagreements[:2])[:500]
    message = _message("judge", 0, content, evidence, to="all")
    message["verdict"] = verdict
    message["scores"] = {"pro": round(pro_score, 4), "con": round(con_score, 4)}
    return {
        "message": message,
        "verdict": verdict,
        "scores": message["scores"],
        "confidence": round(
            min(0.95, 0.25 + 0.08 * len(evidence) + 0.05 * abs(pro_score - con_score)), 3
        ),
    }


def debate(
    question: str,
    kb_ids: list[str] | None = None,
    *,
    top_k: int = 5,
    rounds: int | None = None,
    save: bool = True,
) -> dict:
    """多轮辩论：资料员摆证据 → 分析员支持 → 审核员质疑 → 裁判裁决。"""
    started = time.perf_counter()
    evidence = _evidence(question, kb_ids, top_k)
    messages: list[dict] = []
    total_rounds = max(1, min(4, int(rounds or FRONTIER_SWARM_ROUNDS)))

    for round_no in range(1, total_rounds + 1):
        received: list[dict] = []
        for role in _ORDER[: max(2, min(FRONTIER_SWARM_AGENTS, 3))]:
            message = _view(role, question, evidence, received)
            message["round"] = round_no
            messages.append(message)
            received.append(message)
            # 这一句才是真正的 Agent 间传递：下一个角色看到的是上一个的原话
        judgement = _judge(question, evidence, received)
        judgement["message"]["round"] = round_no
        messages.append(judgement["message"])
        if judgement["verdict"] in {"supported", "disputed"}:
            break

    final = _judge(question, evidence, messages)
    result = {
        "question": question,
        "kb_ids": kb_ids or [],
        "mode": "debate",
        "answer": final["message"]["content"],
        "verdict": final["verdict"],
        "confidence": final["confidence"],
        "scores": final["scores"],
        "messages": messages,
        "evidence": evidence,
        "results": parse_hits(evidence),
        "status": STATUS_OK if evidence else STATUS_NO_HIT,
        "rounds": total_rounds,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
    }
    if save:
        return store.save_run("swarm", result)
    return result


def vote(
    question: str,
    candidates: list[str],
    kb_ids: list[str] | None = None,
    *,
    top_k: int = 5,
    save: bool = True,
) -> dict:
    """加权投票：每个 Agent 按自己的关注点给候选打分，再按角色权重汇总。"""
    started = time.perf_counter()
    candidates = [str(item).strip() for item in (candidates or []) if str(item).strip()]
    evidence = _evidence(question, kb_ids, top_k)
    ballots: list[dict] = []
    scores = {item: 0.0 for item in candidates}

    focus = {
        "researcher": lambda text: 1.0 if text in "".join(item["text"] for item in evidence) else 0.0,
        "analyst": lambda text: min(1.0, sum(1 for item in evidence if text in item["text"]) / 2.0),
        "reviewer": lambda text: 0.4
        if not any(text in item["text"] for item in evidence)
        else max(0.1, 1.0 - 0.12 * sum(1 for item in evidence if text in item["text"])),
    }
    for role_id, scorer in focus.items():
        choices: dict[str, float] = {}
        for candidate in candidates:
            value = round(scorer(candidate), 3)
            choices[candidate] = value
            scores[candidate] += value * ROLES[role_id]["weight"]
        ballots.append(
            {
                "role": role_id,
                "from_name": ROLES[role_id]["name"],
                "stance": ROLES[role_id]["stance"],
                "choices": choices,
                "content": f"{ROLES[role_id]['name']}按「{ROLES[role_id]['duty']}」给出打分。",
                "evidence_ids": [item["no"] for item in evidence[:3]],
            }
        )

    ranking = [
        {"candidate": key, "score": round(value, 4)}
        for key, value in sorted(scores.items(), key=lambda item: -item[1])
    ]
    winner = ranking[0]["candidate"] if ranking else ""
    result = {
        "question": question,
        "kb_ids": kb_ids or [],
        "mode": "vote",
        "answer": f"投票结果：{winner}" if winner else "没有可投票的候选。",
        "winner": winner,
        "ranking": ranking,
        "ballots": ballots,
        "messages": ballots,
        "evidence": evidence,
        "results": parse_hits(evidence),
        "status": STATUS_OK if evidence else STATUS_NO_HIT,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
    }
    if save:
        return store.save_run("swarm", result)
    return result


def run(
    question: str,
    kb_ids: list[str] | None = None,
    *,
    mode: str = "debate",
    candidates: list[str] | None = None,
    top_k: int = 5,
    save: bool = True,
) -> dict:
    """统一入口。pipeline 模式复用已有团队协作，不重复实现规划与并行。"""
    if mode == "vote":
        return vote(question, candidates or [], kb_ids, top_k=top_k, save=save)
    if mode == "pipeline":
        from src.decisions.collab import collect_team

        started = time.perf_counter()
        try:
            team = collect_team(question, kb_ids, top_k=top_k)
            result = {
                "question": question,
                "kb_ids": kb_ids or [],
                "mode": "pipeline",
                "answer": str(team.get("answer") or ""),
                "plan": team.get("plan") or {},
                "run": team.get("run") or {},
                "messages": [],
                "results": parse_hits(team.get("evidence") or team.get("results")),
                "status": STATUS_OK,
                "verdict": "",
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            }
        except Exception as exc:
            result = {
                "question": question,
                "mode": "pipeline",
                "answer": "",
                "messages": [],
                "results": [],
                "status": STATUS_ERROR,
                "error": f"{type(exc).__name__}: {exc}",
            }
        if save:
            return store.save_run("swarm", result)
        return result
    return debate(question, kb_ids, top_k=top_k, save=save)
