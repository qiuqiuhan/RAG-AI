"""前沿 RAG 能力中心弹窗：GraphRAG / Agentic / 评估 / 多模态 / Swarm。"""

from __future__ import annotations

from src import access
import streamlit as st

from ..deps import (
    frontstore,
)
from ..components import (
    _ws_empty,
    _ws_stats,
    dialog_rerun,
)
from .knowledge import (
    render_nebula,
)

def _front_graph_panel(kb_id: str, kb_name: str) -> None:
    """图推理：种子实体 → 社区 → 多跳路径 → 跨文档结论。"""
    from src.frontier import graphrag

    st.caption(f"当前库：**{kb_name}** · 从实体图里找「没有写在同一段文字里」的关联")
    # 提问 + 参数 + 执行收进一张表单卡：三行控件散在白底上时，
    # 那个整行宽的蓝色按钮会把整页压成一个「大色块」。
    with st.container(key="ws_form"):
        question = st.text_input(
            "要推理的问题",
            value="保修政策和上门服务之间有什么关系",
            key="fr_graph_q",
        )
        col1, col2 = st.columns(2)
        with col1:
            hops = st.number_input("最大跳数", min_value=1, max_value=4, value=2, key="fr_graph_hops")
        with col2:
            limit = st.number_input("种子实体上限", min_value=1, max_value=10, value=5, key="fr_graph_limit")
        # 按内容定宽：之前 use_container_width 会在助手打开、中栏只有 447px 时
        # 把「开始图推理」压成「开始图…」。Streamlit 的按钮默认就是内容宽度。
        run = st.button("开始图推理", key="fr_graph_run", type="primary")
    if run:
        if not question.strip():
            st.warning("先写一个问题。")
        else:
            with st.spinner("正在沿实体图多跳推理…"):
                try:
                    st.session_state["fr_graph_result"] = graphrag.graph_query(
                        question.strip(), kb_id, hops=int(hops), limit=int(limit)
                    )
                except Exception as exc:
                    st.error(f"图推理失败：{type(exc).__name__}: {exc}")
    result = st.session_state.get("fr_graph_result")
    if not result:
        # 空态占位：说明跑完会得到什么，顺带把这张只有表单的页面撑住，
        # 不然卡片下面直接是一整屏白页。
        _ws_empty(
            "还没有图推理结果。填好问题后点「开始图推理」，会返回命中实体、实体社区、"
            "多跳关系路径和跨文档结论，每一条都带文档来源。"
        )
        return

    stats = result.get("stats") or {}
    _ws_stats([
        {"label": "实体", "value": stats.get("entities", 0)},
        {"label": "关系", "value": stats.get("relations", 0)},
        {"label": "社区", "value": stats.get("communities", 0)},
        {"label": "路径", "value": stats.get("paths", 0)},
    ])

    if result.get("seeds"):
        st.markdown("**命中的实体**  \n" + "、".join(f"`{item}`" for item in result["seeds"]))
    if result.get("communities"):
        st.markdown("**实体社区**")
        for item in result["communities"][:5]:
            st.caption(
                f"{item['label']} · {item['size']} 个实体 · 跨 {len(item['documents'])} 份文档"
            )
    paths = result.get("paths") or []
    if paths:
        st.markdown("**多跳关系路径**")
        st.dataframe(
            [
                {
                    "跳数": item["hops"],
                    "路径": item.get("text") or "",
                    "文档数": len(item.get("documents") or []),
                    "可信度": item.get("confidence"),
                }
                for item in paths[:12]
            ],
            use_container_width=True,
            hide_index=True,
        )
        subgraph = result.get("subgraph") or {}
        if subgraph.get("entities"):
            try:
                render_nebula(
                    subgraph["entities"], subgraph["relations"], kb_name, height=480
                )
            except Exception:
                pass
    st.markdown("**跨文档推理结论**")
    st.markdown(result.get("reasoning", {}).get("text") or "无结论")

def _front_agentic_panel(kb_id: str, kb_names: dict[str, str]) -> None:
    """展示自主检索的每一步决策：查不查、查哪、重不重、调什么、何时停。"""
    from src.frontier import agentic

    ids = list(kb_names)
    if not ids:
        st.warning("当前没有可见的知识库。")
        return
    question = st.text_input("问题", value="SC-55 的整机保修期是多久", key="fr_ag_q")
    chosen = st.multiselect(
        "参与的知识库",
        ids,
        default=[kb_id] if kb_id in ids else ids[:1],
        format_func=lambda value: kb_names.get(value, value),
        key="fr_ag_kbs",
    )
    # 和 GraphRAG 面板同一套动作行：按钮按内容定宽，不拉成整条蓝色横杠
    if st.button("自主检索", key="fr_ag_run", type="primary"):
        if not question.strip():
            st.warning("先写一个问题。")
        else:
            with st.spinner("正在判断是否需要检索并多轮取证…"):
                try:
                    st.session_state["fr_ag_result"] = agentic.execute(question.strip(), chosen)
                except Exception as exc:
                    st.error(f"自主检索失败：{type(exc).__name__}: {exc}")
    result = st.session_state.get("fr_ag_result")
    if not result:
        _ws_empty(
            "还没有检索记录。点「自主检索」后会逐行列出每一步决策：查不查、查哪个库、"
            "要不要重写问题、调不调工具、什么时候停。"
        )
        return
    decision = result.get("decision") or {}
    st.caption(
        f"策略 **{decision.get('strategy')}** · 停止原因 **{result.get('stop')}** · "
        f"共 {len(result.get('hits') or [])} 条证据 · {result.get('elapsed_ms')} ms"
    )
    st.markdown("**决策轨迹**")
    st.dataframe(
        [
            {
                "步骤": item.get("label"),
                "决定": str(item.get("decision") or ""),
                "依据": item.get("detail"),
                "耗时(ms)": item.get("ms"),
            }
            for item in decision.get("trace") or []
        ],
        use_container_width=True,
        hide_index=True,
    )
    if decision.get("tool", {}).get("needed"):
        tool = decision["tool"]
        if (result.get("tool_result") or {}).get("error"):
            st.info(f"工具 {tool['tool']}：{result['tool_result']['error']}")
        else:
            st.success(f"已调用工具：{tool['tool']}")
    hits = result.get("hits") or []
    if hits:
        st.markdown("**命中的证据**")
        for index, hit in enumerate(hits[:6], start=1):
            meta = hit.get("metadata") or {}
            st.caption(
                f"#{index} {meta.get('source') or hit.get('kb_id') or '未知来源'} · "
                f"{str(hit.get('text') or '')[:160]}"
            )

def _front_eval_panel(kb_id: str) -> None:
    """评估闭环：趋势 → 最近一次诊断 → 建议 → 补丁台账。"""
    from src.frontier import evaluation

    st.caption("自动出题 · 检索/答案/引用三层指标 · 诊断成可执行建议（不自动改生产配置）")
    trend = evaluation.trend(limit=12)
    if trend.get("points"):
        points = trend["points"]
        st.line_chart(
            {
                "综合分": [item.get("overall_score") or 0 for item in points],
                "召回": [
                    (item.get("recall") or 0) * 100 for item in points
                ],
            }
        )
        st.caption(f"最近一批：{points[-1].get('at')} · 综合分 {points[-1].get('overall_score')}")
    else:
        st.info("还没有评估记录。可以先跑一轮，或用示例数据体验诊断。")

    col1, col2 = st.columns(2)
    with col1:
        if st.button("运行一轮评估", key="fr_eval_run", use_container_width=True):
            with st.spinner("评估中（会真实调用检索与问答）…"):
                result = evaluation.evaluate(kb_id)
            if result.get("error"):
                st.error(result["error"])
            else:
                st.success(f"综合分 {result.get('overall_score')} · {result.get('samples')} 条样本")
                dialog_rerun()
    with col2:
        if st.button("自动出题", key="fr_eval_boot", use_container_width=True):
            with st.spinner("从真实片段生成题目…"):
                result = evaluation.bootstrap(kb_id, 10)
            if result.get("error"):
                st.error(result["error"])
            else:
                st.success(f"已生成题集：{result.get('path')}（需人工校对）")

    full_report = evaluation.latest_report()
    latest = (trend.get("latest") or {})
    demo = {
        "samples": 5,
        "summary": {
            "overall_score": latest.get("overall_score") or 61.5,
            "retrieval": {"recall@k": latest.get("recall") if latest.get("recall") is not None else 0.42,
                          "mrr": 0.55},
            "answer": {"citation_precision": latest.get("citation") if latest.get("citation") is not None else 0.38,
                       "faithfulness_score": 0.62, "refusal_accuracy": 0.9, "p95_ms": 1800},
        },
    }
    # 有真实评估就看真实的；没有才用示例数据演示诊断长什么样
    findings = evaluation.diagnose(full_report if full_report else demo)
    if not full_report:
        st.caption("下面是示例数据的诊断结果（还没有真实评估记录）。")
    st.markdown("**改进建议**")
    for item in findings.get("suggestions") or []:
        with st.expander(f"[{item['severity']}] {item['title']}", expanded=False):
            st.caption(item.get("detail") or "")
            st.code(item.get("config_hint") or "", language="text")
            if st.button("记录到补丁台账", key=f"fr_eval_patch_{item['id']}"):
                result = evaluation.apply_suggestion(item["id"])
                st.info(result.get("message") or result.get("error") or "")
    patches = evaluation.patches()
    if patches:
        st.caption(f"补丁台账：{len(patches)} 条（已记录，不会自动修改配置）")

def _front_media_panel() -> None:
    """多模态：能力状态 + 真解析上传文件。"""
    from src.frontier import multimodal

    caps = multimodal.capabilities()
    labels = {
        "text": "文本", "table": "表格", "image_vision": "图片视觉",
        "image_ocr": "图片 OCR", "chart": "图表特征", "audio_meta": "音频元数据",
        "audio_asr": "语音转写", "video_frames": "视频抽帧",
    }
    st.dataframe(
        [
            {"能力": labels.get(key, key), "状态": "可用" if value else "未就绪"}
            for key, value in caps.items()
            if key != "asr_configured"
        ],
        use_container_width=True,
        hide_index=True,
    )
    st.caption(
        "语音转写需显式设置 FRONTIER_ASR_MODEL 并安装 faster-whisper / whisper；"
        "没有视觉模型时图片只降级为元数据，不会假装识别成功。"
    )
    upload = st.file_uploader(
        "上传图片 / 表格 / 音频 / 视频 / 文档",
        type=sorted(
            multimodal.IMAGE_SUFFIXES | multimodal.SHEET_SUFFIXES
            | multimodal.AUDIO_SUFFIXES | multimodal.VIDEO_SUFFIXES
            | multimodal.DOC_SUFFIXES
        ),
        key="fr_media_upload",
    )
    if upload is not None and st.button("解析成检索块", key="fr_media_run", use_container_width=True):
        with st.spinner("解析中…"):
            try:
                st.session_state["fr_media_result"] = multimodal.parse(upload.name, upload.getvalue())
            except Exception as exc:
                st.error(f"解析失败：{type(exc).__name__}: {exc}")
    result = st.session_state.get("fr_media_result")
    if not result:
        return
    if result.get("error"):
        st.error(result["error"])
        return
    st.success(
        f"模态 **{result.get('modality')}** · {result.get('block_count')} 个文本块 · "
        f"{result.get('elapsed_ms')} ms"
    )
    if result.get("note"):
        st.caption(result["note"])
    st.json(result.get("meta") or {})
    st.markdown("**解析出的文本块**")
    for index, block in enumerate(result.get("blocks") or [], start=1):
        st.caption(f"#{index} [{block.get('modality')}] {str(block.get('text') or '')[:240]}")

def _front_swarm_panel(kb_id: str, kb_name: str) -> None:
    """多智能体：消息时间线、正反证据、投票排名。"""
    from src.frontier import swarm

    st.caption(f"当前库：**{kb_name}** · 资料员 → 分析员 → 审核员 → 裁判，每个观点都挂证据编号")
    question = st.text_input("议题", value="整机保修 3 年是否适用于全部机型", key="fr_sw_q")
    mode = st.radio(
        "协作模式",
        ["debate", "vote", "pipeline"],
        horizontal=True,
        key="fr_sw_mode",
        format_func=lambda value: {"debate": "辩论裁决", "vote": "加权投票", "pipeline": "任务流水线"}[value],
    )
    candidates: list[str] = []
    if mode == "vote":
        raw = st.text_area("候选结论（每行一个）", value="整机保修 3 年\n仅限部分机型", key="fr_sw_cands")
        candidates = [line.strip() for line in raw.splitlines() if line.strip()]
    if st.button("开始协作", key="fr_sw_run", use_container_width=True):
        if not question.strip():
            st.warning("先写一个议题。")
        elif mode == "vote" and len(candidates) < 2:
            st.warning("投票至少需要两个候选结论。")
        else:
            with st.spinner("多个 Agent 正在取证、质疑与裁决…"):
                try:
                    st.session_state["fr_sw_result"] = swarm.run(
                        question.strip(), [kb_id], mode=mode, candidates=candidates
                    )
                except Exception as exc:
                    st.error(f"协作失败：{type(exc).__name__}: {exc}")
    result = st.session_state.get("fr_sw_result")
    if not result:
        return
    if result.get("error"):
        st.error(result["error"])
        return
    st.success(
        f"模式 **{result.get('mode')}** · "
        f"{result.get('verdict') or result.get('winner') or '完成'} · "
        f"{result.get('elapsed_ms')} ms"
    )
    st.markdown("**结论**")
    st.markdown(str(result.get("answer") or "")[:1800])
    if result.get("ranking"):
        st.dataframe(result["ranking"], use_container_width=True, hide_index=True)
    messages = result.get("messages") or []
    if messages:
        st.markdown("**Agent 消息时间线**")
        for item in messages:
            evidence = item.get("evidence_ids") or []
            label = f"#{item.get('round')} " if item.get("round") else ""
            st.caption(
                f"{label}**{item.get('from_name') or item.get('role')}** → {item.get('to', 'all')} "
                f"· 证据 {evidence}  \n{str(item.get('content') or '')[:500]}"
            )

@st.dialog("前沿 RAG 能力中心", width="large")
def frontier_hub_dialog(kb_id: str, kb_name: str) -> None:
    """五项前沿 RAG 能力的统一入口。"""
    from src.config import FRONTIER_ENABLED

    status = frontstore.status()
    st.caption(
        f"GraphRAG · Agentic RAG · 自动评估 · 多模态 · 多智能体 · "
        f"已保存 {status.get('runs', {}).get('runs', 0)} 次运行"
    )
    if not FRONTIER_ENABLED:
        st.warning("前沿 RAG 已关闭（FRONTIER_ENABLED=false），历史记录仍可查看。")
    visible = access.visible_kbs()
    names = {str(item.get("id")): str(item.get("name") or item.get("id")) for item in visible}
    tabs = st.tabs(["GraphRAG", "Agentic RAG", "自动评估", "多模态 RAG", "多智能体"])
    with tabs[0]:
        _front_graph_panel(kb_id, kb_name)
    with tabs[1]:
        _front_agentic_panel(kb_id, names)
    with tabs[2]:
        _front_eval_panel(kb_id)
    with tabs[3]:
        _front_media_panel()
    with tabs[4]:
        _front_swarm_panel(kb_id, kb_name)
