"""系统管理弹窗：角色 / Key / API 统计 / 用量 / 日志。"""

from __future__ import annotations

from src import api_keys, auth, oplog
import streamlit as st

from ..deps import (
    apiusage,
    logviewer,
    rbacstore,
    usagestore,
)
from ..components import (
    _ws_chips,
    _ws_empty,
    _ws_lead,
    _ws_stats,
    _ws_table,
    flash,
)

def _sys_roles_panel(me) -> None:
    """功能级 RBAC：查看/编辑每个角色的能力点。"""
    summary = rbacstore.summary()
    _ws_lead(
        "角色与功能权限",
        "数据权限（谁能看哪些知识库）在「管理后台 → 知识库权限」；这里管谁能进哪个模块。",
    )
    _ws_chips([
        ("功能级 RBAC", "已开启" if summary["enabled"] else "未开启（仅管理员可进管理类模块）"),
        ("角色", f"{len(summary['roles'])} 个"),
        ("能力点", f"{len(summary['caps'])} 项"),
        ("总开关", ".env 的 RBAC_ENABLED"),
    ])
    roles = summary["roles"]
    cap_labels = {c["id"]: c["label"] for c in summary["caps"]}
    for role, info in roles.items():
        # 「访客 · 访客」这种重复标题没必要——两个名字一样时只留一个
        role_label = auth.ROLE_LABEL.get(role, role)
        shown = info["label"] if info["label"] == role_label else f"{info['label']} · {role_label}"
        with st.expander(
            f"{shown} — 已授权 {len(info['caps'])}/{len(cap_labels)} 项",
            expanded=(role == auth.ROLE_GUEST),
        ):
            current = set(info["caps"])
            picked = st.multiselect(
                "授权的能力",
                options=list(cap_labels),
                default=[c for c in cap_labels if c in current],
                format_func=lambda c: cap_labels.get(c, c),
                key=f"rbac_caps_{role}",
                disabled=not me.is_admin,
            )
            if me.is_admin:
                save, _pad = st.columns([1, 4], vertical_alignment="center")
                if save.button("保存", key=f"rbac_save_{role}", type="primary"):
                    rbacstore.set_role_caps(role, picked)
                    oplog.log("role_update", target=role, user=me)
                    flash("ok", f"已更新「{auth.ROLE_LABEL.get(role, role)}」的能力")
                    st.rerun()
    if me.is_admin and st.button("恢复默认角色能力", key="rbac_reset"):
        rbacstore.reset()
        flash("ok", "已恢复默认角色能力")
        st.rerun()

def _sys_keys_panel(me) -> None:
    """API Key：过期 / 轮转 / 用量，补齐管理后台 tab 的缺口。"""
    keys = api_keys.list_keys(me, include_revoked=True)
    active = sum(1 for k in keys if not k.get("revoked") and not api_keys._expired(k))
    _ws_lead("API Key 生命周期", "新建与吊销在「管理后台 → API Key」；这里补过期、轮转与调用明细")
    _ws_stats(
        [
            {"label": "Key 总数", "value": len(keys), "note": f"有效 {active} 个"},
            {"label": "已吊销", "value": sum(1 for k in keys if k.get("revoked")), "note": "不可恢复"},
            {"label": "已过期",
             "value": sum(1 for k in keys if not k.get("revoked") and api_keys._expired(k)),
             "note": "需要轮转"},
            {"label": "累计调用",
             "value": sum(int(k.get("calls") or 0) for k in keys), "note": "所有 Key 合计"},
        ],
        cols=4,
    )
    if not keys:
        _ws_empty("还没有 API Key。到「管理后台 → API Key」创建第一个。")
        return
    for key in keys[:30]:
        expired = api_keys._expired(key)
        state = "已吊销" if key.get("revoked") else ("已过期" if expired else "有效")
        with st.expander(f"{key['name']} · {key.get('preview', '')} · {state}"):
            _ws_stats(
                [
                    {"label": "累计调用", "value": key.get("calls", 0), "note": "创建至今"},
                    {"label": "创建", "value": str(key.get("created_at", ""))[:10], "small": True},
                    {"label": "过期", "value": key.get("expires_at") or "永不过期", "small": True},
                ],
                cols=3,
            )
            if not (me.is_admin or key.get("user_id") == me.id):
                st.caption("只能管理自己的 Key。")
                continue
            # 新过期日期
            new_expiry = st.text_input(
                "过期日期（YYYY-MM-DD，留空=永不过期）",
                value=key.get("expires_at", ""),
                key=f"kexp_{key['id']}",
            )
            if st.button("保存过期日期", key=f"kexpsave_{key['id']}"):
                try:
                    api_keys.extend_expiry(key["id"], new_expiry.strip(), me)
                    oplog.log("key_update", target=key["id"], user=me)
                    flash("ok", "过期日期已更新")
                    st.rerun()
                except ValueError as exc:
                    flash("error", str(exc))
            if not key.get("revoked"):
                if st.button("🔄 轮转（旧 Key 立即失效）", key=f"krotate_{key['id']}"):
                    _, plaintext = api_keys.rotate(key["id"], me)
                    oplog.log("key_rotate", target=key["id"], user=me)
                    st.code(plaintext, language="text")
                    st.warning("请把新 Key 复制保存好——它只显示这一次。")
                    st.rerun()
                # 用量明细
                hours = st.select_slider(
                    "统计时间窗", options=[24, 72, 168, 720],
                    value=168, format_func=lambda h: f"{h // 24} 天",
                    key=f"kusageh_{key['id']}",
                )
                usage_info = api_keys.usage_for_key(key["id"], hours=hours)
                st.caption(
                    f"近 {hours // 24} 天调用 {usage_info['requests']} 次 · "
                    f"状态分布 {usage_info['by_status']} · "
                    f"热门端点 {list(usage_info['by_endpoint'].items())[:5]}"
                )

def _sys_api_stats_panel() -> None:
    """HTTP 调用统计：endpoint / status / 延迟 / 趋势。"""
    _ws_lead("HTTP API 调用统计", "每个请求一条流水（含 401/403/429/500），与 LLM 调用监控是两个维度")
    hours = st.select_slider(
        "统计范围", options=[1, 6, 24, 72, 168], value=24,
        format_func=lambda h: f"近 {h} 小时", key="sys_api_hours",
    )
    stats = apiusage.stats(hours=hours)
    _ws_stats(
        [
            {"label": "请求总数", "value": stats["total"], "note": f"近 {hours} 小时"},
            {"label": "错误率", "value": f"{stats['error_rate'] * 100:.1f}%",
             "note": "含 4xx/5xx",
             "tone": "warn" if stats["error_rate"] >= 0.05 else "ok"},
            {"label": "P50 延迟", "value": f"{stats['p50_ms']} ms", "note": "中位数"},
            {"label": "P95 延迟", "value": f"{stats['p95_ms']} ms", "note": "长尾"},
        ],
        cols=4,
    )
    if stats["hourly"]:
        st.bar_chart(stats["hourly"])
    tabs = st.tabs(["按端点", "按用户", "按 Key", "状态码", "最近请求"])
    with tabs[0]:
        _ws_table(
            ["端点", "请求", "错误", "平均ms", "峰值ms"],
            [
                [k, v["calls"], v["errors"], v["avg_ms"], v["max_ms"]]
                for k, v in stats["by_endpoint"].items()
            ],
            num_cols=(1, 2, 3, 4),
        )
    with tabs[1]:
        _ws_table(
            ["用户", "请求", "错误"],
            [[k, v["calls"], v["errors"]] for k, v in stats["by_user"].items()],
            num_cols=(1, 2),
        )
    with tabs[2]:
        _ws_table(
            ["Key", "请求", "错误"],
            [[k or "（会话/无 Key）", v["calls"], v["errors"]] for k, v in stats["by_key"].items()],
            num_cols=(1, 2),
        )
    with tabs[3]:
        _ws_table(
            ["状态码", "次数"],
            [[k, v] for k, v in stats["by_status"].items()],
            num_cols=(1,),
        )
    with tabs[4]:
        rows = apiusage.recent(80)
        _ws_table(
            ["时间", "方法", "端点", "状态", "耗时ms", "用户"],
            [
                [r.get("ts", ""), r.get("method", ""), r.get("endpoint", ""),
                 r.get("status", ""), r.get("latency_ms", ""), r.get("username", "")]
                for r in rows
            ],
            num_cols=(3, 4),
        )
    if st.button("清理 30 天前的调用流水", key="sys_api_prune"):
        deleted = apiusage.prune()
        flash("ok", f"已清理 {deleted} 条过期流水")

def _sys_usage_panel(me) -> None:
    """按用户使用量 + 配额。普通用户看自己，管理员可设配额。"""
    _ws_lead("用户使用量与配额", "请求/Token/费用按周期汇总；配额硬限制由 .env 的 QUOTA_ENFORCE 控制")
    period = st.selectbox(
        "统计周期", options=["today", "week", "month", "quarter", "all"],
        format_func=lambda p: {"today": "今天", "week": "本周", "month": "本月",
                                "quarter": "本季度", "all": "全部"}[p],
        key="sys_usage_period",
    )
    only = "" if me.is_admin else me.id
    overview = usagestore.overview(period)
    _ws_stats(
        [
            {"label": "活跃用户", "value": overview["users"], "note": "有调用记录的用户"},
            {"label": "API 请求", "value": overview["api_requests"], "note": "HTTP 入站"},
            {"label": "Token", "value": overview["tokens"], "note": "LLM 进出合计"},
            {"label": "估算费用", "value": f"¥{overview['cost']:.2f}",
             "note": "按模型单价折算"},
        ],
        cols=4,
    )
    if overview["warnings"]:
        st.warning(f"有 {len(overview['warnings'])} 位用户超出配额：" +
                   "、".join(w["username"] for w in overview["warnings"][:5]))
    _ws_chips([
        ("配额硬限制", "开启" if overview["enforced"] else "关闭（超额仅告警）"),
        ("周期", period),
    ])
    rows = usagestore.by_user(period, user_id=only)
    st.html('<div class="ws-sub">按用户明细</div>')
    _ws_table(
        ["用户", "角色", "API请求", "LLM调用", "Token", "费用"],
        [
            [r["username"], r.get("role", ""), r["api_requests"], r["llm_calls"],
             r["tokens"], f"¥{r['cost']:.2f}"]
            for r in rows
        ],
        num_cols=(2, 3, 4, 5),
    )
    if me.is_admin:
        with st.container(key="ws_form_sys_quota"):
            st.html('<div class="ws-sub">设置用户配额（0 = 不限）</div>')
            users = auth.list_users()
            pick = st.selectbox(
                "用户", options=[u.id for u in users],
                format_func=lambda uid: next(
                    (u.display for u in users if u.id == uid), uid
                ),
                key="sys_quota_user",
            )
            quota = usagestore.get_quota(pick)
            status = usagestore.quota_status(pick, period)
            st.caption("当前用量：" + " · ".join(
                f"{c['name']} {c['used']}/{c['limit'] or '∞'}" for c in status["checks"]
            ))
            col1, col2, col3 = st.columns(3)
            req = col1.number_input("请求数上限", 0, 10_000_000, quota["requests_limit"], key="sys_q_req")
            tok = col2.number_input("Token 上限", 0, 10_000_000_000, quota["tokens_limit"], key="sys_q_tok")
            cost = col3.number_input("费用上限（元）", 0.0, 1_000_000.0, float(quota["cost_limit"]), key="sys_q_cost")
            enabled = st.checkbox("启用该配额", value=quota["enabled"], key="sys_q_enabled")
            if st.button("保存配额", key="sys_q_save", type="primary"):
                usagestore.set_quota(
                    pick, requests_limit=req, tokens_limit=tok, cost_limit=cost, enabled=enabled
                )
                oplog.log("quota_set", target=pick, user=me)
                flash("ok", "配额已保存")
                st.rerun()

def _sys_logs_panel() -> None:
    """系统运行日志：按文件/级别/关键字筛选。"""
    st.markdown("##### 系统日志")
    st.caption("读取 logging_setup 写入的 app / error / query / llm 日志（含轮转历史）。")
    file_info = logviewer.files()
    picks = list(file_info)
    log = st.selectbox(
        "日志文件", options=picks,
        format_func=lambda n: f"{n}.log · {file_info[n]['count']} 个文件 · {file_info[n]['bytes'] // 1024} KB",
        key="sys_log_file",
    )
    col1, col2, col3 = st.columns([1, 1.4, 0.6])
    level = col1.selectbox(
        "最低级别", options=["", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        format_func=lambda x: x or "全部", key="sys_log_level",
    )
    keyword = col2.text_input("关键字过滤（正文）", key="sys_log_kw")
    limit = col3.number_input("最多", 50, 2000, 300, key="sys_log_limit")
    counts = logviewer.level_summary(log)
    st.caption("级别分布：" + " · ".join(f"{k} {v}" for k, v in counts.items() if v))
    lines = logviewer.read(log, level=level, keyword=keyword, limit=int(limit))
    if not lines:
        st.info("没有匹配的日志行。")
    else:
        st.code(
            "\n".join(f"{r['ts']} {r['level']:<8} [{r['logger']}] {r['message']}" for r in lines),
            language="text",
        )
    st.caption("提示：日志写入路径与轮转策略在 .env 的 LOG_LEVEL / LOG_MAX_BYTES / LOG_BACKUPS。")

@st.dialog("系统管理", width="large")
def system_hub_dialog(me) -> None:
    """产品化能力统一面板：角色 / Key / 调用统计 / 用量 / 日志监控。"""
    _ws_lead(
        "用户、Key、用量与日志",
        "多用户与角色 · API Key 生命周期 · 调用统计 · 用量配额 · 系统日志",
    )
    tabs = st.tabs(["用户与角色", "API Key", "API 调用统计", "用户使用量", "系统日志"])
    with tabs[0]:
        _sys_roles_panel(me)
    with tabs[1]:
        _sys_keys_panel(me)
    with tabs[2]:
        _sys_api_stats_panel()
    with tabs[3]:
        _sys_usage_panel(me)
    with tabs[4]:
        _sys_logs_panel()
