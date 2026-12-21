"""Agent 工作流：把「技能 / 提示词 / 检索」串成可配置的步骤链。

一条工作流是一份纯数据 JSON（data/agent/workflows/<id>.json）：

    {
      "name": "产品周报",
      "steps": [
        {"name": "查资料", "type": "llm",
         "prompt": "总结：{input}", "retrieval": "{input}"},
        {"name": "翻译", "type": "llm",
         "prompt": "把以下内容翻译成英文：\n{prev}",
         "when": "nonempty"},
        {"name": "生成报告", "type": "skill",
         "skill": "report_generation",
         "values": {"question": "以周报形式整理：{prev}"}}
      ]
    }

步骤类型：
- llm   自由提示词。retrieval 非空时先检索知识库，把命中片段作为资料附在提示词前。
- skill 复用技能中心的固定流程（总结 / 对比 / 抽取 / 报告）。

模板变量：{input} 用户输入，{prev} 上一步输出，{step:步骤名} 任意已完成步骤的输出。
条件 when（不满足则跳过这一步）：
- 空       总是执行
- contains:文本 / not_contains:文本   上一步输出是否包含某文本
- nonempty / empty                    上一步输出是否非空

刻意不做「任意 Python 表达式」的条件：工作流是用户在界面上配的数据，
给成图灵完备的执行环境会把安全边界搞没（python_exec 的教训）。
"""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from src.config import WORKFLOWS_DIR

_VAR_RE = re.compile(r"\{(input|prev|step:[^}]{1,40})\}")


class WorkflowError(RuntimeError):
    """配置或执行错误，message 直接展示。"""


@dataclass
class Workflow:
    id: str
    name: str
    description: str = ""
    steps: list[dict] = field(default_factory=list)
    created: float = 0.0
    updated: float = 0.0

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "steps": self.steps,
            "created": self.created,
            "updated": self.updated,
        }


# ---------------------------- 存取 ----------------------------


def _path(workflow_id: str) -> Path:
    return WORKFLOWS_DIR / f"{workflow_id}.json"


def list_workflows() -> list[dict]:
    if not WORKFLOWS_DIR.exists():
        return []
    items = []
    for path in sorted(WORKFLOWS_DIR.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(payload, dict) and payload.get("name"):
            items.append(
                {
                    "id": payload.get("id") or path.stem,
                    "name": payload["name"],
                    "description": payload.get("description") or "",
                    "steps": len(payload.get("steps") or []),
                }
            )
    return items


def get_workflow(workflow_id: str) -> Workflow:
    path = _path(workflow_id)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WorkflowError(f"找不到工作流「{workflow_id}」。") from exc
    return _validate(payload)


def _validate(payload: dict) -> Workflow:
    name = str(payload.get("name") or "").strip()
    if not name:
        raise WorkflowError("工作流名称不能为空。")
    steps = payload.get("steps") or []
    if not isinstance(steps, list) or not steps:
        raise WorkflowError("工作流至少要有一个步骤。")

    seen_names: set[str] = set()
    for index, step in enumerate(steps, start=1):
        if not isinstance(step, dict):
            raise WorkflowError(f"第 {index} 步不是有效的配置对象。")
        kind = str(step.get("type") or "llm").strip()
        if kind not in {"llm", "skill"}:
            raise WorkflowError(f"第 {index} 步类型只能是 llm 或 skill。")
        step_name = str(step.get("name") or f"步骤{index}").strip()
        if step_name in seen_names:
            raise WorkflowError(f"步骤名「{step_name}」重复了，步骤名要唯一。")
        seen_names.add(step_name)
        if kind == "llm" and not str(step.get("prompt") or "").strip():
            raise WorkflowError(f"第 {index} 步（{step_name}）缺少提示词。")
        if kind == "skill" and not str(step.get("skill") or "").strip():
            raise WorkflowError(f"第 {index} 步（{step_name}）缺少技能 id。")

    return Workflow(
        id=str(payload.get("id") or "").strip() or f"wf-{uuid.uuid4().hex[:8]}",
        name=name[:40],
        description=str(payload.get("description") or "").strip()[:200],
        steps=steps,
        created=float(payload.get("created") or 0.0),
        updated=float(payload.get("updated") or 0.0),
    )


def save_workflow(payload: dict) -> Workflow:
    workflow = _validate({**payload, "id": payload.get("id") or ""})
    if not workflow.id.startswith("wf-"):
        workflow.id = f"wf-{uuid.uuid4().hex[:8]}"
    now = time.time()
    workflow.created = workflow.created or now
    workflow.updated = now
    WORKFLOWS_DIR.mkdir(parents=True, exist_ok=True)
    _path(workflow.id).write_text(
        json.dumps(workflow.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return workflow


def delete_workflow(workflow_id: str) -> None:
    _path(workflow_id).unlink(missing_ok=True)


# ---------------------------- 可视化 ----------------------------


def diagram_html(
    steps: list[dict],
    states: list[str] | None = None,
    title: str = "",
) -> str:
    """把步骤链渲染成纵向节点流程图（纯 div + CSS，不依赖 SVG / CDN）。

    st.html 会过滤内联 <svg>，所以连线用绝对定位的 div 画。
    states 与 steps 等长时，每个节点按状态着色：
      "" / "…" 待执行 · "运行" 执行中 · "完成" 绿色 · "跳过" 橙色 · "失败" 红色
    编排界面传 steps -preview，执行轨迹传实时 states，两者共用一套图。
    """
    import html as _html

    if not steps:
        return '<div style="color:#8D939D;font-size:12px;padding:8px">还没有步骤</div>'

    states = states or [""] * len(steps)
    state_colors = {
        "完成": ("#12A06B", "#E8F6F0"),
        "跳过": ("#E09A2B", "#FFF4E2"),
        "失败": ("#D64545", "#FDECEC"),
        "运行": ("#3568C4", "#EAF1FD"),
    }
    nodes = []
    for index, step in enumerate(steps):
        name = _html.escape(str(step.get("name") or f"步骤{index + 1}"))
        kind = str(step.get("type") or "llm")
        badge = "提示词" if kind == "llm" else "技能"
        when = str(step.get("when") or "").strip()
        cond = f'<span style="color:#8D939D">· 条件 {_html.escape(when)}</span>' if when else ""
        state = str(states[index] if index < len(states) else "")
        edge, bg = state_colors.get(state, ("#B6BCC6", "#FFFFFF"))
        border = edge if state in state_colors else "#E3E6EA"
        detail = ""
        if kind == "skill":
            detail = _html.escape(str(step.get("skill") or ""))
        else:
            prompt = " ".join(str(step.get("prompt") or "").split())[:70]
            detail = _html.escape(prompt)
        nodes.append(
            '<div style="display:flex;align-items:stretch;gap:10px">'
            f'<div style="width:24px;flex:none;display:flex;flex-direction:column;align-items:center">'
            f'<div style="width:24px;height:24px;border-radius:50%;background:{bg};'
            f'border:1.5px solid {border};color:{edge};font-size:11px;font-weight:700;'
            f'display:flex;align-items:center;justify-content:center">{index + 1}</div>'
            + (
                '<div style="width:1.5px;flex:1;background:#E3E6EA;min-height:18px"></div>'
                if index < len(steps) - 1 else ""
            )
            + '</div>'
            f'<div style="flex:1;min-width:0;border:1px solid {border};border-radius:8px;'
            f'padding:7px 10px;margin:-2px 0 8px;background:#FBFCFD">'
            f'<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">'
            f'<b style="font-size:12.5px;color:#1D2025">{name}</b>'
            f'<span style="font-size:10px;color:#6B7280;background:#EEF0F3;'
            f'border-radius:4px;padding:1px 5px">{badge}</span>'
            f'<span style="font-size:10px;color:{edge};margin-left:auto">{_html.escape(state)}</span>'
            f'</div>'
            f'<div style="font-size:11px;color:#8B919B;margin-top:3px;line-height:1.4">'
            f'{detail} {cond}</div>'
            '</div></div>'
        )
    head = (
        f'<div style="font-size:11px;color:#8D939D;margin-bottom:8px">{_html.escape(title)}</div>'
        if title else ""
    )
    return (
        '<div style="padding:4px 2px">'
        + head
        + '<div style="display:flex;flex-direction:column">'
        + "".join(nodes)
        + '</div></div>'
    )


def compare_html(results: list[dict]) -> str:
    """模型 A/B 对比结果：并排两列，各自展示答案摘要与耗时。"""
    import html as _html

    if not results:
        return '<div style="color:#8D939D;font-size:12px">还没有对比结果</div>'
    cols = []
    for item in results:
        answer = _html.escape(str(item.get("answer") or ""))
        cols.append(
            '<div style="flex:1;min-width:0;border:1px solid #E3E6EA;'
            'border-radius:8px;padding:8px 10px;background:#FBFCFD">'
            f'<div style="font-size:11px;color:#3568C4;font-weight:600;margin-bottom:4px">'
            f'{_html.escape(str(item.get("label") or "模型"))}</div>'
            f'<div style="font-size:12px;color:#374151;line-height:1.5;'
            f'white-space:pre-wrap;word-break:break-word">{answer[:600]}</div>'
            f'<div style="font-size:10px;color:#8B919B;margin-top:6px">'
            f'{item.get("ms", 0)} ms</div>'
            '</div>'
        )
    return '<div style="display:flex;gap:10px">' + "".join(cols) + "</div>"


# ---------------------------- 执行 ----------------------------


def render_template(template: str, variables: dict[str, str]) -> str:
    def repl(match: re.Match) -> str:
        key = match.group(1)
        if key == "input":
            return variables.get("input", "")
        if key == "prev":
            return variables.get("prev", "")
        if key.startswith("step:"):
            return variables.get(f"step:{key[5:]}", "")
        return match.group(0)

    return _VAR_RE.sub(repl, str(template or ""))


def condition_met(condition: str, prev_output: str) -> bool:
    """判断上一步输出是否满足执行条件。"""
    rule = str(condition or "").strip()
    if not rule or rule == "always":
        return True
    text = prev_output or ""
    if rule == "nonempty":
        return bool(text.strip())
    if rule == "empty":
        return not text.strip()
    if rule.startswith("contains:"):
        return rule[len("contains:"):].strip() in text
    if rule.startswith("not_contains:"):
        return rule[len("not_contains:"):].strip() not in text
    # 不认识的规则一律执行：宁可多跑一步，也不要悄悄吞掉用户配置的步骤
    return True


def run_workflow(
    workflow: Workflow,
    text_input: str,
    ctx: dict | None = None,
    history: list[dict] | None = None,
):
    """执行工作流，逐步产出事件（与 run_agent 的事件风格对齐）。

    ctx: {kb_id, filters, top_k, min_score, document_ids}
    事件：
      step_start {name, index, total}   step_delta {text}
      step_done {name, output, ms}      step_skipped {name, reason}
      sources {sources}                 done {output, sources}
    """
    from src import tracing
    from src.rag import build_context, stream_completion
    from src.retriever import retrieve

    ctx = ctx or {}
    variables: dict[str, str] = {"input": text_input or ""}
    outputs: list[dict] = []
    prev_output = ""
    sources_all: list[dict] = []
    total = len(workflow.steps)
    started_all = time.time()

    tracing.new_trace()

    for index, step in enumerate(workflow.steps, start=1):
        name = str(step.get("name") or f"步骤{index}").strip()
        condition = str(step.get("when") or "")

        if index > 1 and not condition_met(condition, prev_output):
            reason = f"条件不满足：{condition or '—'}"
            outputs.append({"name": name, "output": "", "skipped": True})
            yield {"type": "step_skipped", "name": name, "reason": reason}
            continue

        started = time.time()
        yield {"type": "step_start", "name": name, "index": index, "total": total}

        try:
            if str(step.get("type")) == "skill":
                output, sources = "", []
                for ev in _run_skill_step(step, variables, ctx, history):
                    if ev[0] == "delta":
                        yield {"type": "step_delta", "text": ev[1]}
                    else:
                        output, sources = ev[1]
            else:
                prompt = render_template(step.get("prompt") or "", variables)
                retrieval_tpl = render_template(
                    step.get("retrieval") or "", variables
                ).strip()

                context = ""
                if retrieval_tpl:
                    hits = retrieve(
                        retrieval_tpl,
                        top_k=int(ctx.get("top_k") or 4),
                        document_ids=ctx.get("document_ids"),
                        min_score=ctx.get("min_score"),
                        filters=ctx.get("filters"),
                        kb_id=ctx.get("kb_id"),
                    )
                    if hits:
                        context = build_context(hits) + "\n\n"
                        sources_all.extend(hits)

                content = f"以下是知识库中检索到的资料：\n\n{context}\n" if context else ""
                content += prompt
                messages = [{"role": "user", "content": content}]
                buffer = ""
                for piece in stream_completion(messages):
                    buffer += piece
                    yield {"type": "step_delta", "text": piece}
                output, sources = (buffer or "（模型没有返回内容）").strip(), []

        except WorkflowError:
            raise
        except Exception as exc:
            raise WorkflowError(f"步骤「{name}」执行失败：{exc}") from exc

        outputs.append({"name": name, "output": output, "skipped": False})
        variables["prev"] = output
        variables[f"step:{name}"] = output
        prev_output = output
        yield {
            "type": "step_done",
            "name": name,
            "output": output,
            "ms": round((time.time() - started) * 1000),
        }

    final = prev_output or "（工作流没有产出内容：所有步骤都被跳过了）"
    if sources_all:
        yield {"type": "sources", "sources": sources_all}
    yield {
        "type": "done",
        "output": final,
        "sources": sources_all,
        "ms": round((time.time() - started_all) * 1000),
        "steps": outputs,
    }


def _run_skill_step(
    step: dict,
    variables: dict[str, str],
    ctx: dict,
    history: list[dict] | None,
):
    """技能步骤：复用技能中心的检索 + 提示词装配，再流式生成。

    产出 ("delta", text) 事件流，最后一条是 ("result", (输出, 引用))。
    """
    from src import skills as skillstore
    from src.rag import stream_completion

    skill_id = str(step.get("skill") or "").strip()
    skill = skillstore.get_skill(skill_id)

    values: dict = {}
    for key, template in (step.get("values") or {}).items():
        values[str(key)] = render_template(str(template), variables)
    # 没绑定问题参数时，默认把上一步输出塞进去，链式衔接最常见
    if not any(values.get(item.key) for item in skill.inputs if item.type in {"text", "question"}):
        values[skill.question_key] = variables.get("prev") or variables.get("input", "")

    prepared = skillstore.prepare_skill(
        skill_id,
        values,
        history=history,
        filters=ctx.get("filters"),
        top_k=int(ctx.get("top_k") or 4),
        min_score=ctx.get("min_score"),
    )
    if not prepared.get("messages"):
        yield ("result", (str(prepared.get("message") or ""), []))
        return

    buffer = ""
    for piece in stream_completion(prepared["messages"]):
        buffer += piece
        yield ("delta", piece)
    yield ("result", ((buffer or "（模型没有返回内容）").strip(), prepared.get("sources") or []))
