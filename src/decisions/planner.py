"""复杂任务自动规划：把一句话目标拆成带依赖的任务图。

三条硬规则（踩过坑才写下来的）：
1. **必须能降级**。没配 Key、模型返回垃圾、JSON 缺字段，都要能退回规则计划，
   否则「智能决策」在离线环境里直接不可用。
2. **计划必须可执行**。任务 id 唯一、依赖存在的任务、无环，落盘前就修好；
   让执行器去猜依赖关系等于把失败推到运行期。
3. **粒度围绕证据**。一个任务要么去取证据，要么加工已有证据，要么交付结论。
   「再想一想」这种任务拆出来只会多花一次模型调用。

周期检测用 Kahn 拓扑排序；发现环就把参与的依赖切断并记一条 note，
而不是抛错——计划错一点还能跑，抛错就整单失败。
"""

from __future__ import annotations

from src.config import DECISIONS_MAX_TASKS
from src.decisions import llm, roles

_PLAN_SYSTEM = """你是企业知识库的任务规划员。把用户目标拆成 2-{max_tasks} 个任务。

可用角色（role 字段只能填这些 id）：
{roles}

任务类型 kind：
- retrieval  去知识库取证（必须是最前面的任务）
- analysis   对证据做数字分析（趋势 / 对比 / 占比 / 异常）
- review     核对结论是否有证据、是否互相矛盾
- synthesis  合成最终答复
- advice     给业务建议
- approval   产出需要人点头的审批单
- workflow   直接执行一条已编排的工作流
- tool       调一个工具（如读表格、跑 SQL）

输出 JSON（不要 markdown、不要解释）：
{{"rationale": "为什么这么拆，一句话",
  "tasks": [{{"id": "t1", "title": "短标题", "kind": "retrieval",
             "role": "researcher", "query": "给该角色看的检索式",
             "deps": [], "note": "补充说明，可为空"}}]}}

要求：
1. 第一个任务必须是 retrieval，query 写清要找什么（不要照抄用户原话）。
2. 只有真正需要两步计算/两个视角时才拆开；能一步做完就一步。
3. 最后一个任务通常是 synthesis 或 advice。
4. deps 只能引用前面已出现的任务 id。
5. 不要编造知识库里不存在的数据源。
"""

_MODE_HINTS = {
    "analysis": "用户要的是数据结论",
    "advice": "用户要的是可执行建议",
    "review": "用户要核对是否一致",
    "approval": "这个动作需要人点头",
    "workflow": "已有编排好的工作流可以直接复用",
    "crosskb": "需要对比多个知识库",
}


def _mode_of(goal: str) -> str:
    """按关键词判断目标类型。规则排序有讲究：先判「要不要人点头」，
    再判对比/分析，最后兜底成普通问答——审批类误判成分析的代价最大。"""
    text = str(goal or "")
    if any(k in text for k in ("审批", "批准", "发布上线", "上线", "删除", "发送给", "对外发送")):
        return "approval"
    if any(k in text for k in ("对比", "比较", "差异", "区别", "各自", "跨库", "哪个库")):
        return "crosskb"
    if any(k in text for k in ("建议", "怎么办", "如何优化", "改进", "对策", "风险", "下一步")):
        return "advice"
    if any(k in text for k in ("核对", "是否一致", "矛盾", "校验", "抽查", "审计")):
        return "review"
    if any(
        k in text
        for k in ("分析", "统计", "趋势", "增长", "下降", "占比", "环比", "同比", "数据", "多少")
    ):
        return "analysis"
    if any(k in text for k in ("工作流", "周报", "月报", "日报")):
        return "workflow"
    return "qa"


def _task(
    task_id: str,
    title: str,
    kind: str,
    query: str,
    deps: list[str] | None = None,
    note: str = "",
    role: str = "",
    workflow_id: str = "",
    tool: str = "",
    args: dict | None = None,
) -> dict:
    return {
        "id": task_id,
        "title": title,
        "kind": kind,
        "role": role or roles.TASK_ROLE.get(kind, "researcher"),
        "query": query,
        "deps": list(deps or []),
        "note": note,
        "workflow_id": workflow_id,
        "tool": tool,
        "args": dict(args or {}),
    }


def rule_plan(goal: str, mode: str = "", workflows: list[dict] | None = None) -> dict:
    """不依赖模型的最小可行计划。每个分支都只拆真正必要的步骤。"""
    text = str(goal or "").strip()
    mode = mode or _mode_of(text)
    tasks = [_task("t1", "检索相关证据", "retrieval", text)]

    if mode == "crosskb":
        tasks[0]["note"] = "每个知识库各取一份证据，便于横向对比"
        tasks.append(
            _task("t2", "跨库对比", "crosskb", f"对比各知识库对「{text}」的口径与差异", ["t1"])
        )
        tasks.append(_task("t3", "合成结论", "synthesis", text, ["t1", "t2"]))
    elif mode == "analysis":
        tasks.append(_task("t2", "数字分析", "analysis", f"对「{text}」做趋势与占比分析", ["t1"]))
        tasks.append(_task("t3", "证据核对", "review", "核对分析中的数字是否与原文一致", ["t1", "t2"]))
        tasks.append(_task("t4", "输出报告", "synthesis", text, ["t1", "t2", "t3"]))
    elif mode == "advice":
        tasks.append(_task("t2", "提取现状", "analysis", f"梳理「{text}」的现状与问题", ["t1"]))
        tasks.append(_task("t3", "生成建议", "advice", text, ["t1", "t2"]))
    elif mode == "review":
        tasks.append(_task("t2", "一致性审计", "review", f"核对「{text}」是否有矛盾", ["t1"]))
        tasks.append(_task("t3", "输出结论", "synthesis", text, ["t1", "t2"]))
    elif mode == "approval":
        tasks.append(_task("t2", "风险梳理", "review", f"评估「{text}」的影响面与可回滚性", ["t1"]))
        tasks.append(_task("t3", "整理审批单", "approval", text, ["t1", "t2"]))
    else:
        tasks.append(_task("t2", "合成答复", "synthesis", text, ["t1"]))

    # 目标里点名了某条已编排的工作流，就把它当成一个节点插在合成之前。
    # 这是「自动执行工作流」的入口：规划阶段决定跑哪条，执行阶段真跑。
    matched = match_workflow(text, workflows or [])
    if matched and mode not in {"approval"}:
        insert_at = len(tasks) - 1
        wf_task = _task(
            f"t{len(tasks)}w",
            f"执行工作流：{matched['name']}",
            "workflow",
            text,
            [tasks[insert_at - 1]["id"]] if insert_at > 0 else [],
            note=f"命中已编排工作流 {matched['id']}",
            workflow_id=str(matched.get("id") or ""),
        )
        wf_task["role"] = "researcher"
        tasks.insert(insert_at, wf_task)
        # 合成任务要把工作流产出也作为输入
        tasks[-1]["deps"] = sorted({*tasks[-1].get("deps", []), wf_task["id"]})

    return {
        "goal": text,
        "mode": mode,
        "source": "rules",
        "rationale": f"按{mode}类目标的最小可执行路径拆分（规则计划）",
        "tasks": tasks,
    }


def match_workflow(goal: str, workflows: list[dict]) -> dict | None:
    """目标与工作流名的字符二元组覆盖率 ≥0.5 视为命中。"""
    text = str(goal or "")
    if not text or not workflows:
        return None
    goal_bigrams = _bigrams(text)
    best, best_score = None, 0.0
    for item in workflows:
        name = str(item.get("name") or "")
        if not name:
            continue
        if name in text:
            return item
        score = len(goal_bigrams & _bigrams(name)) / max(1, len(_bigrams(name)))
        if score > best_score:
            best, best_score = item, score
    return best if best_score >= 0.5 else None


def _bigrams(text: str) -> set[str]:
    flat = "".join(str(text or "").split())
    return {flat[i : i + 2] for i in range(len(flat) - 1)}


def normalize(payload: dict | list | None, goal: str, mode: str = "") -> dict | None:
    """把模型输出整理成合法计划；结构不对就返回 None 交给规则兜底。"""
    if isinstance(payload, list):
        payload = {"tasks": payload}
    if not isinstance(payload, dict):
        return None
    raw_tasks = payload.get("tasks")
    if not isinstance(raw_tasks, list) or not raw_tasks:
        return None

    tasks: list[dict] = []
    seen: set[str] = set()
    for index, item in enumerate(raw_tasks[:DECISIONS_MAX_TASKS], start=1):
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "retrieval").strip().lower()
        if kind not in roles.TASK_ROLE:
            kind = "retrieval"
        role = str(item.get("role") or "").strip()
        if not roles.exists(role):
            role = roles.TASK_ROLE.get(kind, "researcher")
        task_id = str(item.get("id") or f"t{index}").strip()[:16] or f"t{index}"
        while task_id in seen:
            task_id = f"{task_id}x"
        seen.add(task_id)
        deps = [
            str(dep).strip()
            for dep in (item.get("deps") or [])
            if isinstance(dep, (str, int)) and str(dep).strip()
        ]
        tasks.append(
            {
                "id": task_id,
                "title": str(item.get("title") or roles.TASK_LABEL.get(kind, kind))[:40],
                "kind": kind,
                "role": role,
                "query": str(item.get("query") or goal)[:600],
                "deps": [dep for dep in deps if dep in seen and dep != task_id],
                "note": str(item.get("note") or "")[:200],
                "workflow_id": str(item.get("workflow_id") or "")[:40],
                "tool": str(item.get("tool") or "")[:40],
                "args": item.get("args") if isinstance(item.get("args"), dict) else {},
            }
        )

    if not tasks:
        return None
    if not any(task["kind"] == "retrieval" for task in tasks):
        tasks.insert(0, _task("t0", "检索相关证据", "retrieval", goal))
        for task in tasks[1:]:
            if not task["deps"]:
                task["deps"] = ["t0"]

    return {
        "goal": str(goal or payload.get("goal") or "").strip(),
        "mode": mode or str(payload.get("mode") or "") or _mode_of(goal),
        "source": "llm",
        "rationale": str(payload.get("rationale") or "")[:300],
        "tasks": tasks,
    }


def topo(tasks: list[dict]) -> tuple[list[list[str]], list[str]]:
    """Kahn 分层。返回 (层, 被切断的依赖说明)，无环时说明为空。"""
    ids = [task["id"] for task in tasks]
    deps = {task["id"]: [d for d in task.get("deps") or [] if d in ids] for task in tasks}
    layers: list[list[str]] = []
    remaining = dict(deps)
    done: set[str] = set()
    cut: list[str] = []

    while remaining:
        ready = [tid for tid, need in remaining.items() if all(d in done for d in need)]
        if not ready:
            # 有环：把剩余节点的依赖清掉，按原顺序推进，保证能跑完
            for tid in list(remaining):
                blocked = [d for d in remaining[tid] if d not in done]
                if blocked:
                    cut.append(f"{tid} 依赖成环（{', '.join(blocked)}），已断开")
                remaining[tid] = []
            ready = list(remaining)
        for tid in ready:
            done.add(tid)
            remaining.pop(tid, None)
        layers.append(sorted(ready))
    return layers, cut


def plan(
    goal: str,
    *,
    kb_names: list[str] | None = None,
    workflows: list[dict] | None = None,
    mode: str = "",
    max_tasks: int = DECISIONS_MAX_TASKS,
    use_llm: bool = True,
) -> dict:
    """生成计划。模型可用时优先用模型，任何异常都退回规则计划。"""
    text = str(goal or "").strip()
    if not text:
        raise ValueError("决策目标不能为空。")

    if workflows is None:
        # 没传就自己取：否则「目标里点名了某条工作流」这条能力只在协作入口生效，
        # API / CLI 直接调 plan() 时会静默漏掉。
        try:
            from src import workflows as wfstore

            workflows = wfstore.list_workflows()
        except Exception:
            workflows = []

    result = None
    if use_llm:
        role_lines = "\n".join(
            f"- {r['id']}（{r['name']}）：{r['duty']}" for r in roles.catalog()
        )
        system = _PLAN_SYSTEM.format(max_tasks=max_tasks, roles=role_lines)
        extra = ""
        if kb_names:
            extra += f"\n当前参与的知库：{'、'.join(kb_names)}"
        if workflows:
            extra += "\n可用工作流：" + "、".join(
                f"{item['name']}({item['id']})" for item in workflows[:8]
            )
        payload = llm.try_json(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": text + extra},
            ],
            timeout=60.0,
            temperature=0.1,
            kind="decision_plan",
        )
        result = normalize(payload, text, mode)

    if result is None:
        result = rule_plan(text, mode=mode, workflows=workflows)

    if len(result["tasks"]) > max_tasks:
        result["tasks"] = result["tasks"][:max_tasks]
        result["rationale"] = (result.get("rationale") or "") + f"（已裁剪到 {max_tasks} 个任务）"

    result["layers"], cut = topo(result["tasks"])
    if cut:
        result["rationale"] = (result.get("rationale") or "") + "；" + "；".join(cut)
        result["cycles"] = cut
    return result


def revise(plan_data: dict, failed_id: str, reason: str = "") -> dict:
    """任务失败后的补救计划：在失败点前插一个补充取证任务，其余保持不变。

    为什么不是「整张重规划」：已经跑完的任务是花过 token 的资产，
    推翻重来既贵又不稳定；补一步取证通常就够救回来。
    """
    tasks = [dict(task) for task in plan_data.get("tasks") or []]
    failed = next((task for task in tasks if task["id"] == failed_id), None)
    if failed is None:
        return plan_data

    order = [task["id"] for task in tasks]
    dep_ids = [d for d in failed.get("deps") or [] if d in order]
    new_id = f"{failed_id}r"
    index = order.index(failed_id)
    rescue = _task(
        new_id,
        f"补充取证：{failed.get('title', '')}"[:40],
        "retrieval",
        f"{failed.get('query') or plan_data.get('goal')}（换角度重试：{reason or '证据不足'}）",
        dep_ids,
        note="补救任务：上一轮证据不足",
    )
    tasks.insert(index, rescue)
    failed_copy = dict(failed)
    failed_copy["deps"] = sorted({*dep_ids, new_id})
    tasks[index + 1] = failed_copy

    revised = dict(plan_data)
    revised["tasks"] = tasks
    revised["layers"], cut = topo(tasks)
    revised["revised"] = True
    revised["rationale"] = (plan_data.get("rationale") or "") + f"；补救：{reason[:60]}"
    if cut:
        revised["cycles"] = cut
    return revised


def describe(plan_data: dict) -> str:
    """给模型看的计划文本（执行阶段把上游产出拼进去）。"""
    lines = []
    for index, task in enumerate(plan_data.get("tasks") or [], start=1):
        deps = "、".join(task.get("deps") or []) or "无"
        lines.append(
            f"{index}. [{task['id']}] {task['title']} · 类型 {task['kind']} · "
            f"角色 {task.get('role', '')} · 依赖 {deps}\n   检索式：{task.get('query', '')}"
        )
    return "\n".join(lines)
