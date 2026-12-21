"""企业集成弹窗：IM / 邮件 / 数据库 / REST / 出站 / MCP。"""

from __future__ import annotations

from pathlib import Path
from src import auth
import json
import streamlit as st

from ..deps import (
    integ,
)
from ..components import (
    _ws_stats,
    flash,
)

_INTEG_TABS = [
    ("wecom", "企业微信"),
    ("dingtalk", "钉钉"),
    ("feishu", "飞书"),
    ("email", "邮件接入"),
    ("database", "数据库"),
    ("rest", "业务系统"),
    ("internal", "内部系统"),
    ("mcp", "MCP"),
]

_INTEG_FIELDS = {
    "wecom": ["webhook", "token", "aes_key", "kb_id"],
    "dingtalk": ["webhook", "secret", "app_secret", "kb_id", "verify_mode"],
    "feishu": ["webhook", "secret", "verification_token", "encrypt_key", "app_id", "app_secret", "kb_id"],
    "email": ["host", "port", "user", "password", "folder", "only_unread", "kb_id", "tags"],
    "database": ["driver", "dsn", "query", "key_column", "watermark_column", "name_prefix", "kb_id", "tags"],
    "rest": ["url", "method", "headers", "json_path", "key_field", "title_field", "body_fields", "name_prefix", "kb_id", "tags"],
    "internal": ["callback_url", "secret", "events"],
    "mcp": ["expose_kb", "kb_id", "servers"],
}

_INTEG_HINTS = {
    "wecom": "群机器人 webhook 用来**回发答案**；token + aes_key 用来**校验并解密**回调解密。",
    "dingtalk": "webhook 用于回发；若你的应用不校验签名，把 verify_mode 设成 token 或 none。",
    "feishu": "未配 Encrypt Key 时走明文事件，只需 verification_token；配了加密才需要 AES。",
    "email": "密码建议放环境变量 INTEGRATIONS_EMAIL_PASSWORD；only_unread=true 只取未读邮件。",
    "database": "SQL 只允许 SELECT/WITH。可用占位符 {watermark} 与 {limit} 做增量。",
    "rest": "json_path 支持 data.items 这种点号路径；body_fields 留空表示整条记录都入库。",
    "internal": "知识库入库/问答时推事件给内部系统，带 X-MyRAG-Signature（HMAC-SHA256）。",
    "mcp": "把本平台当 MCP server 用；下面的片段可直接贴到 Claude Desktop / Cursor 配置里。",
}

_INTEG_BADGE = {"im": "消息入口", "pull": "内容入口", "both": "双向"}

_INTEG_EVENT_KIND = {
    "wecom": "callback", "dingtalk": "callback", "feishu": "callback",
    "email": "email_sync", "database": "db_sync", "rest": "rest_sync",
    "internal": "internal_push", "mcp": "mcp",
}

def _integ_events(kind: str = "", limit: int = 5, source: str = "") -> None:
    """按事件类型筛最近流水。

    入库类事件统一记成 `ingest`（带 source 字段），所以邮件/数据库这些
    「内容入口」要同时认 source，否则永远显示「还没有事件记录」。
    """
    rows = integ.status().get("events") or []
    if kind or source:
        rows = [
            row
            for row in rows
            if (kind and kind in str(row.get("kind") or ""))
            or (source and str(row.get("source") or "") == source)
        ]
    if not rows:
        st.caption("还没有事件记录。")
        return
    for row in rows[:limit]:
        flag = "✓" if row.get("ok") else "×"
        st.caption(
            f"{flag} {row.get('ts')} · {row.get('kind')} · {str(row.get('detail') or '')[:70]}"
        )

def _integ_editor(name: str, kb_id: str) -> None:
    """JSON 配置编辑器：字段少、变化快，写小表单反而不如直接给 JSON 清楚。"""
    cfg = (integ.load_config().get(name) or {})
    keep = {key: cfg.get(key) for key in _INTEG_FIELDS[name] if key in cfg}
    st.caption("配置字段：" + "、".join(f"`{f}`" for f in _INTEG_FIELDS[name]))
    text = st.text_area(
        "配置 JSON",
        value=json.dumps(keep, ensure_ascii=False, indent=2),
        height=215,
        key=f"integ_cfg_{name}",
        help="密钥在这里填写也可以，但更推荐用环境变量；展示时会自动打码。",
    )
    # 两个动作按钮放进同一条横排：按内容定宽、间距 12px。
    # 之前按 [1,1,3] 分栏，两个按钮之间空出 90px，看着像两件事；
    # 改成 use_container_width 又会在助手打开（中栏 447px）时把字挤成「保存…」。
    with st.container(horizontal=True, gap="small"):
        save_clicked = st.button(
            "保存配置", key=f"integ_save_{name}", type="primary", width="content"
        )
        test_clicked = st.button("测试连通", key=f"integ_test_{name}", width="content")
    if save_clicked:
        try:
            payload = json.loads(text or "{}")
            if not isinstance(payload, dict):
                raise ValueError("必须是 JSON 对象")
            integ.save_section(name, payload)
            flash("ok", f"{_INTEG_TABS[[k for k, _ in _INTEG_TABS].index(name)][1]}配置已保存")
            st.rerun()
        except Exception as exc:
            st.error(f"保存失败：{type(exc).__name__}: {exc}")
    if test_clicked:
        with st.spinner("正在测试…"):
            result = integ.test(name)
        if result.get("ok"):
            st.success("连通正常：" + json.dumps(result.get("detail") or {}, ensure_ascii=False)[:300])
        else:
            st.error(result.get("error") or "测试失败")

def _integ_pull_panel(name: str, kb_id: str) -> None:
    """内容入口（邮件 / 数据库 / 业务系统）的预览 + 同步。"""
    limit = st.number_input(
        "本次最多同步条数", 1, 200, 20, 1, key=f"integ_limit_{name}"
    )
    c1, c2, _pad = st.columns([1, 1, 3])
    if c1.button("预览（不入库）", key=f"integ_preview_{name}"):
        with st.spinner("读取中…"):
            if name == "email":
                result = integ.sync("email", dry_run=True, limit=int(limit))
            elif name == "database":
                from src.integrations import db_source

                result = db_source.preview(limit=3)
            else:
                from src.integrations import rest_source

                result = rest_source.preview(limit=3)
        if not result.get("ok"):
            st.error(result.get("error") or "预览失败")
        elif name == "email":
            st.caption(f"待处理 {result.get('scanned', 0)} 封邮件")
            for item in (result.get("items") or [])[:5]:
                st.markdown(
                    f"- 《{item['subject']}》 · {item.get('from', '')} · {item.get('date', '')}"
                    f" · 正文 {item.get('body_chars', 0)} 字 · 附件 {len(item.get('attachments') or [])}"
                )
        else:
            st.caption(f"取到 {result.get('count', result.get('records', 0))} 条")
            st.json(result.get("rows") or result.get("records") or [])

    if c2.button("同步入库", key=f"integ_sync_{name}", type="primary", use_container_width=True):
        with st.spinner("同步中，首次会比较慢…"):
            result = integ.sync(name, dry_run=False, limit=int(limit))
        if not result.get("ok"):
            st.error(result.get("error") or "同步失败")
        else:
            applied = result.get("applied") or []
            failed = result.get("failed") or []
            st.success(f"入库 {len(applied)} 条" + (f"，失败 {len(failed)} 条" if failed else ""))
            for row in applied[:8]:
                st.caption(f"· {row.get('name') or row.get('key')} → {row.get('status')}")
            for row in failed[:5]:
                st.caption(f"× {row}")
            st.rerun()

def _integ_im_panel(name: str, kb_id: str) -> None:
    row = (integ.status().get("items") or {}).get(name) or {}
    # 三个都是布尔状态，用「小字号状态卡」而不是 st.metric：
    # 23px 的「无」既不好读，也不该和真正的大数字平起平坐。
    _ws_stats([
        {"label": "配置", "value": "已就绪" if row.get("configured") else "待配置",
         "note": "密钥与回调参数" if row.get("configured") else "填入下方 JSON 后保存",
         "small": True, "tone": "" if row.get("configured") else "warn"},
        {"label": "出站（回发）", "value": "有" if row.get("outbound") else "无",
         "note": "助手主动推送到群", "small": True},
        {"label": "入站（回调）", "value": "有" if row.get("inbound") else "无",
         "note": "平台事件回传入库", "small": True},
    ], cols=3)
    path = row.get("path") or f"/webhook/{name}"
    st.caption(
        "回调地址：`https://<你的公网域名>" + path + "`  —— 把它填到平台后台的事件订阅里。"
        "本地调试可用内网穿透，签名校验用的是同一套算法。"
    )
    _integ_editor(name, kb_id)

@st.dialog("企业集成", width="large")
def integrations_hub_dialog(kb_id: str, kb_name: str) -> None:
    summary = integ.summary()
    # 配置路径只显示末两级目录：整条 C:\Users\... 有 90 多字符，一行铺满还会折行，
    # 把标题区挤成两行灰字，页面上最显眼的反而是一个本机路径。
    conf_path = str(integ.status().get("config_path") or "")
    short_path = "…/" + "/".join(Path(conf_path).parts[-2:]) if conf_path else ""
    st.caption(
        f"当前知识库：**{kb_name}** · {summary['configured']}/{summary['total']} 项已配置 · "
        f"配置在 `{short_path}`（密钥建议走环境变量，界面只显示打码值）"
    )
    if not summary["enabled"]:
        st.warning("集成总开关已关闭（INTEGRATIONS_ENABLED=false），回调会直接返回 503。")

    tabs = st.tabs([label for _, label in _INTEG_TABS])
    for tab, (name, label) in zip(tabs, _INTEG_TABS):
        with tab:
            meta = next(x for x in integ.catalog() if x["id"] == name)
            st.markdown(
                f"**{meta['summary']}** · {_INTEG_BADGE.get(meta['kind'], meta['kind'])}"
            )
            st.caption(_INTEG_HINTS[name] + f" 密钥环境变量前缀：`{meta['env']}_*`")

            if name in {"wecom", "dingtalk", "feishu"}:
                _integ_im_panel(name, kb_id)
            elif name in {"email", "database", "rest"}:
                _integ_editor(name, kb_id)
                st.divider()
                _integ_pull_panel(name, kb_id)
            elif name == "internal":
                _integ_editor(name, kb_id)
                st.divider()
                if st.button("发一条测试事件", key="integ_internal_test", use_container_width=True):
                    from src.integrations import rest_source

                    result = rest_source.push_event("integration_test", {"message": "连通性测试"})
                    if result.get("sent"):
                        st.success("已推送，对方应能收到 integration_test 事件。")
                    else:
                        st.warning(result.get("reason") or "推送失败")
            else:  # mcp
                st.code(
                    json.dumps(
                        integ.mcp_config_snippet(kb_id, auth.current_user().username),
                        ensure_ascii=False,
                        indent=2,
                    ),
                    language="json",
                )
                tools = (integ.status().get("items") or {}).get("mcp", {}).get("tools") or []
                st.caption("暴露的工具：" + "、".join(f"`{t}`" for t in tools))
                clients = (integ.status().get("items") or {}).get("mcp", {}).get("clients") or []
                st.caption(
                    "已接的外部 MCP server：" + ("、".join(clients) if clients else "无（在 data/agent/mcp_servers.json 里加）")
                )
                st.caption(
                    "命令行直连自测：`echo '{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/list\"}' "
                    "| python -m src.integrations.mcp_server`"
                )

            st.divider()
            st.caption("最近事件")
            _integ_events(kind=_INTEG_EVENT_KIND.get(name, name), source=name)
