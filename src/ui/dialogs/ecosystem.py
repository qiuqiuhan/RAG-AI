"""平台生态弹窗：市场 / 开发者 / 租户 / 计费。"""

from __future__ import annotations

from src import auth
import html
import streamlit as st

from ..deps import (
    ecbilling,
    ecdeveloper,
    ecmarket,
    ecosys,
    ectenant,
)
from ..components import (
    _ws_chips,
    _ws_empty,
    _ws_lead,
    _ws_stats,
    _ws_table,
    dialog_rerun,
    flash,
)

def _eco_card_head(
    icon: str, name: str, meta: str, status: str = "", desc: str = "", note: str = ""
) -> None:
    """市场卡片的抬头 + 简介 + 元信息。

    简介走静态 HTML 而不是 st.caption：卡片在网格里要等高，交给 flex 排的
    caption 会被压扁成两行叠字，纯 HTML 段落用 line-clamp 收尾才稳。
    """
    st.html(
        '<div class="eco-head">'
        f'<span class="eco-ico">{html.escape(icon)}</span>'
        '<div class="eco-ttl">'
        f"<b>{html.escape(name)}</b>"
        f"<em>{html.escape(meta)}</em>"
        "</div>"
        + (f'<span class="eco-flag">{html.escape(status)}</span>' if status else "")
        + "</div>"
        + (f'<div class="eco-desc">{html.escape(desc)}</div>' if desc else "")
        + (f'<div class="eco-note">{html.escape(note)}</div>' if note else "")
    )

def _eco_grid(items: list[dict], key: str, cols: int = 0):
    """把市场条目摆成卡片网格，逐张 yield（单元格, 条目）由调用方填内容。

    列数封顶 2：三列时每张卡只有一百六七像素，「安装」两个字都放不下，
    按钮被压成一个没字的蓝块（截图里就是这样）。宁可右下角空一个位子，
    也不能让卡片里的字被裁掉。
    """
    if not cols:
        cols = min(2, len(items)) or 1
    for start in range(0, len(items), cols):
        cells = st.columns(cols, gap="small")
        for cell, item in zip(cells, items[start:start + cols]):
            with cell, st.container(key=f"eco_card_{key}_{item['id']}"):
                yield item

def _eco_plugin_panel() -> None:
    items = ecmarket.catalog("plugin")
    installed = sum(1 for item in items if item.get("installed"))
    _ws_lead("插件市场", f"{len(items)} 个插件 · 已装 {installed} 个 · 卸载只删市场装出来的文件")
    if not items:
        _ws_empty("插件市场还没有条目。")
        return
    for item in _eco_grid(items, "plugin"):
        _eco_card_head(
            item.get("icon") or "🧩", item["name"],
            f"{item['version']} · {item['category']}",
            "已安装" if item.get("installed") else "",
            desc=item["description"],
            note=f"需要权限：{', '.join(item.get('requires') or []) or '无'} · 风险：{item.get('risk')}",
        )
        # 两列均分：原来是 [1,1,2]，第三列是空的，等于把两个按钮又挤窄了一截
        is_installed = bool(item.get("installed"))
        actions = st.columns(
            [1, 1] if is_installed else [1], gap="small", vertical_alignment="center"
        )
        if actions[0].button("安装", key=f"eco_inst_plugin_{item['id']}", type="primary"):
            try:
                row = ecmarket.install_plugin(item["id"], auth.current_user())
                flash("ok", f"已安装 {row['name']}，含 {len(row.get('items') or [])} 个条目。")
                dialog_rerun()
            except Exception as exc:
                st.error(str(exc))
        if is_installed and actions[1].button(
            "卸载", key=f"eco_uninst_plugin_{item['id']}"
        ):
            try:
                row = ecmarket.uninstall_plugin(item["id"], auth.current_user())
                flash("ok", f"已卸载；保留 {len(row.get('kept') or [])} 项用户数据。")
                dialog_rerun()
            except Exception as exc:
                st.error(str(exc))

def _eco_skill_panel() -> None:
    items = ecmarket.catalog("skill")
    _ws_lead("技能市场", f"{len(items)} 个技能 · 装好后「AI 能力中心」与 run_skill 都能直接用")
    if not items:
        _ws_empty("技能市场还没有条目。")
        return
    for item in _eco_grid(items, "skill"):
        _eco_card_head(
            item.get("icon") or "✦", item["name"], item["category"],
            "已安装" if item.get("installed") else "",
            desc=item["description"],
        )
        if item.get("installed"):
            st.button("已在本机技能目录", key=f"eco_inst_skill_{item['id']}", disabled=True)
        elif st.button("安装技能", key=f"eco_inst_skill_{item['id']}", type="primary"):
            try:
                ecmarket.install_skill(item["id"], auth.current_user())
                flash("ok", "安装完成")
                dialog_rerun()
            except Exception as exc:
                st.error(str(exc))

def _eco_agent_panel() -> None:
    items = ecmarket.catalog("agent")
    _ws_lead("Agent 模板", f"{len(items)} 个模板 · 只给工具白名单和系统提示，执行仍走 Agent 主循环")
    if not items:
        _ws_empty("Agent 模板还没有条目。")
        return
    for item in _eco_grid(items, "agent"):
        _eco_card_head(
            item.get("icon") or "🤖", item["name"],
            f"风险 {item.get('risk')} · {item.get('role')}",
            desc=item["description"],
            note=f"工具：{', '.join(item.get('tools') or []) or '无'}",
        )
        if st.button("安装模板", key=f"eco_inst_agent_{item['id']}", type="primary"):
            try:
                row = ecmarket.install_agent_template(item["id"], auth.current_user())
                flash("ok", f"已安装模板 {row['id']}")
                dialog_rerun()
            except Exception as exc:
                st.error(str(exc))

def _eco_kbtemplate_panel(kb_id: str, kb_name: str) -> None:
    items = ecmarket.catalog("kbtemplate")
    _ws_lead("知识库模板", f"{len(items)} 个模板 · 检索参数按库保存，不会偷偷改全局切片策略")
    new_name = st.text_input("新库名称", key="eco_kbt_name", placeholder="留空则用模板名")
    if not items:
        _ws_empty("还没有知识库模板。")
        return
    for item in _eco_grid(items, "kbt"):
        _eco_card_head(
            "📚", item["name"],
            f"切片 {item.get('chunk_strategy')} · Top-K {item.get('top_k')}",
            desc=item["description"],
            note=f"标签：{', '.join(item.get('tags') or []) or '无'}",
        )
        if st.button("照此模板建库", key=f"eco_kbt_create_{item['id']}", type="primary"):
            try:
                row = ecmarket.create_kb_from_template(
                    item["id"], new_name or item["name"], auth.current_user()
                )
                flash("ok", f"已创建知识库 {row['kb_id']}")
                dialog_rerun()
            except Exception as exc:
                st.error(str(exc))
    config = ecmarket.kb_config(kb_id)
    if config:
        st.html('<div class="ws-sub">当前库的模板配置</div>')
        _ws_chips([
            ("模板", str(config.get("template_id") or "未套用")),
            ("Top-K", str(config.get("top_k") or "—")),
            ("标签", ", ".join(config.get("tags") or []) or "无"),
        ])

def _eco_developer_panel() -> None:
    st.caption("开发者 → 应用 → API Key → Webhook。Key 与密钥只在签发那一次显示明文。")
    left, right = st.columns(2)
    with left:
        st.markdown("**注册开发者**")
        name = st.text_input("名称", key="eco_dev_name")
        email = st.text_input("邮箱", key="eco_dev_email")
        org = st.text_input("组织", key="eco_dev_org")
        if st.button("提交注册", key="eco_dev_submit", use_container_width=True):
            try:
                row = ecdeveloper.register(name, email, org, auth.current_user())
                st.success(f"已登记 {row['id']}，等待管理员审核。")
            except Exception as exc:
                st.error(str(exc))
        st.markdown("**创建应用**")
        devs = ecdeveloper.developers(auth.current_user())
        dev_options = {f"{row['name']}（{row['status']}）": row["id"] for row in devs}
        if dev_options:
            chosen = st.selectbox("所属开发者", list(dev_options), key="eco_app_dev")
            app_name = st.text_input("应用名称", key="eco_app_name")
            if st.button("创建应用", key="eco_app_submit", use_container_width=True):
                try:
                    app, secret = ecdeveloper.create_app(
                        dev_options[chosen], app_name, user=auth.current_user()
                    )
                    st.warning("client_secret 只显示这一次，请立刻保存：")
                    st.code(secret)
                    st.caption(f"client_id = `{app['client_id']}`")
                except Exception as exc:
                    st.error(str(exc))
        else:
            st.info("先注册一个开发者账号。")
    with right:
        st.markdown("**应用与审核**")
        apps = ecdeveloper.apps(auth.current_user())
        if not apps:
            st.info("还没有应用。")
        for app in apps:
            with st.expander(f"{app['name']} · {app['status']}"):
                st.caption(f"client_id `{app['client_id']}` · scope {app.get('scopes')}")
                if app.get("key_preview"):
                    st.caption(f"Key：{app['key_preview']}")
                if st.button("签发 Key", key=f"eco_app_key_{app['id']}"):
                    try:
                        _, plaintext = ecdeveloper.issue_key(app["id"], auth.current_user())
                        st.warning("API Key 只显示这一次：")
                        st.code(plaintext)
                    except Exception as exc:
                        st.error(str(exc))
                if st.button("停用应用", key=f"eco_app_susp_{app['id']}"):
                    try:
                        ecdeveloper.suspend(app["id"], "界面操作", auth.current_user())
                        st.warning("已停用，并吊销了已签发的 Key。")
                    except Exception as exc:
                        st.error(str(exc))
        if auth.current_user().is_admin:
            pending = [
                row for row in ecdeveloper.developers(auth.current_user())
                if row.get("status") == "pending"
            ]
            for row in pending:
                if st.button(f"审核通过 {row['name']}", key=f"eco_dev_ok_{row['id']}"):
                    try:
                        ecdeveloper.approve(row["id"], True, auth.current_user())
                        st.success("已通过")
                        dialog_rerun()
                    except Exception as exc:
                        st.error(str(exc))
        with st.expander("接口文档 / OpenAPI"):
            st.markdown(ecdeveloper.docs_markdown())
            st.json(ecdeveloper.openapi()["info"])

def _eco_tenant_panel() -> None:
    _ws_lead(
        "租户与成员",
        "租户只管归属；能否读库仍由既有 ACL 决定，加入租户不会自动获得资料权限。",
    )
    tenants = ectenant.visible(auth.current_user())
    options = {f"{row['name']}（{row['slug']}）": row["id"] for row in tenants}
    left, right = st.columns([1, 1.15], gap="medium")
    with left:
        with st.container(key="ws_form_eco_tenant"):
            st.html('<div class="ws-sub">新建租户</div>')
            name = st.text_input("租户名称", key="eco_ten_name")
            slug = st.text_input("标识（英文）", key="eco_ten_slug")
            if st.button("创建", key="eco_ten_submit", type="primary"):
                try:
                    row = ectenant.create(name, slug, auth.current_user())
                    flash("ok", f"已创建 {row['slug']}（{row['id']}）")
                    dialog_rerun()
                except Exception as exc:
                    st.error(str(exc))
        with st.container(key="ws_form_eco_member"):
            st.html('<div class="ws-sub">成员与建库</div>')
            if not tenants:
                _ws_empty("还没有租户，先在左边建一个。")
            else:
                chosen = st.selectbox("租户", list(options), key="eco_ten_pick")
                tenant_id = options[chosen]
                who = st.text_input("用户 id 或用户名", key="eco_ten_member")
                if st.button("加入为成员", key="eco_ten_add"):
                    try:
                        ectenant.add_member(tenant_id, who, "member", auth.current_user())
                        flash("ok", "已加入（尚未授予任何知识库权限）")
                        dialog_rerun()
                    except Exception as exc:
                        st.error(str(exc))
                kb_name = st.text_input("新库名称", key="eco_ten_kb_name")
                if st.button("为该租户建库", key="eco_ten_kb"):
                    try:
                        row = ectenant.create_kb(tenant_id, kb_name, auth.current_user())
                        flash("ok", f"已建库 {row['kb_id']}")
                        dialog_rerun()
                    except Exception as exc:
                        st.error(str(exc))
    with right:
        st.html('<div class="ws-sub">租户概况</div>')
        if not tenants:
            # 没有租户时右栏也要有内容，否则整页一半是空白
            _ws_empty("还没有租户。先在左边建一个，这里会显示成员、知识库与本月用量。")
            return
        try:
            usage = ectenant.usage(tenant_id, user=auth.current_user())
        except Exception as exc:
            st.error(str(exc))
            return
        _ws_stats(
            [
                {"label": "成员", "value": usage["members"], "note": chosen},
                {"label": "知识库", "value": usage["kbs"], "note": "归属该租户"},
                {"label": "Token", "value": usage["tokens"],
                 "note": f"LLM {usage['llm_calls']} 次 · API {usage['api_requests']} 次"},
                {"label": "本月费用", "value": f"¥{usage['cost']:.2f}", "note": "按计量汇总"},
            ],
            cols=2,
        )
        if usage["by_member"]:
            _ws_table(
                ["用户", "调用", "Token", "费用"],
                [
                    [row["username"], row["llm_calls"], row["tokens"], f"¥{row['cost']:.2f}"]
                    for row in usage["by_member"]
                ],
                num_cols=(1, 2, 3),
            )
        else:
            _ws_empty("该租户还没有成员用量。")

def _eco_billing_panel() -> None:
    _ws_lead(
        "套餐与账单",
        "金额全部由代码按套餐与计量算出；预览不算欠费，存档后才进入账单列表。",
    )
    plans = ecbilling.plans()
    _ws_table(
        ["套餐", "月费", "请求", "Token", "知识库", "席位"],
        [
            [row["name"], row["price_label"], row["requests"], row["tokens"],
             row["kbs"], row["members"]]
            for row in plans
        ],
        num_cols=(2, 3, 4, 5),
    )
    tenants = ectenant.visible(auth.current_user())
    if not tenants:
        _ws_empty("先建一个租户，再给它订阅套餐。")
        return
    options = {f"{row['name']}（{row['slug']}）": row["id"] for row in tenants}
    with st.container(key="ws_form_eco_bill"):
        st.html('<div class="ws-sub">变更订阅</div>')
        pick, months_col = st.columns([2.4, 1], vertical_alignment="bottom")
        chosen = pick.selectbox("租户", list(options), key="eco_bill_tenant")
        tenant_id = options[chosen]
        sub = ecbilling.current(tenant_id)
        plan_keys = {row["name"]: row["id"] for row in plans}
        plan_name = st.selectbox(
            "目标套餐", list(plan_keys), key="eco_bill_plan",
            index=list(plan_keys).index(sub["plan_name"])
            if sub.get("plan_name") in plan_keys else 0,
        )
        months = months_col.number_input(
            "月数", min_value=1, max_value=36, value=1, key="eco_bill_months"
        )
        if st.button("变更订阅", key="eco_bill_submit", type="primary"):
            try:
                ecbilling.subscribe(tenant_id, plan_keys[plan_name], months, auth.current_user())
                flash("ok", "订阅已更新")
                dialog_rerun()
            except Exception as exc:
                st.error(str(exc))
    try:
        preview = ecbilling.invoice(tenant_id, save=False)
        st.html(f'<div class="ws-sub">账单预览 · ¥{preview["amount"]:.2f}</div>')
        _ws_table(
            ["项目", "数量", "单价", "金额"],
            [
                [line["item"], line["qty"], line["unit"], line["amount"]]
                for line in preview["lines"]
            ],
            num_cols=(1, 2, 3),
        )
        st.caption(preview["note"])
        actions = st.columns([1, 1, 2.2], vertical_alignment="center")
        if actions[0].button("应用配额预览", key="eco_bill_quota"):
            try:
                st.json(ecbilling.apply_quotas(tenant_id, auth.current_user()))
            except Exception as exc:
                st.error(str(exc))
        if actions[1].button("存档账单", key="eco_bill_save", type="primary"):
            saved = ecbilling.invoice(tenant_id, save=True, user=auth.current_user())
            flash("ok", f"已存档 {saved['id']}")
            dialog_rerun()
    except Exception as exc:
        st.error(str(exc))

@st.dialog("平台生态", width="large")
def ecosystem_hub_dialog(kb_id: str, kb_name: str) -> None:
    """七项生态能力的统一入口。"""
    from src.config import ECOSYSTEM_ENABLED

    status = ecosys.status()
    _ws_lead(
        "市场、开发者、租户与计费",
        f"当前知识库：{kb_name} · 市场 {status.get('catalog', 0)} 个条目 · "
        f"事件 {status.get('events', 0)} 条",
    )
    _ws_stats(
        [
            {"label": "已装插件", "value": status.get("installed_plugins", 0),
             "note": f"技能 {status.get('installed_skills', 0)} 个"},
            {"label": "Agent 模板", "value": status.get("installed_agents", 0),
             "note": f"库模板 {status.get('installed_kbtemplates', 0)} 个"},
            {"label": "开发者", "value": status.get("developers", 0),
             "note": f"待审核 {status.get('pending_developers', 0)} 个",
             "tone": "warn" if status.get("pending_developers") else ""},
            {"label": "应用", "value": status.get("apps", 0),
             "note": f"启用 {status.get('active_apps', 0)} 个"},
            {"label": "租户", "value": status.get("tenants", 0),
             "note": f"成员 {status.get('members', 0)} 人"},
            {"label": "Webhook", "value": status.get("webhooks", 0), "note": "出站事件订阅"},
        ],
        cols=3,
    )
    if not ECOSYSTEM_ENABLED:
        st.warning("平台生态已关闭（ECOSYSTEM_ENABLED=false），历史记录仍可查看。")

    # 七个 tab 用两字名：原来的「知识库模板 / 开发者平台 / 订阅计费」
    # 加起来超过主区宽度，Streamlit 会把末尾折进一个 › 里，反而看不到。
    tabs = st.tabs(["插件", "技能", "Agent", "库模板", "开发者", "租户", "计费"])
    with tabs[0]:
        _eco_plugin_panel()
    with tabs[1]:
        _eco_skill_panel()
    with tabs[2]:
        _eco_agent_panel()
    with tabs[3]:
        _eco_kbtemplate_panel(kb_id, kb_name)
    with tabs[4]:
        _eco_developer_panel()
    with tabs[5]:
        _eco_tenant_panel()
    with tabs[6]:
        _eco_billing_panel()
