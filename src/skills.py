"""技能中心（Skill Center）。

技能 = 一段可复用的任务流程：取哪些资料、用什么提示词、输出什么结构。
它跟「工具」的区别：
- 技能不改变系统状态，只是换一套提示词 + 资料组织方式；
- 工具才是能执行动作的外部能力（写文件、发邮件、跑代码）。

技能定义是纯数据（JSON），放在 skills/<id>/skill.json；
用户在界面上改过的版本写到 data/agent/skills/<id>.json，覆盖内置值，
所以升级代码不会冲掉用户的定制，也不需要把技能写死在 app.py 里。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from src.config import (
    AGENT_SKILL_OVERRIDES,
    HISTORY_TURNS,
    SKILLS_DIR,
    TOP_K,
)
from src import kb as kbstore

_SKILL_ID = re.compile(r"^[a-z][a-z0-9_]{1,31}$")


class SkillError(RuntimeError):
    """技能配置或执行出错，message 直接展示。"""


@dataclass
class SkillInput:
    key: str
    label: str
    type: str = "text"  # document | documents | text | question
    required: bool = True
    placeholder: str = ""

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "label": self.label,
            "type": self.type,
            "required": self.required,
            "placeholder": self.placeholder,
        }


@dataclass
class Skill:
    id: str
    name: str
    description: str = ""
    icon: str = "✦"
    category: str = "通用"
    inputs: list[SkillInput] = field(default_factory=list)
    retrieval: dict = field(default_factory=lambda: {"mode": "none"})
    tools: list[str] = field(default_factory=list)
    system: str = ""
    template: str = "{question}"
    output: str = "markdown"
    enabled: bool = True
    builtin: bool = True

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "icon": self.icon,
            "category": self.category,
            "inputs": [item.to_dict() for item in self.inputs],
            "retrieval": self.retrieval,
            "tools": self.tools,
            "system": self.system,
            "template": self.template,
            "output": self.output,
            "enabled": self.enabled,
            "builtin": self.builtin,
        }

    @property
    def needs_document(self) -> bool:
        return any(item.type in {"document", "documents"} for item in self.inputs)

    @property
    def document_keys(self) -> list[str]:
        return [item.key for item in self.inputs if item.type in {"document", "documents"}]

    @property
    def question_key(self) -> str:
        for item in self.inputs:
            if item.type in {"text", "question"}:
                return item.key
        return "question"


def _read_json(path: Path) -> dict | None:
    try:
        payload = json.loads(path.read_text("utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _parse(payload: dict, builtin: bool) -> Skill | None:
    skill_id = str(payload.get("id", "")).strip()
    if not _SKILL_ID.match(skill_id):
        return None
    inputs = []
    for item in payload.get("inputs", []) or []:
        if not isinstance(item, dict) or not item.get("key"):
            continue
        inputs.append(
            SkillInput(
                key=str(item["key"]),
                label=str(item.get("label") or item["key"]),
                type=str(item.get("type") or "text"),
                required=bool(item.get("required", True)),
                placeholder=str(item.get("placeholder") or ""),
            )
        )
    return Skill(
        id=skill_id,
        name=str(payload.get("name") or skill_id),
        description=str(payload.get("description") or ""),
        icon=str(payload.get("icon") or "✦"),
        category=str(payload.get("category") or "通用"),
        inputs=inputs,
        retrieval=payload.get("retrieval") or {"mode": "none"},
        tools=list(payload.get("tools") or []),
        system=str(payload.get("system") or ""),
        template=str(payload.get("template") or "{question}"),
        output=str(payload.get("output") or "markdown"),
        enabled=bool(payload.get("enabled", True)),
        builtin=builtin,
    )


_cache: dict[str, tuple[float, list[Skill]]] = {}


def _builtin_skills() -> list[Skill]:
    if not SKILLS_DIR.exists():
        return []
    skills = []
    for path in sorted(SKILLS_DIR.glob("*/skill.json")):
        payload = _read_json(path)
        if not payload:
            continue
        skill = _parse(payload, builtin=True)
        if skill:
            skills.append(skill)
    return skills


def list_skills(include_disabled: bool = False) -> list[Skill]:
    """内置 + 用户覆盖合并。覆盖文件只需写想改的字段。"""
    merged: dict[str, Skill] = {skill.id: skill for skill in _builtin_skills()}

    if AGENT_SKILL_OVERRIDES.exists():
        for path in sorted(AGENT_SKILL_OVERRIDES.glob("*.json")):
            payload = _read_json(path)
            if not payload:
                continue
            skill_id = str(payload.get("id") or path.stem)
            base = merged.get(skill_id)
            if base is None:
                skill = _parse({**payload, "id": skill_id}, builtin=False)
                if skill:
                    merged[skill_id] = skill
                continue
            combined = {**base.to_dict(), **payload, "id": skill_id}
            skill = _parse(combined, builtin=True)
            if skill:
                merged[skill_id] = skill

    items = list(merged.values())
    if not include_disabled:
        items = [item for item in items if item.enabled]
    return sorted(items, key=lambda item: (item.category, item.name))


def get_skill(skill_id: str) -> Skill:
    for skill in list_skills(include_disabled=True):
        if skill.id == skill_id:
            return skill
    raise SkillError(f"找不到技能「{skill_id}」。")


def save_skill(payload: dict) -> Skill:
    """保存为覆盖文件。只做基本校验，避免把界面写坏。"""
    skill_id = str(payload.get("id", "")).strip()
    if not _SKILL_ID.match(skill_id):
        raise SkillError("技能 id 只能用小写字母、数字和下划线，且以字母开头（2~32 位）。")
    name = str(payload.get("name", "")).strip()
    if not name:
        raise SkillError("技能名称不能为空。")
    if not str(payload.get("template") or "").strip():
        raise SkillError("提示词模板不能为空。")

    AGENT_SKILL_OVERRIDES.mkdir(parents=True, exist_ok=True)
    target = AGENT_SKILL_OVERRIDES / f"{skill_id}.json"
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), "utf-8")
    _cache.clear()
    return get_skill(skill_id)


def reset_skill(skill_id: str) -> None:
    """删掉覆盖，回到内置版本。"""
    target = AGENT_SKILL_OVERRIDES / f"{skill_id}.json"
    if target.exists():
        target.unlink()
    _cache.clear()


def delete_skill(skill_id: str) -> None:
    skill = get_skill(skill_id)
    if skill.builtin:
        # 内置技能不物理删除，改成禁用，避免下次升级又冒出来
        payload = skill.to_dict()
        payload["enabled"] = False
        save_skill(payload)
        return
    target = AGENT_SKILL_OVERRIDES / f"{skill_id}.json"
    target.unlink(missing_ok=True)
    _cache.clear()


# ---------------------------- 执行 ----------------------------
def _doc_chunks(document_id: str, limit: int) -> tuple[str, str, int]:
    from src.ingest import list_documents
    from src.vector_store import all_chunks

    docs = {doc["id"]: doc for doc in list_documents()}
    doc = docs.get(document_id)
    if doc is None:
        raise SkillError(f"找不到文档 id={document_id}，可能已被删除。")

    chunks = all_chunks([document_id])
    if not chunks:
        raise SkillError(f"「{doc['name']}」还没有索引片段，请先重建索引。")

    chunks.sort(key=lambda item: int((item.get("metadata") or {}).get("chunk_index", 0)))
    picked = chunks[:limit]
    text = "\n\n".join(chunk["text"] for chunk in picked)
    return doc["name"], text, len(chunks)


def _sources(hits: list[dict]) -> list[dict]:
    sources = []
    for index, hit in enumerate(hits, start=1):
        meta = hit.get("metadata", {}) or {}
        rerank = hit.get("rerank_score")
        flat = " ".join(str(hit.get("text", "")).split())
        sources.append(
            {
                "index": index,
                "source": meta.get("source", "未知文件"),
                "page": int(meta.get("page", 0) or 0),
                "section": meta.get("section", ""),
                "similarity": float(hit.get("similarity", 0.0) or 0.0),
                "rerank_score": float(rerank) if rerank is not None else None,
                "bm25": float(hit.get("bm25", 0.0) or 0.0),
                "snippet": flat if len(flat) <= 100 else flat[:100] + "…",
            }
        )
    return sources


def _format_hits(hits: list[dict]) -> str:
    parts = []
    for index, hit in enumerate(hits, start=1):
        meta = hit.get("metadata", {}) or {}
        location = meta.get("source", "未知文件")
        page = int(meta.get("page", 0) or 0)
        section = meta.get("section", "")
        if page:
            location += f" 第 {page} 页"
        if section:
            location += f"「{section}」"
        parts.append(f"[资料 {index}] 来源：{location}\n{hit['text']}")
    return "\n\n".join(parts)


def prepare_skill(
    skill_id: str,
    values: dict | None = None,
    history: list[dict] | None = None,
    filters: dict | None = None,
    top_k: int = TOP_K,
    min_score: float | None = None,
) -> dict:
    """组装技能要发给模型的消息。返回结构与 rag.prepare_answer 一致，便于复用界面。"""
    skill = get_skill(skill_id)
    values = dict(values or {})
    question = str(values.get(skill.question_key) or "").strip()

    mode = str((skill.retrieval or {}).get("mode", "none")).lower()
    limit = int((skill.retrieval or {}).get("max_chunks", 30) or 30)
    # 技能可以自己指定召回数，没写就沿用界面设置
    top_k = int((skill.retrieval or {}).get("top_k") or top_k)
    hits: list[dict] = []
    sources: list[dict] = []
    doc_names: list[str] = []
    context = ""

    if mode == "document":
        document_id = str(values.get("document_id") or "").strip()
        if not document_id:
            raise SkillError("请先选择一份文档。")
        name, context, total = _doc_chunks(document_id, limit)
        doc_names.append(name)
        if total > limit:
            context += f"\n\n（原文共 {total} 段，以上为前 {limit} 段）"
        context = f"【文档：{name}】\n{context}"

    elif mode == "compare":
        pairs = []
        for key in ("doc_a", "doc_b"):
            document_id = str(values.get(key) or "").strip()
            if not document_id:
                raise SkillError("文档对比需要选择两份文档。")
            name, text, total = _doc_chunks(document_id, limit)
            doc_names.append(name)
            pairs.append((key, name, text, total))
        if len({item[1] for item in pairs}) < 2:
            raise SkillError("请选择两份不同的文档。")
        blocks = []
        for label, (key, name, text, total) in zip(("A", "B"), pairs):
            suffix = "" if total <= limit else f"（共 {total} 段，仅前 {limit} 段）"
            blocks.append(f"【文档 {label}：{name}】{suffix}\n{text}")
        context = "\n\n".join(blocks)

    elif mode == "kb":
        from src.retriever import retrieve

        query = question or str(values.get("query") or "")
        if not query:
            raise SkillError("请输入要处理的内容。")
        hits = retrieve(
            query, top_k=top_k, min_score=min_score, filters=filters or None
        )
        if not hits:
            return {
                "skill": skill,
                "messages": [],
                "hits": [],
                "sources": [],
                "message": "知识库里没有检索到相关内容，换一种问法或先补充文档。",
                "doc_names": [],
            }
        sources = _sources(hits)
        context = _format_hits(hits)

    rendered = skill.template
    replacements = {
        "{question}": question or "（无额外说明）",
        "{context}": context or "（本次任务不需要检索资料）",
        "{doc_names}": "、".join(doc_names) or "（未指定）",
        "{today}": date.today().isoformat(),
        "{kb_name}": kbstore.active_kb().get("name", "当前知识库"),
    }
    for key, value in replacements.items():
        rendered = rendered.replace(key, value)
    for key, value in values.items():
        if isinstance(value, str):
            rendered = rendered.replace("{" + key + "}", value)

    messages = [{"role": "system", "content": skill.system.strip() or "你是一个严谨的中文助理。"}]
    if history:
        for item in history[-(HISTORY_TURNS * 2):]:
            role = item.get("role")
            content = (item.get("content") or "").strip()
            if role in {"user", "assistant"} and content:
                messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": rendered})

    return {
        "skill": skill,
        "messages": messages,
        "hits": hits,
        "sources": sources,
        "message": "",
        "doc_names": doc_names,
        "retrieval_query": question,
        "rewrite_method": "",
    }


def answer_skill(
    skill_id: str,
    values: dict | None = None,
    history: list[dict] | None = None,
    filters: dict | None = None,
    top_k: int = TOP_K,
    min_score: float | None = None,
) -> dict:
    """非流式执行，供 Agent 的 run_skill 工具与命令行使用。"""
    from src import langchain_llm
    from src.rag import _wrap_llm_error

    prepared = prepare_skill(
        skill_id, values, history=history, filters=filters, top_k=top_k, min_score=min_score
    )
    if not prepared["messages"]:
        return {"answer": prepared["message"], "sources": [], "doc_names": prepared["doc_names"]}

    try:
        answer = langchain_llm.chat_text(prepared["messages"], kind="skill")
    except Exception as exc:
        raise _wrap_llm_error(exc) from exc

    return {
        "answer": answer or "",
        "sources": prepared["sources"],
        "doc_names": prepared["doc_names"],
    }


def skill_summary_for_prompt() -> str:
    """给 Agent 的系统提示里列一下有哪些技能，方便它决定调用 run_skill。"""
    lines = []
    for skill in list_skills():
        lines.append(f"- {skill.id}：{skill.name} —— {skill.description}")
    return "\n".join(lines)
