"""管理后台：用户 / 知识库 / Key / 日志 / 任务 / 模型 / 监控 / 评估。"""

from __future__ import annotations

from src.config import (
    EMBEDDING_MODEL,
    CHUNK_SIZE,
    CHUNK_OVERLAP,
    TOP_K,
    USE_RERANKER,
    RERANK_MODEL,
)
from pathlib import Path
from src import access, api_keys, auth, oplog
from datetime import datetime
import html
from src import kb as kbstore
import streamlit as st

from ..deps import (
    jobs,
    models,
    qa_cache,
)
from ..components import (
    flash,
)

_ADMIN_CSS = (Path(__file__).resolve().parents[3] / "assets" / "styles" / "admin.css").read_text(encoding="utf-8")

def _admin_users(me: auth.User) -> None:
    st.caption("创建账号、调整角色、禁用或重置密码。角色决定能看哪些库。")
    for user in auth.list_users():
        title = f"{user.display} · {auth.ROLE_LABEL.get(user.role, user.role)} · {user.username}"
        if user.disabled:
            title += " · 已禁用"
        with st.expander(title):
            cols = st.columns([1.2, 1, 1])
            role = cols[0].selectbox(
                "角色",
                list(auth.ROLE_RANK),
                index=list(auth.ROLE_RANK).index(user.role),
                format_func=lambda value: auth.ROLE_LABEL.get(value, value),
                key=f"adm_role_{user.id}",
            )
            if cols[0].button("保存角色", key=f"adm_saverole_{user.id}", use_container_width=True):
                try:
                    auth.set_role(user.id, role)
                    oplog.log("user_update", target=user.username, detail=f"角色 → {role}")
                    flash("ok", "角色已更新")
                    st.rerun()
                except auth.AuthError as exc:
                    st.error(str(exc))

            if cols[1].button(
                "启用" if user.disabled else "禁用",
                key=f"adm_toggle_{user.id}",
                use_container_width=True,
            ):
                try:
                    auth.set_disabled(user.id, not user.disabled)
                    oplog.log("user_update", target=user.username, detail="禁用/启用")
                    flash("ok", "状态已更新")
                    st.rerun()
                except auth.AuthError as exc:
                    st.error(str(exc))

            if cols[2].button("删除", key=f"adm_del_{user.id}", use_container_width=True):
                try:
                    auth.delete_user(user.id)
                    oplog.log("user_delete", target=user.username)
                    flash("ok", "用户已删除")
                    st.rerun()
                except auth.AuthError as exc:
                    st.error(str(exc))

            new_password = st.text_input(
                "重置密码", type="password", key=f"adm_pwd_{user.id}", placeholder="留空不改"
            )
            if st.button("保存新密码", key=f"adm_savepwd_{user.id}"):
                try:
                    auth.set_password(user.id, new_password)
                    flash("ok", "密码已重置")
                except auth.AuthError as exc:
                    st.error(str(exc))

    st.divider()
    with st.form("adm_new_user"):
        st.markdown("**新建用户**")
        c1, c2 = st.columns(2)
        username = c1.text_input("用户名", key="adm_new_username")
        name = c2.text_input("显示名称", key="adm_new_name")
        c3, c4 = st.columns(2)
        password = c3.text_input("初始密码", type="password", key="adm_new_password")
        role = c4.selectbox(
            "角色",
            list(auth.ROLE_RANK),
            index=1,
            format_func=lambda value: auth.ROLE_LABEL.get(value, value),
            key="adm_new_role",
        )
        if st.form_submit_button("创建", type="primary"):
            try:
                created = auth.create_user(username, password, role, name=name)
                oplog.log("user_create", target=created.username, detail=created.role)
                flash("ok", f"已创建用户「{created.username}」")
                st.rerun()
            except auth.AuthError as exc:
                st.error(str(exc))

def _admin_kb(me: auth.User) -> None:
    st.caption("租户隔离就落在这里：谁能看、谁能写、是否对全员开放。")
    all_kbs = kbstore.list_all_knowledge_bases()
    if not all_kbs:
        st.info("还没有知识库。")
        return

    kb_ids = [item["id"] for item in all_kbs]
    names = {item["id"]: item["name"] for item in all_kbs}
    if len(kb_ids) == 1:
        # 只有一个库时不必再摆个选择器，直接把库名当标题
        picked = kb_ids[0]
        st.markdown(
            "<div class='adm-kbname'>" + html.escape(names.get(picked, picked)) + "</div>",
            unsafe_allow_html=True,
        )
    else:
        picked = st.selectbox(
            "当前知识库",
            kb_ids,
            format_func=lambda value: names.get(value, value),
            key="adm_kb_pick",
        )
    info = access.summary(picked)
    m1, m2, m3 = st.columns(3)
    for col, label, value in (
        (m1, "所有者", info["owner"]),
        (m2, "文档", f"{kbstore.document_count(picked)} 篇"),
        (m3, "成员", f"{len(info['members'])} 人"),
    ):
        col.markdown(
            "<div class='adm-kv'><span>" + html.escape(label) + "</span><b>"
            + html.escape(str(value)) + "</b></div>",
            unsafe_allow_html=True,
        )

    if not access.can_manage(me, picked):
        st.warning("你没有这个库的管理权限，只能查看。")
        return

    visibility = st.radio(
        "可见性",
        [access.VIS_PRIVATE, access.VIS_PUBLIC],
        index=0 if info["visibility"] == access.VIS_PRIVATE else 1,
        format_func=lambda value: access.VIS_LABEL.get(value, value),
        horizontal=True,
        key=f"adm_vis_{picked}",
    )
    if visibility != info["visibility"]:
        access.set_visibility(picked, visibility)
        oplog.log("kb_visibility", target=names.get(picked, picked), kb_id=picked, detail=visibility)
        flash("ok", "可见性已更新")
        st.rerun()

    st.divider()
    st.markdown("**添加成员**")
    candidates = [user for user in auth.list_users() if user.id != info["owner_id"]]
    if not candidates:
        st.caption("没有可授权的其他用户。")
    else:
        c1, c2, c3 = st.columns([2, 1, 1], vertical_alignment="bottom")
        target = c1.selectbox(
            "用户",
            [user.id for user in candidates],
            format_func=lambda value: next(
                (u.display + "（" + u.username + "）" for u in candidates if u.id == value),
                value,
            ),
            key=f"adm_grant_user_{picked}",
        )
        level = c2.selectbox(
            "权限",
            [access.LEVEL_READ, access.LEVEL_WRITE],
            format_func=lambda value: access.LEVEL_LABEL.get(value, value),
            key=f"adm_grant_level_{picked}",
        )
        if c3.button("授权", key=f"adm_grant_{picked}", use_container_width=True):
            access.grant(picked, target, level, by=me)
            oplog.log("kb_grant", target=names.get(picked, picked), kb_id=picked, detail=f"{target}:{level}")
            flash("ok", "已授权")
            st.rerun()

    if info["members"]:
        st.markdown("**成员**")
        for row in info["members"]:
            c1, c2 = st.columns([3, 1], vertical_alignment="center")
            c1.caption(f"{row['name']}（{row['username']}） · {row['level_label']}")
            if c2.button("移除", key=f"adm_revoke_{picked}_{row['user_id']}"):
                access.revoke(picked, row["user_id"], by=me)
                oplog.log("kb_revoke", target=names.get(picked, picked), kb_id=picked, detail=row["username"])
                flash("ok", "已移除")
                st.rerun()

def _admin_keys(me: auth.User) -> None:
    st.caption("给外部应用用的访问凭据。明文只显示一次，服务端只存哈希。")
    plain = st.session_state.pop("adm_new_key", None)
    if plain:
        st.success("Key 已创建，请立刻保存——关闭后无法再次查看。")
        st.code(plain, language="text")

    users = auth.list_users()
    with st.form("adm_new_key_form"):
        st.markdown("**新建 Key**")
        c1, c2 = st.columns(2)
        name = c1.text_input("用途", key="adm_key_name", placeholder="例如：BI 报表只读")
        owner = c2.selectbox(
            "归属用户",
            [user.id for user in users],
            format_func=lambda value: next((u.display for u in users if u.id == value), value),
            key="adm_key_owner",
        )
        c3, c4 = st.columns(2)
        scopes = c3.text_input(
            "限定知识库（留空=该用户全部可见库）", key="adm_key_scopes", placeholder="kb-xxxxxxxx"
        )
        rpm = c4.number_input("每分钟上限", min_value=0, value=60, step=10, key="adm_key_rpm")
        if st.form_submit_button("创建", type="primary"):
            scope_list = [s.strip() for s in scopes.replace("，", ",").split(",") if s.strip()]
            entry, plaintext = api_keys.create_key(
                name or "API Key", owner, scopes=scope_list or ["*"], rpm=int(rpm) or None
            )
            oplog.log("key_create", target=entry["name"], detail=f"{owner} scope={entry['scopes']}")
            st.session_state.adm_new_key = plaintext
            st.rerun()

    keys = api_keys.list_keys(me)
    if not keys:
        st.caption("还没有 Key。")
        return
    for key in keys:
        with st.expander(f"{key['name']} · {key['preview']} · 调用 {key.get('calls', 0)} 次"):
            st.caption(
                f"归属：{key['user_id']} · scope：{key.get('scopes')} · "
                f"限流：{key.get('rpm') or '默认'} 次/分 · 最近使用：{key.get('last_used') or '从未'}"
            )
            if st.button("吊销", key=f"adm_revoke_key_{key['id']}"):
                api_keys.revoke(key["id"], me)
                oplog.log("key_revoke", target=key["name"])
                flash("ok", "已吊销")
                st.rerun()

def _admin_logs(me: auth.User) -> None:
    stats = oplog.stats()
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("今日操作", stats["today"])
    c2.metric("失败", stats["failed"])
    c3.metric("活跃用户", stats["users"])
    c4.metric("日志体积", f"{stats['file_mb']} MB")

    options = ["全部"] + list(oplog.ACTION_LABEL)
    picked = st.selectbox(
        "动作",
        options,
        format_func=lambda value: "全部" if value == "全部" else oplog.ACTION_LABEL[value],
        key="adm_log_action",
    )
    rows = oplog.recent(200, action=None if picked == "全部" else picked)
    if not rows:
        st.caption("没有记录。")
        return
    st.dataframe(
        [
            {
                "时间": row.get("ts"),
                "用户": row.get("username"),
                "动作": row.get("action_label"),
                "对象": row.get("target"),
                "知识库": row.get("kb_id"),
                "结果": "成功" if row.get("ok") else "失败",
                "耗时ms": row.get("ms"),
                "说明": row.get("detail"),
            }
            for row in rows
        ],
        use_container_width=True,
        hide_index=True,
        height=360,
    )

def _admin_jobs(me: auth.User) -> None:
    stats = jobs.stats()
    c1, c2, c3 = st.columns(3)
    c1.metric("排队中", stats["queued"] + stats["pending"])
    c2.metric("执行中", stats["running"])
    c3.metric("失败", stats["failed"])
    st.caption("大文件解析、批量导入、重建索引都会走这里，不阻塞界面。")

    rows = jobs.list_jobs(20, me)
    if not rows:
        st.caption("还没有任务。")
        return
    status_label = {"queued": "排队", "running": "执行中", "done": "完成", "failed": "失败", "cancelled": "已取消"}

    def _render_job(job: dict) -> None:
        text = (
            f"{job['title']} · {status_label.get(job['status'], job['status'])}"
            f" · {job.get('message', '')[:46]}"
        )
        pct = min(job.get("progress", 0), 100) / 100
        # 只有排队/失败才需要按钮，其余整行给进度条，不要留一列空白
        if job["status"] in ("queued", "failed"):
            bar_col, act_col = st.columns([1, 0.1], vertical_alignment="center")
            bar_col.progress(pct, text=text)
        else:
            act_col = None
            st.progress(pct, text=text)
        if job["status"] == "queued":
            if act_col.button("取消", key=f"adm_cancel_{job['id']}", use_container_width=True):
                jobs.cancel(job["id"])
                st.rerun()
        elif job["status"] == "failed":
            if act_col.button("重试", key=f"adm_retry_{job['id']}", use_container_width=True):
                try:
                    jobs.retry(job["id"])
                    flash("ok", f"已重新排队：{job['title']}")
                    st.rerun()
                except (KeyError, ValueError, PermissionError) as exc:
                    st.error(str(exc))

    # 在跑的和出错的留在明面上；已完成的会话记忆抽取一次几十条、内容还都一样，
    # 直接铺开会把整页吃掉，折起来只留一个计数。
    live = [job for job in rows if job["status"] in ("queued", "running", "failed")]
    finished = [job for job in rows if job["status"] not in ("queued", "running", "failed")]

    if live:
        for job in live:
            _render_job(job)
    else:
        st.caption("当前没有排队或执行中的任务。")

    if finished:
        with st.expander(f"已完成 · {len(finished)} 条", expanded=False):
            for job in finished:
                _render_job(job)

def _admin_models(me: auth.User) -> None:
    items = models.profiles()
    ids = [item["id"] for item in items]
    labels = {item["id"]: item.get("label", item["id"]) for item in items}
    current = models.active_id()
    picked = st.radio(
        "当前使用",
        ids,
        index=ids.index(current) if current in ids else 0,
        format_func=lambda value: labels.get(value, value),
        key="adm_model_pick",
    )
    if picked != current:
        models.set_active(picked)
        oplog.log("user_update", target=f"model:{picked}", detail="切换模型")
        flash("ok", f"已切换到 {labels.get(picked, picked)}")
        st.rerun()
    st.caption(
        f"当前模型名：{models.current_model_name()} · 切换后下一次提问立即生效，无需重启。"
    )

    st.divider()
    st.markdown("**连接测试**")
    test_target = st.selectbox(
        "测试档案",
        ids,
        index=ids.index(current) if current in ids else 0,
        format_func=lambda value: labels.get(value, value),
        key="adm_model_test_target",
    )
    if st.button("测试连接", key="adm_model_test", use_container_width=True):
        import time as _time

        with st.spinner("正在发送一条测试消息…"):
            started = _time.perf_counter()
            try:
                from src import langchain_llm

                reply = langchain_llm.chat_text(
                    [{"role": "user", "content": "回复「ok」两个字母即可。"}],
                    kind="probe",
                    profile_id=test_target,
                    timeout=20,
                    retries=0,
                    max_tokens=8,
                    record=False,
                ).strip()[:60]
                elapsed = (_time.perf_counter() - started) * 1000
                st.success(f"连接成功 · {elapsed:.0f} ms · 模型回复「{reply}」")
                oplog.log(
                    "model_switch",
                    target=f"test:{test_target}",
                    detail=f"连接测试 {elapsed:.0f}ms",
                )
            except Exception as exc:
                st.error(f"连接失败（{(_time.perf_counter() - started) * 1000:.0f} ms）：{exc}")

    st.divider()
    st.markdown("**调用状态（最近 24 小时）**")
    try:
        from src import telemetry as _telemetry

        day_stats = _telemetry.stats(24)
        if day_stats.get("calls"):
            st.dataframe(
                [
                    {
                        "模型": name or "（未标注）",
                        "次数": row["calls"],
                        "平均ms": row["avg_ms"],
                        "Token": row["tokens"],
                        "费用¥": row["cost"],
                    }
                    for name, row in day_stats.get("by_model", {}).items()
                ],
                use_container_width=True,
                hide_index=True,
            )
        else:
            st.caption("最近 24 小时还没有模型调用记录。")
    except Exception:
        st.caption("调用统计不可用。")

    st.caption(
        f"嵌入模型：{EMBEDDING_MODEL} · 切片 {CHUNK_SIZE}/{CHUNK_OVERLAP} · "
        f"重排：{RERANK_MODEL if USE_RERANKER else '未启用'}\n\n"
        "嵌入与重排模型绑定索引指纹，修改 .env 后需要「重建全部索引」才生效；"
        "LLM 档案则随时可切换。"
    )

    st.divider()
    with st.form("adm_model_form"):
        st.markdown("**新增 / 更新档案**")
        c1, c2 = st.columns(2)
        pid = c1.text_input("档案 id", key="adm_model_id", placeholder="local-ollama")
        label = c2.text_input("显示名称", key="adm_model_label", placeholder="本地 Qwen2.5")
        c3, c4 = st.columns(2)
        base_url = c3.text_input("base_url", key="adm_model_base", placeholder="http://127.0.0.1:11434/v1")
        model_name = c4.text_input("model", key="adm_model_name", placeholder="qwen2.5:7b")
        c5, c6 = st.columns(2)
        api_key = c5.text_input("api_key（本地可留空）", type="password", key="adm_model_key")
        temperature = c6.number_input(
            "temperature", min_value=0.0, max_value=1.5, value=0.2, step=0.1, key="adm_model_temp"
        )
        if st.form_submit_button("保存档案", type="primary"):
            try:
                models.save_profile(
                    {
                        "id": pid,
                        "label": label or pid,
                        "base_url": base_url,
                        "model": model_name,
                        "api_key": api_key,
                        "temperature": temperature,
                    }
                )
                flash("ok", "档案已保存")
                st.rerun()
            except models.ModelError as exc:
                st.error(str(exc))

    custom = [item for item in items if item["id"] != models.ENV_PROFILE_ID]
    if custom:
        target = st.selectbox(
            "删除自定义档案",
            [item["id"] for item in custom],
            format_func=lambda value: labels.get(value, value),
            key="adm_model_del",
        )
        if st.button("删除"):
            models.delete_profile(target)
            flash("ok", "已删除")
            st.rerun()

def _admin_monitor(me: auth.User) -> None:
    """模型调用量、延迟、Token 与费用；以及缓存 / 队列 / 存储后端状态。"""
    from src import db as dbmod
    from src import telemetry
    from src.vector_store import backend_info

    hours = st.selectbox(
        "时间窗口",
        [6, 24, 72, 168],
        index=1,
        format_func=lambda value: f"最近 {value} 小时",
        key="adm_mon_hours",
    )
    stats = telemetry.stats(hours)
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("模型调用", stats["calls"], f"失败 {stats['errors']}")
    c2.metric("平均延迟", f"{stats['latency_ms']['avg']:.0f} ms", f"P95 {stats['latency_ms']['p95']:.0f}")
    c3.metric("Token", f"{stats['tokens']['total']:,}")
    c4.metric("估算费用", f"¥{stats['cost']:.4f}")

    if stats["calls"] == 0:
        st.caption("这个窗口内还没有模型调用记录。问几个问题再回来看。")
    else:
        ttft = stats["ttft_ms"]["avg"]
        st.caption(
            f"流式首字平均 {ttft:.0f} ms · 未取到服务端 usage 的调用 "
            f"{stats['estimated_calls']} 条（已按字符估算）· 流水 {stats['log_mb']} MB"
        )
        if stats["hourly"]:
            st.bar_chart(
                {hour: value["calls"] for hour, value in stats["hourly"].items()},
                height=160,
            )

        left, right = st.columns(2)
        with left:
            st.markdown("**按调用类型**")
            st.dataframe(
                [
                    {
                        "类型": name,
                        "次数": row["calls"],
                        "平均ms": row["avg_ms"],
                        "Token": row["tokens"],
                        "费用¥": row["cost"],
                    }
                    for name, row in stats["by_kind"].items()
                ],
                use_container_width=True,
                hide_index=True,
            )
        with right:
            st.markdown("**按模型**")
            st.dataframe(
                [
                    {
                        "模型": name or "（未标注）",
                        "次数": row["calls"],
                        "平均ms": row["avg_ms"],
                        "Token": row["tokens"],
                        "费用¥": row["cost"],
                    }
                    for name, row in stats["by_model"].items()
                ],
                use_container_width=True,
                hide_index=True,
            )

        rows = telemetry.recent(30)
        st.markdown("**最近调用**")
        st.dataframe(
            [
                {
                    "时间": row.get("ts"),
                    "链路": row.get("trace") or "—",
                    "类型": row.get("kind"),
                    "模型": row.get("model"),
                    "耗时ms": row.get("latency_ms"),
                    "首字ms": row.get("ttft_ms"),
                    "Token": row.get("total_tokens"),
                    "费用¥": row.get("cost"),
                    "结果": "成功" if row.get("ok") else (row.get("error") or "失败"),
                }
                for row in reversed(rows)
            ],
            use_container_width=True,
            hide_index=True,
            height=240,
        )

    st.divider()
    st.markdown("**基础设施状态**")
    storage = dbmod.info()
    vector = backend_info()
    cache_stats = qa_cache.stats()
    job_stats = jobs.stats()
    st.dataframe(
        [
            {
                "组件": "业务数据",
                "后端": storage["label"],
                "状态": "正常" if storage["ok"] else "不可用",
                "说明": storage["target"],
            },
            {
                "组件": "向量库",
                "后端": vector.get("backend"),
                "状态": "正常" if vector.get("ready") else "不可用",
                "说明": vector.get("detail", ""),
            },
            {
                "组件": "问答缓存",
                "后端": cache_stats.get("backend"),
                "状态": "开启" if cache_stats.get("enabled") else "关闭",
                "说明": f"{cache_stats.get('entries')} 条，命中 {cache_stats.get('hits')} 次",
            },
            {
                "组件": "任务队列",
                "后端": job_stats.get("backend"),
                "状态": "开启" if job_stats.get("enabled") else "同步执行",
                "说明": f"排队 {job_stats.get('queued')}，执行中 {job_stats.get('running')}",
            },
        ],
        use_container_width=True,
        hide_index=True,
    )

    from src.logging_setup import paths as log_paths

    with st.expander("日志文件位置"):
        for name, path in log_paths().items():
            st.code(f"{name}: {path}", language="text")

def _admin_eval(me: auth.User) -> None:
    """检索指标与答案质量的自动评估。"""
    from src import evalkit

    evalkit.ensure_demo_dataset()
    items = evalkit.datasets()
    if not items:
        st.caption("还没有数据集。先在命令行执行：python eval.py init")
        return

    names = [item["name"] for item in items]
    picked = st.selectbox(
        "数据集",
        names,
        format_func=lambda name: f"{name}（{next(i['samples'] for i in items if i['name'] == name)} 条）",
        key="adm_eval_dataset",
    )
    path = next(item["path"] for item in items if item["name"] == picked)

    c1, c2, c3, c4, c5 = st.columns(
        [1.15, 0.8, 1.1, 0.9, 1], vertical_alignment="bottom"
    )
    mode = c1.selectbox("模式", ["both", "retrieval", "rag"], key="adm_eval_mode",
                        format_func=lambda v: {"both": "检索+答案", "retrieval": "只测检索",
                                               "rag": "只测答案"}[v])
    top_k = c2.number_input("Top K", 1, 20, TOP_K, key="adm_eval_topk")
    judge = c3.selectbox("答案判分", ["rule", "llm"], key="adm_eval_judge",
                         format_func=lambda v: "规则" if v == "rule" else "LLM 判分（花 token）")
    limit = c4.number_input("最多几条", 1, 200, 20, key="adm_eval_limit")
    # 主操作跟参数同一行，不再单独占一行、孤零零缩在左边
    run_now = c5.button(
        "运行评估", type="primary", key="adm_eval_run", use_container_width=True
    )

    st.caption(
        "检索指标需要数据集里标了 relevant_sources；答案指标需要 reference_answer / must_contain。"
        "演示数据集是占位符，请先用自己的问题替换。"
    )

    if run_now:
        with st.spinner("正在跑评估（只测检索很快，含生成会慢一些）…"):
            try:
                report = evalkit.run(
                    path,
                    kb_id=kbstore.active_kb_id(),
                    mode=mode,
                    top_k=int(top_k),
                    judge=judge,
                    limit=int(limit),
                )
                st.session_state["adm_eval_report"] = report
                oplog.log(
                    "eval",
                    target=report["id"],
                    user=me,
                    kb_id=report["kb_id"],
                    detail=f"{report['samples']} 条，综合 {report['summary'].get('overall_score')}",
                )
            except Exception as exc:
                st.error(f"评估失败：{exc}")

    report = st.session_state.get("adm_eval_report")
    if report:
        summary = report["summary"]
        retrieval = summary.get("retrieval") or {}
        answer = summary.get("answer") or {}

        def show(value, suffix=""):
            return "—" if value is None else f"{value}{suffix}"

        st.markdown(f"**{report['id']}** · {report['samples']} 条 · {report['duration_s']}s")
        c1, c2, c3, c4 = st.columns(4)
        c1.metric(f"Recall@{report['top_k']}", show(retrieval.get("recall@k")))
        c2.metric("MRR", show(retrieval.get("mrr")))
        c3.metric("NDCG", show(retrieval.get("ndcg@k")))
        c4.metric("综合分", show(summary.get("overall_score")))

        c5, c6, c7, c8 = st.columns(4)
        c5.metric("关键词覆盖", show(answer.get("keyword_coverage")))
        c6.metric("引用准确率", show(answer.get("citation_precision")))
        c7.metric("答案相似度", show(answer.get("similarity")))
        c8.metric("检索平均", show(retrieval.get("avg_ms"), " ms"))

        rows = []
        for item in report.get("items") or []:
            ret = item.get("retrieval") or {}
            ans = item.get("answer") or {}
            rows.append(
                {
                    "问题": item["question"][:40],
                    "Recall": ret.get("recall"),
                    "MRR": ret.get("mrr"),
                    "NDCG": ret.get("ndcg"),
                    "关键词": ans.get("contains"),
                    "引用准确": ans.get("citation_precision"),
                    "相似度": ans.get("similarity"),
                    "耗时ms": (ret.get("ms") or 0) + (ans.get("ms") or 0),
                }
            )
        st.dataframe(rows, use_container_width=True, hide_index=True, height=260)

    st.divider()
    st.markdown("**历史批次**")
    runs = evalkit.list_runs(10)
    if not runs:
        st.caption("还没有历史批次。")
    else:
        st.dataframe(
            [
                {
                    "批次": row["id"],
                    "知识库": row["kb_id"],
                    "模式": row["mode"],
                    "条数": row["samples"],
                    "综合分": (row.get("summary") or {}).get("overall_score"),
                    "时间": row["created_at"],
                }
                for row in runs
            ],
            use_container_width=True,
            hide_index=True,
        )

    st.divider()
    st.markdown("**用户反馈（答案质量）**")
    from src import feedback as feedback_store

    fb = feedback_store.summary()
    f1, f2, f3, f4 = st.columns(4)
    f1.metric("反馈总数", fb["total"])
    f2.metric("点赞", fb["good"])
    f3.metric("点踩", fb["bad"], f"差评率 {fb['bad_rate'] * 100:.0f}%")
    f4.metric("附正确答案", fb["corrected"], "可导出为评估用例")
    if fb["reasons"]:
        st.caption(
            "常见问题：" + " · ".join(f"{k} {v} 次" for k, v in fb["reasons"].items())
        )
    if st.button("把「点踩 + 正确答案」导出为评估数据集", key="adm_fb_export"):
        try:
            path = feedback_store.export_eval_dataset()
            flash("ok", f"已导出：{path.name}，评估数据集下拉框里选择它即可运行")
            st.rerun()
        except ValueError as exc:
            st.error(str(exc))
    recent_fb = feedback_store.list_recent(10)
    if recent_fb:
        st.dataframe(
            [
                {
                    "时间": datetime.fromtimestamp(item.get("ts", 0)).strftime("%m-%d %H:%M"),
                    "评价": "👍" if item.get("rating") == "good" else "👎",
                    "问题": str(item.get("question", ""))[:36],
                    "原因": "、".join(item.get("reasons") or []),
                    "库": item.get("kb_id", ""),
                }
                for item in recent_fb
            ],
            use_container_width=True,
            hide_index=True,
            height=220,
        )

@st.dialog("管理后台", width="large")
def open_admin() -> None:
    me = auth.peek_user() or auth.SYSTEM
    role_label = auth.ROLE_LABEL.get(me.role, me.role)
    # 8 个分区各配一个两字短名：分段控件里放得下，也不会被折叠进「更多」。
    sections = [
        ("用户", "users", _admin_users),
        ("知识库", "kb", _admin_kb),
        ("Key", "keys", _admin_keys),
        ("日志", "logs", _admin_logs),
        ("任务", "jobs", _admin_jobs),
        ("模型", "models", _admin_models),
        ("监控", "monitor", _admin_monitor),
        ("评估", "eval", _admin_eval),
    ]
    with st.container(key="admin_shell"):
        st.html(_ADMIN_CSS)
        st.html(
            '<div class="adm-sub">'
            f'<span class="adm-pill">{html.escape(me.display)}</span>'
            + (
                ""
                if str(role_label) == me.display
                else f'<span class="adm-pill">{html.escape(str(role_label))}</span>'
            )
            + f'<span class="adm-pill">{html.escape(models.describe())}</span>'
            "</div>"
        )
        tabs = st.tabs([label for label, _, _ in sections])
        for (_, slug, render), tab in zip(sections, tabs):
            with tab, st.container(key=f"admcard_{slug}"):
                render(me)
