"""知识库类工具：检索、列文档、通读单篇文档。

这几个是只读能力，默认启用。检索工具会把命中的片段登记进 ctx.sources，
界面上的引用编号就来自这里，保证「模型说的 [2]」和「列表里的第 2 条」一致。
"""

from __future__ import annotations

from src.agent.registry import register
from src.agent.types import RISK_READ, ToolContext, ToolResult
from src.retrieval_result import STATUS_NO_HIT, STATUS_OK, parse_hits

_SEARCH_PARAMS = {
    "type": "object",
    "properties": {
        "query": {
            "type": "string",
            "description": "检索问句。用完整问句效果最好，不要只给一个词。",
        },
        "top_k": {
            "type": "integer",
            "description": "返回片段数，1~10，默认沿用界面设置。",
        },
        "doc_types": {
            "type": "array",
            "items": {"type": "string",
                      "enum": ["pdf", "word", "ppt", "text", "sheet", "image"]},
            "description": "限定文档类型，留空表示全部。",
        },
    },
    "required": ["query"],
}


@register(
    name="kb_search",
    description=(
        "在当前知识库里做混合检索（向量 + 关键词 + 重排），返回最相关的文档片段。"
        "凡是需要依据用户文档回答的问题，都必须先调用它，再根据返回内容作答；"
        "返回的片段带 [编号]，回答时用同样的编号标注出处。"
    ),
    parameters=_SEARCH_PARAMS,
    risk=RISK_READ,
    category="知识库",
    summary="检索当前知识库，返回带编号的片段",
)
def kb_search(
    ctx: ToolContext,
    query: str,
    top_k: int | None = None,
    doc_types: list[str] | None = None,
) -> ToolResult:
    from src.retriever import retrieve

    filters = dict(ctx.filters or {})
    if doc_types:
        # 工具显式指定类型时以工具为准，避免和界面筛选叠加出空结果
        filters["doc_types"] = list(doc_types)

    hits = retrieve(
        query,
        top_k=int(top_k or ctx.top_k),
        document_ids=ctx.document_ids,
        min_score=ctx.min_score,
        filters=filters or None,
        # 显式限定库：不能靠「当前选中的库」猜，否则 Agent 可能读到别的租户
        kb_id=ctx.kb_id or None,
    )
    if not hits:
        return ToolResult(
            ok=True,
            content=(
                "知识库中没有检索到相关片段。可能是文档未索引、问题用词与原文差异过大，"
                "或当前筛选条件太窄。可以换一种问法再试一次。"
            ),
            data={"hits": 0, "results": [], "status": STATUS_NO_HIT},
            summary="没有命中片段",
        )

    hits = parse_hits(hits)
    lines = []
    files: list[str] = []
    for hit in hits:
        index = ctx.add_source(hit)
        meta = hit.get("metadata", {}) or {}
        location = meta.get("source", "未知文件")
        if location not in files:
            files.append(str(location))
        page = int(meta.get("page", 0) or 0)
        section = meta.get("section", "")
        if page:
            location += f" 第 {page} 页"
        if section:
            location += f"「{section}」"
        lines.append(f"[{index}] {location}\n{hit['text']}")

    brief = "、".join(files[:2]) + (f" 等 {len(files)} 份" if len(files) > 2 else "")
    return ToolResult(
        ok=True,
        content="检索到以下片段：\n\n" + "\n\n".join(lines),
        data={
            "hits": len(hits), "query": query,
            "results": hits, "status": STATUS_OK,
        },
        summary=f"命中 {len(hits)} 个片段 · {brief}",
    )


@register(
    name="kb_list_documents",
    description="列出当前知识库里所有文档的名称、类型、片段数与导入时间。需要知道有哪些资料时调用。",
    parameters={"type": "object", "properties": {}},
    risk=RISK_READ,
    category="知识库",
    summary="列出知识库里的文档清单",
)
def kb_list_documents(ctx: ToolContext) -> ToolResult:
    from src.ingest import list_documents

    docs = list_documents(ctx.kb_id or None)
    if not docs:
        return ToolResult(
            ok=True, content="当前知识库还没有文档。", data={"docs": []}, summary="知识库为空"
        )

    lines = [
        f"- {doc['name']}（{doc.get('type', '?')}，{doc.get('chunks', 0)} 个片段，"
        f"导入于 {doc.get('indexed_at', '未知')}）id={doc['id']}"
        for doc in docs
    ]
    return ToolResult(
        ok=True,
        content=f"当前知识库共 {len(docs)} 份文档：\n" + "\n".join(lines),
        data={"docs": [{k: d.get(k) for k in ("id", "name", "type", "chunks")} for d in docs]},
        summary=f"{len(docs)} 份文档 · 共 {sum(int(d.get('chunks', 0) or 0) for d in docs)} 个片段",
    )


@register(
    name="kb_read_document",
    description=(
        "按文档 id 通读一整篇文档的全部片段（按原文顺序）。"
        "适合做全文总结、目录整理、字段抽取；不确定 id 时先调用 kb_list_documents。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "document_id": {"type": "string", "description": "文档 id，来自 kb_list_documents"},
            "max_chunks": {
                "type": "integer",
                "description": "最多读取多少段，默认 30，过长文档可调大但会占用上下文。",
            },
        },
        "required": ["document_id"],
    },
    risk=RISK_READ,
    category="知识库",
    summary="按 id 通读单篇文档全文",
)
def kb_read_document(
    ctx: ToolContext, document_id: str, max_chunks: int | None = None
) -> ToolResult:
    from src.ingest import list_documents
    from src.vector_store import all_chunks

    docs = {doc["id"]: doc for doc in list_documents(ctx.kb_id or None)}
    doc = docs.get(document_id)
    if doc is None:
        return ToolResult.fail(f"找不到 id 为 {document_id} 的文档，请先用 kb_list_documents 确认。")

    chunks = all_chunks([document_id], kb_id=ctx.kb_id or None)
    if not chunks:
        return ToolResult.fail(f"「{doc['name']}」还没有索引片段，可能需要重建索引。")

    limit = int(max_chunks or 30)
    chunks.sort(key=lambda item: int((item.get("metadata") or {}).get("chunk_index", 0)))
    picked = chunks[:limit]
    text = "\n\n".join(chunk["text"] for chunk in picked)
    tail = "" if len(chunks) <= limit else f"\n\n（共 {len(chunks)} 段，只读取了前 {limit} 段）"

    return ToolResult(
        ok=True,
        content=f"文档《{doc['name']}》正文如下：\n\n{text}{tail}",
        data={"document_id": document_id, "name": doc["name"], "chunks": len(picked)},
        summary=f"《{doc['name']}》{len(picked)} 段 · {len(text)} 字",
    )
