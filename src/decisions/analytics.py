"""数据分析与报告生成：把「表格」或「证据里的数字」变成可复现的统计结论。

一条原则贯穿全文件：**统计自己算，模型只负责说人话**。
数字、均值、占比、环比都必须是代码算出来的，模型只做叙述。
这样即使模型抽风，报告里的数字也不会错——而报告里最容易出事的就是数字。

因此这里的函数全部是纯函数（输入文本/表，输出结构），
不依赖 LLM、不依赖网络，测试可以直接断言具体数值。
"""

from __future__ import annotations

import csv
import io
import re
import statistics
from datetime import date
from pathlib import Path

# 数值 + 可选单位。故意不匹配「第3章」这类序号，
# 长单位写在前面（万元 先于 万、个月 先于 月），否则正则先吃短的。
_UNIT = (
    "万元|亿元|千元|个月|公里|小时|分钟|万|亿|元|%|％|个|台|件|人|天|次|"
    "年|月|日|岁|倍|吨|米|秒|分"
)
_NUM_RE = re.compile(
    r"(?<![\d.])([-+]?\d[\d,]*(?:\.\d+)?)\s*(" + _UNIT + r")?"
)
_CLAIM_RE = re.compile(
    r"([\u4e00-\u9fa5A-Za-z][\u4e00-\u9fa5A-Za-z0-9（）()·\-/]{1,14})"
    r"\s*(?:为|是|=|：|:|达到|约为|约)\s*"
    r"([-+]?\d[\d,]*(?:\.\d+)?)\s*(" + _UNIT + r")?"
)
# 中文文档里更常见的是「属性 + 数值 + 单位」直接相连：整机保修 3 年、价格 3999 元。
# 必须要求单位，否则「第 3 章」「共 5 条」这类也算进来。
_CLAIM_BARE_RE = re.compile(
    r"([\u4e00-\u9fa5]{2,12})\s*(\d[\d,]*(?:\.\d+)?)\s*"
    r"(万元|亿元|千元|个月|公里|小时|分钟|万|亿|元|%|％|个|台|件|人|天|次|年|月|日|倍|吨|米|秒)"
)
_SENTENCE_RE = re.compile(r"[^。！？\n；;]+")
_DATE_HEAD_RE = re.compile(
    r"^(年|月|日|日期|时间|季度|周|date|month|year|period|时间戳)", re.I
)

_NUMERIC_HEAD_HINT = (
    "数", "量", "额", "额", "价", "率", "占比", "金额", "收入", "成本", "人数",
    "次数", "count", "amount", "value", "qty", "price", "rate", "total", "num",
)

_UNIT_SCALE = {"万": 1e4, "万元": 1e4, "亿": 1e8, "亿元": 1e8, "千元": 1e3}
_CHANGE_UP = ("增长", "上升", "提高", "增加", "提升", "扩大", "高于")
_CHANGE_DOWN = ("下降", "降低", "减少", "下滑", "缩小", "低于", "亏损")


# ---------------------------- 基础统计 ----------------------------


def parse_number(text) -> float | None:
    """把「1,234.5 万元」这类文本转成数值（按单位换算到元）。

    只认单个数字：一段话里有多个数字时返回 None，
    否则「3 年 48 小时」会被误读成 48，统计就离谱了。
    """
    if isinstance(text, (int, float)):
        return float(text)
    raw = str(text or "").strip()
    if not raw:
        return None
    matches = _NUM_RE.findall(raw)
    if len(matches) != 1:
        return None
    number, unit = matches[0][0], matches[0][1]
    try:
        value = float(number.replace(",", ""))
    except ValueError:
        return None
    return value * _UNIT_SCALE.get(unit, 1.0)


def extract_numbers(text: str) -> list[float]:
    """从一句话里取「像业务数据」的数字。

    带单位的、带小数的才算；纯整数且像年份（1900~2100）的丢掉。
    这样「2024 年」「400-800-1234」这类噪声不会把均值带偏，
    而「保修 3 年」「毛利率 32.5%」能留下。
    """
    values: list[float] = []
    for match in _NUM_RE.finditer(str(text or "")):
        raw, unit = match.group(1), match.group(2) or ""
        try:
            value = float(raw.replace(",", ""))
        except ValueError:
            continue
        if unit in _UNIT_SCALE:
            value *= _UNIT_SCALE[unit]
        elif not unit and "." not in raw:
            continue
        if unit in {"年", ""} and 1900 <= value <= 2100 and "." not in raw:
            continue
        values.append(value)
    return values


def stats(values: list[float]) -> dict:
    """描述性统计。空列表返回全 0，调用方不用到处判空。"""
    clean = [float(v) for v in values if v is not None]
    if not clean:
        return {
            "count": 0, "sum": 0.0, "mean": 0.0, "median": 0.0,
            "min": 0.0, "max": 0.0, "std": 0.0, "p25": 0.0, "p75": 0.0,
        }
    ordered = sorted(clean)
    return {
        "count": len(clean),
        "sum": round(sum(clean), 4),
        "mean": round(statistics.fmean(clean), 4),
        "median": round(statistics.median(clean), 4),
        "min": round(ordered[0], 4),
        "max": round(ordered[-1], 4),
        "std": round(statistics.pstdev(clean), 4) if len(clean) > 1 else 0.0,
        "p25": round(_quantile(ordered, 0.25), 4),
        "p75": round(_quantile(ordered, 0.75), 4),
    }


def _quantile(ordered: list[float], q: float) -> float:
    if not ordered:
        return 0.0
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * q
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def growth(previous: float, current: float) -> float | None:
    """环比 / 同比增幅。基数为 0 时无意义，返回 None 而不是 inf。"""
    if not previous:
        return None
    return round((current - previous) / abs(previous) * 100, 2)


# ---------------------------- 数据集 ----------------------------


def load_dataset(path: str | Path, sheet: str = "", limit: int = 5000) -> dict:
    """读 CSV / XLSX 成 {columns, rows}。不引 pandas：这个量级 stdlib 足够。"""
    file_path = Path(path)
    if not file_path.exists():
        raise FileNotFoundError(f"找不到数据文件：{file_path.name}")
    suffix = file_path.suffix.lower()
    if suffix in {".xlsx", ".xlsm"}:
        rows = _read_xlsx(file_path, sheet=sheet, limit=limit)
    elif suffix in {".csv", ".tsv", ".txt"}:
        rows = _read_csv(file_path, delimiter="\t" if suffix == ".tsv" else ",", limit=limit)
    else:
        raise ValueError(f"不支持的数据格式 {suffix}，请用 CSV / XLSX。")

    columns = list(rows[0].keys()) if rows else []
    typed = []
    for name in columns:
        values = [row.get(name, "") for row in rows]
        numeric = sum(1 for v in values if parse_number(v) is not None)
        typed.append(
            {
                "name": name,
                "type": "number" if values and numeric >= max(1, len(values) * 0.6) else "text",
                "filled": sum(1 for v in values if str(v).strip()),
            }
        )
    return {
        "path": str(file_path),
        "name": file_path.name,
        "rows": rows,
        "columns": typed,
        "row_count": len(rows),
        "truncated": len(rows) >= limit,
    }


def _read_csv(path: Path, delimiter: str = ",", limit: int = 5000) -> list[dict]:
    last_error: Exception | None = None
    for encoding in ("utf-8-sig", "gbk", "utf-8"):
        try:
            text = path.read_text(encoding=encoding, errors="strict")
            break
        except (UnicodeDecodeError, OSError) as exc:
            last_error = exc
    else:
        raise ValueError(f"无法识别 CSV 编码：{last_error}")

    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    rows = []
    for index, row in enumerate(reader):
        if index >= limit:
            break
        rows.append({(key or "").strip(): (value or "").strip() for key, value in row.items()})
    return rows


def _read_xlsx(path: Path, sheet: str = "", limit: int = 5000) -> list[dict]:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover - 依赖缺失时才走到
        raise ValueError("读取 XLSX 需要 openpyxl，请先安装。") from exc

    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        worksheet = workbook[sheet] if sheet and sheet in workbook.sheetnames else workbook.worksheets[0]
        header: list[str] = []
        rows: list[dict] = []
        for index, row in enumerate(worksheet.iter_rows(values_only=True)):
            if index == 0:
                header = [str(cell).strip() if cell is not None else f"列{i + 1}" for i, cell in enumerate(row)]
                continue
            if len(rows) >= limit:
                break
            if all(cell in (None, "") for cell in row):
                continue
            rows.append(
                {
                    header[i] if i < len(header) else f"列{i + 1}": ("" if cell is None else str(cell).strip())
                    for i, cell in enumerate(row)
                }
            )
        return rows
    finally:
        workbook.close()


def numeric_columns(dataset: dict) -> list[str]:
    return [col["name"] for col in dataset.get("columns") or [] if col["type"] == "number"]


def date_columns(dataset: dict) -> list[str]:
    names = []
    for col in dataset.get("columns") or []:
        name = str(col.get("name") or "")
        if _DATE_HEAD_RE.match(name) or re.search(r"(年|季度|月份)$", name):
            names.append(name)
    return names


# ---------------------------- 表格分析 ----------------------------


def analyze_table(
    dataset: dict,
    value_column: str = "",
    group_by: str = "",
    top: int = 8,
) -> dict:
    """表格分析：每列统计 + 分组聚合 + 趋势 + 异常值。

    默认取第一个数值列；没有分组列时按「占比 Top N」输出排名。
    """
    rows = dataset.get("rows") or []
    numeric = numeric_columns(dataset)
    value_column = value_column or (numeric[0] if numeric else "")
    dates = date_columns(dataset)
    result: dict = {
        "name": dataset.get("name") or "",
        "row_count": len(rows),
        "value_column": value_column,
        "group_by": group_by,
        "columns": [col["name"] for col in dataset.get("columns") or []],
        "numeric_columns": numeric,
        "date_columns": dates,
        "column_stats": {},
        "groups": [],
        "trend": [],
        "outliers": [],
        "missing": {},
        "findings": [],
        "tables": [],
    }
    if not numeric:
        result["findings"].append("表里没有可识别的数值列，只能做基数统计。")
        result["missing"] = {
            col["name"]: len(rows) - int(col.get("filled") or 0)
            for col in dataset.get("columns") or []
        }
        return result

    for name in numeric:
        values = [parse_number(row.get(name)) for row in rows]
        result["column_stats"][name] = stats([v for v in values if v is not None])

    result["missing"] = {
        col["name"]: len(rows) - int(col.get("filled") or 0)
        for col in dataset.get("columns") or []
        if (len(rows) - int(col.get("filled") or 0)) > 0
    }

    values = [parse_number(row.get(value_column)) for row in rows]
    pairs = [
        (row, value)
        for row, value in zip(rows, values)
        if value is not None
    ]

    # 分组聚合：有指定列就用它，否则用第一个文本列（地区/部门/渠道这类最常见）
    group_column = group_by
    if not group_column:
        for col in dataset.get("columns") or []:
            if col["type"] == "text" and col["name"] not in dates:
                group_column = col["name"]
                break
    if group_column:
        buckets: dict[str, list[float]] = {}
        for row, value in pairs:
            key = str(row.get(group_column) or "（空）").strip() or "（空）"
            buckets.setdefault(key, []).append(value)
        total = sum(sum(items) for items in buckets.values())
        groups = [
            {
                "key": key,
                "count": len(items),
                "sum": round(sum(items), 2),
                "mean": round(statistics.fmean(items), 2),
                "share": round(sum(items) / total * 100, 2) if total else 0.0,
            }
            for key, items in buckets.items()
        ]
        groups.sort(key=lambda item: item["sum"], reverse=True)
        result["groups"] = groups[:top]
        result["group_by"] = group_column
        result["tables"].append(
            {
                "title": f"按「{group_column}」汇总「{value_column}」",
                "columns": [group_column, "条数", value_column, "占比%"],
                "rows": [
                    [item["key"], item["count"], item["sum"], item["share"]]
                    for item in groups[:top]
                ],
            }
        )
        if groups:
            head = groups[0]
            result["findings"].append(
                f"「{head['key']}」的{value_column}合计 {head['sum']}，占比 {head['share']}%（最高）"
            )
            if len(groups) > 1:
                tail = groups[-1]
                result["findings"].append(
                    f"最低的是「{tail['key']}」，合计 {tail['sum']}，占比 {tail['share']}%"
                )

    # 趋势：先按日期聚合同一天的多个分组（否则同一天会有好几行并列），
    # 再取首尾对比。比拟合回归更稳，也更好解释。
    if dates:
        date_key = dates[0]
        buckets: dict[str, float] = {}
        for row, value in pairs:
            label = str(row.get(date_key) or "").strip()
            if not label:
                continue
            buckets[label] = buckets.get(label, 0.0) + value
        series = sorted(buckets.items())
        if len(series) >= 2:
            result["trend"] = [
                {"label": label, "value": round(value, 2)} for label, value in series[:40]
            ]
            rate = growth(series[0][1], series[-1][1])
            result["findings"].append(
                f"从 {series[0][0]} 到 {series[-1][0]}，{value_column}由 "
                f"{round(series[0][1], 2)} 变为 {round(series[-1][1], 2)}"
                + (f"（变化 {rate}%）" if rate is not None else "")
            )

    # 异常值：均值 ±2σ 之外，且偏离均值 30% 以上才报，避免正态数据处处异常
    column_stats = result["column_stats"].get(value_column) or {}
    mean, std = column_stats.get("mean", 0.0), column_stats.get("std", 0.0)
    if std > 0:
        outliers = []
        for row, value in pairs:
            if abs(value - mean) > 2 * std and abs(value - mean) > abs(mean) * 0.3:
                label = str(row.get(group_column or (dates[0] if dates else "")) or "")
                outliers.append({"label": label or "—", "value": round(value, 2)})
        outliers.sort(key=lambda item: abs(item["value"] - mean), reverse=True)
        result["outliers"] = outliers[:5]
        if result["outliers"]:
            result["findings"].append(
                f"发现 {len(outliers)} 个明显偏离均值的记录，最大偏离为 "
                f"{result['outliers'][0]['label']}（{result['outliers'][0]['value']}）"
            )

    stats_table = {
        "title": f"「{value_column}」分布",
        "columns": ["指标", "值"],
        "rows": [
            ["样本数", column_stats.get("count", 0)],
            ["合计", column_stats.get("sum", 0)],
            ["均值", column_stats.get("mean", 0)],
            ["中位数", column_stats.get("median", 0)],
            ["最小", column_stats.get("min", 0)],
            ["最大", column_stats.get("max", 0)],
            ["标准差", column_stats.get("std", 0)],
        ],
    }
    result["tables"].insert(0, stats_table)
    return result


# ---------------------------- 证据里的数字 ----------------------------


def extract_claims(text: str, source: str = "") -> list[dict]:
    """从证据文本里抠「属性 = 数值 + 单位」。这是跨文档比大小的基础。"""
    claims: list[dict] = []
    seen: set[tuple] = set()

    def _push(attr: str, number: str, unit: str, raw: str) -> None:
        attr = re.sub(r"^[^\u4e00-\u9fa5A-Za-z]+", "", str(attr or "")).strip("（）()·- ")
        if len(attr) < 2:
            return
        try:
            value = float(str(number).replace(",", ""))
        except ValueError:
            return
        unit = unit or ""
        key = (attr, value, unit)
        if key in seen:
            return
        seen.add(key)
        claims.append(
            {
                "attribute": attr,
                "value": value,
                "unit": unit,
                "scale": _UNIT_SCALE.get(unit, 1.0),
                "source": source,
                "raw": raw[:60],
            }
        )

    body = str(text or "")
    for match in _CLAIM_RE.finditer(body):
        _push(match.group(1), match.group(2), match.group(3) or "", match.group(0))
    for match in _CLAIM_BARE_RE.finditer(body):
        _push(match.group(1), match.group(2), match.group(3), match.group(0))
    return claims


def analyze_evidence(sources: list[dict] | str, limit: int = 40) -> dict:
    """对检索证据做数字层面的整理：谁大谁小、哪些说法互相冲突。

    sources 可以是 ToolContext 那种 {source, text, snippet}，也可以直接一段文本。
    """
    if isinstance(sources, str):
        items = [{"source": "文本", "text": sources}]
    else:
        items = list(sources or [])

    claims: list[dict] = []
    sentences: list[dict] = []
    for item in items:
        label = str(item.get("source") or item.get("doc") or "")
        text = str(item.get("text") or item.get("snippet") or "")
        if not text:
            continue
        claims.extend(extract_claims(text, label))
        for sentence in _SENTENCE_RE.findall(text):
            sentence = sentence.strip()
            if len(sentence) < 8:
                continue
            if any(word in sentence for word in (*_CHANGE_UP, *_CHANGE_DOWN)) or _NUM_RE.search(sentence):
                sentences.append({"text": sentence[:160], "source": label})

    # 同名属性按单位归并，值不唯一即为冲突
    groups: dict[tuple[str, str], list[dict]] = {}
    for claim in claims:
        groups.setdefault((claim["attribute"], claim["unit"]), []).append(claim)

    comparisons = []
    conflicts = []
    for (attribute, unit), rows in groups.items():
        values = {row["value"] for row in rows}
        entry = {
            "attribute": attribute,
            "unit": unit,
            "values": sorted(values),
            "sources": sorted({row["source"] for row in rows if row["source"]}),
            "raw": rows[0]["raw"],
        }
        comparisons.append(entry)
        if len(values) > 1:
            conflicts.append(entry)
    comparisons.sort(key=lambda item: len(item["sources"]), reverse=True)

    numbers = []
    for item in items:
        numbers.extend(extract_numbers(str(item.get("text") or item.get("snippet") or "")))

    findings = []
    if comparisons:
        findings.append(f"证据中出现 {len(comparisons)} 组带数值的口径，覆盖 {len(items)} 个片段")
    if conflicts:
        findings.append(f"其中 {len(conflicts)} 组在不同文档里取值不一致，需要人工确认口径")
    if numbers:
        units = sorted({claim["unit"] for claim in claims if claim["unit"]})
        findings.append(
            f"共识别 {len(numbers)} 处数值"
            + (f"，涉及 {'、'.join(units[:5])} 等单位" if units else "，多数没有单位")
            + ("；不同单位不能直接比较，需先统一口径" if len(units) > 1 else "")
        )
    if not findings:
        findings.append("证据里没有可提取的数值，只能做定性分析")

    ups = [s for s in sentences if any(w in s["text"] for w in _CHANGE_UP)]
    downs = [s for s in sentences if any(w in s["text"] for w in _CHANGE_DOWN)]

    return {
        "claims": claims[:limit],
        "comparisons": comparisons[:limit],
        "conflicts": conflicts[:limit],
        "sentences": sentences[:limit],
        "ups": ups[:5],
        "downs": downs[:5],
        "numbers": stats(numbers),
        "findings": findings,
        "tables": [
            {
                "title": "证据中的数值口径",
                "columns": ["属性", "取值", "单位", "出现文档"],
                "rows": [
                    [
                        item["attribute"],
                        "、".join(str(v) for v in item["values"][:4]),
                        item["unit"],
                        "、".join(s.split("/")[-1] for s in item["sources"][:2]),
                    ]
                    for item in comparisons[:10]
                ],
            }
        ]
        if comparisons
        else [],
    }


# ---------------------------- 报告 ----------------------------


def report_markdown(analysis: dict, title: str = "", narrative: str = "") -> str:
    """把分析结构渲染成 Markdown 报告。narrative 由模型给，没有就只用事实。"""
    lines: list[str] = []
    head = title or (analysis.get("name") and f"《{analysis['name']}》数据分析") or "数据分析"
    lines.append(f"# {head}")
    lines.append("")

    meta = []
    if analysis.get("row_count"):
        meta.append(f"样本 {analysis['row_count']} 行")
    if analysis.get("value_column"):
        meta.append(f"主指标「{analysis['value_column']}」")
    if analysis.get("group_by"):
        meta.append(f"分组「{analysis['group_by']}」")
    if meta:
        lines.append("> " + " · ".join(meta))
        lines.append("")

    if narrative:
        lines.append("## 结论")
        lines.append(narrative.strip())
        lines.append("")

    findings = analysis.get("findings") or []
    if findings:
        lines.append("## 关键发现")
        for index, item in enumerate(findings, start=1):
            lines.append(f"{index}. {item}")
        lines.append("")

    for table in analysis.get("tables") or []:
        columns = table.get("columns") or []
        rows = table.get("rows") or []
        if not columns:
            continue
        lines.append(f"## {table.get('title') or '明细'}")
        lines.append("")
        lines.append("| " + " | ".join(str(c) for c in columns) + " |")
        lines.append("| " + " | ".join("---" for _ in columns) + " |")
        for row in rows:
            lines.append("| " + " | ".join(_cell(value) for value in row) + " |")
        lines.append("")

    if analysis.get("conflicts"):
        lines.append("## 口径冲突")
        for item in analysis["conflicts"]:
            values = "、".join(f"{v}{item['unit']}" for v in item["values"])
            lines.append(f"- **{item['attribute']}**：{values}")
            if item.get("sources"):
                lines.append(f"  - 出处：{'、'.join(item['sources'][:4])}")
        lines.append("")

    if analysis.get("outliers"):
        lines.append("## 异常值")
        for item in analysis["outliers"]:
            lines.append(f"- {item['label']}：{item['value']}")
        lines.append("")

    lines.append("---")
    lines.append("*数字均由代码按原始数据计算；口径冲突与异常值需人工复核后再采用。*")
    return "\n".join(lines)


def _cell(value) -> str:
    from src.text_utils import md_cell

    return md_cell(value, 40)


def tables_markdown(tables: list[dict], limit: int = 3) -> str:
    """只渲染表格部分，供任务产出里附「算好的数」。"""
    lines: list[str] = []
    for table in (tables or [])[:limit]:
        columns = table.get("columns") or []
        rows = table.get("rows") or []
        if not columns or not rows:
            continue
        lines.append(f"**{table.get('title') or '明细'}**")
        lines.append("")
        lines.append("| " + " | ".join(str(c) for c in columns) + " |")
        lines.append("| " + " | ".join("---" for _ in columns) + " |")
        for row in rows:
            lines.append("| " + " | ".join(_cell(value) for value in row) + " |")
        lines.append("")
    return "\n".join(lines)


def save_report(markdown: str, name: str = "") -> dict:
    """把报告落成 data/exports 下的 .md 文件，界面可以直接给下载按钮。"""
    import re
    import time

    from src.config import EXPORT_DIR

    stem = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9_-]+", "-", str(name or "决策报告")).strip("-")
    if not stem:
        stem = "决策报告"
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    path = EXPORT_DIR / f"{stem}-{time.strftime('%Y%m%d-%H%M%S')}.md"
    path.write_text(str(markdown or ""), encoding="utf-8")
    return {
        "name": path.name,
        "path": str(path),
        "kind": "markdown",
        "size": path.stat().st_size,
    }


def chart_data(analysis: dict) -> dict:
    """给界面画图用的最小结构：分组柱图优先，其次趋势折线。"""
    if analysis.get("trend"):
        return {
            "kind": "line",
            "label": analysis.get("value_column") or "数值",
            "labels": [item["label"] for item in analysis["trend"]],
            "values": [item["value"] for item in analysis["trend"]],
        }
    if analysis.get("groups"):
        return {
            "kind": "bar",
            "label": analysis.get("value_column") or "数值",
            "labels": [item["key"] for item in analysis["groups"]],
            "values": [item["sum"] for item in analysis["groups"]],
        }
    return {"kind": "", "label": "", "labels": [], "values": []}


def today_text() -> str:
    return date.today().isoformat()
