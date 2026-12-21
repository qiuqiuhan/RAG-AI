"""智能知识运营弹窗：缺口 / 冲突 / 过期 / 重复 / 质量 / 反馈 / 投放目录。"""

from __future__ import annotations

from src import auth, oplog
import html
import streamlit as st

from ..deps import (
    opsstore,
)
from ..components import (
    _ws_empty,
    _ws_stats,
    flash,
    human_size,
)

def _ops_badge(level: str) -> str:
    return {
        "high": "🔴 高",
        "medium": "🟠 中",
        "low": "🟡 低",
    }.get(level, level)

def _ops_overview(kb_id: str) -> None:
    report = opsstore.report(kb_id)
    counts = report["counts"]

    grade = str(report.get("grade") or "—")
    health = max(0.0, min(100.0, float(report.get("health") or 0)))
    # 健康度是这一页的总开关，单独做成一张横贯卡片：数字、进度、口径说明在一起，
    # 比「一个 metric + 一条裸进度条 + 一行 caption」更容易读懂。
    st.html(
        '<div class="ops-health">'
        '<div class="ops-health-head">'
        '<span class="ops-health-label">知识健康度</span>'
        f'<b class="ops-health-value">{health:.0f}</b>'
        f'<span class="ops-health-grade">等级 {html.escape(grade)}</span>'
        "</div>"
        f'<div class="ops-health-bar"><i style="width:{health:.1f}%"></i></div>'
        '<div class="ops-health-note">'
        "健康度 = 100 减去问题扣分：索引缺失与冲突最伤信任，缺口影响可用性，"
        "重复只是浪费存储和注意力。它不是精确指标，是「这一周该先干什么」的排序依据。"
        "</div></div>"
    )

    _ws_stats([
        {"label": "知识缺口", "value": counts["gaps"],
         "note": "按覆盖率与反馈排序" if counts["gaps"] else "未发现明显缺口",
         "tone": "warn" if counts["gaps"] else ""},
        {"label": "数值冲突", "value": counts["conflicts"],
         "note": f"其中高严重度 {counts['conflicts_high']} 处"},
        {"label": "过期 / 待复核", "value": counts["stale"],
         "note": f"建议优先处理 {counts['stale_high']} 份"},
        {"label": "重复文档", "value": counts["duplicate_documents"],
         "note": "内容哈希已拦住完全相同的文件"},
        {"label": "平均质量分", "value": counts["quality_average"],
         "note": "六个维度加权"},
        {"label": "差评率", "value": f"{counts['bad_rate']:.0%}",
         "note": "问答反馈中点的踩"},
        {"label": "待补问答", "value": counts["drafts"],
         "note": "用户提供了正确答案"},
        {"label": "文档总数", "value": counts["documents"],
         "note": "当前知识库"},
    ], cols=4)

    st.markdown("#### 建议动作")
    if not report["actions"]:
        _ws_empty("没有发现需要立即处理的问题，索引、冲突与缺口都在可控范围内。")
    else:
        st.caption("按影响排序：先修索引与冲突，再看缺口，重复与质量放在最后。")
        cards = []
        for index, action in enumerate(report["actions"], start=1):
            priority = int(action.get("priority") or 3)
            cards.append(
                '<div class="ops-action">'
                f'<span class="ops-pill p{min(3, max(1, priority))}">P{priority}</span>'
                '<div class="ops-action-body">'
                f'<div class="ops-action-title">{index}. {html.escape(str(action["title"]))}</div>'
                f'<div class="ops-action-detail">{html.escape(str(action["detail"]))}</div>'
                "</div></div>"
            )
        st.html('<div class="ops-actions">' + "".join(cards) + "</div>")

    foot1, foot2 = st.columns([3, 1], vertical_alignment="center")
    foot1.caption(f"数据生成于 {report['generated_at']} · 内容变更后会自动重算")
    if foot2.button("重新分析", key="ops_refresh"):
        opsstore.invalidate(kb_id)
        st.rerun()

def _ops_gaps(kb_id: str) -> None:
    result = opsstore.gap_analysis(kb_id)
    stats = result["stats"]
    if result.get("index_empty"):
        st.warning(result.get("message") or "向量索引为空，先重建索引再看缺口。")
        return
    st.caption(
        f"扫描了 {stats['scanned_questions']} 个问过的题目："
        f"{stats['gap_questions']} 个答得不好 · {stats['zero_hit']} 次检索 0 命中 · "
        f"{stats['bad_feedback']} 次点踩。缺口按「术语覆盖率 + 反馈信号」排序。"
    )
    if not result["gaps"]:
        st.success(
            "没有发现明显缺口。这个判断依赖真实提问记录：多问几句、"
            "或在问答里点几次踩，缺口的排序会更有意义。"
        )
        return

    for gap in result["gaps"]:
        title = f"{gap['topic']} · 覆盖率 {gap['coverage']:.0%} · 影响 {gap['asked']} 次提问"
        with st.expander(title, expanded=gap is result["gaps"][0]):
            st.progress(min(1.0, gap["severity"]))
            st.markdown(f"**典型问法**：{html.escape(gap['question'])}")
            if len(gap["variants"]) > 1:
                st.caption("其他问法：" + " ｜ ".join(gap["variants"][1:]))
            if gap.get("whole_missing"):
                st.caption("整句都没有在正文里出现过 —— 库里没有这个主题的记录。")
            elif gap["missing"]:
                st.markdown(
                    "**库中缺失的表述**："
                    + "、".join(f"`{html.escape(term)}`" for term in gap["missing"])
                )
            st.markdown("**判断依据**：" + "；".join(gap["reasons"]))
            st.info(gap["suggestion"])

def _ops_conflicts(kb_id: str) -> None:
    sub = st.tabs(["数值冲突", "过期知识"])
    with sub[0]:
        result = opsstore.conflicts(kb_id)
        stats = result["stats"]
        st.caption(
            f"从 {stats['documents']} 份文档里抽出 {stats['claims']} 条「属性 = 数值 + 单位」断言，"
            f"归并成 {stats['attributes']} 个属性后比对，发现 {stats['conflicts']} 处不一致。"
            "工具只摆事实，不判断哪个数值对：那需要权威来源和时间上下文。"
        )
        if not result["conflicts"]:
            st.success("没有发现同一属性给出不同数值的情况。")
        for row in result["conflicts"]:
            with st.expander(
                f"{_ops_badge(row['severity'])} · {row['attribute']}（{row['unit']}）",
                expanded=row is result["conflicts"][0],
            ):
                if row["aliases"]:
                    st.caption("相关表述：" + "、".join(row["aliases"]))
                for value in row["values"]:
                    st.markdown(
                        f"**{value['value']} {row['unit']}** —— "
                        + "、".join(html.escape(name) for name in value["documents"])
                    )
                    for quote in value["quotes"]:
                        st.caption("原文：" + quote)
                st.info(row["suggestion"])
    with sub[1]:
        _ops_stale(kb_id)

def _ops_stale(kb_id: str) -> None:
    result = opsstore.stale_documents(kb_id)
    stats = result["stats"]
    st.caption(
        f"按 {stats['days']} 天未更新为基准，结合正文有效期、标题年份、"
        "「暂行/试行」表述与用户「内容过时」反馈打分。共 "
        f"{stats['stale']} 份待复核，其中 {stats['high']} 份建议优先处理。"
    )
    if not result["stale"]:
        st.success("没有发现明显过期的文档。")
    for row in result["stale"]:
        with st.expander(
            f"{_ops_badge(row['level'])} · {row['name']}（{row['score']:.0%}）",
            expanded=row["level"] == "high",
        ):
            st.progress(min(1.0, row["score"]))
            st.caption(
                f"导入于 {row['indexed_at']}"
                + (f" · 已 {row['age_days']} 天" if row["age_days"] is not None else "")
                + f" · {row['chunks']} 个片段"
            )
            for reason in row["reasons"]:
                st.markdown(f"- {reason}")
            st.info(row["suggestion"])

def _ops_duplicates(kb_id: str) -> None:
    result = opsstore.duplicates(kb_id)
    st.caption(
        f"文档级用正文 3-gram 相似度（阈值 {result['stats']['threshold']:.0%}），"
        "并额外看「包含度」——改个模板、加一节附则的同一份文件，Jaccard 会偏低但包含度接近 100%。"
        "完全相同的文件在入库阶段就被内容哈希拦住了，所以这里抓的是近似重复。"
    )
    if result["documents"]:
        st.markdown("**重复文档**")
        for row in result["documents"]:
            with st.expander(
                f"{row['similarity']:.0%} · 《{row['a']['name']}》 ≈ 《{row['b']['name']}》",
                expanded=row is result["documents"][0],
            ):
                st.caption(
                    f"Jaccard {row['jaccard']:.0%} · 包含度 {row['containment']:.0%}"
                    + (" · 内容完全相同" if row["same_content"] else "")
                )
                st.info(row["suggestion"])
                confirm = st.checkbox(
                    f"我确认删除《{row['b']['name']}》",
                    key=f"ops_dup_ok_{row['b']['document_id']}",
                )
                if st.button(
                    "删除这份重复文档",
                    key=f"ops_dup_del_{row['b']['document_id']}",
                    disabled=not confirm,
                    use_container_width=True,
                ):
                    try:
                        done = opsstore.remove_duplicate(
                            kb_id, row["b"]["document_id"], dry_run=False
                        )
                        opsstore.invalidate(kb_id)
                        oplog.log(
                            "ops_dedup_delete",
                            target=done.get("name", ""),
                            user=auth.current_user(),
                            kb_id=kb_id,
                            detail="界面确认删除重复文档",
                        )
                        flash("ok", f"已删除重复文档《{done.get('name', '')}》")
                        st.rerun()
                    except Exception as exc:
                        st.error(f"删除失败：{exc}")
    if result["chunks"]:
        st.markdown("**重复片段**")
        for row in result["chunks"][:10]:
            st.markdown(
                f"- {'完全重复' if row['kind'] == 'exact' else '内容近似'} ×{row['count']}"
                f"（{'、'.join(html.escape(name) for name in row['documents'])}）"
            )
            st.caption(row["text"])
    if not result["documents"] and not result["chunks"]:
        st.success("没有发现重复内容。")

def _ops_quality(kb_id: str) -> None:
    result = opsstore.quality_scores(kb_id)
    stats = result["stats"]
    cols = st.columns(5)
    cols[0].metric("平均分", stats["average"], help=f"等级 {stats['grade']}")
    for index, grade in enumerate("ABCD"):
        cols[index + 1].metric(f"{grade} 级", stats["by_grade"].get(grade, 0))
    st.caption(
        "六个维度全部来自已有事实：完整性（字符量/片段数）、结构（章节与页码）、"
        "可检索性（片段长度是否落在切片目标的合理区间）、新鲜度、丰富度（标签/摘要/图表）、"
        "可信度（被引用后的好评率）。分数低不代表文档没价值，只代表「以现在的形态不好用」。"
    )
    for row in result["documents"]:
        mark = " · ⚠ 索引缺失" if row.get("index_missing") else ""
        with st.expander(f"{row['grade']} · {row['score']:.1f} 分 · {row['name']}{mark}"):
            st.progress(min(1.0, row["score"] / 100))
            st.caption(f"{row['chars']} 字 · {row['chunks']} 片 · 导入于 {row['indexed_at']}")
            for key, dim in row["dimensions"].items():
                st.markdown(
                    f"- **{dim['label']}** {dim['score']} 分 · {dim['note']}"
                    + ("  ← 短板" if key == row["weakest"] else "")
                )
            st.info(row["advice"])

def _ops_feedback(kb_id: str) -> None:
    result = opsstore.feedback_insights(kb_id)
    stats = result["stats"]
    st.caption(
        f"共 {stats['total']} 条反馈：好评 {stats['good']} · 差评 {stats['bad']}"
        f"（差评率 {stats['bad_rate']:.0%}）· 其中 {stats['drafts']} 条附了正确答案。"
    )
    if stats["total"] == 0:
        st.info("还没有反馈。问答时点一下 👍 / 👎，这里才会积累出可执行结论。")

    if stats["reasons"]:
        st.markdown(
            "**差评原因分布**："
            + " · ".join(f"{reason} {count}" for reason, count in stats["reasons"].items())
        )

    if result["topics"]:
        st.markdown("**问题聚类**")
        for topic in result["topics"]:
            with st.expander(f"{topic['topic']} · {topic['count']} 条"):
                for example in topic["examples"]:
                    st.markdown(f"- {html.escape(example)}")
                if topic["sources"]:
                    st.caption("涉及文档：" + "、".join(topic["sources"]))
                st.info("建议：" + topic["action"])

    if result["documents"]:
        st.markdown("**文档口碑**")
        for doc in result["documents"][:8]:
            st.markdown(
                f"- {html.escape(doc['name'])}：好评 {doc['good']} · 差评 {doc['bad']}"
            )

    if result["drafts"]:
        st.markdown("**可以入库的补充知识**")
        for draft in result["drafts"][:5]:
            st.markdown(f"- **{html.escape(draft['question'])}**")
            st.caption(draft["answer"])
        if st.button("整理成《问答补充》放进投放目录", key="ops_draft_make",
                     use_container_width=True):
            try:
                made = opsstore.draft_from_feedback(kb_id, dry_run=False)
                flash("ok", f"已生成 {made['name']}，到「自动更新」里同步入库")
                st.rerun()
            except Exception as exc:
                st.error(str(exc))

def _ops_inbox(kb_id: str) -> None:
    plan = opsstore.scan_inbox(kb_id)
    st.caption(
        "把新版本文件放进投放目录，点一次同步就走标准导入流程："
        "去重、版本快照、缓存失效、摘要排队全部与手动上传一致，成功后文件移入 .done/。"
        "这是「知识自动更新」的落点 —— 目录对接到共享盘或定时任务即可无人值守。"
    )
    st.code(plan["inbox"], language=None)

    cols = st.columns(3)
    cols[0].metric("待新增", len(plan["new"]))
    cols[1].metric("待更新", len(plan["changed"]))
    cols[2].metric("已一致", len(plan["same"]))

    for label, items in (("新增", plan["new"]), ("内容变更", plan["changed"])):
        if items:
            st.markdown(f"**{label}**")
            for item in items[:12]:
                st.markdown(
                    f"- {html.escape(item['name'])} · {human_size(item['size_bytes'])}"
                    f" · {item['modified']}"
                )
    if plan["same"]:
        st.caption("内容未变（不会重复向量化）：" + "、".join(x["name"] for x in plan["same"][:8]))

    if plan["pending"] == 0:
        st.success("投放目录里没有需要同步的文件。")
        return
    if st.button(f"同步 {plan['pending']} 个文件", key="ops_sync_run",
                 type="primary", use_container_width=True):
        with st.spinner("正在解析并重建索引…"):
            report = opsstore.sync_inbox(kb_id, dry_run=False)
        opsstore.invalidate(kb_id)
        for item in report["applied"]:
            st.markdown(f"- ✅ {item['name']}（{item['status']}）{item['message']}")
        for item in report["failed"]:
            st.error(f"{item['name']}：{item['error']}")
        if report["applied"]:
            flash("ok", f"已同步 {len(report['applied'])} 个文件")
            oplog.log("ops_sync", target=f"{len(report['applied'])} 个文件",
                      user=auth.current_user(), kb_id=kb_id, detail="界面同步投放目录")
            st.rerun()

@st.dialog("智能运营", width="large")
def knowledge_ops_dialog(kb_id: str, kb_name: str) -> None:
    """把「用户问了什么」和「库里写了什么」对上账。"""
    st.caption(
        f"当前知识库：**{kb_name}** · 七项运营能力全部基于已有事实，默认零 token"
    )
    state = opsstore.index_state(kb_id)
    if state["index_empty"]:
        st.warning(
            f"登记表里有 {state['documents']} 份文档（{state['registry_chunks']} 个片段），"
            "但向量库里检索不到内容 —— 缺口、冲突、质量分会全部失真。"
            "请先在「检索与索引设置」里重建索引。"
        )
    tabs = st.tabs(
        ["运营总览", "知识缺口", "冲突与过期", "重复清理", "质量评分", "反馈优化", "自动更新"]
    )
    with tabs[0]:
        _ops_overview(kb_id)
    with tabs[1]:
        _ops_gaps(kb_id)
    with tabs[2]:
        _ops_conflicts(kb_id)
    with tabs[3]:
        _ops_duplicates(kb_id)
    with tabs[4]:
        _ops_quality(kb_id)
    with tabs[5]:
        _ops_feedback(kb_id)
    with tabs[6]:
        _ops_inbox(kb_id)
