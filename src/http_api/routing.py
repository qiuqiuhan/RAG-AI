"""HTTP 路由表：方法 + 路径模式 → 处理函数名（Handler 上的方法）。

由原 base.py 里的 if/elif 分发链等价改写而来：顺序即优先级，先匹配先生效。
路径模式语法：
    "/documents"            精确匹配
    ("/health", "/")        多路径精确匹配（等价 path in (...)）
    "/stats/*"              前缀匹配（等价 path.startswith("/stats/")）
    "/documents/*/versions" 前+后缀匹配（等价 startswith(P) and endswith(S)，两段允许重叠）
    "*" 匹配任意字符（含 /）

新增接口时：在对应元组里追加一行 Route，再在对应 routes/*.py 的 Mixin 里实现处理函数即可。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field


def _pattern_to_regex(p: str) -> str:
    """把路径模式转成正则片段。

    "*" 匹配任意字符（含 /），出现多段时逐段拼接：
        "/stats/*"            → "/stats/.*"              （前缀匹配）
        "/documents/*/versions" → "/documents/.*/versions"（前+后缀匹配）
        "/documents/*/image/*"  → "/documents/.*/image/.*"（两段通配）
    外层统一加 ^...$，所以 .* 不会跨出整条路径。
    """
    if "*" not in p:
        return re.escape(p)
    return ".*".join(re.escape(piece) for piece in p.split("*"))


@dataclass(frozen=True)
class Route:
    """一条路由：方法、路径模式、处理函数名（Handler 上的方法）、原始条件表达式。"""

    method: str
    pattern: str | tuple[str, ...]
    handler: str
    cond: str
    _regex: re.Pattern[str] | None = field(init=False, repr=False, compare=False, default=None)

    def __post_init__(self) -> None:
        pats = self.pattern if isinstance(self.pattern, tuple) else (self.pattern,)
        parts = [_pattern_to_regex(p) for p in pats]
        object.__setattr__(self, "_regex", re.compile("^(?:" + "|".join(parts) + ")$"))

    def match(self, path: str) -> bool:
        return bool(self._regex and self._regex.match(path))

    def display(self) -> str:
        """人类可读的一行：GET /documents → _r_get_documents"""
        pat = " | ".join(self.pattern) if isinstance(self.pattern, tuple) else self.pattern
        return f"{self.method:6} {pat:42} -> {self.handler}"


GET_ROUTES: tuple[Route, ...] = (
    Route("GET", ("/health", "/"), "_r_get_health", 'path in ("/health", "/")'),

    Route("GET", "/documents", "_r_get_documents", 'path == "/documents"'),

    # 当前库也要过 ACL：和 /stats/<id> 同一道闸门，不能因为没带 id 就跳过
    Route("GET", "/stats", "_r_get_stats", 'path == "/stats"'),

    Route("GET", "/stats/*", "_r_get_stats_prefix", 'path.startswith("/stats/")'),

    Route("GET", "/ops", "_r_get_ops", 'path == "/ops"'),

    Route("GET", "/settings", "_r_get_settings", 'path == "/settings"'),

    Route("GET", "/profile", "_r_get_profile", 'path == "/profile"'),

    Route("GET", "/ops/*", "_r_get_ops_prefix", 'path.startswith("/ops/")'),

    Route("GET", "/documents/*/content", "_r_get_documents_content", 'path.startswith("/documents/") and path.endswith("/content")'),

    Route("GET", "/documents/*/versions", "_r_get_documents_versions", 'path.startswith("/documents/") and path.endswith("/versions")'),

    # 原文下载：返回二进制流（attachment），不是 JSON。引用条上的「下载」走这里
    Route("GET", "/documents/*/file", "_r_get_documents_file", 'path.startswith("/documents/") and path.endswith("/file")'),

    # OCR 原图：识别文本取自哪张图，回看时按 image_id 取原图
    Route("GET", "/documents/*/image/*", "_r_get_documents_image", 'path.startswith("/documents/") and "/image/" in path'),

    # 远程文档（SSH 只读共享）：主列表、本机共享设置、远端目录与在线正文
    Route("GET", "/remote/hosts", "_r_get_remote_hosts", 'path == "/remote/hosts"'),

    Route("GET", "/remote/share", "_r_get_remote_share", 'path == "/remote/share"'),

    Route("GET", "/remote/hosts/*/files", "_r_get_remote_hosts_files", 'path.startswith("/remote/hosts/") and path.endswith("/files")'),

    Route("GET", "/remote/hosts/*/content", "_r_get_remote_hosts_content", 'path.startswith("/remote/hosts/") and path.endswith("/content")'),

    Route("GET", "/versions", "_r_get_versions", 'path == "/versions"'),

    Route("GET", "/summaries", "_r_get_summaries", 'path == "/summaries"'),

    Route("GET", "/summaries/document/*", "_r_get_summaries_document_prefix", 'path.startswith("/summaries/document/")'),

    Route("GET", "/summaries/kb", "_r_get_summaries_kb", 'path == "/summaries/kb"'),

    Route("GET", "/graph", "_r_get_graph", 'path == "/graph"'),

    # 星云图谱：src/nebula.py 的交互画布
    Route("GET", "/graph/nebula", "_r_get_graph_nebula", 'path == "/graph/nebula"'),

    Route("GET", "/graph/search", "_r_get_graph_search", 'path == "/graph/search"'),

    Route("GET", "/memories", "_r_get_memories", 'path == "/memories"'),

    # 统一模型适配层：五类能力一处可读，telemetry_kind 用于监控聚合
    Route("GET", "/models/capabilities", "_r_get_models_capabilities", 'path == "/models/capabilities"'),

    Route("GET", "/models/routes", "_r_get_models_routes", 'path == "/models/routes"'),

    Route("GET", "/workflows", "_r_get_workflows", 'path == "/workflows"'),

    Route("GET", "/workflows/*", "_r_get_workflows_prefix", 'path.startswith("/workflows/")'),

    Route("GET", "/chats", "_r_get_chats", 'path == "/chats"'),

    Route("GET", "/chats/*/export", "_r_get_chats_export", 'path.startswith("/chats/") and path.endswith("/export")'),

    Route("GET", "/chats/*", "_r_get_chats_prefix", 'path.startswith("/chats/")'),

    Route("GET", "/permissions", "_r_get_permissions", 'path == "/permissions"'),

    Route("GET", "/knowledge_bases", "_r_get_knowledge_bases", 'path == "/knowledge_bases"'),

    Route("GET", "/skills", "_r_get_skills", 'path == "/skills"'),

    Route("GET", "/tools", "_r_get_tools", 'path == "/tools"'),

    Route("GET", "/me", "_r_get_me", 'path == "/me"'),

    Route("GET", "/models", "_r_get_models", 'path == "/models"'),

    Route("GET", "/jobs", "_r_get_jobs", 'path == "/jobs"'),

    Route("GET", "/logs", "_r_get_logs", 'path == "/logs"'),

    Route("GET", "/users", "_r_get_users", 'path == "/users"'),

    Route("GET", "/api_keys", "_r_get_api_keys", 'path == "/api_keys"'),

    Route("GET", "/api_keys/*/usage", "_r_get_api_keys_usage", 'path.startswith("/api_keys/") and path.endswith("/usage")'),

    Route("GET", "/cache", "_r_get_cache", 'path == "/cache"'),

    Route("GET", "/metrics", "_r_get_metrics", 'path == "/metrics"'),

    Route("GET", "/api_usage", "_r_get_api_usage", 'path == "/api_usage"'),

    Route("GET", "/usage", "_r_get_usage", 'path == "/usage"'),

    Route("GET", "/usage/quota", "_r_get_usage_quota", 'path == "/usage/quota"'),

    Route("GET", "/system_logs", "_r_get_system_logs", 'path == "/system_logs"'),

    # 指令级链路回放：给 X-Request-Id 返回的 trace_id，还原这次请求的全过程
    Route("GET", "/traces", "_r_get_traces", 'path == "/traces"'),

    Route("GET", "/traces/*", "_r_get_traces_prefix", 'path.startswith("/traces/")'),

    Route("GET", "/rbac", "_r_get_rbac", 'path == "/rbac"'),

    Route("GET", "/circuit/status", "_r_get_circuit_status", 'path == "/circuit/status"'),

    Route("GET", "/backups", "_r_get_backups", 'path == "/backups"'),

    Route("GET", "/backups/*/verify", "_r_get_backups_verify", 'path.startswith("/backups/") and path.endswith("/verify")'),

    Route("GET", "/migrations/status", "_r_get_migrations_status", 'path == "/migrations/status"'),

    Route("GET", "/index/fingerprint", "_r_get_index_fingerprint", 'path == "/index/fingerprint"'),

    Route("GET", "/eval/datasets", "_r_get_eval_datasets", 'path == "/eval/datasets"'),

    Route("GET", "/eval/runs", "_r_get_eval_runs", 'path == "/eval/runs"'),

    Route("GET", "/eval/runs/*", "_r_get_eval_runs_prefix", 'path.startswith("/eval/runs/")'),

    Route("GET", "/integrations", "_r_get_integrations", 'path == "/integrations"'),

    # 数据浏览：左侧源清单 + 某个源的条目清单（只读）。必须排在 /integrations/* 前面
    Route("GET", "/integrations/browse", "_r_get_integrations_browse", 'path == "/integrations/browse"'),

    Route("GET", "/integrations/browse/*", "_r_get_integrations_browse_prefix", 'path.startswith("/integrations/browse/")'),

    Route("GET", "/integrations/*", "_r_get_integrations_prefix", 'path.startswith("/integrations/")'),

    Route("GET", "/decisions", "_r_get_decisions", 'path == "/decisions"'),

    Route("GET", "/decisions/runs", "_r_get_decisions_runs", 'path == "/decisions/runs"'),

    Route("GET", "/decisions/runs/*", "_r_get_decisions_runs_prefix", 'path.startswith("/decisions/runs/")'),

    Route("GET", "/decisions/tickets", "_r_get_decisions_tickets", 'path == "/decisions/tickets"'),

    Route("GET", "/decisions/tickets/*", "_r_get_decisions_tickets_prefix", 'path.startswith("/decisions/tickets/")'),

    Route("GET", "/decisions/plan", "_r_get_decisions_plan", 'path == "/decisions/plan"'),

    Route("GET", "/decisions/crosskb", "_r_get_decisions_crosskb", 'path == "/decisions/crosskb"'),

    Route("GET", "/decisions/advice", "_r_get_decisions_advice", 'path == "/decisions/advice"'),

    Route("GET", "/ecosystem", "_r_get_ecosystem", 'path == "/ecosystem"'),

    Route("GET", "/ecosystem/market", "_r_get_ecosystem_market", 'path == "/ecosystem/market"'),

    Route("GET", "/ecosystem/plugins", "_r_get_ecosystem_plugins", 'path == "/ecosystem/plugins"'),

    Route("GET", "/ecosystem/developers", "_r_get_ecosystem_developers", 'path == "/ecosystem/developers"'),

    Route("GET", "/ecosystem/apps", "_r_get_ecosystem_apps", 'path == "/ecosystem/apps"'),

    Route("GET", "/ecosystem/tenants", "_r_get_ecosystem_tenants", 'path == "/ecosystem/tenants"'),

    Route("GET", "/ecosystem/tenants/*", "_r_get_ecosystem_tenants_prefix", 'path.startswith("/ecosystem/tenants/")'),

    Route("GET", "/ecosystem/plans", "_r_get_ecosystem_plans", 'path == "/ecosystem/plans"'),

    Route("GET", "/ecosystem/invoices", "_r_get_ecosystem_invoices", 'path == "/ecosystem/invoices"'),

    Route("GET", "/ecosystem/invoices/*", "_r_get_ecosystem_invoices_prefix", 'path.startswith("/ecosystem/invoices/")'),

    Route("GET", "/ecosystem/docs", "_r_get_ecosystem_docs", 'path == "/ecosystem/docs"'),

    Route("GET", "/ecosystem/events", "_r_get_ecosystem_events", 'path == "/ecosystem/events"'),

    Route("GET", "/frontier", "_r_get_frontier", 'path == "/frontier"'),

    Route("GET", "/frontier/capabilities", "_r_get_frontier_capabilities", 'path == "/frontier/capabilities"'),

    Route("GET", "/frontier/runs", "_r_get_frontier_runs", 'path == "/frontier/runs"'),

    Route("GET", "/frontier/runs/*", "_r_get_frontier_runs_prefix", 'path.startswith("/frontier/runs/")'),

    Route("GET", "/frontier/trend", "_r_get_frontier_trend", 'path == "/frontier/trend"'),

    Route("GET", "/frontier/patches", "_r_get_frontier_patches", 'path == "/frontier/patches"'),

    Route("GET", "/frontier/media/capabilities", "_r_get_frontier_media_capabilities", 'path == "/frontier/media/capabilities"'),

    Route("GET", "/frontier/roles", "_r_get_frontier_roles", 'path == "/frontier/roles"'),

    Route("GET", "/openapi.json", "_r_get_openapi_json", 'path == "/openapi.json"'),

)

POST_ROUTES: tuple[Route, ...] = (
    Route("POST", "/profile/avatar", "_r_post_profile_avatar", 'parsed.path == "/profile/avatar"'),

    Route("POST", "/upload", "_r_post_upload", 'parsed.path == "/upload"'),

    Route("POST", "/upload/batch", "_r_post_upload_batch", 'parsed.path == "/upload/batch"'),

    # 文档状态（撤回 / 草稿 / 归档 / 发布）：撤回改动登记表标签即刻生效，不必重建索引
    Route("POST", "/documents/*/status", "_r_post_documents_status", 'parsed.path.startswith("/documents/") and parsed.path.endswith("/status")'),

    Route("POST", ("/query", "/search"), "_r_post_query_search", 'parsed.path in ("/query", "/search")'),

    Route("POST", "/query/plan", "_r_post_query_plan", 'parsed.path == "/query/plan"'),

    Route("POST", "/knowledge_bases", "_r_post_knowledge_bases", 'parsed.path == "/knowledge_bases"'),

    Route("POST", "/knowledge_bases/*/rename", "_r_post_knowledge_bases_rename", 'parsed.path.startswith("/knowledge_bases/") and parsed.path.endswith("/rename")'),

    Route("POST", "/knowledge_bases/*/activate", "_r_post_knowledge_bases_activate", 'parsed.path.startswith("/knowledge_bases/") and parsed.path.endswith("/activate")'),

    Route("POST", "/graph/build", "_r_post_graph_build", 'parsed.path == "/graph/build"'),

    Route("POST", "/graph/clear", "_r_post_graph_clear", 'parsed.path == "/graph/clear"'),

    Route("POST", "/graph/import", "_r_post_graph_import", 'parsed.path == "/graph/import"'),

    Route("POST", "/rebuild", "_r_post_rebuild", 'parsed.path == "/rebuild"'),

    Route("POST", "/settings", "_r_post_settings", 'parsed.path == "/settings"'),

    Route("POST", "/summaries/document/*/generate", "_r_post_summaries_document_generate", 'parsed.path.startswith("/summaries/document/") and parsed.path.endswith("/generate")'),

    Route("POST", "/summaries/kb/generate", "_r_post_summaries_kb_generate", 'parsed.path == "/summaries/kb/generate"'),

    Route("POST", "/ops/sync", "_r_post_ops_sync", 'parsed.path == "/ops/sync"'),

    Route("POST", "/ops/duplicates/remove", "_r_post_ops_duplicates_remove", 'parsed.path == "/ops/duplicates/remove"'),

    Route("POST", "/ops/draft", "_r_post_ops_draft", 'parsed.path == "/ops/draft"'),

    # 集成配置是平台级能力（密钥、回调地址），只给管理员
    Route("POST", "/integrations/*", "_r_post_integrations_prefix", 'parsed.path.startswith("/integrations/")'),

    Route("POST", "/versions/*/restore", "_r_post_versions_restore", 'parsed.path.startswith("/versions/") and parsed.path.endswith("/restore")'),

    Route("POST", "/versions/*/delete", "_r_post_versions_delete", 'parsed.path.startswith("/versions/") and parsed.path.endswith("/delete")'),

    Route("POST", "/permissions/visibility", "_r_post_permissions_visibility", 'parsed.path == "/permissions/visibility"'),

    Route("POST", "/permissions/members", "_r_post_permissions_members", 'parsed.path == "/permissions/members"'),

    Route("POST", "/eval/run", "_r_post_eval_run", 'parsed.path == "/eval/run"'),

    Route("POST", "/agent", "_r_post_agent", 'parsed.path == "/agent"'),

    Route("POST", ("/skills/run", "/skills"), "_r_post_skills_run_skills", 'parsed.path in ("/skills/run", "/skills")'),

    Route("POST", "/models/save", "_r_post_models_save", 'parsed.path == "/models/save"'),

    Route("POST", "/models/delete", "_r_post_models_delete", 'parsed.path == "/models/delete"'),

    Route("POST", "/models/activate", "_r_post_models_activate", 'parsed.path == "/models/activate"'),

    Route("POST", "/models/route", "_r_post_models_route", 'parsed.path == "/models/route"'),

    Route("POST", "/models/check", "_r_post_models_check", 'parsed.path == "/models/check"'),

    Route("POST", "/usage/quota", "_r_post_usage_quota", 'parsed.path == "/usage/quota"'),

    Route("POST", "/rbac/role", "_r_post_rbac_role", 'parsed.path == "/rbac/role"'),

    Route("POST", "/rbac/reset", "_r_post_rbac_reset", 'parsed.path == "/rbac/reset"'),

    Route("POST", "/hallucination/check", "_r_post_hallucination_check", 'parsed.path == "/hallucination/check"'),

    Route("POST", "/circuit/reset", "_r_post_circuit_reset", 'parsed.path == "/circuit/reset"'),

    Route("POST", "/backups", "_r_post_backups", 'parsed.path == "/backups"'),

    Route("POST", "/backups/prune", "_r_post_backups_prune", 'parsed.path == "/backups/prune"'),

    Route("POST", "/backups/*/restore", "_r_post_backups_restore", 'parsed.path.startswith("/backups/") and parsed.path.endswith("/restore")'),

    Route("POST", "/migrations/up", "_r_post_migrations_up", 'parsed.path == "/migrations/up"'),

    Route("POST", "/migrations/down", "_r_post_migrations_down", 'parsed.path == "/migrations/down"'),

    Route("POST", "/index/export", "_r_post_index_export", 'parsed.path == "/index/export"'),

    Route("POST", "/index/import", "_r_post_index_import", 'parsed.path == "/index/import"'),

    Route("POST", "/api_keys/*/rotate", "_r_post_api_keys_rotate", 'parsed.path.startswith("/api_keys/") and parsed.path.endswith("/rotate")'),

    Route("POST", "/api_usage/prune", "_r_post_api_usage_prune", 'parsed.path == "/api_usage/prune"'),

    Route("POST", "/memories", "_r_post_memories", 'parsed.path == "/memories"'),

    Route("POST", "/workflows", "_r_post_workflows", 'parsed.path == "/workflows"'),

    # 远程文档：保存主机、测试连接、复制到本机、保存本机共享设置
    Route("POST", "/remote/hosts", "_r_post_remote_hosts", 'parsed.path == "/remote/hosts"'),

    Route("POST", "/remote/hosts/*/test", "_r_post_remote_hosts_test", 'parsed.path.startswith("/remote/hosts/") and parsed.path.endswith("/test")'),

    Route("POST", "/remote/hosts/*/copy", "_r_post_remote_hosts_copy", 'parsed.path.startswith("/remote/hosts/") and parsed.path.endswith("/copy")'),

    Route("POST", "/remote/share", "_r_post_remote_share", 'parsed.path == "/remote/share"'),

    Route("POST", "/workflows/run", "_r_post_workflows_run", 'parsed.path == "/workflows/run"'),

    Route("POST", "/memories/extract", "_r_post_memories_extract", 'parsed.path == "/memories/extract"'),

    # 注意：/auth/login 与 /login 不在这里 —— do_POST 在 _enter() 之前直接走 _handle_login（免 Bearer），
    # 文档里由 openapi.EXTRA_OPERATIONS 补录

    Route("POST", ("/auth/logout", "/logout"), "_r_post_auth_logout_logout", 'parsed.path in ("/auth/logout", "/logout")'),

    Route("POST", "/api_keys", "_r_post_api_keys", 'parsed.path == "/api_keys"'),

    Route("POST", "/users", "_r_post_users", 'parsed.path == "/users"'),

    Route("POST", "/jobs/*/cancel", "_r_post_jobs_cancel", 'parsed.path.startswith("/jobs/") and parsed.path.endswith("/cancel")'),

    Route("POST", "/jobs/*/retry", "_r_post_jobs_retry", 'parsed.path.startswith("/jobs/") and parsed.path.endswith("/retry")'),

    Route("POST", "/jobs/*/resolve", "_r_post_jobs_resolve", 'parsed.path.startswith("/jobs/") and parsed.path.endswith("/resolve")'),

    Route("POST", "/decisions/team", "_r_post_decisions_team", 'parsed.path == "/decisions/team"'),

    Route("POST", "/decisions/plan", "_r_post_decisions_plan", 'parsed.path == "/decisions/plan"'),

    Route("POST", ("/decisions/analyze", "/decisions/crosskb"), "_r_post_decisions_analyze_decisions_crosskb", 'parsed.path in ("/decisions/analyze", "/decisions/crosskb")'),

    Route("POST", "/decisions/tickets", "_r_post_decisions_tickets", 'parsed.path == "/decisions/tickets"'),

    Route("POST", "/decisions/tickets/*/decide", "_r_post_decisions_tickets_decide", 'parsed.path.startswith("/decisions/tickets/") and parsed.path.endswith("/decide")'),

    Route("POST", "/ecosystem/*", "_r_post_ecosystem_prefix", 'parsed.path.startswith("/ecosystem/")'),

    Route("POST", "/frontier/*", "_r_post_frontier_prefix", 'parsed.path.startswith("/frontier/")'),

)

DELETE_ROUTES: tuple[Route, ...] = (
    Route("DELETE", "/documents/*", "_r_delete_documents_prefix", 'path.startswith("/documents/")'),

    Route("DELETE", "/knowledge_bases/*", "_r_delete_knowledge_bases_prefix", 'path.startswith("/knowledge_bases/")'),

    Route("DELETE", "/api_keys/*", "_r_delete_api_keys_prefix", 'path.startswith("/api_keys/")'),

    Route("DELETE", "/users/*", "_r_delete_users_prefix", 'path.startswith("/users/")'),

    Route("DELETE", "/versions/*", "_r_delete_versions_prefix", 'path.startswith("/versions/")'),

    Route("DELETE", "/summaries/*", "_r_delete_summaries_prefix", 'path.startswith("/summaries/")'),

    Route("DELETE", "/graph", "_r_delete_graph", 'path == "/graph"'),

    Route("DELETE", "/memories/*", "_r_delete_memories_prefix", 'path.startswith("/memories/")'),

    Route("DELETE", "/workflows/*", "_r_delete_workflows_prefix", 'path.startswith("/workflows/")'),

    Route("DELETE", "/remote/hosts/*", "_r_delete_remote_hosts_prefix", 'path.startswith("/remote/hosts/")'),

    Route("DELETE", "/chats/*", "_r_delete_chats_prefix", 'path.startswith("/chats/")'),

    Route("DELETE", "/permissions/members/*", "_r_delete_permissions_members_prefix", 'path.startswith("/permissions/members/")'),

    Route("DELETE", "/decisions/runs/*", "_r_delete_decisions_runs_prefix", 'path.startswith("/decisions/runs/")'),

    Route("DELETE", "/frontier/runs/*", "_r_delete_frontier_runs_prefix", 'path.startswith("/frontier/runs/")'),

    Route("DELETE", "/profile/avatar", "_r_delete_profile_avatar", 'path == "/profile/avatar"'),

)

ROUTES: dict[str, tuple[Route, ...]] = {"GET": GET_ROUTES, "POST": POST_ROUTES, "DELETE": DELETE_ROUTES}


def match_route(method: str, path: str) -> str | None:
    """按声明顺序匹配，返回 Handler 上的处理函数名；没有命中返回 None（调用方回 404）。"""
    for route in ROUTES.get(method, ()):
        if route.match(path):
            return route.handler
    return None


def iter_routes():
    """遍历全部路由（给文档 / OpenAPI 导出用）。"""
    for method in ("GET", "POST", "DELETE"):
        yield from ROUTES[method]
