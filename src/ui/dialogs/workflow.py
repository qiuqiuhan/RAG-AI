"""工作流编排与执行条。"""

from __future__ import annotations

from src.config import AGENT_ENABLED
import streamlit as st

from ..deps import (
    skillstore,
    workflowstore,
)
from ..components import (
    flash,
)

_WHEN_OPTIONS = [
    ("", "总是执行"),
    ("nonempty", "上一步有内容"),
    ("empty", "上一步无内容"),
    ("contains:", "包含指定文本…"),
    ("not_contains:", "不包含指定文本…"),
]

@st.dialog("编排工作流", width="large")
def workflow_builder() -> None:
    """创建 / 编辑工作流：添加技能与提示词步骤、设置条件分支。"""
    st.caption(
        "步骤模板变量：{input} 用户输入 · {prev} 上一步输出 · {step:步骤名} 指定步骤输出。"
        "条件不满足的步骤会被跳过，链路在执行图里可见。"
    )
    st.text_input("工作流名称", key="wf_name", max_chars=40)
    st.text_input("说明", key="wf_desc", max_chars=200)

    steps = st.session_state.wf_steps
    skill_ids = [s.id for s in skillstore.list_skills()] if AGENT_ENABLED else []

    for index, step in enumerate(steps):
        base_title = f"步骤 {index + 1}"
        with st.expander(f"{base_title}：{step.get('name') or '未命名'}", expanded=len(steps) <= 3):
            s1, s2 = st.columns([1, 1])
            step["name"] = s1.text_input(
                "步骤名（要唯一）", value=step.get("name", ""), key=f"wf_step_name_{index}"
            )
            step["type"] = s2.selectbox(
                "类型",
                ["llm", "skill"],
                index=0 if step.get("type", "llm") == "llm" else 1,
                format_func=lambda v: "提示词" if v == "llm" else "技能",
                key=f"wf_step_type_{index}",
            )
            if step["type"] == "llm":
                step["prompt"] = st.text_area(
                    "提示词（支持模板变量）",
                    value=step.get("prompt", ""),
                    height=110,
                    key=f"wf_step_prompt_{index}",
                )
                step["retrieval"] = st.text_input(
                    "检索知识库（选填，填了会先按该问题检索并把资料附给提示词）",
                    value=step.get("retrieval", ""),
                    key=f"wf_step_ret_{index}",
                )
            else:
                if not skill_ids:
                    st.warning("没有可用技能，先到 skills/ 目录添加 skill.json。")
                else:
                    if step.get("skill") not in skill_ids:
                        step["skill"] = skill_ids[0]
                    step["skill"] = st.selectbox(
                        "技能",
                        skill_ids,
                        index=skill_ids.index(step["skill"]) if step.get("skill") in skill_ids else 0,
                        key=f"wf_step_skill_{index}",
                    )
                    picked_skill = skillstore.get_skill(step["skill"])
                    values = step.setdefault("values", {})
                    st.caption(
                        "参数绑定（支持模板变量，留空的文本参数默认填上一步输出）"
                    )
                    for item in picked_skill.inputs:
                        values[item.key] = st.text_input(
                            f"{item.label}（{item.key}）",
                            value=str(values.get(item.key, "")),
                            key=f"wf_step_val_{index}_{item.key}",
                        )
            when_default = str(step.get("when", ""))
            matched_when = next(
                (i for i, (key, _) in enumerate(_WHEN_OPTIONS)
                 if when_default == key or (key and when_default.startswith(key))),
                0,
            )
            w1, w2 = st.columns([1, 1])
            picked_when = w1.selectbox(
                "执行条件",
                range(len(_WHEN_OPTIONS)),
                index=matched_when,
                format_func=lambda i: _WHEN_OPTIONS[i][1],
                key=f"wf_step_when_{index}",
            )
            keyword = ""
            if _WHEN_OPTIONS[picked_when][0].endswith(":"):
                keyword = w2.text_input(
                    "判断文本",
                    value=when_default.split(":", 1)[1] if ":" in when_default else "",
                    key=f"wf_step_when_kw_{index}",
                )
            step["when"] = _WHEN_OPTIONS[picked_when][0] + keyword if _WHEN_OPTIONS[picked_when][0] else ""

            if st.button("删除这个步骤", key=f"wf_step_del_{index}", type="tertiary"):
                st.session_state.wf_steps = [
                    s for i, s in enumerate(steps) if i != index
                ]
                st.rerun()

    add_col, save_col = st.columns([1, 1])
    if add_col.button("＋ 添加步骤", use_container_width=True):
        steps.append({"name": f"步骤{len(steps) + 1}", "type": "llm", "prompt": "", "when": ""})
        st.rerun()
    if save_col.button("保存工作流", type="primary", use_container_width=True):
        try:
            wf = workflowstore.save_workflow(
                {
                    "name": st.session_state.get("wf_name", ""),
                    "description": st.session_state.get("wf_desc", ""),
                    "steps": steps,
                }
            )
            st.session_state.wf_steps = []
            st.session_state.pop("wf_name", None)
            st.session_state.pop("wf_desc", None)
            flash("ok", f"工作流「{wf.name}」已保存，在右栏选择它即可运行")
            st.rerun()
        except workflowstore.WorkflowError as exc:
            st.error(str(exc))

def render_workflow_bar() -> dict | None:
    """工作流模式的工具条：选择已有工作流 / 新建 / 删除。返回选中的工作流。"""
    items = workflowstore.list_workflows()
    ops = st.columns([2.4, 0.8, 0.8])
    if not items:
        # 这里原来是一条 use_container_width + type="primary" 的按钮：
        # 主题的 primaryColor 是近黑 #26292E，铺满整栏就是一条「漆黑一坨」，
        # 还压在欢迎语上面。改成两行说明 + 内容宽度的次要按钮。
        st.html(
            '<div class="wf-empty"><b>还没有工作流</b>'
            "<span>把技能和提示词串成一条执行链，运行时按步骤依次产出。</span></div>"
        )
        if st.button("新建工作流", key="wf_create_empty", icon=":material/add:", width="content"):
            st.session_state.wf_steps = [{"name": "步骤1", "type": "llm", "prompt": "", "when": ""}]
            workflow_builder()
        return None

    names = [f"{item['name']}（{item['steps']} 步）" for item in items]
    picked = ops[0].selectbox(
        "工作流",
        range(len(items)),
        format_func=lambda i: names[i],
        key="wf_pick",
        label_visibility="collapsed",
    )
    if ops[1].button("新建", key="wf_create", use_container_width=True):
        st.session_state.wf_steps = [{"name": "步骤1", "type": "llm", "prompt": "", "when": ""}]
        workflow_builder()
    if ops[2].button("删除", key="wf_delete", use_container_width=True):
        workflowstore.delete_workflow(items[picked]["id"])
        flash("ok", f"已删除工作流「{items[picked]['name']}」")
        st.session_state.pop("wf_pick", None)
        st.rerun()
    return items[picked]
