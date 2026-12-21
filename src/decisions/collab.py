"""多 Agent 协作执行器：按计划把任务分给不同角色，并行跑完再汇总。

三块核心机制：

**黑板（blackboard）**
任务之间不直接调用，只读写黑板。上游产出按 task_id 存放，下游任务通过 deps
取用。好处是「谁依赖谁」只由计划决定，运行时不需要知道彼此的调用栈——
这也是并行执行的前提。

**分层并行**
同一层内没有依赖的任务用线程池并发跑（默认 4）；每完成一个就立刻抛事件，
界面不用等整层跑完才动。线程必须 `copy_context()`，
否则线程里的 current_user 会回落成 system，多租户隔离被绕过（踩过）。

**降级不失败**
每个任务先试模型，模型不可用就走规则产出（证据要点 / 统计结论 / 结构化汇总）。
一次决策只要有一半任务成功就还能给出答案，比整单报错有用得多。
"""

from __future__ import annotations

import contextvars
import re
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from typing import Iterator

from src import oplog
from src.config import (
    DECISIONS_EVIDENCE_CHARS,
    DECISIONS_TASK_TOP_K,
    DECISIONS_WORKERS,
)
from src.decisions import analytics, approval, crosskb, llm, planner, roles, store
from src.retrieval_result import score_of

_SENTENCE_SPLIT = ("。", "；", "\n")
# 任务产出里用于标注来源的「【任务名】」前缀
_HEADER_RE = re.compile(r"^【[^】]{1,40}】\s*")


class SourceBook:
    """全局引用编号：同一片段多处命中只占一个编号，编号稳定可回查。"""

    def __init__(self) -> None:
        self.items: list[dict] = []
        self._index: dict[tuple, int] = {}

    def add(self, hit: dict, kb_id: str = "", kb_name: str = "") -> int:
        metadata = hit.get("metadata") or {}
        key = (
            kb_id or metadata.get("kb_id") or "",
            metadata.get("source") or "",
            int(metadata.get("page") or 0),
            str(metadata.get("section") or ""),
        )
        if key in self._index:
            return self._index[key]
        text = " ".join(str(hit.get("text") or "").split())
        entry = {
            "index": len(self.items) + 1,
            "kb_id": key[0],
            "kb_name": kb_name,
            "source": key[1] or "未知文件",
            "page": key[2],
            "section": key[3],
            "score": round(score_of(hit), 3),
            "snippet": text[:120],
            "text": text,
        }
        self.items.append(entry)
        self._index[key] = entry["index"]
        return entry["index"]

    def block(self, numbers: list[int] | None = None, limit: int = DECISIONS_EVIDENCE_CHARS) -> str:
        """拼成给模型看的证据块，带 [n] 编号与出处。"""
        used = 0
        lines: list[str] = []
        for item in self.items:
            if numbers is not None and item["index"] not in numbers:
                continue
            text = item["text"][:600]
            if used + len(text) > limit:
                break
            used += len(text)
            page = f" p.{item['page']}" if item["page"] else ""
            kb_part = f"（{item['kb_name']}）" if item["kb_name"] else ""
            lines.append(f"[{item['index']}] {item['source']}{page}{kb_part}：{text}")
        return "\n".join(lines)

    def by_numbers(self, numbers: list[int]) -> list[dict]:
        wanted = set(numbers)
        return [item for item in self.items if item["index"] in wanted]


def _pick_sentences(text: str, limit: int = 3) -> str:
    """从片段里截一句最能当证据的话。片段常以半句开头，尽量从第一个完整句读起。"""
    flat = " ".join(str(text or "").split())
    if not flat:
        return ""
    for sep in _SENTENCE_SPLIT:
        parts = [part.strip() for part in flat.split(sep) if len(part.strip()) >= 12]
        if parts:
            return parts[0][:160]
    return flat[:160]


def _retrieve(query: str, kb_ids: list[str], top_k: int, filters: dict | None) -> list[dict]:
    """取证走 decisions.evidence：未过滤候选 + 自己判相关。

    直接用默认检索阈值会踩「重排分被当绝对阈值」的坑，
    小知识库上经常一条都召不回来（详见 evidence 模块注释）。
    """
    from src.decisions import evidence

    return evidence.search(query, kb_ids=kb_ids, top_k=top_k, filters=filters)


def _role_prompt(role, task: dict, goal: str, evidence: str, upstream: str) -> list[dict]:
    limits = (
        "规则：\n"
        "1. 只依据「证据」和「上游产出」，不要用常识补齐。\n"
        "2. 引用证据时用 [编号]。\n"
        "3. 证据不足就直说缺什么，不要编。\n"
        "4. 中文输出，结论先行，不要复述过程。"
    )
    user = [f"总目标：{goal}", f"你这一步的任务：{task.get('title', '')}"]
    if task.get("note"):
        user.append(f"补充要求：{task['note']}")
    if upstream:
        user.append(f"\n上游产出：\n{upstream}")
    user.append(f"\n证据：\n{evidence or '（没有检索到相关片段）'}")
    return [
        {"role": "system", "content": f"{role.system}\n\n{limits}"},
        {"role": "user", "content": "\n".join(user)},
    ]


def _bigrams(text: str) -> set[str]:
    flat = "".join(str(text or "").split())
    return {flat[i : i + 2] for i in range(len(flat) - 1)}


def _merge_parts(parts: list[str], threshold: float = 0.6) -> str:
    """合并上游产出时去掉重复内容。

    合成任务的上游常常「检索要点」和「跨库对比」说的是同一件事，
    直接拼接会让同一段话出现两遍。这里从最下游开始收，
    与已收内容重合度过高的部分丢掉。

    最下游那段去掉「【任务名】」前缀：它自己的正文已经带了标题，
    再套一层就变成「【跨库对比】跨库对比：…」，读起来像机器拼接。
    其余段保留前缀（它们是依据，需要标出来源）。
    """
    cleaned = [str(part).strip() for part in parts if str(part).strip()]
    if cleaned:
        # parts 按 deps 顺序排（上游 → 下游），最下游是最后一个
        cleaned[-1] = _HEADER_RE.sub("", cleaned[-1], count=1)

    kept: list[str] = []
    grams: list[set[str]] = []
    for part in reversed(cleaned):
        current = _bigrams(part)
        if any(
            len(current & other) / max(1, len(current | other)) > threshold
            for other in grams
        ):
            continue
        # 依据段的前缀与正文分开比：前缀只有几个字，会把重合度算虚高
        kept.append(part)
        grams.append(current)
    # 不翻转：先收的本来就是最下游的结论，读起来是「结论 → 依据」
    return "\n\n".join(kept)


def _deterministic_output(role_id: str, task: dict, hits: list[dict], board_parts: list[str], book: SourceBook, numbers: list[int]) -> str:
    """没有模型时的产出：把证据按角色职责整理成结构化文本。"""
    kind = task.get("kind")
    if kind == "retrieval" or role_id == "researcher":
        if not numbers:
            return "（没有检索到相关片段）"
        lines = []
        for number in numbers[:6]:
            item = next((x for x in book.items if x["index"] == number), None)
            if not item:
                continue
            page = f" p.{item['page']}" if item["page"] else ""
            lines.append(f"- [{number}] {item['source']}{page}：{_pick_sentences(item['text'])}")
        return "\n".join(lines)

    if kind == "review" or role_id == "reviewer":
        text = "\n".join(board_parts)
        if not text:
            return "（没有可审计的上游产出）"
        try:
            from src import faithfulness

            grounded = faithfulness.groundedness(text, book.items)
            numbers_check = faithfulness.number_consistency(text, book.items)
        except Exception:
            return f"- 上游结论共 {len(text)} 字，未做自动核对（模块不可用）"
        verdict = "通过" if grounded.get("grounded_rate", 0) >= 0.6 else "存疑"
        lines = [
            f"- 判定：{verdict}（有证据支撑的句子占 {grounded.get('grounded_rate', 0):.0%}）",
            f"- 数字一致性：{numbers_check.get('rate', 0):.0%}"
            f"，对不上的数字 {len(numbers_check.get('missing') or [])} 个",
        ]
        for sentence in (grounded.get("unsupported") or [])[:3]:
            lines.append(f"- 缺证据：{str(sentence)[:80]}")
        return "\n".join(lines)

    if kind == "crosskb":
        return ""  # 由 _crosskb_task 单独产出

    if kind == "synthesis":
        if not board_parts:
            return "（上游没有产出）"
        merged = _merge_parts(board_parts)
        if numbers:
            merged += "\n\n**引用**：" + "、".join(f"[{n}]" for n in numbers[:8])
        return merged

    if kind == "approval":
        return "（审批单已生成，等待人工处理）"

    # analysis / advice 由各自模块给出结构化结果，这里只做兜底汇总
    if not board_parts:
        return "（没有可分析的内容）"
    return "\n\n".join(part.strip() for part in board_parts if part.strip())


def _task_evidence(task: dict, kb_ids: list[str], top_k: int, filters: dict | None, cache: dict, cache_lock) -> tuple[list[dict], list[int]]:
    """取该任务的证据。同一个检索式在一次运行内只查一次。"""
    query = str(task.get("query") or "").strip()
    key = (query, tuple(kb_ids), top_k)
    with cache_lock:
        cached = cache.get(key)
    if cached is None:
        hits = _retrieve(query, kb_ids, top_k, filters)
        with cache_lock:
            cache[key] = hits
    else:
        hits = cached
    return hits, []


def _execute_task(
    task: dict,
    *,
    goal: str,
    kb_ids: list[str],
    book: SourceBook,
    board: dict[str, dict],
    cache: dict,
    cache_lock,
    top_k: int,
    filters: dict | None,
    use_llm: bool,
    run_id: str,
    extra_evidence: list[dict] | None = None,
) -> dict:
    """跑一个任务，返回结构化结果。**不抛异常**：失败也返回 ok=False。"""
    started = time.time()
    kind = str(task.get("kind") or "retrieval")
    role = roles.get(task.get("role") or roles.TASK_ROLE.get(kind, "researcher"))
    numbers: list[int] = []
    analysis: dict | None = None
    ticket: dict | None = None
    result: dict = {
        "id": task["id"],
        "title": task.get("title", ""),
        "kind": kind,
        "role": role.id,
        "role_name": role.name,
        "ok": True,
        "output": "",
        "error": "",
        "sources": [],
        "tools": [],
        "llm": False,
        "ms": 0,
        "analysis": None,
        "ticket": None,
    }

    try:
        if kind == "workflow":
            output, sources, tools = _run_workflow_task(task, goal, kb_ids, board, top_k, filters)
            result.update(output=output, sources=sources, tools=tools)
            result["ms"] = round((time.time() - started) * 1000)
            return result

        if kind == "tool":
            output, tools, sources = _run_tool_task(task, kb_ids)
            result.update(output=output, tools=tools, sources=sources)
            result["ms"] = round((time.time() - started) * 1000)
            return result

        if kind == "approval":
            ticket = _make_ticket(task, goal, board, run_id)
            result.update(
                output=(
                    f"已生成审批单 {ticket['id']}（{ticket['status_label']}）\n\n"
                    f"- 事项：{ticket['title']}\n- 风险：{ticket['risk_label']}\n"
                    f"- 说明：{ticket['detail'][:300]}"
                ),
                ticket=ticket,
            )
            result["ms"] = round((time.time() - started) * 1000)
            return result

        if kind == "crosskb":
            comparison = crosskb.compare(goal or task.get("query", ""), kb_ids=kb_ids, top_k=top_k, filters=filters)
            for item in comparison.get("per_kb") or []:
                for hit in item.get("evidence") or []:
                    numbers.append(book.add(hit, item["kb_id"], item["name"]))
            text = crosskb.render(comparison)
            if use_llm:
                summary = llm.try_chat(
                    [
                        {
                            "role": "system",
                            "content": (
                                "你在做跨知识库对比。依据分库证据写结论，必须区分"
                                "「多库一致」「单库独有」「互相矛盾」三种情况，矛盾时不要替人拍板。"
                            ),
                        },
                        {
                            "role": "user",
                            "content": f"问题：{goal}\n\n{text[:5000]}\n\n证据：\n{book.block(numbers)}",
                        },
                    ],
                    timeout=90.0,
                    kind="decision_crosskb",
                )
                if summary:
                    text = summary + "\n\n---\n\n" + text
                    result["llm"] = True
            analysis = {
                "findings": comparison.get("findings") or [],
                "conflicts": [
                    {
                        "attribute": row["attribute"],
                        "unit": row["unit"],
                        "values": [v for item in row["values"] for v in item["value"]],
                        "sources": [item["kb"] for item in row["values"]],
                    }
                    for row in comparison.get("conflicts") or []
                ],
                "tables": [_crosskb_table(comparison)] if comparison.get("per_kb") else [],
                "comparison": comparison,
            }
            result.update(output=text, analysis=analysis)
            result["ms"] = round((time.time() - started) * 1000)
            return result

        # 通用任务：先取证，再按角色加工
        hits, _ = _task_evidence(task, kb_ids, top_k, filters, cache, cache_lock)
        if extra_evidence:
            hits = list(extra_evidence) + list(hits)
        for hit in hits:
            kb_id = (hit.get("metadata") or {}).get("kb_id") or (kb_ids[0] if kb_ids else "")
            numbers.append(book.add(hit, kb_id, _kb_name(kb_id) if kb_id else ""))

        upstream_parts = []
        for dep in task.get("deps") or []:
            item = board.get(dep)
            if item and item.get("output"):
                upstream_parts.append(f"【{item.get('title') or dep}】\n{item['output']}")
        upstream = "\n\n".join(upstream_parts)[:4000]
        evidence = book.block(numbers[-12:] if len(numbers) > 12 else numbers)

        if kind == "analysis":
            analysis = analytics.analyze_evidence(
                [
                    {
                        "source": item["source"],
                        "text": item["text"],
                    }
                    for item in book.items
                    if item["index"] in numbers
                ]
            ) if numbers else analytics.analyze_evidence([])
            stats_lines = "\n".join(f"- {line}" for line in analysis["findings"])
            if use_llm:
                text = llm.try_chat(
                    _role_prompt(
                        role,
                        task,
                        goal,
                        evidence + f"\n\n已由代码算好的统计（不要改数字）：\n{stats_lines}",
                        upstream,
                    ),
                    timeout=90.0,
                    temperature=0.2,
                    kind="decision_analysis",
                )
                if text:
                    result["llm"] = True
                else:
                    text = "**统计结论（代码计算）**\n" + stats_lines
            else:
                text = "**统计结论（代码计算）**\n" + stats_lines
            if analysis.get("tables"):
                text += "\n\n" + analytics.tables_markdown(analysis["tables"])
            result.update(output=text, analysis=analysis)
            result["ms"] = round((time.time() - started) * 1000)
            return result

        if kind == "advice":
            from src.decisions import advisor

            advice = advisor.advise(
                goal,
                analysis=(board.get(task["deps"][0], {}) or {}).get("analysis") if task.get("deps") else None,
                limit=6,
                use_llm=use_llm,
            )
            result.update(output=advisor.to_markdown(advice), advice=advice)
            result["ms"] = round((time.time() - started) * 1000)
            return result

        if use_llm:
            text = llm.try_chat(
                _role_prompt(role, task, goal, evidence, upstream),
                timeout=120.0,
                temperature=0.2,
                kind="decision_task",
            )
            if text:
                result["llm"] = True
            else:
                text = _deterministic_output(role.id, task, hits, upstream_parts, book, numbers)
        else:
            text = _deterministic_output(role.id, task, hits, upstream_parts, book, numbers)

        result["output"] = text
        result["sources"] = book.by_numbers(numbers)
        if not text.strip() or text.startswith("（没有"):
            result["ok"] = False
            result["error"] = "没有取到可用证据"
        result["ms"] = round((time.time() - started) * 1000)
        return result

    except Exception as exc:
        result["ok"] = False
        result["error"] = f"{type(exc).__name__}: {exc}"
        result["ms"] = round((time.time() - started) * 1000)
        return result


def _kb_name(kb_id: str) -> str:
    if not kb_id:
        return ""
    return crosskb._kb_name(kb_id)


def _crosskb_table(comparison: dict) -> dict:
    return {
        "title": "各知识库命中情况",
        "columns": ["知识库", "命中", "最高分"],
        "rows": [[item["name"], item["hits"], item["best"]] for item in comparison.get("per_kb") or []],
    }


def _run_workflow_task(task: dict, goal: str, kb_ids: list[str], board: dict, top_k: int, filters: dict | None):
    """把一个已编排的工作流当成任务节点自动执行。"""
    from src import workflows as wfstore

    workflow_id = str(task.get("workflow_id") or "").strip()
    if not workflow_id:
        # 计划里没带 id 时按标题反查，避免「命中但没记 id」的旧数据跑不起来
        for item in wfstore.list_workflows():
            if item["name"] and item["name"] in str(task.get("title") or ""):
                workflow_id = item["id"]
                break
    if not workflow_id:
        return "（未指定工作流 id，已跳过）", [], []

    workflow = wfstore.get_workflow(workflow_id)
    ctx = {
        "kb_id": kb_ids[0] if kb_ids else None,
        "top_k": top_k,
        "filters": filters,
    }
    text_input = goal
    for dep in task.get("deps") or []:
        item = board.get(dep) or {}
        if item.get("output"):
            text_input = str(item["output"])[:2000]
            break

    output, sources = "", []
    for event in wfstore.run_workflow(workflow, text_input, ctx=ctx):
        if event["type"] == "done":
            output = event.get("output") or ""
            sources = event.get("sources") or []
        elif event["type"] == "step_skipped":
            pass
    return output or "（工作流没有产出）", sources[:8], [f"workflow:{workflow_id}"]


def _run_tool_task(task: dict, kb_ids: list[str]):
    from src.agent import registry
    from src.agent.types import ToolContext

    name = str(task.get("tool") or "").strip()
    if not name:
        return "（未指定工具）", [], []
    ctx = ToolContext(kb_id=kb_ids[0] if kb_ids else "", top_k=DECISIONS_TASK_TOP_K)
    result = registry.call(name, ctx, dict(task.get("args") or {}))
    return (
        result.content if result.ok else f"工具调用失败：{result.error}",
        [name],
        ctx.sources,
    )


def _make_ticket(task: dict, goal: str, board: dict, run_id: str) -> dict:
    """按目标措辞判断风险：对外发送最重，删除/上线其次，其余按写文件处理。"""
    text = f"{goal} {task.get('query', '')}"
    if any(word in text for word in ("发送", "对外", "通知客户", "邮件", "推送")):
        risk = "danger"
    elif any(word in text for word in ("删除", "上线", "发布", "执行", "改动", "迁移")):
        risk = "execute"
    else:
        risk = "write"

    detail_parts = []
    for dep in task.get("deps") or []:
        item = board.get(dep) or {}
        if item.get("output"):
            detail_parts.append(f"【{item.get('title') or dep}】\n{item['output'][:800]}")
    return approval.submit(
        title=str(task.get("title") or goal)[:120],
        detail="\n\n".join(detail_parts) or str(task.get("query") or goal),
        risk=risk,
        kind="decision",
        payload={"goal": goal, "run_id": run_id, "task": task.get("id", "")},
        run_id=run_id,
    )


def run_team(
    goal: str,
    kb_ids: list[str] | None = None,
    *,
    plan_data: dict | None = None,
    mode: str = "",
    use_llm: bool = True,
    top_k: int = DECISIONS_TASK_TOP_K,
    filters: dict | None = None,
    auto_replan: bool = True,
    save: bool = True,
    workflows: list[dict] | None = None,
    user=None,
) -> Iterator[dict]:
    """跑一次多 Agent 协作。事件流与 run_agent 风格一致，界面直接渲染。"""
    text = str(goal or "").strip()
    if not text:
        yield {"type": "error", "message": "决策目标不能为空。"}
        return

    targets = crosskb.visible_kb_ids(kb_ids)
    kb_names = [_kb_name(kb_id) for kb_id in targets]
    run_id = store.new_id("run")

    if plan_data is None:
        if workflows is None:
            try:
                from src import workflows as wfstore

                workflows = wfstore.list_workflows()
            except Exception:
                workflows = []
        plan_data = planner.plan(
            text,
            kb_names=kb_names,
            workflows=workflows,
            mode=mode,
            use_llm=use_llm,
        )
    else:
        plan_data = dict(plan_data)
        if not plan_data.get("layers"):
            plan_data["layers"], _ = planner.topo(plan_data.get("tasks") or [])

    tasks = plan_data.get("tasks") or []
    yield {"type": "plan", "plan": plan_data, "run_id": run_id}

    book = SourceBook()
    board: dict[str, dict] = {}
    cache: dict = {}
    cache_lock = __import__("threading").Lock()
    started_all = time.time()
    failed: list[str] = []

    for layer_index, layer in enumerate(plan_data.get("layers") or []):
        layer_tasks = [task for task in tasks if task["id"] in layer]
        for task in layer_tasks:
            yield {
                "type": "task_start",
                "id": task["id"],
                "title": task.get("title", ""),
                "role": task.get("role", ""),
                "role_name": roles.get(task.get("role") or "researcher").name,
                "kind": task.get("kind", ""),
                "layer": layer_index,
                "index": tasks.index(task) + 1,
                "total": len(tasks),
            }

        if len(layer_tasks) == 1:
            task = layer_tasks[0]
            result = _execute_task(
                task,
                goal=text,
                kb_ids=targets,
                book=book,
                board=board,
                cache=cache,
                cache_lock=cache_lock,
                top_k=top_k,
                filters=filters,
                use_llm=use_llm,
                run_id=run_id,
            )
            board[task["id"]] = result
            yield _task_event(result)
            if not result["ok"]:
                failed.append(task["id"])
            continue

        # 同层并行：每个任务一份独立 Context，保住 current_user
        with ThreadPoolExecutor(
            max_workers=min(DECISIONS_WORKERS, len(layer_tasks)),
            thread_name_prefix="decision",
        ) as pool:
            futures = {
                pool.submit(
                    contextvars.copy_context().run,
                    _execute_task,
                    task,
                    goal=text,
                    kb_ids=targets,
                    book=book,
                    board=board,
                    cache=cache,
                    cache_lock=cache_lock,
                    top_k=top_k,
                    filters=filters,
                    use_llm=use_llm,
                    run_id=run_id,
                ): task
                for task in layer_tasks
            }
            pending = set(futures)
            while pending:
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    task = futures[future]
                    try:
                        result = future.result()
                    except Exception as exc:  # 线程里未捕获的异常也要收口
                        result = {
                            "id": task["id"],
                            "title": task.get("title", ""),
                            "kind": task.get("kind", ""),
                            "role": task.get("role", ""),
                            "role_name": "",
                            "ok": False,
                            "output": "",
                            "error": f"{type(exc).__name__}: {exc}",
                            "sources": [],
                            "tools": [],
                            "llm": False,
                            "ms": 0,
                            "analysis": None,
                            "ticket": None,
                        }
                    board[task["id"]] = result
                    if not result["ok"]:
                        failed.append(task["id"])
                    yield _task_event(result)

    # 补救轮：失败的通用任务换角度再取一次证据，只补一轮，避免无限重试
    if failed and auto_replan:
        retry_ids = [tid for tid in failed if board.get(tid, {}).get("kind") not in {"workflow", "tool", "approval", "crosskb"}]
        if retry_ids:
            yield {"type": "notice", "text": f"{len(retry_ids)} 个任务证据不足，换角度重试一次"}
            for task_id in retry_ids:
                task = next((item for item in tasks if item["id"] == task_id), None)
                if not task:
                    continue
                widened = dict(task)
                widened["query"] = f"{task.get('query') or text} 定义 说明 流程"
                hits = _retrieve(widened["query"], targets, max(top_k, 6), filters)
                retry = _execute_task(
                    task,
                    goal=text,
                    kb_ids=targets,
                    book=book,
                    board=board,
                    cache=cache,
                    cache_lock=cache_lock,
                    top_k=top_k,
                    filters=filters,
                    use_llm=use_llm,
                    run_id=run_id,
                    extra_evidence=hits,
                )
                retry["rescued"] = retry["ok"]
                board[task_id] = retry
                yield _task_event(retry)

    # 汇总：优先取最下游的结论类任务
    final = _final_result(tasks, board)
    answer = str(final.get("output") or "").strip()
    if not answer:
        answer = "本次决策没有产出结论：所有任务都缺少可用证据。建议先确认知识库索引是否已建。"

    ok = any(item.get("ok") for item in board.values())
    run = {
        "run_id": run_id,
        "kind": "team",
        "mode": plan_data.get("mode") or mode,
        "goal": text,
        "plan": plan_data,
        "kb_ids": targets,
        "kb_names": kb_names,
        "agent_outputs": {key: {k: v for k, v in value.items() if k != "analysis"} for key, value in board.items()},
        "answer": answer,
        "sources": book.items,
        "ms": round((time.time() - started_all) * 1000),
        "ok": ok,
        "llm_used": any(item.get("llm") for item in board.values()),
        "failed": [tid for tid, item in board.items() if not item.get("ok")],
    }
    if save:
        run = store.save_run(run)
        store.log_event(
            "team_run",
            ok=ok,
            detail=f"{text[:60]} · {len(board)} 个任务 · {'失败' + str(len(run['failed'])) if run['failed'] else '全部完成'}",
            run_id=run["run_id"],
            ms=run["ms"],
        )
        oplog.log(
            "decision_run",
            target=text[:100],
            user=user,
            kb_id=targets[0] if targets else "",
            detail=f"多 Agent 协作 · {len(board)} 个任务 · {run['ms']}ms",
            ms=run["ms"],
        )

    yield {"type": "done", "run": run, "answer": answer, "sources": book.items, "plan": plan_data}


def _task_event(result: dict) -> dict:
    return {
        "type": "task_done",
        "id": result.get("id", ""),
        "title": result.get("title", ""),
        "role": result.get("role", ""),
        "role_name": result.get("role_name", ""),
        "kind": result.get("kind", ""),
        "ok": bool(result.get("ok")),
        "output": result.get("output", ""),
        "error": result.get("error", ""),
        "ms": result.get("ms", 0),
        "llm": bool(result.get("llm")),
        "rescued": bool(result.get("rescued")),
        "sources": result.get("sources") or [],
        "ticket": result.get("ticket"),
        "analysis": result.get("analysis"),
        "tools": result.get("tools") or [],
    }


def _final_result(tasks: list[dict], board: dict) -> dict:
    order = [task["id"] for task in tasks]
    for preferred in ("synthesis", "advice", "approval", "crosskb"):
        for task_id in reversed(order):
            task = next((item for item in tasks if item["id"] == task_id), None)
            item = board.get(task_id) or {}
            if task and task.get("kind") == preferred and item.get("output"):
                return item
    for task_id in reversed(order):
        item = board.get(task_id) or {}
        if item.get("output"):
            return item
    return {}


def collect_team(goal: str, kb_ids: list[str] | None = None, **kwargs) -> dict:
    """非流式版本，给 API / 命令行用。"""
    answer, run, plan = "", {}, {}
    for event in run_team(goal, kb_ids, **kwargs):
        if event["type"] == "done":
            answer, run, plan = event["answer"], event["run"], event["plan"]
        elif event["type"] == "error":
            raise RuntimeError(event["message"])
    return {"answer": answer, "run": run, "plan": plan}
