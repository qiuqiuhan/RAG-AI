"""HTTP 路由表自检：src/http_api/routing.py 的声明与 Handler 上的处理函数必须对得上。

拆分后路由从 base.py 的 if/elif 链改成了声明式路由表，这里守住三件事：
  1. 表里每条路由的处理函数都在 Handler 上真实存在，且没有重复声明；
  2. 每条路由都能被自己的样例路径命中（顺序写错被前面更宽的模式吞掉会在这里暴露）；
  3. 关键路径的映射保持稳定，未注册路径一律返回 None（由调用方回 404）。

    .venv/Scripts/python.exe tests/test_routes.py
"""

from __future__ import annotations

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="myrag-routes-")
os.environ["MYRAG_DATA_DIR"] = _TMP
os.environ["AUTH_ENABLED"] = "false"
os.environ["REDIS_URL"] = ""
os.environ["DATABASE_URL"] = ""

from src.http_api.base import _RATE_LIMIT_EXEMPT, is_client_gone  # noqa: E402
from src.http_api.handler import Handler  # noqa: E402
from src.http_api.openapi import build_spec  # noqa: E402
from src.http_api.routing import ROUTES, iter_routes, match_route  # noqa: E402

passed, failed = 0, 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global passed, failed
    if ok:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


def sample_path(pattern) -> str:
    p = pattern if isinstance(pattern, str) else pattern[0]
    return p.replace("*", "x")


def main() -> int:
    routes = list(iter_routes())
    check("路由表非空且三个方法都有路由",
          len(routes) >= 150 and all(ROUTES.get(v) for v in ("GET", "POST", "DELETE")),
          str({k: len(v) for k, v in ROUTES.items()}))

    check("没有重复的 (方法, 路径模式) 声明",
          len({(r.method, r.pattern) for r in routes}) == len(routes))

    missing = [r.handler for r in routes if not callable(getattr(Handler, r.handler, None))]
    check("每条路由的处理函数都在 Handler 上存在", not missing, str(missing[:5]))

    bad_verb = [r.handler for r in routes if not r.handler.startswith(f"_r_{r.method.lower()}_")]
    check("处理函数命名与方法一致（_r_<verb>_*）", not bad_verb, str(bad_verb[:5]))

    unreachable = []
    for r in routes:
        pats = r.pattern if isinstance(r.pattern, tuple) else (r.pattern,)
        for p in pats:
            if match_route(r.method, sample_path(p)) != r.handler:
                unreachable.append((r.method, p, r.handler))
    check("每条路由都能被自己的样例路径命中（顺序/遮蔽检查）", not unreachable, str(unreachable[:5]))

    check("display() 输出可读的一行", routes[0].display().startswith(("GET", "POST", "DELETE")))

    expect = {
        ("GET", "/health"): "_r_get_health",
        ("GET", "/"): "_r_get_health",
        ("GET", "/documents"): "_r_get_documents",
        ("GET", "/stats"): "_r_get_stats",
        ("GET", "/stats/kb1"): "_r_get_stats_prefix",
        ("GET", "/documents/kb1/versions"): "_r_get_documents_versions",
        ("GET", "/api_keys/k1/usage"): "_r_get_api_keys_usage",
        ("POST", "/query"): "_r_post_query_search",
        ("POST", "/search"): "_r_post_query_search",
        ("POST", "/knowledge_bases/kb1/rename"): "_r_post_knowledge_bases_rename",
        ("DELETE", "/documents/d1"): "_r_delete_documents_prefix",
        ("DELETE", "/profile/avatar"): "_r_delete_profile_avatar",
    }
    wrong = {k: (v, match_route(*k)) for k, v in expect.items() if match_route(*k) != v}
    check("关键路径映射稳定", not wrong, str(wrong))

    # 方法与路径不匹配时不能串味：GET /query 不存在，POST /documents 不存在
    check("跨方法不串路由", match_route("GET", "/query") is None and match_route("POST", "/documents") is None)
    check("未注册路径返回 None",
          all(match_route(v, "/definitely-not-a-route") is None for v in ("GET", "POST", "DELETE", "PUT")))
    check("未知方法返回 None", match_route("PATCH", "/documents") is None)

    check_openapi(routes)
    check_disconnect_and_ratelimit()

    print(f"\n通过 {passed} 项，失败 {failed} 项")
    return None if failed == 0 else 1


def check_disconnect_and_ratelimit() -> None:
    """连接被客户端掐断不算服务端故障；轻量只读接口不吃限流桶。"""
    check("断连判定：ConnectionAbortedError", is_client_gone(ConnectionAbortedError(10053, "aborted")))
    check("断连判定：ConnectionResetError / BrokenPipeError",
          is_client_gone(ConnectionResetError(10054, "reset")) and is_client_gone(BrokenPipeError()))
    check("断连判定：Winsock 10053/10054 错误码",
          is_client_gone(OSError(10053, "aborted")) or is_client_gone(OSError(10054, "reset")))
    check("断连判定：业务异常不误判",
          not is_client_gone(ValueError("bad")) and not is_client_gone(KeyError("x"))
          and not is_client_gone(None))
    check("限流豁免：健康检查 / 个人资料 / 索引指纹 / OpenAPI 在列",
          {"/health", "/profile", "/index/fingerprint", "/openapi.json"} <= _RATE_LIMIT_EXEMPT)
    check("限流豁免：/me 与耗资源接口仍在限流内",
          "/me" not in _RATE_LIMIT_EXEMPT and "/query" not in _RATE_LIMIT_EXEMPT
          and "/upload" not in _RATE_LIMIT_EXEMPT)


def check_openapi(routes) -> None:
    """OpenAPI 文档必须由路由表完整推导：每条路由都在文档里，且字段自洽。"""
    spec = build_spec()
    check("OpenAPI 版本为 3.0.3", spec.get("openapi") == "3.0.3", str(spec.get("openapi")))

    ops: dict[tuple[str, str], dict] = {}
    op_ids: list[str] = []
    for tpl, methods in spec["paths"].items():
        for m, op in methods.items():
            ops[(m.upper(), tpl)] = op
            op_ids.append(op.get("operationId", ""))
    check("operationId 全局唯一且非空", len(op_ids) == len(set(op_ids)) and all(op_ids))

    # 路由表每一条都能在文档里找到（"*" 映射为 {id}）
    missing = []
    for r in routes:
        pats = r.pattern if isinstance(r.pattern, tuple) else (r.pattern,)
        for p in pats:
            tpl = p.split("*", 1)[0] + "{id}" + p.split("*", 1)[1] if "*" in p else p
            if (r.method, tpl) not in ops:
                missing.append((r.method, tpl))
    check("路由表全部 1:1 进入 OpenAPI paths", not missing, str(missing[:5]))

    sample = ops.get(("POST", "/query"), {})
    check("公开接口带 bearerAuth 安全声明", sample.get("security") == [{"bearerAuth": []}])
    check("POST 接口带通用 requestBody", "requestBody" in sample)
    check("上传接口为 multipart", "multipart/form-data" in ops.get(("POST", "/upload"), {}).get("requestBody", {}).get("content", {}))
    check("路径参数 {id} 已声明", any(p.get("name") == "id" and p.get("in") == "path"
                                     for p in ops.get(("GET", "/stats/{id}"), {}).get("parameters", [])))
    login = ops.get(("POST", "/login"), {})
    check("免鉴权入口（登录 / 回调 / 前端日志）已补录且 security 为空",
          login.get("security") == [] and ("POST", "/webhook/{id}") in ops and ("POST", "/client-log") in ops)
    check("错误响应统一引用 components", "401" in sample.get("responses", {})
          and "Error401" in spec.get("components", {}).get("responses", {}))
    check("摘要：人工摘要优先，缺失时回退为「方法 路径」",
          ops[("GET", "/documents")]["summary"] == "当前知识库的文档列表"
          and ops[("GET", "/backups")]["summary"] != "")
    check("/openapi.json 自身也在文档里", ("GET", "/openapi.json") in ops)
    check("components 含 bearerAuth 与 Error 模型",
          "bearerAuth" in spec["components"]["securitySchemes"]
          and "Error" in spec["components"]["schemas"])


if __name__ == "__main__":
    raise SystemExit(main())