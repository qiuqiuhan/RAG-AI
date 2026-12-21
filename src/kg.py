"""知识图谱：把用户主动提供的数据整理成可查可看的实体关系图。

图谱不引入图数据库：实体和关系各一张表，边用 ``source -> target`` 明确记录，
足够支撑「按实体找文档」「一度邻居」「全图预览」这些真正会被用到的操作。

数据来源只有三种，且都必须由用户主动触发：
1. 本地构建（默认）：只读本机文档标题、章节与少量关键词，不调用外部模型；
2. 用户导入：上传自己的 JSON 实体/关系文件；
3. 模型抽取：显式 ``allow_remote=True`` 且管理员开启配置才会把文档内容发送给模型服务。

上传文档本身不会再自动建图，更不会把原文偷偷发到外部。所有入口都过 access：
图里含原文派生信息，跨库读取同样禁止。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from src import access, db, kb
from src.config import GRAPH_MAX_DOCS, GRAPH_REMOTE_EXTRACTION_ALLOWED

_ENT = "kg_entities"
_REL = "kg_relations"
_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.I | re.M)


def _normalize(name: str) -> str:
    return re.sub(r"\s+", "", str(name or "")).strip().lower()[:80]


def _ent_id(kb_id: str, name: str) -> str:
    return f"{kb_id}:{_normalize(name)}"


def _rel_id(kb_id: str, source: str, rel_type: str, target: str) -> str:
    return f"{kb_id}:{_normalize(source)}|{_normalize(rel_type)}|{_normalize(target)}"


def _dumps(value) -> str:
    return json.dumps(list(value or []), ensure_ascii=False)


def _loads(value) -> list:
    try:
        result = json.loads(value or "[]")
        return result if isinstance(result, list) else []
    except (TypeError, ValueError):
        return []


def _parse_loose(text: str) -> dict:
    """模型偶尔会包 ```json 或补一句解释，这里做容错解析。"""
    raw = _FENCE_RE.sub("", str(text or "")).strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        return {"entities": [], "relations": []}
    try:
        payload = json.loads(raw[start : end + 1])
    except (TypeError, ValueError):
        return {"entities": [], "relations": []}
    if not isinstance(payload, dict):
        return {"entities": [], "relations": []}
    entities = payload.get("entities")
    relations = payload.get("relations")
    return {
        "entities": entities if isinstance(entities, list) else [],
        "relations": relations if isinstance(relations, list) else [],
    }


def _require_active(kb_id: str) -> None:
    if kb.active_kb_id() != kb_id:
        raise ValueError("请先切换到这个知识库，再操作知识图谱。")


# ---------------------------- 抽取 ----------------------------

def _section_pairs(document_id: str, doc: dict) -> tuple[list[tuple[str, str]], str]:
    """取「章节 → 正文」片段对，并返回来源标记（chunks / file / none）。

    优先用向量库里的切片；索引缺失时（例如刚清过索引、从未重建过）直接解析
    本机 uploads 里的原文件。这一步只读本地文件、不调模型、不发网络请求——
    否则「索引没建好」就会表现为「图谱只有一个文档点、0 条关系」，让人以为
    功能坏了。解析失败就算了，宁可少几个节点，也不猜内容。
    """
    try:
        from src.vector_store import all_chunks

        chunks = all_chunks([document_id])
    except Exception:
        chunks = []
    if chunks:
        pairs = []
        for chunk in chunks:
            meta = chunk.get("metadata") or {}
            pairs.append((
                str(meta.get("section") or ""),
                str(chunk.get("text") or chunk.get("content") or ""),
            ))
        return pairs, "chunks"

    raw_path = str(doc.get("path") or "")
    if raw_path:
        path = Path(raw_path)
        if path.is_file():
            try:
                from src.document_loader import load_blocks

                blocks = load_blocks(path.name, path.read_bytes())
            except Exception:
                blocks = []
            if blocks:
                return [
                    (str(b.get("section") or ""), str(b.get("text") or ""))
                    for b in blocks
                ], "file"
    return [], "none"


# 结构层类型按 GB/T 1.1-2020 的层次划分：部分 → 章 → 条 → 段 → 列项。
# 段和列项没有独立编号，抽不成节点，所以图上只有「章」和「条」两级。
# 识别不了编号的标题落到「章节」，宁可粗一点，也不把标题猜成别的层级。
_CHAPTER_RE = re.compile(
    r"^\s*(?:第\s*[一二三四五六七八九十百零〇\d]{1,4}\s*(?:章|部分)"
    r"|[一二三四五六七八九十]{1,3}\s*[、.．]\s*\S"
    r"|\d{1,2}\s*[、.．](?!\d)\s*\S"
    r"|\d{1,2}\s+\S)"
)
_ARTICLE_RE = re.compile(
    r"^\s*(?:第\s*[一二三四五六七八九十百零〇\d]{1,4}\s*条"
    r"|\d{1,2}(?:\.\d{1,3}){1,3}(?![\d.])"
    r"|[（(]\s*[一二三四五六七八九十百零〇\d]{1,3}\s*[）)])"
)
_SECTION_DESC = {
    "章": "文档中的一级标题",
    "条": "章下有编号的细分标题",
    "章节": "文档中出现的章节标题",
}

# 「字段名：值」→ 实体类型。设备表、接口规范里这些字段几乎不会写错，
# 比任何语义猜测都稳，所以本地抽取直接按字段落类型。
_FIELD_KIND = {
    "品牌": "组织",
    "型号": "型号",
    "软件名称": "产品",
    "产品名称": "产品",
    "设备名称": "产品",
    "系统名称": "产品",
    "功能区": "地点",
}

# 机构/产品名里出现这些词，多半是从句子里截出来的一段，不是名字本身。
_NOT_ORG = (
    "显示", "称为", "包括", "以及", "作为", "负责", "使用", "通过", "进行", "需要",
    "支持", "提供", "位于", "属于", "设置", "配置", "例如", "比如", "其中", "其他",
    "相关", "上述", "如下", "所示", "便于", "可按", "由", "并", "均", "该", "本",
)


def _section_kind(title: str) -> str:
    """按编号形态判断标题属于哪一层：章 / 条 / 章节（兜底）。"""
    text = str(title or "").strip()
    if not text:
        return "章节"
    if _CHAPTER_RE.match(text):
        return "章"
    if _ARTICLE_RE.match(text):
        return "条"
    return "章节"


def _local_extract(kb_id: str, document_id: str, doc: dict) -> dict:
    """纯本机抽取：只用文档名、章节标题与显式标记的词，不调用模型。

    这里刻意不做「智能」推断：隐私优先的场景里，宁可少抽几个节点，也不能
    把原文整段发给外部服务。返回结构与模型抽取一致，后续写图逻辑共用。
    """
    doc_name = str(doc.get("name") or document_id)
    entities: list[dict] = []
    relations: list[dict] = []
    seen: set[str] = set()
    rel_seen: set[tuple[str, str, str]] = set()

    def relate(source: str, target: str, kind: str) -> None:
        left, right = _normalize(source), _normalize(target)
        if not left or not right or left == right:
            return
        key = (left, right, kind)
        if key in rel_seen:
            return
        rel_seen.add(key)
        relations.append({"from": source, "to": target, "type": kind})

    def add(name: str, kind: str, description: str = "", mentions: int = 1) -> str:
        name = re.sub(r"\s+", " ", str(name or "")).strip(" ：:·-—")
        key = _normalize(name)
        if not name or len(name) > 80 or key in seen:
            return ""
        seen.add(key)
        entities.append({
            "name": name,
            "type": kind,
            "description": str(description or "")[:60],
            "mentions": max(1, int(mentions or 1)),
        })
        return key

    doc_key = add(doc_name, "文档", "本地从文档标题生成")
    pairs, source = _section_pairs(document_id, doc)

    sections: list[tuple[str, str, str]] = []
    # 章 → 条 的父子关系靠「最近一次出现的章」推，标题平铺时也能还原出文档树。
    current_chapter = ""
    for section, content in pairs:
        section = section.strip()
        anchor = doc_name
        parent = doc_name
        if section and len(section) <= 80 and section != doc_name:
            kind = _section_kind(section)
            key = add(section, kind, content.strip()[:40] or _SECTION_DESC.get(kind, ""))
            parent = current_chapter if (kind == "条" and current_chapter) else doc_name
            if key and key != doc_key:
                relate(parent, section, "包含")
            if kind == "章":
                current_chapter = section
            anchor = section
            if (kind, section) not in sections:
                sections.append((kind, section, parent))
        # 表格/规范类文本里「字段名：值」是最稳的实体来源：品牌、型号、软件名称、
        # 功能区后面跟的一定是具体对象，不需要模型猜。只在冒号紧邻时抓，宁可漏。
        for field, value in re.findall(
            r"(品牌|型号|软件名称|产品名称|设备名称|系统名称|功能区)\s*[:：]\s*"
            r"([^\s，,；;、|（）()]{2,24})",
            content,
        ):
            kind = _FIELD_KIND.get(field)
            if not kind or value.isdigit():
                continue
            if add(value, kind, f"原文「{field}」字段"):
                relate(anchor, value, "提及")

        # 型号：带连字符的字母数字代号（JBN-CK-GTGP / P116A）。这类串以前一律算「概念」，
        # 于是设备表里的型号全混在概念团里，看不出「这一片是硬件」。
        for raw in re.findall(r"\b[A-Z]{2,6}(?:-[A-Z0-9]{2,8}){1,3}\b", content):
            if add(raw, "型号", "原文中出现的型号编码"):
                relate(anchor, raw, "提及")

        # 指标：带比较符的量化要求（不低于 90% / ≤ 20ms），是规范类文档的核心约束。
        for raw in re.findall(
            r"(?:≥|≤|>=|<=|不低于|不高于|不超过|不少于|至少)\s?\d+(?:\.\d+)?\s?"
            r"(?:%|寸|英寸|mm|cm|MB|GB|TB|Mbps|ms|小时|分钟|天|人|台|套|位)",
            content,
        ):
            if add(raw, "指标", "原文中的量化要求"):
                relate(anchor, raw, "提及")

        # 组织 / 产品不做自由文本猜测：中文没有词边界，「成功后写入平台」这类句子碎片
        # 会被当成产品名，图上就多出一片假节点。只有「字段名：值」里出现的才算。
        # 需要更全的人物 / 地点 / 事件，走模型抽取（设置里需显式授权）。


        # 条款：标准号（GB/T 1.1-2020 / ISO 9001），规范文本的引用来源。
        for raw in re.findall(
            r"(?:GB/T|GB|GA/T|GA|ISO/IEC|ISO|IEC)\s?\d+(?:\.\d+)*(?:[—–-]\d{4})?",
            content,
        ):
            if add(raw, "条款", "原文引用的标准条款"):
                relate(anchor, raw, "提及")

        # 显式书名号 / 方括号 / 全大写代号，才是「原文明确给出的专名」。
        for raw in re.findall(r"《[^》]{2,24}》|【[^】]{2,24}】|\b[A-Z][A-Z0-9-]{2,23}\b", content):
            token = raw.strip("《》【】")
            if not token or token.lower() in {"http", "https", "json", "api"}:
                continue
            add(token, "概念", "原文中明确出现的专名")
            relate(anchor, token, "提及")
        if len(sections) >= 30 and len(seen) >= 60:
            break

    # 同级相邻连一条弱关系：只在同一个父节点下连（章连章、同一章的条连条），
    # 跨章的条不连，否则 2.1 会连到上一章的 1.2，图上多出一条不存在的结构边。
    last_of_parent: dict[tuple[str, str], str] = {}
    for kind, title, parent in sections:
        slot = (kind, parent)
        previous = last_of_parent.get(slot)
        if previous and previous != title:
            relate(previous, title, "相邻")
        last_of_parent[slot] = title
    return {"entities": entities, "relations": relations, "source": source}


def extract_document(document_id: str, kb_id: str = "", *, allow_remote: bool = False) -> dict:
    """抽取单份文档的实体与关系，返回结构化结果（不写库）。

    默认纯本机。只有显式 ``allow_remote=True`` 且管理员开启配置时，才会把
    文档内容交给 ``entity_extract`` 技能（即外部模型服务）。
    """
    kb_id = kb_id or kb.active_kb_id()
    access.assert_read(kb_id)
    _require_active(kb_id)
    from src.ingest import list_documents

    doc = next((x for x in list_documents(kb_id) if x.get("id") == document_id), None)
    if doc is None:
        raise KeyError(f"找不到文档：{document_id}")

    if allow_remote:
        if not GRAPH_REMOTE_EXTRACTION_ALLOWED:
            raise ValueError(
                "模型抽取未启用：需管理员在 .env 设置 GRAPH_REMOTE_EXTRACTION_ALLOWED=true，"
                "并明确同意将文档内容发送给模型服务。"
            )
        from src import skills
        try:
            result = skills.answer_skill(
                "entity_extract", {"document_id": document_id, "question": ""}
            )
            data = _parse_loose(result.get("answer") or "")
            if data["entities"]:
                return data
        except Exception:
            pass
    return _local_extract(kb_id, document_id, doc)


def _merge(kb_id: str, document_id: str, data: dict) -> tuple[int, int]:
    """把一次抽取结果并入图，返回新增实体/关系数。"""
    now = time.time()
    names: set[str] = set()
    added_entities = 0
    added_relations = 0

    for raw in data.get("entities") or []:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        if not name or len(name) > 80:
            continue
        names.add(_normalize(name))
        eid = _ent_id(kb_id, name)
        current = db.one(f"SELECT * FROM {_ENT} WHERE id=?", (eid,))
        documents = _loads((current or {}).get("documents"))
        if document_id not in documents:
            documents.append(document_id)
        delta = max(1, int(raw.get("mentions") or 1))
        if current:
            db.execute(
                f"UPDATE {_ENT} SET documents=?, mentions=mentions+?, updated=? WHERE id=?",
                (_dumps(documents), delta, now, eid),
            )
        else:
            db.upsert(
                _ENT,
                "id",
                {
                    "id": eid,
                    "kb_id": kb_id,
                    "name": name,
                    "type": str(raw.get("type") or "概念")[:20],
                    "description": str(raw.get("description") or "")[:300],
                    "mentions": delta,
                    "documents": _dumps(documents),
                    "created": now,
                    "updated": now,
                },
            )
            added_entities += 1

    for raw in data.get("relations") or []:
        if not isinstance(raw, dict):
            continue
        source = str(raw.get("from") or raw.get("source") or "").strip()
        target = str(raw.get("to") or raw.get("target") or "").strip()
        rel_type = str(raw.get("type") or "相关").strip()[:20]
        if not source or not target or source == target:
            continue
        if len(source) > 80 or len(target) > 80:
            continue
        rid = _rel_id(kb_id, source, rel_type, target)
        current = db.one(f"SELECT * FROM {_REL} WHERE id=?", (rid,))
        documents = _loads((current or {}).get("documents"))
        if document_id not in documents:
            documents.append(document_id)
        if current:
            db.execute(
                f"UPDATE {_REL} SET documents=? WHERE id=?", (_dumps(documents), rid)
            )
            continue
        # 关系两端必须是图里存在的节点，模型漏给实体时补一个占位节点
        for name in (source, target):
            if _normalize(name) in names:
                continue
            eid = _ent_id(kb_id, name)
            if db.one(f"SELECT id FROM {_ENT} WHERE id=?", (eid,)):
                continue
            db.upsert(
                _ENT,
                "id",
                {
                    "id": eid,
                    "kb_id": kb_id,
                    "name": name,
                    "type": "概念",
                    "description": "",
                    "mentions": 1,
                    "documents": _dumps([document_id]),
                    "created": now,
                    "updated": now,
                },
            )
            added_entities += 1
        db.upsert(
            _REL,
            "id",
            {
                "id": rid,
                "kb_id": kb_id,
                "source": source,
                "target": target,
                "type": rel_type,
                "documents": _dumps([document_id]),
                "created": now,
            },
        )
        added_relations += 1
    return added_entities, added_relations


# ---------------------------- 构建 ----------------------------

def _purge_document(kb_id: str, document_id: str) -> None:
    """从图里摘掉某份文档的贡献，没人引用的节点/边一并删除。"""
    for table in (_ENT, _REL):
        rows = db.query(
            f"SELECT id, documents FROM {table} WHERE kb_id=? AND documents LIKE ?",
            (kb_id, f"%{document_id}%"),
        )
        for row in rows:
            documents = [item for item in _loads(row.get("documents")) if item != document_id]
            if documents:
                db.execute(
                    f"UPDATE {table} SET documents=? WHERE id=?",
                    (_dumps(documents), row["id"]),
                )
            else:
                db.delete(table, "id=?", (row["id"],))


def purge_document(kb_id: str, document_id: str) -> int:
    access.assert_write(kb_id)
    before = stats(kb_id)["entities"]
    _purge_document(kb_id, document_id)
    return before - stats(kb_id)["entities"]


def build(
    kb_id: str = "",
    document_ids: list[str] | None = None,
    force: bool = False,
    progress=None,
    *,
    allow_remote: bool = False,
) -> dict:
    """构建/增量更新图谱。不传 document_ids 时按当前库的文档全量重建。

    默认本地抽取；只有显式 allow_remote=True 才会考虑外部模型服务。
    """
    kb_id = kb_id or kb.active_kb_id()
    access.assert_write(kb_id)
    _require_active(kb_id)
    from src.ingest import list_documents

    all_docs = list_documents(kb_id)
    if document_ids:
        wanted = set(document_ids)
        docs = [doc for doc in all_docs if doc.get("id") in wanted]
        whole = False
    else:
        docs = all_docs[: max(1, int(GRAPH_MAX_DOCS))]
        whole = True

    if not docs:
        # 图谱只来自用户上传的文档：库里没有文档就必须得到空图，
        # 不能让历史残留数据冒充「从当前文档生成」的图谱。
        clear(kb_id)
        return {
            "documents": 0, "entities": 0, "relations": 0, "skipped": 0,
            "failed": [], "reason": "no_documents",
        }

    if whole:
        clear(kb_id)
    else:
        for doc in docs:
            _purge_document(kb_id, str(doc.get("id") or ""))

    entities = relations = skipped = 0
    from_files = 0
    failed: list[str] = []
    for index, doc in enumerate(docs, start=1):
        document_id = str(doc.get("id") or "")
        name = str(doc.get("name") or document_id)
        if progress:
            progress(index, len(docs), name)
        try:
            data = extract_document(document_id, kb_id, allow_remote=allow_remote)
            added_e, added_r = _merge(kb_id, document_id, data)
            entities += added_e
            relations += added_r
            if data.get("source") == "file":
                from_files += 1
        except Exception as exc:
            failed.append(f"{name}: {exc}")
        if not document_ids:
            skipped += 0
    return {
        "documents": len(docs),
        "entities": entities,
        "relations": relations,
        "skipped": skipped,
        "from_files": from_files,
        "failed": failed,
    }


def clear(kb_id: str) -> None:
    access.assert_write(kb_id)
    db.delete(_ENT, "kb_id=?", (kb_id,))
    db.delete(_REL, "kb_id=?", (kb_id,))


def import_graph(
    kb_id: str,
    entities: list[dict],
    relations: list[dict],
    *,
    replace: bool = True,
) -> dict:
    """导入用户自己准备的图谱数据（本地写入，不读取文档、不调用模型）。

    传入 ``{"entities": [...], "relations": [...]}`` 的两个列表。实体需要 name，
    关系需要 from/source 与 to/target；两端必须出现在实体列表里，避免生成幽灵节点。
    """
    access.assert_write(kb_id)
    if not isinstance(entities, list) or not isinstance(relations, list):
        raise ValueError("图谱文件格式应为 {\"entities\": [...], \"relations\": [...]}")

    if replace:
        clear(kb_id)

    now = time.time()
    valid: set[str] = set()
    added_entities = 0
    for raw in entities:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        if not name or len(name) > 80:
            continue
        key = _normalize(name)
        if not key or key in valid:
            continue
        valid.add(key)
        db.upsert(
            _ENT,
            "id",
            {
                "id": _ent_id(kb_id, name),
                "kb_id": kb_id,
                "name": name,
                "type": str(raw.get("type") or "概念")[:20],
                "description": str(raw.get("description") or "")[:300],
                "mentions": max(0, int(raw.get("mentions") or 1)),
                "documents": "[]",
                "created": now,
                "updated": now,
            },
        )
        added_entities += 1

    added_relations = 0
    for raw in relations:
        if not isinstance(raw, dict):
            continue
        source = str(raw.get("from") or raw.get("source") or "").strip()
        target = str(raw.get("to") or raw.get("target") or "").strip()
        rel_type = str(raw.get("type") or "相关").strip()[:20] or "相关"
        if (
            not source or not target or source == target
            or _normalize(source) not in valid or _normalize(target) not in valid
        ):
            continue
        db.upsert(
            _REL,
            "id",
            {
                "id": _rel_id(kb_id, source, rel_type, target),
                "kb_id": kb_id,
                "source": source,
                "target": target,
                "type": rel_type,
                "documents": "[]",
                "created": now,
            },
        )
        added_relations += 1

    return {
        "entities": added_entities,
        "relations": added_relations,
        "replaced": bool(replace),
    }


# ---------------------------- 查询 ----------------------------

def _entity(row: dict) -> dict:
    item = dict(row)
    item["documents"] = _loads(item.get("documents"))
    item.pop("kb_id", None)
    return item


def _relation(row: dict) -> dict:
    item = dict(row)
    item["documents"] = _loads(item.get("documents"))
    item.pop("kb_id", None)
    return item


def get_graph(kb_id: str, limit: int = 300) -> dict:
    access.assert_read(kb_id)
    entity_rows = db.query(
        f"SELECT * FROM {_ENT} WHERE kb_id=? ORDER BY mentions DESC, name ASC LIMIT ?",
        (kb_id, int(limit)),
    )
    relation_rows = db.query(
        f"SELECT * FROM {_REL} WHERE kb_id=? ORDER BY created DESC LIMIT ?",
        (kb_id, int(limit) * 2),
    )
    return {
        "entities": [_entity(row) for row in entity_rows],
        "relations": [_relation(row) for row in relation_rows],
        "stats": stats(kb_id),
    }


def search(kb_id: str, query: str, limit: int = 20) -> list[dict]:
    access.assert_read(kb_id)
    term = str(query or "").strip().lower()
    if not term:
        return [_entity(row) for row in db.query(
            f"SELECT * FROM {_ENT} WHERE kb_id=? ORDER BY mentions DESC LIMIT ?",
            (kb_id, int(limit)),
        )]
    rows = db.query(
        f"SELECT * FROM {_ENT} WHERE kb_id=? AND (LOWER(name) LIKE ? OR LOWER(description) LIKE ?) "
        f"ORDER BY mentions DESC LIMIT ?",
        (kb_id, f"%{term}%", f"%{term}%", int(limit)),
    )
    return [_entity(row) for row in rows]


def match_entities(kb_id: str, query: str, limit: int = 5) -> list[dict]:
    """从问句里认出图里的实体，供 GraphRAG 做图扩展。

    为什么不直接用 `search()`：那是整串 LIKE 匹配，「SC-55 的保修期是多久」
    不可能命中实体名「SC-55」。这里改成「实体名被问句覆盖了多少」：
    实体名的字符二元组有多少出现在问句里，覆盖率高的就是用户真正提到的实体。
    纯字符重叠，不引入分词依赖，也不花 token。
    """
    access.assert_read(kb_id)
    text = "".join(str(query or "").lower().split())
    if not text:
        return []

    grams = {text[i:i + 2] for i in range(len(text) - 1)} or {text}
    rows = db.query(
        f"SELECT * FROM {_ENT} WHERE kb_id=? ORDER BY mentions DESC LIMIT ?",
        (kb_id, 2000),
    )

    scored: list[tuple[float, dict]] = []
    for row in rows:
        name = str(row.get("name") or "").strip()
        key = _normalize(name)
        if len(key) < 2:
            continue
        # 单字实体（如「轴」）噪音太大，要求至少两个字符才有区分度
        name_grams = {key[i:i + 2] for i in range(len(key) - 1)}
        if not name_grams:
            continue
        cover = len(name_grams & grams) / len(name_grams)
        if key in text:
            cover = 1.0
        # 0.3 而不是 0.5：中文短名的二元组只有两三个，命中一个就该算提到过
        if cover < 0.30:
            continue
        # 覆盖率相同的时候，越短的名字越可能是专名（「保修期」优于「保修期说明」）
        scored.append((cover - len(key) * 0.002, _entity(row)))

    scored.sort(key=lambda item: item[0], reverse=True)
    return [item for _score, item in scored[: max(1, int(limit))]]


def neighbors(kb_id: str, name: str, limit: int = 60) -> dict:
    """一度邻居子图：给某个实体的上下游关系。"""
    access.assert_read(kb_id)
    key = _normalize(name)
    rows = db.query(
        f"SELECT * FROM {_REL} WHERE kb_id=? AND (LOWER(source)=? OR LOWER(target)=?) "
        f"ORDER BY created DESC LIMIT ?",
        (kb_id, key, key, int(limit)),
    )
    relations = [_relation(row) for row in rows]
    involved = {key}
    for rel in relations:
        involved.add(_normalize(rel["source"]))
        involved.add(_normalize(rel["target"]))
    entities = []
    for item in involved:
        row = db.one(f"SELECT * FROM {_ENT} WHERE id=?", (f"{kb_id}:{item}",))
        if row:
            entities.append(_entity(row))
    return {"entities": entities, "relations": relations}


def stats(kb_id: str) -> dict:
    access.assert_read(kb_id)
    entity_count = db.scalar(f"SELECT COUNT(*) AS n FROM {_ENT} WHERE kb_id=?", (kb_id,), 0)
    relation_count = db.scalar(f"SELECT COUNT(*) AS n FROM {_REL} WHERE kb_id=?", (kb_id,), 0)
    doc_ids: set[str] = set()
    for row in db.query(f"SELECT documents FROM {_ENT} WHERE kb_id=?", (kb_id,)):
        doc_ids.update(str(item) for item in _loads(row.get("documents")))
    types: dict[str, int] = {}
    for row in db.query(
        f"SELECT type, COUNT(*) AS n FROM {_ENT} WHERE kb_id=? GROUP BY type", (kb_id,)
    ):
        types[str(row.get("type") or "未分类")] = int(row.get("n") or 0)
    top = [
        {"name": row["name"], "mentions": int(row.get("mentions") or 0)}
        for row in db.query(
            f"SELECT name, mentions FROM {_ENT} WHERE kb_id=? ORDER BY mentions DESC LIMIT 8",
            (kb_id,),
        )
    ]
    return {
        "entities": int(entity_count or 0),
        "relations": int(relation_count or 0),
        "documents": len(doc_ids),
        "types": dict(sorted(types.items(), key=lambda kv: -kv[1])),
        "top": top,
    }
