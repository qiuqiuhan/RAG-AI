"""知识库数据统计弹窗。"""

from __future__ import annotations

from src import auth
import html
import streamlit as st

from ..deps import (
    chatstore,
    statsmod,
)
from ..components import (
    _ws_lead,
    _ws_stats,
    human_size,
)

FILTER_LABEL = {
    "all": "全部", "pdf": "PDF", "word": "Word", "text": "文本",
    "sheet": "表格", "image": "图片",
}

def _stats_composition(data: dict) -> None:
    """统计页下半部分：类型分布 / 图谱规模 / 最大的文档 / 最近入库。

    上半回答「这个库多大、最近用得多不多」，这四块回答「里面装的是什么」。
    数据全部取 statsmod.kb_stats 已经算好的 types / knowledge，不额外扫盘。
    """
    know = data.get("knowledge") or {}
    graph = know.get("graph") or {}
    types = data.get("types") or {}

    total = sum(int(v) for v in types.values()) or 1
    rows = []
    for key, count in sorted(types.items(), key=lambda kv: -int(kv[1])):
        label = FILTER_LABEL.get(key, key)
        pct = round(int(count) / total * 100)
        rows.append(
            f'<div class="sp-bar"><span class="sp-bar-name">{html.escape(label)}</span>'
            f'<span class="sp-bar-track"><i style="width:{pct}%"></i></span>'
            f"<b>{count}</b></div>"
        )
    type_card = (
        '<div class="sp-card"><div class="sp-title">文档类型分布</div>'
        + ("".join(rows) or '<div class="sp-empty">还没有导入文档</div>')
        + "</div>"
    )

    def _num(value) -> int:
        if isinstance(value, (list, tuple, set, dict)):
            return len(value)
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    summaries = know.get("summaries") or {}
    summ_total = _num(summaries.get("documents")) or int(data.get("documents") or 0)
    summ_done = _num(summaries.get("summarized"))
    graph_card = (
        '<div class="sp-card"><div class="sp-title">知识图谱</div>'
        '<div class="sp-grid">'
        f'<div class="sp-kv"><span>实体</span><b>{_num(graph.get("entities"))}</b></div>'
        f'<div class="sp-kv"><span>关系</span><b>{_num(graph.get("relations"))}</b></div>'
        f'<div class="sp-kv"><span>已覆盖文档</span><b>{_num(graph.get("documents"))}</b></div>'
        f'<div class="sp-kv"><span>文档摘要</span><b>{summ_done}/{summ_total}</b></div>'
        "</div></div>"
    )

    largest = know.get("largest") or []
    large_card = (
        '<div class="sp-card"><div class="sp-title">最大的文档</div>'
        + (
            "".join(
                f'<div class="sp-row"><span class="sp-row-name" title="{html.escape(str(item.get("name") or ""))}">'
                f'{html.escape(str(item.get("name") or "未命名"))}</span>'
                f'<span class="sp-row-meta">{human_size(int(item.get("size_bytes") or 0))}</span></div>'
                for item in largest[:5]
            )
            or '<div class="sp-empty">暂无文档</div>'
        )
        + "</div>"
    )

    left, mid, right = st.columns(3, gap="small")
    with left:
        st.html(type_card)
    with mid:
        st.html(graph_card)
    with right:
        st.html(large_card)

@st.dialog("知识库统计", width="large")
def kb_stats_dialog(kb_id: str, kb_name: str) -> None:
    """内容规模 + 使用情况：文档 / 切片 / 存储 / 每日提问 / 检索成功率 / 费用。"""
    data = statsmod.kb_stats(kb_id, days=7)
    usage = data["usage"]

    _ws_lead(kb_name, "内容规模与最近 7 天的使用情况")
    _ws_stats([
        {"label": "文档总数", "value": data["documents"],
         "note": f"待重建 {data['stale']} 份" if data["stale"] else "索引均为最新",
         "tone": "warn" if data["stale"] else "ok"},
        {"label": "切片总数", "value": data["chunks"],
         "note": "已写入向量库" if data["chunks"] else "索引为空，问答前先重建",
         "tone": "" if data["chunks"] else "warn"},
        {"label": "原始文件", "value": human_size(data["storage_bytes"]),
         "note": "uploads 目录占用"},
        {"label": "向量索引", "value": human_size(data["vector_bytes"]),
         "note": "chroma 目录占用"},
    ])

    # 类型明细交给下面的「文档类型分布」卡片，这里不再重复一行英文 chips

    # 近 7 天用量：和 web/ 前端同一套视觉 —— 一条 spark 柱状（按 token 量
    # 归一化到 46px）+ 四行指标。原来这里是四张独立卡片加一个原生
    # st.bar_chart，卡片占满一整行但只有四个数字，图又只在「有提问」时
    # 才出现；合成一张卡之后，没数据的日子也能看到 7 根基线。
    daily = usage.get("daily") or {}
    ordered_days = sorted(daily.items())[-7:]
    peak = max([1] + [int((item or {}).get("tokens") or 0) for _, item in ordered_days])
    bars = []
    for day, item in ordered_days:
        tokens = int((item or {}).get("tokens") or 0)
        height = max(3, round(tokens / peak * 46))
        bars.append(
            f'<div class="k7-col" title="{html.escape(day)} · {tokens} tokens">'
            f'<div class="k7-bar" style="height:{height}px"></div>'
            f"<span>{(day[8:] or day[-2:])}</span></div>"
        )
    if not bars:
        bars.append('<div class="k7-empty">最近 7 天还没有使用记录</div>')
    rate = usage["retrieval_success_rate"]
    st.html(
        '<div class="k7-card">'
        '<div class="k7-title">近 7 天用量</div>'
        f'<div class="k7-spark">{"".join(bars)}</div>'
        '<div class="k7-rows">'
        f'<div class="k7-row"><span>问答次数</span><b>{usage["questions"]}</b></div>'
        f'<div class="k7-row"><span>Tokens</span><b>{usage["tokens"]:,}</b></div>'
        f'<div class="k7-row"><span>成本</span><b>¥{usage["cost"]:.4f}</b></div>'
        "<div class=\"k7-row\"><span>检索成功率</span><b>"
        f'{f"{rate * 100:.0f}%" if rate is not None else "—"}</b></div>'
        "</div></div>"
    )

    # ---- 页面下半部分：内容构成 ----
    # 上半是"这个库有多大、用得多不多"，下面是"里面是什么"：
    # 类型分布、图谱规模、最大的文档、最近入库。
    _stats_composition(data)

    chat_stat = chatstore.stats(auth.current_user().id)
    if chat_stat["conversations"]:
        st.caption(
            f"你的会话：{chat_stat['conversations']} 个对话 · "
            f"共 {chat_stat['messages']} 条消息（全部知识库）"
        )
