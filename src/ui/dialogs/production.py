"""企业级生产化弹窗：质量 / 检测 / 容错 / 备份 / 迁移。"""

from __future__ import annotations

import streamlit as st

from ..deps import (
    backupstore,
    dbmod,
    faithfulstore,
    migrationstore,
    resilstore,
)
from ..components import (
    _ws_chips,
    _ws_empty,
    _ws_lead,
    _ws_stats,
    _ws_table,
    flash,
)

def _prod_quality_panel() -> None:
    """RAG 质量：分级相关性、可信度、引用句支撑的说明 + 最近一次评估摘要。"""
    # evalkit 之前没在这个函数里 import，整页只显示 name 'evalkit' is not defined。
    try:
        from src import evalkit

        runs = evalkit.list_runs(limit=6)
    except Exception as exc:
        st.warning(f"评估批次暂不可用：{exc}")
        runs = []

    _ws_lead(
        "三层评估：检索、答案、可信度",
        "python eval.py run --judge faithful 一次跑完三层，--assert 不达标时退出码 2。",
    )

    def _fmt(value, digits: int = 3) -> str:
        return f"{value:.{digits}f}" if isinstance(value, (int, float)) else "—"

    if not runs:
        # 没有批次时这页只剩一句灰字，下面整屏留白。改成三步引导卡：
        # 现状 + 建集 + 跑三层 + 卡门槛，都是这个功能真实存在的入口。
        st.html(
            '<div class="ws-guide">'
            '<div class="ws-guide-title">还没有评估批次：先建数据集，再跑三层评估</div>'
            '<div class="ws-guide-steps">'
            '<div class="ws-guide-step"><b>STEP 1</b><code>python eval.py init</code>'
            "<span>按模板生成检索/答案样本，填 relevance_grades</span></div>"
            '<div class="ws-guide-step"><b>STEP 2</b><code>python eval.py run --judge faithful</code>'
            "<span>一次跑完检索、答案、可信度三层</span></div>"
            '<div class="ws-guide-step"><b>STEP 3</b><code>--assert grounded&gt;=0.7</code>'
            "<span>不达标退出码 2，可直接挂到 CI</span></div>"
            "</div></div>"
        )
    else:
        latest = runs[0]
        summary = latest.get("summary") or {}
        retrieval = summary.get("retrieval") or {}
        answer = summary.get("answer") or {}
        hall = answer.get("hallucination") or {}
        risky = (hall.get("high_risk") or 0) + (hall.get("medium_risk") or 0)
        grounded = hall.get("groundedness")
        _ws_stats(
            [
                {"label": "综合得分", "value": _fmt(summary.get("overall_score"), 1),
                 "note": f"{latest.get('kb_id', '')} · {latest.get('created_at', '')}"},
                {"label": "Recall@K", "value": _fmt(retrieval.get("recall@k")),
                 "note": f"样本 {retrieval.get('evaluated', 0)} 条"},
                {"label": "MRR", "value": _fmt(retrieval.get("mrr")),
                 "note": f"nDCG {_fmt(retrieval.get('ndcg@k'))}"},
                {"label": "命中@1", "value": _fmt(retrieval.get("hit@1")),
                 "note": f"检索 {retrieval.get('avg_ms', 0)} ms"},
                {"label": "证据支撑度",
                 "value": _fmt(grounded),
                 "note": "门槛 0.70", "pct": grounded,
                 "tone": "ok" if isinstance(grounded, (int, float)) and grounded >= 0.7 else "warn"},
                {"label": "数字一致性", "value": _fmt(hall.get("number_consistency")),
                 "note": "门槛 0.90",
                 "tone": "ok" if isinstance(hall.get("number_consistency"), (int, float))
                 and hall.get("number_consistency") >= 0.9 else "warn"},
                {"label": "引用句支撑", "value": _fmt(answer.get("citation_sentence_support")),
                 "note": f"引用准确率 {_fmt(answer.get('citation_precision'))}"},
                {"label": "幻觉风险", "value": risky, "note": "高风险 + 中风险句数",
                 "tone": "warn" if risky else "ok"},
            ],
            cols=4,
        )
        st.html('<div class="ws-sub">最近评估批次</div>')
        _ws_table(
            ["时间", "知识库", "样本", "综合", "Recall@K", "高风险"],
            [
                [
                    str(row.get("created_at", ""))[:16],
                    row.get("kb_id", ""),
                    row.get("samples", 0),
                    _fmt((row.get("summary") or {}).get("overall_score"), 1),
                    _fmt((((row.get("summary") or {}).get("retrieval") or {}).get("recall@k"))),
                    ((row.get("summary") or {}).get("answer") or {}).get("hallucination", {}).get("high_risk", 0)
                    if isinstance(((row.get("summary") or {}).get("answer") or {}).get("hallucination"), dict)
                    else 0,
                ]
                for row in runs
            ],
            num_cols=(2, 3, 4, 5),
        )

    with st.expander("评估口径说明", expanded=False):
        st.markdown(
            "**检索**：Recall@K / MRR / 分级 nDCG（数据集标 `relevance_grades`）\n\n"
            "**答案**：关键词覆盖 / 引用准确率 / **引用句支撑**\n\n"
            "**可信度**：证据支撑度 / 数字一致性 / LLM 忠实度 / 幻觉风险\n\n"
            "**幻觉检测**：答案每句与检索证据做字面对齐，抽出的数字/型号若证据里不存在"
            "即判高风险；该拒答却作答同样计入。纯启发式零成本，`judge=faithful` 时再加一次 LLM 蕴含判分。\n\n"
            "质量门槛：`--assert grounded>=0.7,num_consist>=0.9` 不达标退出码 2。"
        )

def _prod_detector_panel() -> None:
    """对一段答案实时跑幻觉检测，便于人工验证。"""
    _ws_lead("幻觉检测（不调模型）", "输入答案与证据片段，立即看逐句支撑与数字核验结果")
    with st.container(key="ws_form_prod_detector"):
        answer = st.text_area("答案", key="prod_det_answer", height=90,
                              placeholder="SC-55 分辨率 3840×2160")
        evidence = st.text_area("证据片段", key="prod_det_evidence", height=90,
                                placeholder="SC-55 显示器分辨率为 3840×2160")
        if st.button("检测", key="prod_det_run", type="primary"):
            if not answer.strip():
                st.warning("请先填答案。")
            else:
                sources = [{"text": line} for line in evidence.splitlines() if line.strip()]
                result = faithfulstore.detect_hallucination(answer, sources)
                badge = {"low": "低", "medium": "中", "high": "高"}[result["risk"]]
                _ws_stats(
                    [
                        {"label": "幻觉风险", "value": badge, "small": True,
                         "note": f"综合 {result['score']}",
                         "tone": "ok" if result["risk"] == "low" else "warn"},
                        {"label": "证据支撑度", "value": result["groundedness"]["score"],
                         "note": "逐句比对", "pct": result["groundedness"]["score"]},
                        {"label": "数字一致性", "value": result["numbers"]["ratio"],
                         "note": "证据中可核验的数字比例"},
                        {"label": "无据数字", "value": len(result["numbers"]["unsupported"]),
                         "note": "、".join(result["numbers"]["unsupported"][:4]) or "无"},
                    ],
                    cols=4,
                )
                for signal in result["signals"]:
                    st.warning(signal)
                with st.expander("逐句判定明细", expanded=False):
                    _ws_table(
                        ["句子", "支撑度"],
                        [[row.get("text", ""), row.get("score", "")] for row in result["groundedness"]["sentences"]],
                        num_cols=(1,),
                    )

def _prod_resilience_panel() -> None:
    """熔断状态 + 手动复位。"""
    try:
        state = resilstore.status()
    except Exception as exc:
        st.warning(f"熔断状态暂不可用：{exc}")
        return
    _ws_lead("模型调用熔断与故障转移", "连续失败自动熔断，冷却后半开探测；故障转移按档案链跳过熔断中的档案")
    _ws_stats(
        [
            {"label": "熔断开关", "value": "已开启" if state["enabled"] else "未开启", "small": True,
             "note": "CIRCUIT_BREAKER_ENABLED"},
            {"label": "失败阈值", "value": state["threshold"], "note": "连续失败次数"},
            {"label": "冷却", "value": f"{state['recovery_s']}s", "note": "之后半开探测"},
            {"label": "档案", "value": len(state["profiles"]), "note": "有状态记录的档案数"},
        ],
        cols=4,
    )
    _ws_chips([("故障转移顺序", " → ".join(state["chain"]))])
    if state["profiles"]:
        _ws_table(
            ["档案", "状态", "失败数", "冷却剩余", "最近错误"],
            [
                [item["id"], item["state"], item["fails"], f"{item['cooldown_s']}s",
                 (item["last_error"] or "")[:60]]
                for item in state["profiles"]
            ],
            num_cols=(2, 3),
        )
    else:
        _ws_empty("还没有熔断记录（模型调用正常时这里是空的）。")
    if st.button("复位全部熔断", key="prod_cb_reset"):
        count = resilstore.reset()
        flash("ok", f"已复位 {count} 个档案")
        st.rerun()

def _prod_backup_panel() -> None:
    """备份 / 校验 / 恢复演练 / 执行恢复（管理员确认）。"""
    st.caption("备份整个数据目录 + 清单校验 + 恢复演练；恢复前自动存快照。")
    try:
        stats = backupstore.stats()
    except Exception as exc:
        st.warning(f"备份目录暂不可用：{exc}")
        return
    st.markdown(
        f"**目录** `{stats['dir']}` · 共 {stats['count']} 份 / {stats['total_mb']} MB · 保留 {stats['keep']} 份"
    )
    if st.button("立即备份", key="prod_bk_create", use_container_width=True):
        with st.spinner("打包中…"):
            result = backupstore.create(kind="manual")
        st.success(f"备份完成：{result['id']}（{result['files']} 个文件）")
        st.rerun()
    items = backupstore.list_backups(limit=20)
    if not items:
        st.info("还没有备份。")
        return
    st.markdown("**备份列表**")
    options = {item["id"]: item for item in items}
    picked = st.selectbox("选择备份", list(options.keys()), key="prod_bk_pick")
    chosen = options[picked]
    st.caption(
        f"创建 {chosen.get('created_at')} · {chosen.get('files')} 文件 · "
        f"{round(int(chosen.get('archive_bytes') or 0) / 1024 / 1024, 2)} MB · "
        f"后端 {chosen.get('database_backend')}"
    )
    ver = chosen.get("schema_version")
    st.caption(
        f"schema v{ver if ver is not None else '?'} · "
        f"索引指纹 {chosen.get('index_fingerprint') or '?'} · "
        f"{'含 .env' if chosen.get('has_config_env') else '无 .env'}"
    )
    if chosen.get("needs_pg_dump"):
        st.warning("PostgreSQL 部署：本备份只含数据卷，还需 `deploy/backup.sh` 单独做 pg_dump。")
    col1, col2 = st.columns(2)
    with col1:
        if st.button("校验完整性", key="prod_bk_verify", use_container_width=True):
            result = backupstore.verify(picked)
            if result["ok"]:
                st.success("校验通过：" + "；".join(result["details"]))
            else:
                st.error("校验失败：" + "；".join(result["details"]))
            compat = result.get("compatibility") or {}
            if compat.get("level") == "older":
                st.info("这是旧版本备份：恢复后会自动执行 schema 迁移升级。")
            elif compat.get("level") == "newer":
                st.warning("此备份来自更高代码版本，请先升级程序再恢复。")
    with col2:
        if st.button("恢复演练（dry-run）", key="prod_bk_dry", use_container_width=True):
            result = backupstore.restore(picked, dry_run=True)
            if result["ok"]:
                st.info(f"演练通过，将恢复 {result['would_restore_files']} 个文件（未写入）。")
            else:
                st.error(result.get("error") or "演练失败")
    if chosen.get("kind") == "pre-restore":
        st.caption("这是恢复前自动快照，不建议手动恢复。")
    confirm = st.checkbox("我了解：恢复会覆盖当前数据目录", key="prod_bk_confirm")
    config_env = st.checkbox(
        "异机恢复：同时还原归档里的 .env 到项目根（会先备份现有 .env.bak）",
        key="prod_bk_env",
    ) if chosen.get("has_config_env") else False
    allow_newer = st.checkbox("强制恢复更高 schema 版本的备份（不推荐）", key="prod_bk_newer")
    if st.button("执行恢复", key="prod_bk_restore", disabled=not confirm, use_container_width=True):
        with st.spinner("恢复中…"):
            result = backupstore.restore(
                picked, config_env=config_env, allow_newer=allow_newer,
                rollback=(chosen.get("kind") == "pre-restore"),
            )
        if result["ok"]:
            extra = []
            if result.get("config_env_restored"):
                extra.append(".env 已还原（重启后生效）")
            if result.get("schema_version"):
                extra.append(f"schema v{result['schema_version']}（迁移 {result['migration_steps']} 步）")
            st.success(
                f"恢复完成，{result['restored_files']} 个文件已还原"
                + (" · " + "；".join(extra) if extra else "") + "。请刷新页面。"
            )
            st.rerun()
        else:
            st.error(result.get("error") or "恢复失败")

def _prod_migration_panel() -> None:
    """数据库版本迁移：状态 / 计划 / 升级 / 回滚 / 索引指纹。"""
    st.caption("旧版本升级 · 版本审计 · 可逆回滚 · 解析配置指纹；结构回滚请优先用备份恢复。")
    try:
        state = migrationstore.status(dbmod.database())
    except Exception as exc:
        st.warning(f"读取 schema 状态失败：{exc}")
        return
    healthy = state["healthy"]
    mark = "🟢" if healthy else "🔴"
    st.markdown(
        f"{mark} **当前 v{state['current']}** / 最新 v{state['latest']} · "
        f"后端 {state['backend']} · 待迁移 {state['pending'] or '无'}"
    )
    if state["failures"]:
        st.error("存在迁移失败记录：")
        for fail in state["failures"][:5]:
            st.caption(f"v{fail['version']} {fail['name']} · {fail['applied']} · {fail['detail']}")
    st.markdown("**迁移历史**")
    for item in state["applied"]:
        applied = item["applied"] or "未执行"
        st.caption(f"- v{item['version']} {item['name']} — {applied}")
    col1, col2 = st.columns(2)
    with col1:
        steps = migrationstore.plan(dbmod.database())
        st.caption("待执行计划：" + ("、".join(f"v{s['version']} {s['name']}" for s in steps) or "无"))
        if st.button("执行升级到最新", key="prod_mig_up", use_container_width=True):
            try:
                result = migrationstore.migrate(dbmod.database())
                st.success(f"升级 v{result['from']} → v{result['to']}（{len(result['steps'])} 步）")
                st.rerun()
            except Exception as exc:
                st.error(f"升级失败：{exc}")
    with col2:
        target = st.number_input("回滚目标版本", min_value=0, max_value=int(state["current"]),
                                 value=0, step=1, key="prod_mig_target")
        if st.button("执行回滚", key="prod_mig_down", use_container_width=True):
            st.warning("结构性回滚不撤销数据导入，完整回滚请用「备份与恢复」里的 pre-restore 快照。")
            try:
                result = migrationstore.downgrade(dbmod.database(), int(target))
                st.success(f"回滚 v{result['from']} → v{result['to']}")
                st.rerun()
            except Exception as exc:
                st.error(f"回滚失败：{exc}")

    st.markdown("**索引指纹（解析配置）**")
    try:
        from src import vector_store as vs

        st.code(vs.index_fingerprint(), language="text")
        st.json(vs.index_fingerprint_fields())
        st.caption("上述任一字段变化都会生成新集合名，旧索引自动失效需重建。")
    except Exception as exc:
        st.warning(f"读取指纹失败：{exc}")

@st.dialog("生产化中心", width="large")
def production_hub_dialog() -> None:
    """企业级生产化能力：质量评估 / 可信度 / 高可用 / 备份恢复。"""
    _ws_lead(
        "质量、可信度与高可用",
        "自动化测试 · RAG 质量评估 · 检索与答案可信度 · 幻觉检测 · 熔断 · 备份恢复",
    )
    tabs = st.tabs(
        ["质量评估", "幻觉检测", "高可用熔断", "备份与恢复", "数据库迁移"]
    )
    with tabs[0]:
        _prod_quality_panel()
    with tabs[1]:
        _prod_detector_panel()
    with tabs[2]:
        _prod_resilience_panel()
    with tabs[3]:
        _prod_backup_panel()
    with tabs[4]:
        _prod_migration_panel()
