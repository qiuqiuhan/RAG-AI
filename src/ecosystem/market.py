"""四类市场：插件 / 技能 / Agent 模板 / 知识库模板。

设计上把它们做成四层而不是一个大列表：
    知识库模板 = 一套检索与切片配置，用来「从模板建库」
    Agent 模板 = 一组工具白名单 + 系统提示，用来「从模板起 Agent」
    技能模板   = 一份可直接执行的 skill.json，装进既有的技能覆盖目录
    插件       = 把上面三者打包，附带工作流，一键装一整套

为什么不直接往数据库塞模板：模板是产品内容，跟代码一起发版最稳；用户改过的东西
落在 data/ecosystem 的记录里，升级不会把自定义内容冲掉。卸载时只删带市场标记的
文件，绝不碰用户自己建的知识库 —— 删库是不可逆的，插件市场不配拥有这个权力。
"""

from __future__ import annotations

from src import access, oplog, rbac
from src import kb as kbstore
from src import skills as skillstore
from src import workflows as workflowstore
from src.agent import registry as tool_registry
from src.config import ECOSYSTEM_ENABLED
from src.ecosystem import store

# ---------------- 市场内容（随代码发版） ----------------

SKILL_TEMPLATES: list[dict] = [
    {
        "id": "mkt_ticket_triage",
        "name": "工单智能分诊",
        "icon": "🎫",
        "category": "售后",
        "description": "从售后工单里抽出产品型号、故障现象、严重级别与建议处理动作",
        "inputs": [
            {
                "key": "question",
                "label": "工单内容",
                "type": "question",
                "required": True,
                "placeholder": "把客户提交的工单原文粘贴进来",
            }
        ],
        "retrieval": {"mode": "kb", "top_k": 5},
        "tools": ["kb_search"],
        "system": "你是售后工单分诊助手。只依据知识库资料判断，不确定的字段写「待确认」，不要编造。",
        "template": (
            "请对下面的工单做分诊，用 Markdown 输出四行：\n"
            "**产品型号**：\n**故障现象**：\n**严重级别**：高/中/低 + 一句理由\n"
            "**建议动作**：\n\n资料：\n{context}\n\n工单：{question}\n\n"
            "要求：型号、时限、金额按资料原文照抄；资料没有依据的字段写「待确认」。"
        ),
    },
    {
        "id": "mkt_policy_check",
        "name": "制度条款核对",
        "icon": "📋",
        "category": "合规",
        "description": "把一段做法逐条对照制度原文，标出符合、不符合与缺少依据的地方",
        "inputs": [
            {
                "key": "question",
                "label": "待核对的做法",
                "type": "question",
                "required": True,
                "placeholder": "例如：项目组计划把差旅住宿标准提高到每晚 800 元",
            }
        ],
        "retrieval": {"mode": "kb", "top_k": 6},
        "tools": ["kb_search"],
        "system": "你是制度核对助手。逐条引用制度原文，不做法律解释，也不替使用者下最终结论。",
        "template": (
            "依据资料逐条核对下面的做法，输出表格：做法 | 制度原文 | 结论(符合/不符合/无依据) | 出处。\n\n"
            "资料：\n{context}\n\n待核对：{question}\n\n"
            "要求：只引用资料里存在的话；制度之间没有统一口径时，把两种口径都列出来。"
        ),
    },
    {
        "id": "mkt_meeting_brief",
        "name": "会议材料提炼",
        "icon": "📝",
        "category": "办公",
        "description": "从会议记录里提炼结论、待办、责任人与时间节点",
        "inputs": [
            {
                "key": "question",
                "label": "会议记录",
                "type": "question",
                "required": True,
                "placeholder": "粘贴会议纪要原文",
            }
        ],
        "retrieval": {"mode": "kb", "top_k": 3},
        "tools": ["kb_search"],
        "system": "你是会议材料提炼助手。只做归纳，不补写没提到的责任人和时间。",
        "template": (
            "把下面的会议记录整理成四段：结论 / 待办 / 责任人 / 时间节点。\n\n"
            "补充资料：\n{context}\n\n会议记录：{question}\n\n"
            "要求：每条待办一行；没有明确责任人或时间就写「未提及」，不要推测。"
        ),
    },
    {
        "id": "mkt_contract_risk",
        "name": "合同风险点速览",
        "icon": "🔍",
        "category": "合规",
        "description": "按知识库里的评审口径列出合同值得复核的条款，仅作线索不作法律意见",
        "inputs": [
            {
                "key": "question",
                "label": "合同片段",
                "type": "question",
                "required": True,
                "placeholder": "粘贴需要复核的合同条款",
            }
        ],
        "retrieval": {"mode": "kb", "top_k": 5},
        "tools": ["kb_search"],
        "system": "你是合同复核线索整理助手。输出必须带「仅供参考，不构成法律意见」的提示。",
        "template": (
            "按资料里的评审口径，列出下面合同片段中值得人工复核的点。\n\n"
            "评审口径：\n{context}\n\n合同片段：{question}\n\n"
            "要求：每个风险点写「条款原文 → 复核理由」；结尾单独一行写明"
            "「仅供参考，不构成法律意见，请由法务最终判断」。"
        ),
    },
]

AGENT_TEMPLATES: list[dict] = [
    {
        "id": "tpl_service",
        "name": "售后诊断员",
        "icon": "🛠",
        "description": "只查知识库、按原文回答的售后助手，适合一线客服",
        "role": "researcher",
        "risk": "read",
        "tools": ["kb_search", "kb_list_documents", "kb_read_document"],
        "system": (
            "你是售后诊断员。先查知识库再回答；型号、期限、金额必须原样引用；"
            "资料不足时明确说明，不用常识补全。"
        ),
        "goals": ["SC-55 保修多久", "上门服务包含哪些内容", "常见故障怎么处理"],
    },
    {
        "id": "tpl_auditor",
        "name": "口径核对员",
        "icon": "⚖️",
        "description": "对照制度原文逐条核对，发现多种口径时并列展示",
        "role": "reviewer",
        "risk": "read",
        "tools": ["kb_search", "kb_read_document"],
        "system": (
            "你是口径核对员。每个结论都要给出原文片段；不同文档说法不一致时并列列出，"
            "不自行选一个「更对的」。"
        ),
        "goals": ["对比各库的保修期口径", "核对差旅标准是否与制度一致"],
    },
    {
        "id": "tpl_analyst",
        "name": "知识洞察员",
        "icon": "📊",
        "description": "检索后调用既有技能做归纳，产出带出处的简要分析",
        "role": "analyst",
        "risk": "read",
        "tools": ["kb_search", "run_skill"],
        "system": (
            "你是知识洞察员。数字与结论必须来自检索或技能产出；"
            "描述性统计之外不要声称因果关系。"
        ),
        "goals": ["总结投诉高频问题", "提炼会议待办", "列出合同复核线索"],
    },
]

KB_TEMPLATES: list[dict] = [
    {
        "id": "kbt_support",
        "name": "产品售后库",
        "description": "FAQ / 保修政策 / 故障处理，按段落切片，检索宽一些",
        "chunk_strategy": "paragraph",
        "top_k": 5,
        "filters": {},
        "visibility": "private",
        "tags": ["售后", "FAQ"],
        "hints": ["保修政策", "服务承诺", "故障排查"],
    },
    {
        "id": "kbt_policy",
        "name": "制度合规库",
        "description": "制度条文按标题切片，保留章节层级，便于逐条引用",
        "chunk_strategy": "heading",
        "top_k": 6,
        "filters": {},
        "visibility": "private",
        "tags": ["制度", "合规"],
        "hints": ["差旅标准", "审批权限", "保密要求"],
    },
    {
        "id": "kbt_report",
        "name": "数据报表库",
        "description": "表格类资料多，按行切片并重复表头，检索时优先表格片段",
        "chunk_strategy": "table",
        "top_k": 4,
        "filters": {"doc_types": ["sheet", "csv", "pdf"]},
        "visibility": "private",
        "tags": ["报表", "指标"],
        "hints": ["月度销售", "经营指标", "统计口径"],
    },
]

WORKFLOW_TEMPLATES: list[dict] = [
    {
        "id": "wf-mkt-triage",
        "name": "工单分诊流水线",
        "description": "先检索售后资料，再由模型输出结构化分诊结果",
        "steps": [
            {
                "name": "查售后资料",
                "type": "skill",
                "skill": "mkt_ticket_triage",
                "values": {},
            },
            {
                "name": "整理分诊结论",
                "type": "llm",
                "prompt": "把上一步结果压缩成三行：严重级别 / 建议动作 / 依据文档。\n\n{prev}",
            },
        ],
    },
    {
        "id": "wf-mkt-compare",
        "name": "材料对照流水线",
        "description": "抽取要点后再做逐条对照，适合制度与合同场景",
        "steps": [
            {
                "name": "提炼要点",
                "type": "skill",
                "skill": "mkt_policy_check",
                "values": {},
            },
            {
                "name": "汇总结论",
                "type": "llm",
                "prompt": "把上一步的核对表改写成一段结论，并保留每条出处。\n\n{prev}",
            },
        ],
    },
]

PLUGINS: list[dict] = [
    {
        "id": "plug_support",
        "name": "售后支持包",
        "version": "1.0.0",
        "category": "业务套件",
        "description": "工单分诊技能 + 分诊工作流 + 售后诊断 Agent + 售后知识库模板",
        "requires": ["query", "skill", "workflow"],
        "risk": "read",
        "items": [
            {"kind": "skill", "id": "mkt_ticket_triage"},
            {"kind": "workflow", "id": "wf-mkt-triage"},
            {"kind": "agent", "id": "tpl_service"},
            {"kind": "kbtemplate", "id": "kbt_support"},
        ],
    },
    {
        "id": "plug_compliance",
        "name": "合规审查包",
        "version": "1.0.0",
        "category": "业务套件",
        "description": "制度核对 + 合同复核技能，口径核对 Agent 与制度库模板",
        "requires": ["query", "skill"],
        "risk": "read",
        "items": [
            {"kind": "skill", "id": "mkt_policy_check"},
            {"kind": "skill", "id": "mkt_contract_risk"},
            {"kind": "agent", "id": "tpl_auditor"},
            {"kind": "kbtemplate", "id": "kbt_policy"},
        ],
    },
    {
        "id": "plug_insight",
        "name": "知识洞察包",
        "version": "1.0.0",
        "category": "业务套件",
        "description": "会议提炼技能 + 材料对照工作流 + 洞察 Agent + 报表库模板",
        "requires": ["query", "skill", "workflow"],
        "risk": "read",
        "items": [
            {"kind": "skill", "id": "mkt_meeting_brief"},
            {"kind": "workflow", "id": "wf-mkt-compare"},
            {"kind": "agent", "id": "tpl_analyst"},
            {"kind": "kbtemplate", "id": "kbt_report"},
        ],
    },
]

_CATALOGS = {
    "plugin": PLUGINS,
    "skill": SKILL_TEMPLATES,
    "agent": AGENT_TEMPLATES,
    "kbtemplate": KB_TEMPLATES,
    "workflow": WORKFLOW_TEMPLATES,
}
_LABEL = {
    "plugin": "插件",
    "skill": "技能",
    "agent": "Agent 模板",
    "kbtemplate": "知识库模板",
    "workflow": "工作流模板",
}
_BRIEF = {
    "plugin": ("id", "name", "version", "category", "description", "risk", "requires"),
    "skill": ("id", "name", "icon", "category", "description"),
    "agent": ("id", "name", "icon", "description", "role", "risk", "tools"),
    "kbtemplate": (
        "id", "name", "description", "chunk_strategy", "top_k", "tags"
    ),
    "workflow": ("id", "name", "description"),
}


def _require_enabled() -> None:
    if not ECOSYSTEM_ENABLED:
        raise PermissionError("平台生态已关闭（ECOSYSTEM_ENABLED=false）。")


def require_enabled() -> None:
    _require_enabled()


def catalog(kind: str = "") -> list[dict]:
    """市场目录。列表只返回摘要，详情走 detail()，避免界面一次拉一堆提示词。"""
    # 工作流是插件的内部组成，不单列成第五个市场；detail("workflow", ...) 仍可用。
    kinds = [kind] if kind else [name for name in _CATALOGS if name != "workflow"]
    rows: list[dict] = []
    for name in kinds:
        items = _CATALOGS.get(name, [])
        fields = _BRIEF.get(name, ("id", "name", "description"))
        for item in items:
            row = {key: item.get(key) for key in fields}
            row["kind"] = name
            row["label"] = _LABEL.get(name, name)
            installed = store.get(name, str(item.get("id") or ""))
            row["installed"] = bool(installed)
            row["installed_at"] = (installed or {}).get("created_text", "")
            rows.append(row)
    return rows


def detail(kind: str, item_id: str) -> dict:
    items = _CATALOGS.get(kind, [])
    for item in items:
        if item.get("id") == item_id:
            return dict(item)
    raise KeyError(f"找不到{kind}「{item_id}」")


def kinds() -> list[dict]:
    return [
        {"id": key, "name": label, "count": len(_CATALOGS[key])}
        for key, label in _LABEL.items()
    ]


# ---------------- 技能 / Agent / 知识库模板 ----------------


def install_skill(skill_id: str, user=None) -> dict:
    _require_enabled()
    payload = detail("skill", skill_id)
    existing = store.get("skill", skill_id)
    if existing:
        return existing
    # 装进既有技能覆盖目录，界面「AI 能力中心」立刻能看到，不需要生态自己再造一套执行器
    skillstore.save_skill(payload)
    row = store.save(
        "skill",
        {
            "id": skill_id,
            "skill_id": skill_id,
            "name": payload["name"],
            "market_version": "1.0.0",
            "installed_by": getattr(user, "id", ""),
        },
    )
    oplog.log("eco_plugin_install", target=skill_id, user=user, detail="市场技能安装")
    store.log_event("skill_install", skill_id=skill_id, user_id=row["installed_by"])
    return row


def uninstall_skill(skill_id: str, user=None) -> bool:
    if not store.get("skill", skill_id):
        return False
    skillstore.delete_skill(skill_id)
    store.delete("skill", skill_id)
    store.log_event("skill_uninstall", skill_id=skill_id, user_id=getattr(user, "id", ""))
    return True


def install_workflow(workflow_id: str, user=None) -> dict:
    _require_enabled()
    payload = detail("workflow", workflow_id)
    existing = store.get("workflow", workflow_id)
    if existing:
        return existing
    workflowstore.save_workflow(payload)
    return store.save(
        "workflow",
        {
            "id": workflow_id,
            "workflow_id": workflow_id,
            "name": payload["name"],
            "installed_by": getattr(user, "id", ""),
        },
    )


def install_agent_template(template_id: str, user=None) -> dict:
    _require_enabled()
    payload = detail("agent", template_id)
    existing = store.get("agent", template_id)
    if existing:
        return existing
    # 只保留真实存在的工具名。模板随代码发版，工具注册表却可能因环境不同而缺几个，
    # 悬空的工具名会让 Agent 第一轮就报 tool not found。
    known = {item.name for item in tool_registry.all_tools()}
    tools = [name for name in payload.get("tools", []) if name in known]
    row = store.save(
        "agent",
        {
            "id": template_id,
            "name": payload["name"],
            "role": payload.get("role", ""),
            "risk": payload.get("risk", "read"),
            "system": payload.get("system", ""),
            "tools": tools,
            "missing_tools": [name for name in payload.get("tools", []) if name not in known],
            "goals": payload.get("goals", []),
            "installed_by": getattr(user, "id", ""),
        },
    )
    store.log_event("agent_install", agent_id=template_id, user_id=row["installed_by"])
    return row


def agent_config(template_id: str, kb_id: str = "") -> dict:
    """给 Agent 主循环用的配置：allow_tools 直接可喂给 run_agent()。"""
    row = store.get("agent", template_id) or install_agent_template(template_id)
    return {
        "id": row["id"],
        "name": row["name"],
        "role": row.get("role", ""),
        "risk": row.get("risk", "read"),
        "allow_tools": list(row.get("tools") or []),
        "system": row.get("system", ""),
        "kb_id": kb_id,
    }


def install_kbtemplate(template_id: str, user=None) -> dict:
    _require_enabled()
    payload = detail("kbtemplate", template_id)
    existing = store.get("kbtemplate", template_id)
    if existing:
        return existing
    return store.save(
        "kbtemplate",
        {
            "id": template_id,
            "name": payload["name"],
            "chunk_strategy": payload.get("chunk_strategy", "paragraph"),
            "top_k": int(payload.get("top_k") or 4),
            "filters": payload.get("filters") or {},
            "tags": payload.get("tags") or [],
            "installed_by": getattr(user, "id", ""),
        },
    )


def create_kb_from_template(template_id: str, name: str, user=None) -> dict:
    """从模板建库：库是真的建，检索配置写进生态记录，不悄悄改全局切片策略。"""
    _require_enabled()
    tpl = detail("kbtemplate", template_id)
    install_kbtemplate(template_id, user)
    title = str(name or "").strip() or tpl["name"]
    created = kbstore.create_knowledge_base(title, tpl.get("description", ""))
    kb_id = str(created.get("id") or "")
    if not kb_id:
        raise RuntimeError("知识库创建成功但没有返回 id，请检查 kb 模块。")
    # 私有 + 模板标签，避免模板库一建出来就对所有人可见
    kbstore_access = access
    kbstore_access.set_visibility(kb_id, tpl.get("visibility") or "private")
    config = store.save(
        "kbtconfig",
        {
            "id": kb_id,
            "kb_id": kb_id,
            "template_id": template_id,
            "name": title,
            "chunk_strategy": tpl.get("chunk_strategy", "paragraph"),
            "top_k": int(tpl.get("top_k") or 4),
            "filters": tpl.get("filters") or {},
            "tags": tpl.get("tags") or [],
            "created_by": getattr(user, "id", ""),
        },
    )
    oplog.log("eco_kb_from_template", target=kb_id, user=user, detail=template_id)
    store.log_event("kb_from_template", kb_id=kb_id, template_id=template_id)
    return config


def kb_config(kb_id: str) -> dict | None:
    return store.get("kbtconfig", kb_id)


def retrieve_for_template(query: str, kb_id: str, top_k: int | None = None) -> list[dict]:
    """按模板配置检索，仍走 access 闸门；配置只是参数，不是绕过权限的旁路。"""
    from src import retriever

    access.assert_read(kb_id)
    config = kb_config(kb_id) or {}
    return retriever.retrieve(
        query,
        top_k=int(top_k or config.get("top_k") or 4),
        filters=config.get("filters") or None,
        kb_id=kb_id,
    )


# ---------------- 插件市场 ----------------


def _check_requires(plugin: dict, user=None) -> None:
    for capability in plugin.get("requires") or []:
        if not rbac.has(user, capability):
            raise PermissionError(f"插件「{plugin['name']}」需要 {capability} 权限。")


def install_plugin(plugin_id: str, user=None) -> dict:
    """装插件 = 把它携带的技能/工作流/Agent/库模板逐项安装。重复安装是幂等的。"""
    _require_enabled()
    plugin = detail("plugin", plugin_id)
    _check_requires(plugin, user)
    existing = store.get("plugin", plugin_id)
    if existing and existing.get("version") == plugin.get("version"):
        return existing
    installed: list[dict] = []
    for item in plugin.get("items") or []:
        kind, item_id = item.get("kind"), item.get("id")
        if kind == "skill":
            row = install_skill(item_id, user)
        elif kind == "workflow":
            row = install_workflow(item_id, user)
        elif kind == "agent":
            row = install_agent_template(item_id, user)
        elif kind == "kbtemplate":
            row = install_kbtemplate(item_id, user)
        else:
            continue
        installed.append({"kind": kind, "id": item_id, "name": row.get("name", item_id)})
    row = store.save(
        "plugin",
        {
            "id": plugin_id,
            "name": plugin.get("name", ""),
            "version": plugin.get("version", ""),
            "risk": plugin.get("risk", "read"),
            "items": installed,
            "installed_by": getattr(user, "id", ""),
        },
    )
    oplog.log("eco_plugin_install", target=plugin_id, user=user, detail=plugin.get("name", ""))
    store.log_event("plugin_install", plugin_id=plugin_id, user_id=row["installed_by"])
    return row


def uninstall_plugin(plugin_id: str, user=None) -> dict:
    """只删市场装出来的技能与工作流；知识库保留，模板配置也保留。"""
    row = store.get("plugin", plugin_id)
    if not row:
        raise KeyError(f"插件「{plugin_id}」未安装。")
    removed: list[str] = []
    kept: list[str] = []
    for item in row.get("items") or []:
        kind, item_id = item.get("kind"), item.get("id")
        if kind == "skill" and uninstall_skill(item_id, user):
            removed.append(f"skill:{item_id}")
        elif kind == "workflow" and store.get("workflow", item_id):
            workflowstore.delete_workflow(str(item_id))
            store.delete("workflow", item_id)
            removed.append(f"workflow:{item_id}")
        elif kind in {"agent", "kbtemplate", "kbtconfig"}:
            store.delete(kind, item_id)
            removed.append(f"{kind}:{item_id}")
        else:
            kept.append(f"{kind}:{item_id}（用户数据，保留）")
    store.delete("plugin", plugin_id)
    oplog.log("eco_plugin_uninstall", target=plugin_id, user=user)
    store.log_event("plugin_uninstall", plugin_id=plugin_id, user_id=getattr(user, "id", ""))
    return {"id": plugin_id, "removed": removed, "kept": kept}


def installed(kind: str = "plugin", user=None) -> list[dict]:
    rows = store.list_all(kind, limit=500)
    user_id = getattr(user, "id", "") if user else ""
    if user_id and not getattr(user, "is_admin", False):
        rows = [row for row in rows if row.get("installed_by") in ("", user_id)]
    return rows


def status() -> dict:
    installed_map = store.stats()
    return {
        "enabled": bool(ECOSYSTEM_ENABLED),
        "catalog": len(PLUGINS) + len(SKILL_TEMPLATES) + len(AGENT_TEMPLATES) + len(KB_TEMPLATES),
        "installed_plugins": installed_map.get("plugin", 0),
        "installed_skills": installed_map.get("skill", 0),
        "installed_agents": installed_map.get("agent", 0),
        "installed_kbtemplates": installed_map.get("kbtemplate", 0),
    }
