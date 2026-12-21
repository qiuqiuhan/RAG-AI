"""把知识库暴露成一个 MCP server（stdio 传输）。

这样 Claude Desktop / Cursor / 公司内部的 agent 平台可以直接调用本项目的检索与
问答能力，而不必再写一层 HTTP 客户端。协议按 2024-11-05 的 JSON-RPC 子集实现：
`initialize` / `tools/list` / `tools/call` / `ping`，与 `src/agent/builtin/mcp.py`
的客户端正好对得上，可以互测。

用法（客户端配置里写）：

    {
      "mcpServers": {
        "myrag": {
          "command": "python",
          "args": ["-m", "src.integrations.mcp_server", "--user", "svc-bot", "--kb", "default"]
        }
      }
    }

**身份**：必须显式绑定一个系统账号（`--user`）。不指定就启动失败，绝不回落
SYSTEM —— 那样客户端只要能起进程就等于拿到全库管理员，ACL 形同虚设。
这个账号能读哪些库完全由 access 决定；客户端传来的 kb_id 只是「想读哪个」，
不是通行证，取数前的 assert_read 会逐库拦住越权请求。

**注意**：stdout 是协议通道，任何调试输出都必须走 stderr，否则客户端会解析失败。
"""

from __future__ import annotations

import argparse
import json
import sys
import traceback
from typing import Any

from src.config import ADVANCED_RAG_MODE
from src.retrieval_result import score_of

SERVER_NAME = "myrag-knowledge"
SERVER_VERSION = "1.0.0"
PROTOCOL = "2024-11-05"

TOOLS: list[dict] = [
    {
        "name": "search_knowledge",
        "description": "在企业知识库里做混合检索（向量 + BM25 + 重排），返回最相关的片段与出处。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索词或问句"},
                "kb_id": {"type": "string", "description": "知识库 id，留空用默认库"},
                "top_k": {"type": "integer", "description": "返回条数，默认 5", "default": 5},
            },
            "required": ["query"],
        },
    },
    {
        "name": "ask_knowledge",
        "description": "基于知识库回答问题，返回答案与引用来源（会调用大模型）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "kb_id": {"type": "string"},
                "top_k": {"type": "integer", "default": 4},
                "mode": {
                    "type": "string",
                    "description": "检索架构：auto / basic / graph / crag / self_rag / agentic / multimodal / parent_child / hierarchical",
                },
            },
            "required": ["question"],
        },
    },
    {
        "name": "list_documents",
        "description": "列出知识库里的文档（名称、片段数、类型、导入时间）。",
        "inputSchema": {
            "type": "object",
            "properties": {"kb_id": {"type": "string"}},
        },
    },
    {
        "name": "knowledge_health",
        "description": "知识库健康度：缺口、冲突、过期、重复、质量分与待办清单。",
        "inputSchema": {
            "type": "object",
            "properties": {"kb_id": {"type": "string"}},
        },
    },
]


def _text(payload: Any) -> dict:
    if not isinstance(payload, str):
        payload = json.dumps(payload, ensure_ascii=False, indent=2)
    return {"content": [{"type": "text", "text": payload}]}


def _resolve(kb_id: str) -> str:
    from src import access, kb

    resolved = str(kb_id or "").strip() or kb.active_kb_id()
    # 客户端传来的 kb_id 只是请求，不是授权。每次取数前显式过一遍 ACL，
    # 避免某天某个工具忘了走 get_collection 的闸门就漏出别的库。
    access.assert_read(resolved)
    return resolved


def _tool_search(args: dict) -> dict:
    from src.retriever import retrieve

    query = str(args.get("query") or "").strip()
    if not query:
        raise ValueError("query 不能为空")
    top_k = max(1, min(20, int(args.get("top_k") or 5)))
    hits = retrieve(query, top_k=top_k, kb_id=_resolve(args.get("kb_id", "")))
    rows = [
        {
            "source": (hit.get("metadata") or {}).get("source"),
            "page": (hit.get("metadata") or {}).get("page"),
            "section": (hit.get("metadata") or {}).get("section"),
            "score": round(score_of(hit), 4),
            "text": str(hit.get("text") or "")[:1200],
        }
        for hit in hits
    ]
    return _text({"query": query, "count": len(rows), "hits": rows})


def _tool_ask(args: dict) -> dict:
    from src.rag import answer_question

    question = str(args.get("question") or "").strip()
    if not question:
        raise ValueError("question 不能为空")
    result = answer_question(
        question,
        top_k=max(1, min(12, int(args.get("top_k") or 4))),
        kb_id=_resolve(args.get("kb_id", "")),
        mode=str(args.get("mode") or ADVANCED_RAG_MODE),
    )
    return _text(
        {
            "answer": result.get("answer", ""),
            "sources": result.get("sources") or [],
            "advanced": result.get("advanced") or {},
        }
    )


def _tool_documents(args: dict) -> dict:
    from src.ingest import list_documents

    docs = list_documents(_resolve(args.get("kb_id", "")))
    return _text(
        [
            {
                "name": doc.get("name"),
                "chunks": doc.get("chunks"),
                "type": doc.get("type"),
                "indexed_at": doc.get("indexed_at"),
                "tags": doc.get("tags") or [],
            }
            for doc in docs
        ]
    )


def _tool_health(args: dict) -> dict:
    from src import knowledge_ops

    report = knowledge_ops.report(_resolve(args.get("kb_id", "")), use_cache=False)
    return _text(
        {
            "health": report.get("health"),
            "grade": report.get("grade"),
            "counts": report.get("counts"),
            "actions": report.get("actions"),
        }
    )


_HANDLERS = {
    "search_knowledge": _tool_search,
    "ask_knowledge": _tool_ask,
    "list_documents": _tool_documents,
    "knowledge_health": _tool_health,
}


def handle(request: dict) -> dict | None:
    method = str(request.get("method") or "")
    req_id = request.get("id")

    if method in {"notifications/initialized", "initialized"}:
        return None  # 通知不需要响应
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = request.get("params") or {}
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        handler = _HANDLERS.get(name)
        if not handler:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"未知工具：{name}"},
            }
        try:
            return {"jsonrpc": "2.0", "id": req_id, "result": handler(args)}
        except Exception as exc:
            # 工具执行错误按 MCP 约定放进 result.isError，客户端才能把错误文本给模型看
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "isError": True,
                    "content": [
                        {"type": "text", "text": f"{type(exc).__name__}: {exc}"}
                    ],
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"不支持的方法：{method}"},
    }


def serve(kb_id: str = "", user: str = "") -> int:
    """主循环：按行读 JSON-RPC，按行写响应。

    user 必须指向一个真实存在的系统账号；绑定后所有工具调用都以该身份过 ACL。
    """
    from src import auth, kb
    from src.logging_setup import get_logger

    logger = get_logger("integrations.mcp")

    # 绑定服务账号：查不到就明确失败，绝不回落 SYSTEM（全库管理员）。
    # 这是 MCP 与 CLI 的关键区别 —— CLI 是本机主人，MCP 是外部客户端拉起的进程。
    who = auth.find_user(user) if user else None
    if who is None:
        print(
            "MCP 启动失败：必须用 --user 指定一个已存在的系统账号。\n"
            "  该账号能访问哪些知识库由权限系统决定；不指定账号时拒绝以管理员身份运行。",
            file=sys.stderr,
        )
        return 2
    auth.set_current_user(who)
    logger.info("MCP 服务账号：%s (%s)", who.username, who.id)

    # 默认库仍要过一遍 ACL：无权就启动失败，别等客户端来问时才报错
    if kb_id:
        try:
            kb.set_active_kb(kb_id)
        except Exception as exc:
            print(f"服务账号无法访问默认库 {kb_id}：{exc}", file=sys.stderr)
            return 2

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            sys.stdout.write(
                json.dumps(
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "JSON 解析失败"}}
                )
                + "\n"
            )
            sys.stdout.flush()
            continue

        try:
            response = handle(request if isinstance(request, dict) else {})
        except Exception:
            logger.warning("mcp_server handle failed\n%s", traceback.format_exc())
            response = {
                "jsonrpc": "2.0",
                "id": request.get("id") if isinstance(request, dict) else None,
                "error": {"code": -32603, "message": "内部错误，详见 stderr 日志"},
            }
        if response is None:
            continue
        sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="把 MyRAG 知识库暴露成 MCP server（stdio）")
    parser.add_argument("--kb", default="", help="默认知识库 id，留空用当前激活库")
    parser.add_argument(
        "--user", required=True, help="服务账号用户名（必填），工具调用以该账号权限运行"
    )
    args = parser.parse_args()
    return serve(args.kb, args.user)


if __name__ == "__main__":
    raise SystemExit(main())
