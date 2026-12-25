"""从声明式路由表自动生成 OpenAPI 3 文档。

唯一数据源是 routing.iter_routes()（150+ 条 Route）：路由表和 Handler 上的处理函数
是权威清单，接口文档由它们推导，不再手写一份「迟早和实现对不上」的清单。

产物：
    build_spec(base_url="")     → OpenAPI 3.0.3 文档（dict）
    GET /openapi.json           → 运行时实时生成（routes/meta.py）
    python scripts/export_openapi.py --out docs/openapi.json  → 导出成文件

说明：本项目的接口入参校验分散在各处理函数内部，路由表里没有字段级 schema，
所以除 3 个不经过路由表的公开入口（登录 / IM 回调 / 前端日志）手工补录外，
其余接口的 requestBody 统一声明为 application/json 对象（/upload、头像为 multipart）。
"""

from __future__ import annotations

import re

from .routing import iter_routes

API_TITLE = "MyRAG AI HTTP API"
API_VERSION = "1.0.0"
DEFAULT_BASE_URL = "http://127.0.0.1:8600"

# 路由所属 Mixin 类 → (OpenAPI tag, 中文说明)；见 handler.py 的组合顺序
TAGS: dict[str, tuple[str, str]] = {
    "MetaRoutes": ("meta", "元信息：接口文档"),
    "KnowledgeRoutes": ("knowledge", "知识库：文档、上传、问答/检索、设置、图谱、摘要、版本、权限、运营"),
    "ChatRoutes": ("chat", "对话与 AI：登录、会话、记忆、工作流、技能、工具、模型、Agent"),
    "AdminRoutes": ("admin", "管理：用户、API Key、用量、RBAC、日志、备份、迁移、评估、熔断"),
    "IntegrationRoutes": ("integrations", "企业集成：IM / 邮件 / 数据库 / REST 配置与回调"),
    "DecisionRoutes": ("decisions", "智能决策：多 Agent、规划、跨库分析、建议、审批工单"),
    "EcosystemRoutes": ("ecosystem", "平台生态：市场、开发者、租户、计费"),
    "FrontierRoutes": ("frontier", "前沿 RAG：GraphRAG、Agentic、评估、多模态、Swarm"),
}

# 高频 / 对外接口的中文摘要（key = Handler 上的方法名）；未列出的回退为「方法 + 路径」
SUMMARIES: dict[str, str] = {
    "_r_get_health": "健康检查",
    "_r_get_openapi_json": "获取本接口文档（OpenAPI 3 JSON）",
    # ---------- 知识库 ----------
    "_r_get_documents": "当前知识库的文档列表",
    "_r_get_stats": "当前知识库统计",
    "_r_get_stats_prefix": "指定知识库统计（/stats/<kb_id>）",
    "_r_get_ops": "知识运营总览（当前库）",
    "_r_get_ops_prefix": "知识运营子项（缺口 / 冲突 / 过期 / 重复 / 质量 / 反馈）",
    "_r_get_settings": "读取系统设置（Key 已脱敏）",
    "_r_post_settings": "保存系统设置",
    "_r_get_profile": "当前用户档案",
    "_r_post_profile_avatar": "上传头像（multipart）",
    "_r_delete_profile_avatar": "删除头像",
    "_r_post_upload": "上传文档入库（multipart，支持批量）",
    "_r_post_query_search": "知识库问答 / 检索（/query 与 /search 同一处理函数）",
    "_r_post_rebuild": "重建当前库向量索引",
    "_r_get_documents_versions": "某文档的历史版本（/documents/<id>/versions）",
    "_r_get_documents_image": "OCR 原图（/documents/<id>/image/<image_id>，返回 data URL）",
    "_r_get_documents_file": "下载文档原始文件（/documents/<id>/file，attachment 二进制流）",
    "_r_get_versions": "版本列表",
    "_r_post_versions_restore": "回滚文档到指定版本",
    "_r_post_versions_delete": "删除某个历史版本",
    "_r_get_summaries": "摘要列表",
    "_r_get_summaries_document_prefix": "某文档的摘要（/summaries/document/<doc_id>）",
    "_r_get_summaries_kb": "知识库总览摘要",
    "_r_post_summaries_document_generate": "生成文档摘要",
    "_r_post_summaries_kb_generate": "生成知识库总览摘要",
    "_r_delete_summaries_prefix": "删除摘要",
    "_r_get_graph": "当前库知识图谱",
    "_r_get_graph_nebula": "星云图谱渲染数据",
    "_r_get_graph_search": "图谱搜索",
    "_r_post_graph_build": "构建知识图谱（可带 document_ids / allow_remote）",
    "_r_post_graph_clear": "清空知识图谱",
    "_r_post_graph_import": "导入图谱（entities / relations）",
    "_r_delete_graph": "删除整个知识图谱",
    "_r_get_permissions": "当前库权限设置",
    "_r_post_permissions_visibility": "设置知识库可见性",
    "_r_post_permissions_members": "新增 / 更新知识库成员",
    "_r_delete_permissions_members_prefix": "移除知识库成员",
    "_r_get_knowledge_bases": "知识库列表",
    "_r_post_knowledge_bases": "创建知识库",
    "_r_post_knowledge_bases_rename": "重命名知识库",
    "_r_post_knowledge_bases_activate": "切换当前知识库",
    "_r_delete_knowledge_bases_prefix": "删除知识库",
    "_r_post_ops_sync": "同步运营扫描数据",
    "_r_post_ops_duplicates_remove": "清理重复文档",
    "_r_post_ops_draft": "生成运营草稿",
    # ---------- 对话与 AI ----------
    "_r_post_auth_login_login": "账号登录，换取会话 token（免 Bearer）",
    "_r_post_auth_logout_logout": "退出登录，作废当前会话 token",
    "_r_get_me": "当前登录用户信息",
    "_r_get_chats": "会话历史列表",
    "_r_get_chats_prefix": "会话详情（/chats/<id>）",
    "_r_get_chats_export": "导出会话（/chats/<id>/export）",
    "_r_delete_chats_prefix": "删除会话",
    "_r_get_memories": "长期记忆列表",
    "_r_post_memories": "新增一条长期记忆",
    "_r_post_memories_extract": "从对话中抽取长期记忆",
    "_r_delete_memories_prefix": "删除长期记忆",
    "_r_post_agent": "Agent 模式：工具调用 + 多步推理",
    "_r_get_skills": "技能列表",
    "_r_post_skills_run_skills": "运行技能（/skills/run 与 /skills）",
    "_r_get_tools": "可用工具列表与权限状态",
    "_r_get_workflows": "工作流列表",
    "_r_get_workflows_prefix": "工作流详情（/workflows/<id>）",
    "_r_post_workflows_run": "执行工作流",
    "_r_get_remote_hosts": "远端电脑列表",
    "_r_post_remote_hosts": "新增 / 编辑远端电脑",
    "_r_delete_remote_hosts_prefix": "删除远端电脑",
    "_r_post_remote_hosts_test": "测试远端电脑连接",
    "_r_get_remote_hosts_files": "列出远端共享文件夹（?path=/）",
    "_r_get_remote_hosts_content": "读取远端文档正文（?path=/a.md）",
    "_r_post_remote_hosts_copy": "把远端文档复制到本机知识库",
    "_r_get_remote_share": "本机 SSH 只读共享设置与状态",
    "_r_post_remote_share": "保存 / 启停本机 SSH 只读共享",
    "_r_get_models": "模型档案列表",
    "_r_get_models_capabilities": "五类模型能力配置状态",
    "_r_get_models_routes": "任务路由配置",
    "_r_post_models_save": "保存模型档案",
    "_r_post_models_delete": "删除模型档案",
    "_r_post_models_activate": "启用模型档案",
    "_r_post_models_route": "调整任务路由",
    "_r_post_models_check": "检查模型连通性",
    # ---------- 管理 ----------
    "_r_get_users": "用户列表",
    "_r_post_users": "创建用户",
    "_r_delete_users_prefix": "删除用户",
    "_r_get_api_keys": "API Key 列表",
    "_r_post_api_keys": "创建 API Key",
    "_r_post_api_keys_rotate": "轮转 API Key",
    "_r_get_api_keys_usage": "单个 API Key 的调用统计",
    "_r_delete_api_keys_prefix": "吊销 API Key",
    "_r_get_cache": "问答缓存状态",
    "_r_get_metrics": "运行指标（请求 / 检索 / 模型流水聚合）",
    "_r_get_logs": "操作日志",
    "_r_get_system_logs": "系统日志（轮转历史 / 筛选）",
    "_r_get_traces": "最近的请求回放记录（新的在前）",
    "_r_get_traces_prefix": "按 trace_id 还原完整请求（/traces/<trace_id>：请求流水 + 请求体 + 操作 + 模型调用 + 日志）",
    "_r_get_api_usage": "HTTP 调用统计",
    "_r_post_api_usage_prune": "裁剪历史调用流水",
    "_r_get_usage": "用户用量",
    "_r_get_usage_quota": "用量配额配置",
    "_r_post_usage_quota": "保存用量配额",
    "_r_get_rbac": "功能级 RBAC 配置",
    "_r_post_rbac_role": "设置角色能力点",
    "_r_post_rbac_reset": "重置 RBAC 为默认",
    "_r_get_circuit_status": "模型熔断器状态",
    "_r_post_circuit_reset": "手动复位熔断器",
    "_r_get_backups": "备份列表",
    "_r_post_backups": "创建备份",
    "_r_post_backups_prune": "按份数清理旧备份",
    "_r_get_backups_verify": "校验备份完整性（manifest sha256）",
    "_r_post_backups_restore": "从备份恢复",
    "_r_get_migrations_status": "数据库迁移状态",
    "_r_post_migrations_up": "执行迁移（升级）",
    "_r_post_migrations_down": "回滚迁移",
    "_r_get_index_fingerprint": "向量索引指纹（判断是否需要重建）",
    "_r_post_index_export": "导出向量索引",
    "_r_post_index_import": "导入向量索引",
    "_r_get_eval_datasets": "评估数据集",
    "_r_get_eval_runs": "评估批次列表",
    "_r_get_eval_runs_prefix": "评估批次详情（/eval/runs/<id>）",
    "_r_post_eval_run": "运行一次评估",
    "_r_post_hallucination_check": "幻觉风险检测",
    "_r_get_jobs": "后台任务列表（?scope=ingest 只看入库任务）",
    "_r_post_jobs_cancel": "取消后台任务",
    "_r_post_jobs_retry": "人工重试失败 / 转人工的任务",
    "_r_post_jobs_resolve": "死信结案（人工已处理）",
    "_r_post_upload_batch": "批量上传：一次多个文件，统一转后台入库",
    "_r_post_documents_status": "设置文档状态（active/draft/archived/revoked）：撤回即刻退出检索，无需重建索引",
    # ---------- 企业集成 / 决策 / 生态 / 前沿 ----------
    "_r_get_integrations": "企业集成配置列表",
    "_r_get_integrations_browse": "数据浏览：可浏览的源清单",
    "_r_get_integrations_browse_prefix": "数据浏览：某个源的条目清单（只读）",
    "_r_get_integrations_prefix": "单个集成配置（/integrations/<id>）",
    "_r_post_integrations_prefix": "保存 / 测试 / 同步 / 按条同步集成配置",
    "_r_get_decisions": "决策能力总览",
    "_r_get_decisions_runs": "决策运行记录",
    "_r_get_decisions_runs_prefix": "决策运行详情（/decisions/runs/<id>）",
    "_r_delete_decisions_runs_prefix": "删除决策运行记录",
    "_r_get_decisions_tickets": "审批工单列表",
    "_r_get_decisions_tickets_prefix": "工单详情（/decisions/tickets/<id>）",
    "_r_post_decisions_tickets": "创建审批工单",
    "_r_post_decisions_tickets_decide": "审批工单：通过 / 驳回",
    "_r_get_decisions_plan": "规划记录",
    "_r_post_decisions_plan": "生成任务规划",
    "_r_get_decisions_crosskb": "跨库对账记录",
    "_r_get_decisions_advice": "建议卡列表",
    "_r_post_decisions_team": "多 Agent 协作决策",
    "_r_post_decisions_analyze_decisions_crosskb": "分析 / 跨库取证对账（/decisions/analyze 与 /decisions/crosskb）",
    "_r_get_ecosystem": "平台生态总览",
    "_r_get_ecosystem_market": "市场条目",
    "_r_get_ecosystem_plugins": "插件市场",
    "_r_get_ecosystem_developers": "开发者列表",
    "_r_get_ecosystem_apps": "应用列表",
    "_r_get_ecosystem_tenants": "租户列表",
    "_r_get_ecosystem_tenants_prefix": "租户详情（/ecosystem/tenants/<id>）",
    "_r_get_ecosystem_plans": "套餐列表",
    "_r_get_ecosystem_invoices": "账单列表",
    "_r_get_ecosystem_invoices_prefix": "账单详情（/ecosystem/invoices/<id>）",
    "_r_get_ecosystem_docs": "开发者文档（含精简 OpenAPI 清单）",
    "_r_get_ecosystem_events": "生态审计事件",
    "_r_post_ecosystem_prefix": "生态域写操作（市场 / 开发者 / 租户 / 计费）",
    "_r_get_frontier": "前沿 RAG 能力总览",
    "_r_get_frontier_capabilities": "能力清单",
    "_r_get_frontier_runs": "运行记录",
    "_r_get_frontier_runs_prefix": "运行详情（/frontier/runs/<id>）",
    "_r_delete_frontier_runs_prefix": "删除运行记录",
    "_r_get_frontier_trend": "评估趋势",
    "_r_get_frontier_patches": "优化补丁台账",
    "_r_get_frontier_media_capabilities": "多模态解析能力",
    "_r_get_frontier_roles": "多智能体角色",
    "_r_post_frontier_prefix": "前沿域写操作（GraphRAG / Agentic / 评估 / 多模态 / Swarm）",
}

# 不经过路由表的公开入口：base.do_POST 在 _enter() 之前直接处理（免 Bearer）
EXTRA_OPERATIONS: tuple[dict, ...] = (
    {
        "method": "POST",
        "paths": ("/auth/login", "/login"),
        "handler": "HandlerBase._handle_login",
        "summary": "账号登录，换取会话 token（免鉴权）",
        "tag": "chat",
        "json": True,
    },
    {
        "method": "POST",
        "paths": ("/webhook/*",),
        "handler": "HandlerBase._handle_webhook",
        "summary": "IM 回调入口（企业微信 / 钉钉 / 飞书），走平台自身验签（免 Bearer）",
        "tag": "integrations",
        "json": True,
    },
    {
        "method": "POST",
        "paths": ("/client-log",),
        "handler": "HandlerBase._handle_client_log",
        "summary": "前端异常上报（免登录）",
        "tag": "meta",
        "json": True,
    },
)

ERROR_RESPONSES: dict[str, str] = {
    "400": "参数 / 请求体不合法",
    "401": "未授权或凭据失效（Bearer API Key / 会话 token）",
    "403": "无权限（角色 / 知识库 ACL / API Key scope 不满足）",
    "404": "资源不存在或路径未注册",
    "429": "触发限流或用量配额",
    "500": "服务端错误",
}

_MULTIPART_HANDLERS = {"_r_post_upload", "_r_post_profile_avatar"}


def _openapi_paths(pattern) -> list[tuple[str, str]]:
    """路由模式 → [(OpenAPI 路径, 路径参数名)]；"*" 转成路径参数 {id}。"""
    pats = pattern if isinstance(pattern, tuple) else (pattern,)
    out: list[tuple[str, str]] = []
    for p in pats:
        if "*" in p:
            before, after = p.split("*", 1)
            out.append((before + "{id}" + after, "id"))
        else:
            out.append((p, ""))
    return out


def _operation_id(method: str, path_tpl: str) -> str:
    slug = re.sub(r"[^0-9a-zA-Z]+", "_", path_tpl).strip("_").lower() or "root"
    return f"{method.lower()}_{slug}"


def _owner_of(handler_name: str) -> str:
    from .handler import Handler

    fn = getattr(Handler, handler_name, None)
    return (getattr(fn, "__qualname__", "") or "").split(".")[0]


def _tag_of(handler_name: str) -> str:
    return TAGS.get(_owner_of(handler_name), ("other", "其他"))[0]


def _request_body(handler_name: str) -> dict:
    if handler_name in _MULTIPART_HANDLERS:
        return {
            "required": False,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "properties": {"file": {"type": "string", "format": "binary"}},
                        "additionalProperties": True,
                    }
                }
            },
        }
    return {
        "required": False,
        "content": {
            "application/json": {"schema": {"type": "object", "additionalProperties": True}}
        },
    }


def _responses() -> dict:
    out: dict = {
        "200": {
            "description": "成功",
            "content": {"application/json": {"schema": {"type": "object"}}},
        }
    }
    for code in ERROR_RESPONSES:
        out[code] = {"$ref": f"#/components/responses/Error{code}"}
    return out


def build_spec(base_url: str = "") -> dict:
    """生成完整 OpenAPI 3.0.3 文档（纯函数，无 IO）。"""
    paths: dict[str, dict] = {}
    used_op_ids: set[str] = set()
    tag_names = [tag for tag, _ in TAGS.values()]

    def add_operation(tpl_path: str, method: str, op: dict) -> None:
        entry = paths.setdefault(tpl_path, {})
        assert method.lower() not in entry, f"重复的 OpenAPI 操作：{method} {tpl_path}"
        entry[method.lower()] = op

    # 1) 路由表里的 151 条路由
    for route in iter_routes():
        tag = _tag_of(route.handler)
        if tag not in tag_names:
            tag_names.append(tag)
        summary = SUMMARIES.get(route.handler) or f"{route.method} {route.pattern}"
        for tpl_path, param in _openapi_paths(route.pattern):
            op_id = _operation_id(route.method, tpl_path)
            assert op_id not in used_op_ids, f"operationId 冲突：{op_id}"
            used_op_ids.add(op_id)
            op: dict = {
                "operationId": op_id,
                "summary": summary,
                "tags": [tag],
                "security": [{"bearerAuth": []}],
                "responses": _responses(),
                "x-handler": route.handler,
                "x-route-pattern": route.pattern if isinstance(route.pattern, str) else " | ".join(route.pattern),
            }
            if param:
                op["parameters"] = [
                    {
                        "name": param,
                        "in": "path",
                        "required": True,
                        "description": "资源 ID 或子路径（对应路由表模式里的 *）",
                        "schema": {"type": "string"},
                    }
                ]
            if route.method == "POST":
                op["requestBody"] = _request_body(route.handler)
            add_operation(tpl_path, route.method, op)

    # 2) 补录不经过路由表的公开入口
    for extra in EXTRA_OPERATIONS:
        for tpl_path, param in _openapi_paths(extra["paths"] if len(extra["paths"]) > 1 else extra["paths"][0]):
            op_id = _operation_id(extra["method"], tpl_path)
            assert op_id not in used_op_ids, f"operationId 冲突：{op_id}"
            used_op_ids.add(op_id)
            op = {
                "operationId": op_id,
                "summary": extra["summary"],
                "tags": [extra["tag"]],
                "security": [],
                "responses": _responses(),
                "x-handler": extra["handler"],
            }
            if param:
                op["parameters"] = [
                    {
                        "name": param,
                        "in": "path",
                        "required": True,
                        "description": "回调 / 子路径标识",
                        "schema": {"type": "string"},
                    }
                ]
            if extra.get("json"):
                op["requestBody"] = {
                    "required": False,
                    "content": {
                        "application/json": {"schema": {"type": "object", "additionalProperties": True}}
                    },
                }
            add_operation(tpl_path, extra["method"], op)

    return {
        "openapi": "3.0.3",
        "info": {
            "title": API_TITLE,
            "version": API_VERSION,
            "description": (
                "由 src/http_api/routing.py 路由表自动生成，与实现同源。\n\n"
                "鉴权：请求头 `Authorization: Bearer <凭据>`，凭据可以是 `mrag_` 开头的 API Key、"
                "`/auth/login` 换来的会话 token，或环境变量 `API_TOKEN` 设置的共享密钥；"
                "`AUTH_ENABLED=false` 的单机模式下可省略。\n"
                "路径参数 `{id}` 对应路由表模式里的 `*`（可能是 kb_id / 文档 id / 子操作名）。"
            ),
        },
        "servers": [{"url": base_url or DEFAULT_BASE_URL}],
        "tags": [
            {
                "name": tag,
                "description": next((desc for t, desc in TAGS.values() if t == tag), "其他"),
            }
            for tag in tag_names
        ],
        "paths": paths,
        "components": {
            "securitySchemes": {
                "bearerAuth": {
                    "type": "http",
                    "scheme": "bearer",
                    "description": "mrag_ 开头的 API Key / 会话 token / API_TOKEN 共享密钥",
                }
            },
            "schemas": {
                "Error": {
                    "type": "object",
                    "properties": {
                        "error": {"type": "string", "description": "人类可读的错误说明"},
                        "retry_after": {
                            "type": "number",
                            "description": "仅 429 限流时出现：建议等待秒数",
                        },
                    },
                    "required": ["error"],
                }
            },
            "responses": {
                f"Error{code}": {
                    "description": desc,
                    "content": {
                        "application/json": {"schema": {"$ref": "#/components/schemas/Error"}}
                    },
                }
                for code, desc in ERROR_RESPONSES.items()
            },
        },
    }