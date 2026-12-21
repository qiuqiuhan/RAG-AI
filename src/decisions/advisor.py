"""自动生成业务建议：把「知识库的毛病」和「数据的信号」翻译成能排期的事。

三条纪律：

1. **建议必须有出处**。每条建议都挂 evidence（哪份文档、哪段数据），
   没有出处的建议一律丢掉——「建议加强管理」这种话没有价值。
2. **必须能排序**。没有优先级清单，建议就是一堆正确的废话。
   这里用 impact × confidence ÷ effort 算一个 0~100 的分，简单粗暴但可解释。
3. **模型只改措辞，不造事实**。模型拿到的只是已有建议卡的编号，
   返回时按编号回填；编出来的编号对不上就整条丢弃，
   这样模型没法往清单里塞没依据的内容。
"""

from __future__ import annotations

import re

from src.config import DECISIONS_ADVICE_LIMIT
from src.decisions import llm

_IMPACT = {"高": 3, "中": 2, "低": 1}
_EFFORT = {"小": 1, "中": 2, "大": 3}
_HORIZON = {"高": "本周", "中": "本月", "低": "本季度"}

# 运营问题的处理模板：kind → (建议动作, 影响, 成本, 责任方)
_OPS_TEMPLATE = {
    "index": (
        "重建向量索引并核对登记表与向量库的片段数",
        "高",
        "小",
        "知识运营",
    ),
    "conflict": (
        "召集文档责任人确认口径，统一后回写并标注生效版本",
        "高",
        "中",
        "业务负责人",
    ),
    "stale": (
        "下线或更新过期文档，并在源头上加有效期字段",
        "中",
        "小",
        "知识运营",
    ),
    "gap": (
        "针对高频未命中的问题补文档，优先补最常被问到的三条",
        "高",
        "中",
        "业务负责人",
    ),
    "duplicate": (
        "合并重复文档，保留唯一权威版本并建立引用关系",
        "低",
        "小",
        "知识运营",
    ),
    "quality": (
        "对低分文档做结构化改写：补标题层级、拆长段落、加表格",
        "中",
        "中",
        "文档作者",
    ),
    "feedback": (
        "复盘差评问题，按原因分流到补文档 / 改口径 / 调检索",
        "高",
        "小",
        "知识运营",
    ),
    "approval": (
        "把高风险动作纳入审批流，明确审批人与超时处理",
        "中",
        "小",
        "管理员",
    ),
}


def _card(
    title: str,
    action: str,
    why: str,
    evidence: list[dict] | None = None,
    impact: str = "中",
    effort: str = "中",
    confidence: float = 0.6,
    owner: str = "知识运营",
    source_kind: str = "ops",
    refs: list[str] | None = None,
) -> dict:
    impact = impact if impact in _IMPACT else "中"
    effort = effort if effort in _EFFORT else "中"
    confidence = max(0.05, min(1.0, float(confidence or 0.0)))
    score = _IMPACT[impact] * confidence * 100 / _EFFORT[effort]
    return {
        "id": "",
        "title": str(title)[:80],
        "action": str(action)[:200],
        "why": str(why)[:300],
        "evidence": list(evidence or [])[:4],
        "impact": impact,
        "effort": effort,
        "confidence": round(confidence, 2),
        "priority": round(min(100.0, score), 1),
        "horizon": _HORIZON.get(impact, "本月"),
        "owner": owner,
        "source_kind": source_kind,
        "refs": list(refs or []),
    }


def from_ops(kb_id: str, report: dict | None = None) -> list[dict]:
    """知识运营看板 → 建议。运营报告本身已经带 priority/kind/title/detail。"""
    if report is None:
        try:
            from src import knowledge_ops

            report = knowledge_ops.report(kb_id)
        except Exception:
            return []

    cards: list[dict] = []
    for row in (report.get("actions") or [])[:10]:
        kind = str(row.get("kind") or "")
        action, impact, effort, owner = _OPS_TEMPLATE.get(
            kind, (_OPS_TEMPLATE["quality"][0], "中", "中", "知识运营")
        )
        # 运营报告里的 priority 1 最急，映射成影响度与置信度
        urgent = int(row.get("priority") or 3)
        confidence = 0.9 if urgent == 1 else (0.7 if urgent == 2 else 0.5)
        cards.append(
            _card(
                title=str(row.get("title") or action),
                action=action,
                why=str(row.get("detail") or "运营看板标记的问题"),
                evidence=[
                    {
                        "source": f"知识库健康度 {report.get('health', 0)}",
                        "snippet": str(row.get("detail") or "")[:120],
                    }
                ],
                impact="高" if urgent == 1 else impact,
                effort=effort,
                confidence=confidence,
                owner=owner,
                source_kind=f"ops:{kind}",
            )
        )
    return cards


def from_analysis(analysis: dict) -> list[dict]:
    """分析结果 → 建议。冲突、异常、趋势各对应不同的动作。"""
    cards: list[dict] = []
    for item in (analysis.get("conflicts") or [])[:3]:
        values = "、".join(f"{v}{item.get('unit', '')}" for v in item.get("values") or [])
        cards.append(
            _card(
                title=f"统一「{item.get('attribute')}」的口径",
                action="比对取值来源，确认唯一有效值，其余文档标注废弃",
                why=f"同一属性出现多个取值：{values}",
                evidence=[
                    {"source": s.split("/")[-1], "snippet": f"{item.get('attribute')}={values}"}
                    for s in (item.get("sources") or [])[:3]
                ],
                impact="高",
                effort="中",
                confidence=0.85,
                owner="业务负责人",
                source_kind="analysis:conflict",
            )
        )
    for item in (analysis.get("outliers") or [])[:2]:
        cards.append(
            _card(
                title=f"核查异常值：{item.get('label')}",
                action="确认该记录是否为录入错误、一次性大单或特殊政策",
                why=f"数值 {item.get('value')} 明显偏离整体分布",
                evidence=[
                    {
                        "source": analysis.get("name") or "数据表",
                        "snippet": f"{item.get('label') or '该记录'} = {item.get('value')}",
                    }
                ],
                impact="中",
                effort="小",
                confidence=0.6,
                owner="数据分析",
                source_kind="analysis:outlier",
            )
        )

    trend = analysis.get("trend") or []
    if len(trend) >= 2:
        first, last = trend[0]["value"], trend[-1]["value"]
        if last < first:
            cards.append(
                _card(
                    title=f"止损：{analysis.get('value_column') or '关键指标'}在下滑",
                    action="拆解下滑区间，先定位是量降还是价降，再定动作",
                    why=f"{trend[0]['label']} 的 {first} 降到 {trend[-1]['label']} 的 {last}",
                    evidence=[{"source": analysis.get("name") or "数据表", "snippet": "首尾对比"}],
                    impact="高",
                    effort="中",
                    confidence=0.7,
                    owner="业务负责人",
                    source_kind="analysis:trend",
                )
            )
        elif last > first:
            cards.append(
                _card(
                    title=f"加码：{analysis.get('value_column') or '关键指标'}在增长",
                    action="复盘增长来源，确认可复制后加大投入",
                    why=f"{trend[0]['label']} 的 {first} 升到 {trend[-1]['label']} 的 {last}",
                    evidence=[{"source": analysis.get("name") or "数据表", "snippet": "首尾对比"}],
                    impact="中",
                    effort="中",
                    confidence=0.6,
                    owner="业务负责人",
                    source_kind="analysis:trend",
                )
            )

    for item in (analysis.get("groups") or [])[:1]:
        if item.get("share", 0) >= 50:
            cards.append(
                _card(
                    title=f"降低对「{item['key']}」的集中度依赖",
                    action="评估单点依赖风险，储备第二来源或第二渠道",
                    why=f"「{item['key']}」占比 {item['share']}%，超过一半",
                    evidence=[
                        {
                            "source": analysis.get("name") or "数据表",
                            "snippet": f"{item['key']}：合计 {item.get('sum')}，占比 {item['share']}%",
                        }
                    ],
                    impact="中",
                    effort="大",
                    confidence=0.55,
                    owner="业务负责人",
                    source_kind="analysis:concentration",
                )
            )
    return cards


def from_feedback(kb_id: str, insights: dict | None = None) -> list[dict]:
    """差评反馈 → 建议。按原因分流，避免所有差评都变成「补文档」。"""
    if insights is None:
        try:
            from src import knowledge_ops

            insights = knowledge_ops.feedback_insights(kb_id)
        except Exception:
            return []

    cards: list[dict] = []
    reasons = (insights.get("reasons") or {})
    mapping = {
        "答非所问": ("优化检索：调整切分与查询改写，先解决召回不准", "中", "中", 0.7),
        "答案错误": ("核对被引用文档的准确性，优先修错误知识本身", "高", "中", 0.8),
        "信息不全": ("补充缺失主题的文档，优先覆盖高频未命中问题", "高", "中", 0.75),
        "更新不及时": ("建立更新机制：给文档加有效期与责任人", "中", "小", 0.65),
        "其他": ("逐条回访差评用户，确认真实诉求", "低", "小", 0.4),
    }
    for reason, count in sorted(reasons.items(), key=lambda kv: kv[1], reverse=True)[:3]:
        action, impact, effort, confidence = mapping.get(
            str(reason), ("复盘差评原因并归类", "低", "小", 0.4)
        )
        cards.append(
            _card(
                title=f"处理「{reason}」类差评（{count} 条）",
                action=action,
                why=f"用户反馈中「{reason}」出现 {count} 次",
                evidence=[
                    {"source": "用户反馈", "snippet": str(reason)},
                ],
                impact=impact,
                effort=effort,
                confidence=confidence,
                source_kind=f"feedback:{reason}",
            )
        )
    return cards


def from_crosskb(comparison: dict) -> list[dict]:
    """跨库冲突 → 建议。跨库口径不一致在业务上通常比单库冲突更严重。"""
    cards: list[dict] = []
    for item in (comparison.get("conflicts") or [])[:3]:
        values = "；".join(
            f"{row['kb']}={'/'.join(str(v) for v in row['value'])}" for row in item["values"]
        )
        cards.append(
            _card(
                title=f"跨库统一「{item['attribute']}」",
                action="指定一个权威库作为口径来源，其余库引用而非重写",
                why=f"不同知识库取值不一致：{values}{item.get('unit', '')}",
                evidence=[
                    {"source": row["kb"], "snippet": "/".join(str(v) for v in row["value"])}
                    for row in item["values"][:3]
                ],
                impact="高",
                effort="中",
                confidence=0.8,
                owner="知识运营",
                source_kind="crosskb:conflict",
            )
        )
    empty = [item for item in (comparison.get("per_kb") or []) if not item.get("hits")]
    if empty:
        cards.append(
            _card(
                title="补齐没有命中的知识库",
                action="确认是索引未建还是确实缺文档，分别处理",
                why="、".join(item["name"] for item in empty) + " 在该问题上没有命中",
                evidence=[{"source": item["name"], "snippet": "0 命中"} for item in empty[:3]],
                impact="中",
                effort="小",
                confidence=0.7,
                source_kind="crosskb:gap",
            )
        )
    return cards


def _bigrams(text: str) -> set[str]:
    flat = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]+", "", str(text or ""))
    return {flat[i : i + 2] for i in range(len(flat) - 1)}


def _dedupe(cards: list[dict], threshold: float = 0.6) -> list[dict]:
    """按标题去重：同一件事别因为来自运营看板又来自分析就出现两条。"""
    kept: list[dict] = []
    for card in cards:
        grams = _bigrams(card["title"])
        duplicate = False
        for existing in kept:
            other = _bigrams(existing["title"])
            if not grams or not other:
                continue
            overlap = len(grams & other) / max(1, len(grams | other))
            if overlap >= threshold:
                duplicate = True
                # 保留置信度更高的那条，但把证据合并
                if card["confidence"] > existing["confidence"]:
                    existing.update({k: card[k] for k in ("title", "action", "why", "impact", "effort", "confidence", "priority", "source_kind")})
                existing["evidence"] = (existing["evidence"] + card["evidence"])[:4]
                break
        if not duplicate:
            kept.append(card)
    return kept


def polish(cards: list[dict], goal: str = "", use_llm: bool = True) -> list[dict]:
    """让模型改措辞。只接受「编号在给定范围内」的返回，编造的一律丢弃。"""
    if not use_llm or not cards:
        return cards
    listing = "\n".join(
        f"{index}. 标题：{card['title']}｜动作：{card['action']}｜依据：{card['why']}"
        for index, card in enumerate(cards, start=1)
    )
    payload = llm.try_json(
        [
            {
                "role": "system",
                "content": (
                    "你在润色业务建议。只改措辞，让动作更具体、更像人话，"
                    "不得新增事实、不得改变影响程度。只输出 JSON："
                    '{"cards":[{"index":1,"title":"","action":"","why":""}]}'
                    " 编号必须来自输入，否则该条会被丢弃。"
                ),
            },
            {"role": "user", "content": f"目标：{goal or '知识库改进'}\n\n建议清单：\n{listing}"},
        ],
        timeout=60.0,
        kind="decision_advice",
    )
    if not isinstance(payload, dict):
        return cards
    rows = payload.get("cards")
    if not isinstance(rows, list):
        return cards

    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            index = int(row.get("index")) - 1
        except (TypeError, ValueError):
            continue
        if not 0 <= index < len(cards):
            continue  # 编号越界的建议直接丢弃，不给模型夹带私货的机会
        card = cards[index]
        for key, limit in (("title", 80), ("action", 200), ("why", 300)):
            text = str(row.get(key) or "").strip()
            if text:
                card[key] = text[:limit]
    return cards


def advise(
    goal: str = "",
    *,
    kb_id: str = "",
    analysis: dict | None = None,
    comparison: dict | None = None,
    report: dict | None = None,
    insights: dict | None = None,
    limit: int = DECISIONS_ADVICE_LIMIT,
    use_llm: bool = True,
) -> dict:
    """汇总所有信号生成建议清单。任何一路信号缺失都不影响其余。"""
    cards: list[dict] = []
    if kb_id:
        cards += from_ops(kb_id, report=report)
        cards += from_feedback(kb_id, insights=insights)
    if analysis:
        cards += from_analysis(analysis)
    if comparison:
        cards += from_crosskb(comparison)

    if not cards:
        cards.append(
            _card(
                title="先补齐证据再谈建议",
                action="明确问题范围并上传相关文档，或指定可分析的数据表",
                why="当前没有可用的运营问题、分析结果或跨库冲突信号",
                evidence=[
                    {
                        "source": "决策中心",
                        "snippet": "未收到运营看板、分析结果或跨库对比信号",
                    }
                ],
                impact="中",
                effort="小",
                confidence=0.5,
                source_kind="fallback",
            )
        )

    cards = _dedupe(cards)
    cards = polish(cards, goal=goal, use_llm=use_llm)
    cards.sort(key=lambda card: card["priority"], reverse=True)
    cards = cards[: max(1, limit)]
    for index, card in enumerate(cards, start=1):
        card["id"] = f"a{index}"

    return {
        "goal": goal,
        "cards": cards,
        "count": len(cards),
        "top": cards[0]["title"] if cards else "",
    }


def to_markdown(advice: dict) -> str:
    lines = ["# 业务建议", ""]
    if advice.get("goal"):
        lines.append(f"> 目标：{advice['goal']}")
        lines.append("")
    for card in advice.get("cards") or []:
        lines.append(
            f"## {card['id']}. {card['title']}（优先级 {card['priority']}）"
        )
        lines.append(f"- **做什么**：{card['action']}")
        lines.append(f"- **为什么**：{card['why']}")
        lines.append(
            f"- **影响 / 成本 / 置信度**：{card['impact']} / {card['effort']} / {card['confidence']}"
        )
        lines.append(f"- **建议责任方 / 时间窗**：{card['owner']} · {card['horizon']}")
        for item in card.get("evidence") or []:
            lines.append(f"  - 依据：{item.get('source', '')} — {item.get('snippet', '')}")
        lines.append("")
    lines.append("---")
    lines.append("*优先级 = 影响 × 置信度 ÷ 成本，只用于排序，不代表投入产出比。*")
    return "\n".join(lines)
