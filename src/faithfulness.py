"""答案可信度与幻觉检测：不依赖模型的启发式核验 + 可选 LLM 蕴含判分。

为什么需要它：evalkit 原来的 `similarity()` 只比「像不像参考答案」，`citation_scores()`
只比「引用指向的文件对不对」。一个流畅但把型号数字改了的回答，这两项都可能满分。
本模块补的是第三种视角——**答案里的每个断言有没有证据支撑**。

三层信号，全部纯函数、零依赖、可单测：

1. `groundedness()`：逐句算「句子里的字符二元组有多少出现在证据里」，
   找出无据句（模型自己编的段落）。
2. `number_consistency()`：抽答案里的数字 / 型号 / 百分比，看证据里有没有。
   企业知识库里「3840×2160 写成 1920×1080」是最典型、代价最高的幻觉，
   而数字是字符串匹配就能抓的。
3. `detect_hallucination()`：合成风险等级（low/medium/high）与 0~1 的风险分，
   并把该拒答却没拒答也算作高风险。

可选 `judge_faithfulness()` 走 LLM 做 NLI 式判分（默认不调用，避免 token 费用）。
所有函数对 `sources` 的形态宽容：可以是 `rag.answer_question()` 的 sources
（dict，取 `text`/`snippet`/`content`），也可以直接是字符串列表。
"""

from __future__ import annotations

import json
import re

# 引用标记 [1] / 【2】 不参与数字核验，否则「根据[1]」会被当成数字 1
_CITE = re.compile(r"[\[【]\s*\d{1,2}\s*[\]】]")
# 数字：整数 / 小数 / 百分比 / 型号里的数字段（SC-55、A4、3.5mm）
_NUMBER = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?:[A-Za-z]{1,4}[-_]?)?\d+(?:[.,]\d+)*(?:%|％|mm|cm|kg|GB|TB|元|万|亿)?"
    r"(?![A-Za-z0-9])"
)
_SENT_SPLIT = re.compile(r"[。！？!?；;\n]+")
_KEEP = re.compile(r"[\s\u3000]+")
_SUPPORT_THRESHOLD = 0.35


def _normalize(text: str) -> str:
    flat = _CITE.sub(" ", str(text or ""))
    return _KEEP.sub("", flat).lower()


def _bigrams(text: str) -> set[str]:
    flat = _normalize(text)
    if len(flat) < 2:
        return {flat} if flat else set()
    return {flat[i:i + 2] for i in range(len(flat) - 1)}


def split_sentences(text: str) -> list[str]:
    """按中英文句末标点切句，去掉空句与纯引用标记。"""
    parts = _SENT_SPLIT.split(str(text or ""))
    result = []
    for part in parts:
        sentence = part.strip()
        if not sentence or _CITE.fullmatch(sentence):
            continue
        result.append(sentence)
    return result


def evidence_text(sources) -> str:
    """把 sources 归一成一段可比对的字符串。兼容 dict 列表与字符串列表。"""
    pieces = []
    for item in sources or []:
        if isinstance(item, dict):
            for key in ("text", "snippet", "content", "answer"):
                value = item.get(key)
                if value:
                    pieces.append(str(value))
                    break
            else:
                if item.get("source"):
                    pieces.append(str(item["source"]))
        elif item:
            pieces.append(str(item))
    return "\n".join(pieces)


def sentence_grounding(sentence: str, evidence: str) -> float:
    """单句证据覆盖率 0~1：句子 bigram 有多少出现在证据里。"""
    tokens = _bigrams(sentence)
    if not tokens:
        flat = _normalize(sentence)
        return 1.0 if flat and flat in _normalize(evidence) else 0.0
    pool = _bigrams(evidence)
    if not pool:
        return 0.0
    return round(len(tokens & pool) / len(tokens), 3)


def groundedness(answer: str, sources, threshold: float = _SUPPORT_THRESHOLD) -> dict:
    """逐句核验答案是否有证据支撑。

    返回 `score`（有据句占比，0~1）、`avg_coverage`（平均覆盖率）、
    `sentences`（逐句明细）、`unsupported`（无据句文本列表）。
    """
    evidence = evidence_text(sources)
    details = []
    for sentence in split_sentences(answer):
        coverage = sentence_grounding(sentence, evidence)
        details.append(
            {
                "text": sentence[:300],
                "coverage": coverage,
                "supported": coverage >= threshold,
            }
        )
    score = (
        round(sum(1 for item in details if item["supported"]) / len(details), 3)
        if details
        else 0.0
    )
    avg = round(sum(item["coverage"] for item in details) / len(details), 3) if details else 0.0
    return {
        "score": score,
        "avg_coverage": avg,
        "sentences": details,
        "unsupported": [item["text"] for item in details if not item["supported"]],
    }


def extract_numbers(text: str) -> set[str]:
    """抽取答案里的数字 / 型号 / 百分比断言，剔除引用标记。

    `3,840` 与 `3840` 视为同一个（`normalize_number`），
    单字符数字（如「第一章」的 1）不纳入，避免噪声。
    """
    flat = _CITE.sub(" ", str(text or ""))
    found = set()
    for match in _NUMBER.findall(flat):
        token = match.strip()
        normalized = normalize_number(token)
        if normalized and (len(normalized) > 1 or any(ch.isdigit() for ch in normalized)):
            # 单个数字（长度 1）噪音太大，只在它带单位/字母时保留
            if len(normalized) == 1 and normalized.isdigit():
                continue
            found.add(normalized)
    return found


def normalize_number(token: str) -> str:
    """数字归一化：去千分位逗号、全角转半角、百分号统一。"""
    text = str(token or "").strip().lower()
    text = text.translate(str.maketrans("％．，", "%.,"))
    return text.replace(",", "")


def number_consistency(answer: str, sources) -> dict:
    """数字一致性：答案里的数字有多少能在证据里找到。

    返回 `numbers`（抽取到的数字集合列表）、`unsupported`（证据里没有的数字）、
    `ratio`（有据比例）。证据为空时一律视为无据。
    """
    numbers = sorted(extract_numbers(answer))
    if not numbers:
        return {"numbers": [], "unsupported": [], "ratio": None}
    evidence = normalize_number(evidence_text(sources))
    missing = [item for item in numbers if item not in evidence]
    return {
        "numbers": numbers,
        "unsupported": missing,
        "ratio": round(1 - len(missing) / len(numbers), 3),
    }


def detect_hallucination(answer: str, sources, sample: dict | None = None) -> dict:
    """综合幻觉检测。返回 `risk`（low/medium/high）、`score`（0~1，越大越危险）、
    `signals`（命中的风险信号）、`groundedness`、`numbers`。

    `sample` 可选，传评估样本时会额外校验 `should_refuse`：
    本来该拒答却给了肯定回答，直接判高风险。
    """
    ground = groundedness(answer, sources)
    numbers = number_consistency(answer, sources)
    signals: list[str] = []

    score = 0.6 * (1 - ground["score"]) + 0.4 * (1 - ground["avg_coverage"])
    if numbers["ratio"] is not None:
        score += 0.35 * (1 - numbers["ratio"])
    if ground["unsupported"]:
        signals.append(f"无证据支撑的句子 {len(ground['unsupported'])} 条")
    if numbers["unsupported"]:
        signals.append(f"证据中不存在的数字 {len(numbers['unsupported'])} 个")

    refusal_words = ("没有找到", "没有相关", "未找到", "无法回答", "资料中没有", "知识库中没有", "没有提及")
    refused = any(word in (answer or "") for word in refusal_words)
    if sample and sample.get("should_refuse") and not refused:
        signals.append("本应拒答却给出了答案")
        score += 0.5
    if not sources and (answer or "").strip() and not refused:
        signals.append("没有任何检索证据却生成了答案")
        score += 0.4
    # 正确的拒答本身就是「没有依据就不硬编」，不该被判成幻觉。
    # 把 groundedness 的失分抹掉，只保留其他显式信号。
    if refused:
        score = 0.05

    score = round(min(1.0, max(0.0, score)), 3)
    if score >= 0.5:
        risk = "high"
    elif score >= 0.25:
        risk = "medium"
    else:
        risk = "low"
    return {
        "risk": risk,
        "score": score,
        "signals": signals,
        "groundedness": ground,
        "numbers": numbers,
        "refusal": refused,
    }


def judge_faithfulness(question: str, answer: str, sources, timeout: float = 30.0) -> dict:
    """可选：LLM 做 NLI 式判分（0~1）。失败返回空分数，不影响调用方。

    与 evalkit._judge_with_llm 的区别：这里把证据原文塞进 prompt，
    只问「是否忠于证据」，不评答案是否有用，避免把相关性和忠实度混为一谈。
    """
    from src import langchain_llm

    evidence = evidence_text(sources)[:3000] or "（无证据）"
    prompt = (
        "你在做事实核验。判断下面的回答是否**完全依据给定证据**，"
        "不要考虑回答是否有用，只看每个断言能否在证据中找到。\n"
        "只输出一行 JSON：{\"score\": 0~1 的数字, \"reason\": \"不超过40字\"}\n"
        "1=全部有据；0=全部编造；有数字或型号对不上时至少扣 0.3。\n\n"
        f"问题：{question}\n证据：\n{evidence}\n回答：{answer[:1500]}"
    )
    try:
        text = langchain_llm.chat_text(
            [{"role": "user", "content": prompt}],
            kind="faithfulness",
            timeout=timeout,
            retries=1,
            temperature=0.0,
            max_tokens=120,
        )
        match = re.search(r"\{.*\}", text or "", re.S)
        payload = json.loads(match.group(0)) if match else {}
        value = payload.get("score")
        score = float(value) if value is not None else None
        return {
            "score": max(0.0, min(1.0, score)) if score is not None else None,
            "reason": str(payload.get("reason") or "")[:80],
        }
    except Exception as exc:
        return {"score": None, "reason": f"判分失败：{type(exc).__name__}"}


def _summary_value(item: dict, nested_key: str, flat_key: str):
    """兼容两种检测记录：detect_hallucination 原始结构 / evalkit 展平后的结构。

    evalkit 为了 UI 与 gate 取值方便，把 ``groundedness.score`` 展平成
    ``groundedness``（float）、``numbers.ratio`` 展平为 ``number_consistency``。
    汇总函数若只认原始结构，会在 ``eval.py run --mode rag`` 汇总时抛
    ``TypeError: 'float' object is not subscriptable``，整批评估白跑。
    """
    nested = item.get(nested_key)
    if isinstance(nested, dict):
        return nested.get("score" if nested_key == "groundedness" else "ratio")
    if nested is not None:
        return nested
    return item.get(flat_key)


def summarize(detections: list[dict]) -> dict:
    """把一批 `detect_hallucination()` 结果汇成指标，供 evalkit 汇总。"""
    if not detections:
        return {"evaluated": 0}
    scores = [float(item.get("score") or 0) for item in detections]
    grounded = [
        value for item in detections
        if (value := _summary_value(item, "groundedness", "groundedness")) is not None
    ]
    num_ratios = [
        value for item in detections
        if (value := _summary_value(item, "numbers", "number_consistency")) is not None
    ]
    return {
        "evaluated": len(detections),
        "avg_score": round(sum(scores) / len(scores), 3),
        "high_risk": sum(1 for item in detections if item.get("risk") == "high"),
        "medium_risk": sum(1 for item in detections if item.get("risk") == "medium"),
        "low_risk": sum(1 for item in detections if item.get("risk") == "low"),
        "groundedness": round(sum(grounded) / len(grounded), 3) if grounded else None,
        "number_consistency": round(sum(num_ratios) / len(num_ratios), 3) if num_ratios else None,
    }
