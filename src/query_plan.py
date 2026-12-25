"""查询理解层：把用户的一句话变成一份「可执行的检索计划」。

一次检索要回答清楚四件事，缺一件就会退化成「把整句话丢给向量库」：

1. **问的到底是什么**（结合对话历史改写，把「那第二年呢」补全成完整问题）；
2. **有没有结构化条件**（部门、日期、型号、工号、错误码、密级、文档类型）——
   这些条件交给向量库当语义去猜是猜不准的，必须抽出来变成过滤条件；
3. **要不要拆成几问**（「A 和 B 的区别」拆成两条，分别召回再融合，
   比把 A、B 混在一句里去检索要准得多）；
4. **这是什么类型的问题**（事实 / 汇总 / 比较 / 计算 / 流程），
   决定后面召回多少条、要不要扩父块、要不要让模型给表格。

设计上分两层，规则永远在、模型可缺席：
- 规则层：正则 + 词表，零 token、可复现、毫秒级，任何情况下都能给出结果；
- 模型层：只在「看起来复杂」时才调用一次小模型补强（多意图、口语化、隐含条件），
  失败/超时一律静默回落到规则结果 —— 改写只是锦上添花，不能拖慢或拖垮提问。
"""

from __future__ import annotations

import json
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from src.config import (
    BASE_DIR,
    ENABLE_QUERY_PLAN,
    QUERY_PLAN_MAX_SUBQUERIES,
    TERM_ALIASES_PATH,
)

# ---------------------------------------------------------------- 词表与正则

# 内置术语表：左边是用户可能写的写法（缩写 / 大小写 / 常见错别字），右边是库里的标准写法。
# 只用于「检索用的 query」，不会改写用户原话，所以即使替换错了，模型看到的仍是原问题。
_BUILTIN_ALIASES: dict[str, str] = {
    "rag": "RAG 检索增强生成",
    "ragflow": "RAGFlow",
    "llm": "大模型 LLM",
    "ocr": "OCR 文字识别",
    "bm25": "BM25 关键词检索",
    "rrf": "RRF 融合",
    "kb": "知识库",
    "切片": "切片 chunk",
    "切分": "切片 chunk",
    "分块": "切片 chunk",
    "向量化": "向量化 embedding",
    "重排": "重排 rerank",
    "召回": "召回 recall",
    "工单": "工单",
    "接口": "接口 API",
    "报错": "错误",
    "登陆": "登录",
    "帐号": "账号",
    "帐户": "账户",
    "权限组": "角色权限",
    "数据库库": "数据库",
    "配置档": "配置文件",
}

# 部门/科室这类组织的通用后缀。中文机构名没法靠词典穷举，
# 用「2~6 个汉字 + 后缀」的形态去抓，比维护一份全国部门表现实得多。
_DEPT_SUFFIX = r"(?:事业部|办公室|中心|部|处|科|室|局|办|组)"
_DEPT_RE = re.compile(rf"([\u4e00-\u9fff]{{2,6}}{_DEPT_SUFFIX})")
# 后缀本身太泛（「这个部」「全部」），抓到后要过一遍黑名单
_DEPT_STOP = {
    "这个部", "那个部", "全部", "部分", "内部", "外部", "干部", "局部",
    "科室", "科室里", "办公室", "中心", "小组", "组织", "部门",
}

_PROJECT_RE = re.compile(r"([\u4e00-\u9fffA-Za-z0-9（）()\-_]{2,16}?项目)")

# 型号 / 编号：字母开头带数字，允许中间横线（SC-55 / RTX4090 / A-1234 / v2.1.3）
_MODEL_RE = re.compile(r"\b(?=[A-Za-z]*\d)[A-Za-z]{1,8}[-_]?\d{2,6}(?:[-_.][A-Za-z0-9]{1,6})*\b")
# 纯数字（如 2025、10086）不算型号，年份和金额要排掉
_YEAR_RE = re.compile(r"^(19|20)\d{2}$")

_EMP_RE = re.compile(r"(?:工号|员工号|职工号|员工编号)\s*[:：]?\s*([A-Za-z]{0,4}\d{3,12})", re.I)
_EMP_BARE_RE = re.compile(r"\b(?:EMP|GH|HR|STF)[-_]?\d{3,10}\b", re.I)

_ERR_RE = re.compile(
    r"(?:错误码|错误号|报错码|error\s*code|err(?:or)?|code)\s*[:：]?\s*([A-Za-z]{0,6}[-_]?\d{2,6})",
    re.I,
)
_ERR_BARE_RE = re.compile(r"\b(?:E|ERR|HTTP|SQLSTATE)[-_]?\d{2,5}\b", re.I)
_HTTP_RE = re.compile(r"\b(?:HTTP|状态码)\s*(\d{3})\b", re.I)

_LEVEL_WORDS = {
    "公开": "public",
    "内部": "internal",
    "秘密": "secret",
    "机密": "confidential",
    "绝密": "confidential",
}

_DOC_TYPE_WORDS = {
    "pdf": "pdf",
    "word": "word",
    "doc": "word",
    "docx": "word",
    "excel": "sheet",
    "xls": "sheet",
    "xlsx": "sheet",
    "表格": "sheet",
    "csv": "sheet",
    "ppt": "ppt",
    "幻灯片": "ppt",
    "图片": "image",
    "截图": "image",
    "照片": "image",
    "邮件": "email",
    "markdown": "markdown",
    "md": "markdown",
    "代码": "code",
}

# 问题类型：先看这几个强特征词，命中数最多的那类胜出
_INTENT_WORDS: dict[str, tuple[str, ...]] = {
    "summary": (
        "总结", "概述", "概览", "综述", "整体", "主要讲", "讲了什么", "讲什么",
        "汇总一下", "梳理", "归纳", "全貌", "大纲", "目录",
    ),
    "compare": (
        "对比", "比较", "区别", "差异", "不同", "异同", "相比", "哪个更",
        "优缺点", "分别", "各自",
    ),
    "calc": (
        "多少", "几笔", "几个", "几条", "总计", "合计", "总共", "一共",
        "平均", "占比", "比例", "增长率", "算一下", "计算", "加总", "累计",
    ),
    "procedure": (
        "怎么", "如何", "步骤", "流程", "怎样做", "操作", "配置方法",
        "怎么弄", "怎么做", "教程",
    ),
    "fact": (
        "是什么", "是谁", "叫什么", "什么时候", "哪天", "哪里", "在哪",
        "几点", "多少号", "属于", "定义", "含义",
    ),
}

# 子问题切分：中文里多意图几乎都靠这些连接词串起来
_SPLIT_RE = re.compile(
    r"[；;\n]+|(?<=[？?])\s*|(?:另外|此外|还有|同时|顺便|以及|并且|然后)"
    # 「先总结…，再说明…」是典型双意图：只在逗号后面接「再」时拆，
    # 避免把「再见」「再试一次」这种词也当成分隔
    r"|(?:[，,]\s*再)"
)
# 比较类砍掉结尾的疑问壳：「SC-100 哪个更省电」里的实体只有 SC-100
_DETAIL_TRIM_RE = re.compile(
    r"[，,]?\s*(?:哪个|哪一个|哪种|那位|谁|更|比较|对比|好一些|怎么样).*$"
)
_COMPARE_SPLIT_RE = re.compile(r"(?:和|与|跟|、|vs\.?|VS|对比|比较)+")

_DATE_ABS = [
    # 2025-01-01 / 2025/1/1 / 2025.1.1
    (re.compile(r"((?:19|20)\d{2})[-/.](\d{1,2})[-/.](\d{1,2})"), "ymd"),
    # 2025年1月1日
    (re.compile(r"((?:19|20)\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日?"), "ymd"),
    # 2025年1月（整月）
    (re.compile(r"((?:19|20)\d{2})\s*年\s*(\d{1,2})\s*月(?!\s*\d)"), "ym"),
    # 2025年（整年）
    (re.compile(r"((?:19|20)\d{2})\s*年"), "y"),
]

_REL_DAYS = {"今天": 0, "昨天": 1, "前天": 2, "大前天": 3}
_REL_RANGES = {
    "本周": ("week", 0),
    "这周": ("week", 0),
    "上周": ("week", -1),
    "本月": ("month", 0),
    "这个月": ("month", 0),
    "上个月": ("month", -1),
    "上月": ("month", -1),
    "今年": ("year", 0),
    "去年": ("year", -1),
    "前年": ("year", -2),
}
_RECENT_RE = re.compile(r"(?:近|最近|过去)\s*(\d{1,3})\s*(天|周|个月|月|年)")

# 术语表缓存：按 (路径, mtime) 失效，改完 JSON 不用重启后端
_alias_cache: dict[str, object] = {"key": None, "table": {}}


# ---------------------------------------------------------------- 工具函数

def _today() -> date:
    return date.today()


def _fmt(value: date) -> str:
    return value.strftime("%Y-%m-%d")


def _month_bounds(anchor: date, offset: int = 0) -> tuple[date, date]:
    """取某个月的起止日。offset=-1 即上个月。"""
    year = anchor.year
    month = anchor.month + offset
    while month <= 0:
        month += 12
        year -= 1
    while month > 12:
        month -= 12
        year += 1
    first = date(year, month, 1)
    nxt = date(year + (month // 12), (month % 12) + 1, 1)
    return first, nxt - timedelta(days=1)


def _load_aliases() -> dict[str, str]:
    """内置表 + 用户表（data/term_aliases.json），用户表优先。"""
    path = Path(TERM_ALIASES_PATH)
    if not path.is_absolute():
        path = BASE_DIR / path
    try:
        stamp = path.stat().st_mtime if path.exists() else 0
    except OSError:
        stamp = 0
    key = f"{path}|{stamp}"
    if _alias_cache["key"] == key:
        return _alias_cache["table"]  # type: ignore[return-value]

    table = dict(_BUILTIN_ALIASES)
    if path.exists():
        try:
            custom = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(custom, dict):
                table.update(
                    {
                        str(k).strip().lower(): str(v).strip()
                        for k, v in custom.items()
                        if str(k).strip() and str(v).strip()
                    }
                )
        except Exception:
            # 用户表写坏了不能影响检索：静默用内置表，问题留给保存时的校验
            pass
    _alias_cache.update(key=key, table=table)
    return table


def normalize_terms(text: str) -> tuple[str, list[dict]]:
    """把缩写与常见错别字换成标准写法。返回 (标准化后的文本, 替换记录)。

    只做「整词命中」替换：`rag` 命中 `ragflow` 这种子串误伤，靠按长度倒序匹配规避。
    """
    table = _load_aliases()
    value = str(text or "")
    applied: list[dict] = []
    for alias in sorted(table, key=len, reverse=True):
        if not alias:
            continue
        pattern = re.compile(rf"(?<![A-Za-z0-9]){re.escape(alias)}(?![A-Za-z0-9])", re.I)
        if pattern.search(value):
            canonical = table[alias]
            value = pattern.sub(canonical, value)
            applied.append({"from": alias, "to": canonical})
    return value, applied


# ---------------------------------------------------------------- 结构化条件

def extract_dates(text: str) -> dict:
    """抽日期条件。绝对日期优先，没有才看相对说法（「上个月」依赖今天）。"""
    found: dict = {}
    raw = ""
    for pattern, kind in _DATE_ABS:
        match = pattern.search(text or "")
        if not match:
            continue
        raw = match.group(0)
        try:
            if kind == "ymd":
                y, m, d = (int(x) for x in match.groups()[:3])
                day = date(y, m, d)
                found = {"date_from": _fmt(day), "date_to": _fmt(day)}
            elif kind == "ym":
                y, m = int(match.group(1)), int(match.group(2))
                first, last = _month_bounds(date(y, m, 1))
                found = {"date_from": _fmt(first), "date_to": _fmt(last)}
            else:
                y = int(match.group(1))
                found = {
                    "date_from": f"{y}-01-01",
                    "date_to": f"{y}-12-31",
                }
        except ValueError:
            # 2 月 30 日这种：当作没抽到，别把非法日期传给过滤层
            found = {}
        if found:
            break

    if found:
        return {**found, "date_raw": raw}

    today = _today()
    for word, days in _REL_DAYS.items():
        if word in (text or ""):
            target = today - timedelta(days=days)
            return {
                "date_from": _fmt(target),
                "date_to": _fmt(target),
                "date_raw": word,
            }

    for word, (unit, offset) in _REL_RANGES.items():
        if word not in (text or ""):
            continue
        if unit == "week":
            start = today - timedelta(days=today.weekday()) + timedelta(weeks=offset)
            return {
                "date_from": _fmt(start),
                "date_to": _fmt(start + timedelta(days=6)),
                "date_raw": word,
            }
        if unit == "month":
            first, last = _month_bounds(today, offset)
            return {"date_from": _fmt(first), "date_to": _fmt(last), "date_raw": word}
        return {
            "date_from": f"{today.year + offset}-01-01",
            "date_to": f"{today.year + offset}-12-31",
            "date_raw": word,
        }

    match = _RECENT_RE.search(text or "")
    if match:
        amount, unit = int(match.group(1)), match.group(2)
        span = {
            "天": timedelta(days=amount),
            "周": timedelta(weeks=amount),
            "个月": timedelta(days=30 * amount),
            "月": timedelta(days=30 * amount),
            "年": timedelta(days=365 * amount),
        }[unit]
        return {
            "date_from": _fmt(today - span),
            "date_to": _fmt(today),
            "date_raw": match.group(0),
        }
    return {}


def extract_entities(text: str) -> dict:
    """抽型号、工号、错误码、部门、项目、密级、文档类型。

    返回的每一项都保留 `raw` 原文，界面可以直接展示「我按这些条件去查了」，
    用户才看得出是条件抽错还是库里真没有。
    """
    value = str(text or "")
    models: list[str] = []

    # 先抽工号与错误码：它们的形态（EMP0012 / E1001）和型号高度相似，
    # 不先占位就会把一个工号同时当成型号，最后过滤条件互相打架
    employees: list[str] = []
    for match in _EMP_RE.finditer(value):
        item = match.group(1)
        if item and item not in employees:
            employees.append(item)
    for hit in _EMP_BARE_RE.findall(value):
        if hit not in employees:
            employees.append(hit)

    error_codes: list[str] = []
    for match in _ERR_RE.finditer(value):
        item = match.group(1)
        if item and item not in error_codes:
            error_codes.append(item)
    for hit in _ERR_BARE_RE.findall(value):
        if hit not in error_codes:
            error_codes.append(hit)
    for match in _HTTP_RE.finditer(value):
        item = match.group(1)
        if item not in error_codes:
            error_codes.append(item)

    taken = {item.lower() for item in [*employees, *error_codes]}
    for hit in _MODEL_RE.findall(value):
        token = hit.strip()
        if not token or _YEAR_RE.match(token) or token.lower() in {"v1", "v2", "v3"}:
            continue
        # 已经被判成工号/错误码的，不再重复算型号
        if token.lower() in taken or any(token.lower() in t for t in taken):
            continue
        if token not in models:
            models.append(token)

    departments: list[str] = []
    for hit in _DEPT_RE.findall(value):
        if hit in _DEPT_STOP or hit in departments:
            continue
        departments.append(hit)

    projects = []
    for hit in _PROJECT_RE.findall(value):
        if hit not in projects:
            projects.append(hit)

    levels = []
    for word, code in _LEVEL_WORDS.items():
        if word in value and code not in levels:
            levels.append(code)

    doc_types = []
    lowered = value.lower()
    for word, code in _DOC_TYPE_WORDS.items():
        pattern = re.compile(rf"(?<![a-z]){re.escape(word)}(?![a-z])", re.I)
        if pattern.search(lowered) and code not in doc_types:
            doc_types.append(code)

    return {
        "models": models,
        "employees": employees,
        "error_codes": error_codes,
        "departments": departments,
        "projects": projects,
        "levels": levels,
        "doc_types": doc_types,
    }


def extract_filters(text: str) -> dict:
    """合成为过滤层能直接吃的 dict（键名与 vector_store.build_where 对齐）。

    日期这里必须用 content_date_*，不能用 date_from/date_to：
    后两个在 build_where 里是「文档入库时间（indexed_ts）」的意思，
    而问题里的「2025年3月的报销单」指的是**内容时间**。混用会直接把
    「去年入库、内容是今年 3 月」的文档全过滤掉 —— 问一句就一条都召不回。
    """
    entities = extract_entities(text)
    dates = extract_dates(text)
    filters: dict = {}
    if dates.get("date_from"):
        filters["content_date_from"] = dates["date_from"]
    if dates.get("date_to"):
        filters["content_date_to"] = dates["date_to"]
    if dates.get("date_raw"):
        filters["content_date_raw"] = dates["date_raw"]
    if entities["doc_types"]:
        filters["doc_types"] = entities["doc_types"]
    if entities["departments"]:
        filters["departments"] = entities["departments"]
    if entities["projects"]:
        filters["projects"] = entities["projects"]
    if entities["levels"]:
        filters["max_level"] = entities["levels"][-1]
    if entities["models"]:
        filters["models"] = entities["models"]
    if entities["employees"]:
        filters["employees"] = entities["employees"]
    if entities["error_codes"]:
        filters["error_codes"] = entities["error_codes"]
    return filters


# ---------------------------------------------------------------- 子问题与意图

def detect_intent(text: str) -> dict:
    """判断问题类型。规则打分，命中越多越强；全不命中按 fact 处理。"""
    value = str(text or "").strip()
    if not value:
        return {"intent": "empty", "labels": [], "source": "rule"}

    scored: dict[str, list[str]] = {}
    for intent, words in _INTENT_WORDS.items():
        hits = [word for word in words if word in value]
        if hits:
            scored[intent] = hits

    if not scored:
        # 带问号、没有明显特征词的，按事实型处理（最常见也最安全）
        intent = "fact" if ("?" in value or "？" in value) else "lookup"
        return {"intent": intent, "labels": [], "source": "rule"}

    # 比较/计算类的判定优先级高于「是什么」这类通用词：
    # 「A 和 B 有什么区别，哪个便宜」应该按比较处理，而不是被「什么」带到 fact
    priority = {"compare": 3, "calc": 2.5, "procedure": 2, "summary": 1.5, "fact": 1}
    ranked = sorted(
        scored.items(),
        key=lambda item: (priority.get(item[0], 1) * len(item[1])),
        reverse=True,
    )
    intent, labels = ranked[0]
    return {"intent": intent, "labels": labels, "source": "rule"}


_CJK_ONLY = re.compile(r"[A-Za-z0-9\-_. ]+")


def _fragment_ok(part: str) -> bool:
    """判断一个碎片够不够格当子查询。

    太碎的片段（「工号 EMP0012 提交的」「那个呢」）不但召不回东西，
    还会因为是短查询而引入大量噪音，把真正相关的结果在 RRF 里挤下去。
    规则：去掉编号/字母后至少还有 3 个汉字，且不是以「的」收尾的残句。
    """
    text = str(part or "").strip()
    if not text:
        return False
    if text.endswith("的") or text.endswith("了"):
        return False
    return len(_CJK_ONLY.sub("", text)) >= 3


def split_subqueries(text: str, intent: str = "") -> list[str]:
    """把多意图问题拆成几条子查询。

    只在「确实有多个意图」时拆：拆得太碎会让每一路召回都缺上下文，
    RRF 融合后反而把正确答案挤下去。所以单句、短句一律不拆。
    """
    value = str(text or "").strip()
    if not value:
        return []

    parts = [part.strip(" ，,。.、") for part in _SPLIT_RE.split(value) if part and part.strip()]
    parts = [part for part in parts if len(part) >= 4 and _fragment_ok(part)]
    if len(parts) < 2:
        # 比较类即使只有一个逗号也值得拆：A 和 B 分开召回，命中率明显更高。
        # 先砍掉「的区别是什么」这一截，否则拆出来的是半句话。
        if intent == "compare":
            head = re.split(r"的?(?:区别|差异|异同|对比|比较|优缺点)", value)[0].strip()
            pieces = [
                _DETAIL_TRIM_RE.sub("", piece.strip(" 的、，,")).strip(" 的、，,")
                for piece in _COMPARE_SPLIT_RE.split(head)
                if piece and piece.strip(" 的、，,")
            ]
            pieces = [piece for piece in pieces if 2 <= len(piece) <= 24]
            if len(pieces) >= 2:
                # 补上「是什么」：单给一个名词去检索，向量会召回一大堆沾边的，
                # 而「X 是什么」正好对上文档里的定义型章节，命中率高得多
                return [f"{piece} 是什么" for piece in pieces][:QUERY_PLAN_MAX_SUBQUERIES]
        return []

    return parts[:QUERY_PLAN_MAX_SUBQUERIES]


# ---------------------------------------------------------------- 模型增强

_LLM_SYSTEM = (
    "你是检索查询分析器。读用户的问题，输出一个 JSON 对象，不要任何解释。字段：\n"
    "rewritten: 把问题改写成一句可独立检索的完整问句（补全指代、保留编号与时间）；\n"
    "subqueries: 字符串数组，若问题含多个意图就拆成独立子问题，否则给空数组；\n"
    "intent: fact / summary / compare / calc / procedure / lookup 之一；\n"
    "filters: 对象，可有 department（部门）、project（项目）、date_from / date_to"
    "（YYYY-MM-DD）、doc_type（pdf/word/sheet/ppt/image/email）、model（型号）、"
    "employee_id（工号）、error_code（错误码）、level（public/internal/secret）；"
    "没有的字段不要出现。\n"
    "只输出 JSON。"
)


def _llm_plan(question: str, history: list[dict] | None) -> dict | None:
    """一次小模型调用；任何异常返回 None，由规则结果兜底。"""
    from src import models

    turns = (history or [])[-4:]
    dialogue = "\n".join(
        f"{'用户' if item.get('role') == 'user' else '助手'}：{str(item.get('content') or '')[:200]}"
        for item in turns
        if item.get("content")
    )
    user = f"对话历史：\n{dialogue}\n\n用户最新问题：{question}\n\n输出 JSON。" if dialogue else f"用户问题：{question}\n\n输出 JSON。"

    token = models.use_task("query_rewrite")
    try:
        from src import langchain_llm

        text = langchain_llm.chat_text(
            [
                {"role": "system", "content": _LLM_SYSTEM},
                {"role": "user", "content": user},
            ],
            kind="query_rewrite",
            timeout=8.0,
            retries=0,
            temperature=0.0,
            max_tokens=260,
        )
    except Exception:
        return None
    finally:
        models.reset_task(token)

    raw = str(text or "").strip()
    if not raw:
        return None
    # 模型偶尔会套 ```json 围栏或加前缀，截取第一个大括号到最后一个
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(raw[start:end + 1])
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _merge_llm_filters(base: dict, extra: dict) -> dict:
    """模型给的过滤条件只补规则没抽到的，不覆盖规则结果。

    规则抽出来的是「原文里明确写了」的，模型可能凭上下文猜，
    两者冲突时以原文为准更安全。
    """
    merged = dict(base or {})
    if not isinstance(extra, dict):
        return merged

    mapping = {
        "department": "departments",
        "project": "projects",
        "doc_type": "doc_types",
    }
    for src_key, dst_key in mapping.items():
        value = extra.get(src_key)
        if not value or merged.get(dst_key):
            continue
        merged[dst_key] = [str(value)] if isinstance(value, str) else [str(v) for v in value]

    # 模型给的日期同样是「问题里说的时间」，落 content_date_*，
# 绝不能写进 date_from/date_to —— 那两个是入库时间（indexed_ts）语义
    if extra.get("date_from") and not merged.get("content_date_from"):
        merged["content_date_from"] = str(extra["date_from"])
    if extra.get("date_to") and not merged.get("content_date_to"):
        merged["content_date_to"] = str(extra["date_to"])
    if extra.get("model") and not merged.get("models"):
        merged["models"] = [str(extra["model"])]
    if extra.get("employee_id") and not merged.get("employees"):
        merged["employees"] = [str(extra["employee_id"])]
    if extra.get("error_code") and not merged.get("error_codes"):
        merged["error_codes"] = [str(extra["error_code"])]
    if extra.get("level") and not merged.get("max_level"):
        level = _LEVEL_WORDS.get(str(extra["level"]), str(extra["level"]))
        if level in ("public", "internal", "secret", "confidential"):
            merged["max_level"] = level
    return merged


# ---------------------------------------------------------------- 对外入口

def _dedupe(items: list[str]) -> list[str]:
    seen: list[str] = []
    for item in items:
        text = str(item or "").strip()
        if text and text not in seen:
            seen.append(text)
    return seen


def build_plan(
    question: str,
    history: list[dict] | None = None,
    *,
    use_llm: bool | None = None,
    rewritten: str | None = None,
) -> dict:
    """产出完整检索计划。

    rewritten 由上层传入（rag.prepare_answer 已经调用过 query_rewrite.build_query），
    避免同一句话被改写两次、多花一次模型调用。
    """
    started = time.perf_counter()
    original = str(question or "").strip()
    if not original:
        return {
            "question": "",
            "rewritten": "",
            "normalized": "",
            "queries": [],
            "filters": {},
            "intent": "empty",
            "intent_labels": [],
            "entities": {},
            "aliases": [],
            "source": "rule",
            "ms": 0.0,
        }

    base_query = str(rewritten or original).strip()
    normalized, aliases = normalize_terms(base_query)
    intent = detect_intent(normalized)
    entities = extract_entities(normalized)
    filters = extract_filters(normalized)
    subqueries = split_subqueries(normalized, intent["intent"])

    source = "rule"
    # 什么时候值得多花一次模型调用：多意图 / 比较 / 计算 / 汇总，
    # 或者句子里有指示代词却没抽出像样的条件。简单事实查询直接走规则。
    complex_enough = (
        len(subqueries) >= 2
        or intent["intent"] in {"compare", "calc", "summary"}
        or (len(normalized) >= 40 and not filters)
    )
    if use_llm is None:
        use_llm = ENABLE_QUERY_PLAN and complex_enough

    if use_llm:
        data = _llm_plan(original, history)
        if data:
            source = "llm+rule"
            rewritten_llm = str(data.get("rewritten") or "").strip()
            if rewritten_llm and len(rewritten_llm) >= 2:
                # 模型改写过的句子也要再过一遍术语标准化
                normalized, more = normalize_terms(rewritten_llm)
                aliases = _dedupe([*(a["from"] for a in aliases), *(a["from"] for a in more)])
            llm_intent = str(data.get("intent") or "").strip().lower()
            # 规则已经靠明确特征词判出类型时以规则为准：
            # 模型很容易把「多少钱」判成 lookup，但这明明是计算/取值类问题
            if (
                llm_intent in {"fact", "summary", "compare", "calc", "procedure", "lookup"}
                and not intent.get("labels")
            ):
                intent = {**intent, "intent": llm_intent, "source": "llm+rule"}
            llm_sub = data.get("subqueries")
            if isinstance(llm_sub, list):
                extra = [str(x).strip() for x in llm_sub if str(x).strip()]
                if extra:
                    subqueries = _dedupe([*subqueries, *extra])[:QUERY_PLAN_MAX_SUBQUERIES]
            filters = _merge_llm_filters(filters, data.get("filters") or {})

    # 主查询 + 子查询去重。
    # 这里不再做「子查询是主查询子串就删掉」的过滤 —— 比较类拆出来的
    # 「RAG 是什么」天然就是主查询的一部分，删掉就等于没拆。
    queries = _dedupe([normalized, *subqueries])

    return {
        "question": original,
        "rewritten": base_query,
        "normalized": normalized,
        "queries": queries or [normalized],
        "filters": filters,
        "intent": intent["intent"],
        "intent_labels": intent.get("labels") or [],
        "entities": entities,
        "aliases": aliases,
        "source": source,
        "ms": round((time.perf_counter() - started) * 1000, 1),
    }


def describe_filters(filters: dict | None) -> list[str]:
    """把过滤条件翻成人话，给界面提示「这次按什么条件查的」。"""
    labels = {
        "date_from": "入库起始日期",
        "date_to": "入库截止日期",
        "content_date_from": "内容日期从",
        "content_date_to": "内容日期到",
        "content_date_raw": "时间说法",
        "doc_types": "文档类型",
        "departments": "部门",
        "projects": "项目",
        "max_level": "密级上限",
        "models": "型号",
        "employees": "工号",
        "error_codes": "错误码",
        "doc_status": "文档状态",
    }
    out: list[str] = []
    for key, value in (filters or {}).items():
        if not value:
            continue
        name = labels.get(key)
        if not name:
            continue
        if isinstance(value, (list, tuple)):
            out.append(f"{name}：{'、'.join(str(v) for v in value)}")
        else:
            out.append(f"{name}：{value}")
    return out


def now_stamp() -> str:
    """统一的时间戳格式，日志与响应里都用它，避免各写各的。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")