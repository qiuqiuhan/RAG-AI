"""对话与 AI 域路由：登录、对话历史、记忆、工作流、技能、工具、模型档案、Agent。

作为 Handler 的 Mixin 使用：方法体从原 api.py 的 Handler 原样搬出，
`self` 上的公共能力（_send / _enter / _current_kb 等）见 base.HandlerBase。
"""

from __future__ import annotations

import base64
import json
import time
import uuid
from urllib.parse import parse_qs, urlparse

from src.config import AGENT_MAX_STEPS, TOP_K
from src import access, auth, models, oplog
from src import profile as profilemod
from src import kb
from src import skills as skillstore
from src.agent import registry as tool_registry
from src.agent.loop import collect_agent
from src.agent.types import ToolContext
from src.skills import answer_skill
from src import telemetry
from src import chats as chatstore
from src import workflows as workflowstore
from src import memory as memorystore


from ..payloads import _profile_payload, _models_payload


class ChatRoutes:
    """对话与 AI 域路由：登录、对话历史、记忆、工作流、技能、工具、模型档案、Agent。"""

    def _handle_login(self) -> None:
        payload = json.loads(self._body() or b"{}")
        username = str(payload.get("username") or "")
        password = str(payload.get("password") or "")
        user, token = auth.login(username, password, ip=self._ip())
        oplog.log("login", target=user.username, user=user, ip=self._ip())
        self._send(
            200,
            {
                "token": token,
                "token_type": "Bearer",
                "expires_in_days": 7,
                "user": user.public(),
            },
        )

    def _handle_agent(self) -> None:
        """让模型自己选工具跑一轮。工具权限沿用 data/agent/permissions.json。"""
        payload = json.loads(self._body() or b"{}")
        question = (payload.get("question") or "").strip()
        if not question:
            raise ValueError("缺少 question 字段")

        active = kb.active_kb()
        if self._deny_scope(active["id"]):
            return
        ctx = ToolContext(
            kb_id=active["id"],
            kb_name=active["name"],
            filters=payload.get("filters") or {},
            document_ids=payload.get("document_ids") or None,
            top_k=int(payload.get("top_k") or TOP_K),
            min_score=payload.get("min_score"),
        )
        started = time.perf_counter()
        result = collect_agent(
            question,
            ctx,
            history=payload.get("history") or None,
            max_steps=int(payload.get("max_steps") or AGENT_MAX_STEPS),
            allow_tools=payload.get("tools") or None,
        )
        self._send(
            200,
            {
                "question": question,
                "knowledge_base": active["id"],
                "answer": result["answer"],
                "sources": result.get("sources", []),
                "artifacts": result.get("artifacts", []),
                "steps": result.get("steps", 0),
                "trace": [
                    {
                        "tool": item["tool"],
                        "ok": item["ok"],
                        "duration_ms": item["duration_ms"],
                        "args": item["args"],
                        "error": item["error"],
                    }
                    for item in result.get("trace", [])
                ],
            },
        )

    def _handle_skill(self) -> None:
        payload = json.loads(self._body() or b"{}")
        skill_id = (payload.get("skill") or "").strip()
        if not skill_id:
            raise ValueError("缺少 skill 字段")
        result = answer_skill(
            skill_id,
            payload.get("values") or {"question": payload.get("question", "")},
            history=payload.get("history") or None,
            filters=payload.get("filters") or None,
            top_k=int(payload.get("top_k") or TOP_K),
            min_score=payload.get("min_score"),
        )
        self._send(
            200,
            {
                "skill": skill_id,
                "knowledge_base": kb.active_kb_id(),
                **result,
            },
        )

    def _r_get_profile(self, path, parsed) -> None:
        self._send(200, _profile_payload())

    def _r_get_memories(self, path, parsed) -> None:
        qs = parse_qs(urlparse(self.path).query)
        kb_filter = qs.get("kb_id", [self._current_kb()])[0]
        if kb_filter:
            access.assert_read(kb_filter, user=self.user)
        self._send(200, {
            "memories": memorystore.list_memories(
                self.user.id, kb_id=kb_filter or None,
                kind=qs.get("kind", [""])[0] or None,
            ),
            "stats": memorystore.stats(self.user.id),
        })

    def _r_get_models_capabilities(self, path, parsed) -> None:
        self._send(200, {
            "capabilities": models.capabilities(),
            "routes": models.routes(),
            "telemetry": models.capability_telemetry(),
        })

    def _r_get_models_routes(self, path, parsed) -> None:
        self._send(200, {"routes": models.routes(), "active": models.active_id()})

    def _r_get_workflows(self, path, parsed) -> None:
        self._send(200, {"workflows": workflowstore.list_workflows()})

    def _r_get_workflows_prefix(self, path, parsed) -> None:
        wf_id = path.rsplit("/", 1)[-1]
        try:
            wf = workflowstore.get_workflow(wf_id)
            self._send(200, {"workflow": wf.to_dict()})
        except workflowstore.WorkflowError as exc:
            self._send(404, {"error": str(exc)})

    def _r_get_chats(self, path, parsed) -> None:
        kb_filter = self._current_kb()
        self._send(200, {
            "conversations": chatstore.list_conversations(self.user.id, kb_filter),
        })

    def _r_get_chats_export(self, path, parsed) -> None:
        parts = path.split("/")
        conv_id = parts[2] if len(parts) > 2 else ""
        kb_filter = self._current_kb()
        fmt = parse_qs(urlparse(self.path).query).get("format", ["markdown"])[0]
        conv = chatstore.get_conversation(self.user.id, kb_filter, conv_id)
        if conv is None:
            self._send(404, {"error": "对话不存在"})
        elif fmt == "json":
            self._send(200, {"content": chatstore.export_json(self.user.id, kb_filter, conv_id)})
        else:
            self._send(200, {"content": chatstore.export_markdown(self.user.id, kb_filter, conv_id)})

    def _r_get_chats_prefix(self, path, parsed) -> None:
        conv_id = path.split("/")[2]
        conv = chatstore.get_conversation(self.user.id, self._current_kb(), conv_id)
        if conv is None:
            self._send(404, {"error": "对话不存在"})
        else:
            self._send(200, {
                "conversation": {
                    "id": conv.get("id"),
                    "title": conv.get("title") or "",
                    "updated": conv.get("updated") or conv.get("created"),
                    "starred": bool(conv.get("starred")),
                    "messages": conv.get("messages") or [],
                }
            })

    def _r_get_skills(self, path, parsed) -> None:
        self._send(
            200,
            {
                "skills": [
                    {
                        "id": item.id,
                        "name": item.name,
                        "category": item.category,
                        "description": item.description,
                        "inputs": [one.to_dict() for one in item.inputs],
                        "retrieval": item.retrieval,
                        "builtin": item.builtin,
                    }
                    for item in skillstore.list_skills(include_disabled=True)
                ]
            },
        )

    def _r_get_tools(self, path, parsed) -> None:
        self._send(200, tool_registry.status())

    def _r_get_me(self, path, parsed) -> None:
        self._send(
            200,
            {
                "user": self.user.public(),
                "key": (
                    {
                        "id": self.key["id"],
                        "name": self.key["name"],
                        "scopes": self.key.get("scopes") or ["*"],
                    }
                    if self.key
                    else None
                ),
                "visible_kbs": access.visible_kb_ids(self.user),
            },
        )

    def _r_get_models(self, path, parsed) -> None:
        self._send(200, _models_payload())

    def _r_post_profile_avatar(self, path, parsed) -> None:
        payload = json.loads(self._body() or b"{}")
        image = str(payload.get("image") or "")
        prefix = "data:image/"
        if not image.startswith(prefix) or ";base64," not in image[:64]:
            raise ValueError("头像需要是 base64 图片数据。")
        encoded = image.split(";base64,", 1)[1]
        try:
            raw = base64.b64decode(encoded, validate=True)
        except Exception as exc:  # noqa: BLE001
            raise ValueError("头像图片解码失败。") from exc
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("头像图片不能超过 8 MB。")
        profilemod.save_avatar(raw)
        self._send(200, _profile_payload())

    def _r_post_agent(self, path, parsed) -> None:
        self._handle_agent()

    def _r_post_skills_run_skills(self, path, parsed) -> None:
        self._handle_skill()

    def _r_post_models_save(self, path, parsed) -> None:
        if not self._require_admin():
            return
        payload = json.loads(self._body() or b"{}")
        pid = str(payload.get("id") or "").strip()
        if not pid:
            pid = "custom-" + uuid.uuid4().hex[:8]
            payload["id"] = pid
        existing_ids = {item["id"] for item in models.profiles()}
        saved = models.save_profile(payload)
        oplog.log(
            "model_update" if pid in existing_ids else "model_create",
            target=f"model:{saved['id']}",
            user=self.user,
            detail=f"{saved.get('label') or saved['id']} · {saved.get('model')}",
        )
        result = _models_payload()
        result["saved"] = saved["id"]
        self._send(200, result)

    def _r_post_models_delete(self, path, parsed) -> None:
        if not self._require_admin():
            return
        payload = json.loads(self._body() or b"{}")
        pid = str(payload.get("id") or "").strip()
        models.delete_profile(pid)
        oplog.log("model_delete", target=f"model:{pid}", user=self.user)
        self._send(200, _models_payload())

    def _r_post_models_activate(self, path, parsed) -> None:
        payload = json.loads(self._body() or b"{}")
        models.set_active(str(payload.get("id") or ""))
        oplog.log("user_update", target=f"model:{models.active_id()}",
                  user=self.user, kb_id=self._current_kb())
        self._send(200, {"active": models.active_id(),
                         "model": models.current_model_name()})

    def _r_post_models_route(self, path, parsed) -> None:
        payload = json.loads(self._body() or b"{}")
        task = str(payload.get("task") or "")
        models.set_route(task, str(payload.get("profile_id") or ""))
        oplog.log("model_switch", target=f"route:{task}", user=self.user)
        self._send(200, {"routes": models.routes()})

    def _r_post_models_check(self, path, parsed) -> None:
        payload = json.loads(self._body() or b"{}")
        pid = str(payload.get("id") or "").strip()
        if pid:
            if pid not in {item["id"] for item in models.profiles()}:
                raise ValueError(f"没有这个模型档案：{pid}")
            results = [models.check_profile(pid)]
        else:
            results = models.check_all()
        self._send(200, {"results": results})

    def _r_post_memories(self, path, parsed) -> None:
        payload = json.loads(self._body() or b"{}")
        content = str(payload.get("content") or "").strip()
        if not content:
            raise ValueError("记忆内容不能为空")
        item = memorystore.add(
            self.user.id,
            content,
            kind=str(payload.get("kind") or "fact"),
            kb_id=str(payload.get("kb_id") or ""),
        )
        oplog.log("memory_add", target=content[:60], user=self.user)
        self._send(200, {"memory": item})

    def _r_post_workflows(self, path, parsed) -> None:
        """新建 / 更新一条工作流：payload 带 id 就是更新，不带就新建。"""
        payload = json.loads(self._body() or b"{}")
        try:
            wf = workflowstore.save_workflow(
                {
                    "id": str(payload.get("id") or "").strip(),
                    "name": payload.get("name") or "",
                    "description": payload.get("description") or "",
                    "steps": payload.get("steps") or [],
                }
            )
        except workflowstore.WorkflowError as exc:
            raise ValueError(str(exc)) from exc
        oplog.log("workflow_save", target=wf.name, user=self.user, kb_id=self._current_kb())
        self._send(200, {"workflow": wf.to_dict()})

    def _r_delete_workflows_prefix(self, path, parsed) -> None:
        wf_id = path.rsplit("/", 1)[-1]
        try:
            wf = workflowstore.get_workflow(wf_id)
        except workflowstore.WorkflowError as exc:
            self._send(404, {"error": str(exc)})
            return
        workflowstore.delete_workflow(wf_id)
        oplog.log("workflow_delete", target=wf.name, user=self.user, kb_id=self._current_kb())
        self._send(200, {"deleted": wf_id})

    def _r_post_workflows_run(self, path, parsed) -> None:
        payload = json.loads(self._body() or b"{}")
        wf = workflowstore.get_workflow(str(payload.get("id") or ""))
        result = {"output": "", "sources": [], "steps": []}
        for event in workflowstore.run_workflow(
            wf, str(payload.get("input") or ""),
            {"kb_id": self._current_kb()},
        ):
            if event["type"] == "done":
                result = {
                    "output": event["output"],
                    "sources": event.get("sources") or [],
                    "steps": event.get("steps") or [],
                }
        oplog.log("workflow", target=wf.name, user=self.user, kb_id=self._current_kb())
        self._send(200, result)

    def _r_post_memories_extract(self, path, parsed) -> None:
        payload = json.loads(self._body() or b"{}")
        messages = payload.get("messages")
        if not isinstance(messages, list):
            raise ValueError("messages 必须是数组")
        saved = memorystore.extract_from_conversation(
            self.user.id, self._current_kb(), messages,
            conv_id=str(payload.get("conv_id") or ""),
        )
        self._send(200, {"saved": saved})

    def _r_post_auth_logout_logout(self, path, parsed) -> None:
        token = (self.headers.get("Authorization") or "")[7:].strip()
        auth.drop_session(token)
        self._send(200, {"ok": True})

    def _r_delete_memories_prefix(self, path, parsed) -> None:
        memory_id = path.rsplit("/", 1)[-1]
        ok = memorystore.delete(self.user.id, memory_id)
        if not ok:
            self._send(404, {"error": "记忆不存在"})
            return
        oplog.log("memory_delete", target=memory_id, user=self.user)
        self._send(200, {"deleted": memory_id})

    def _r_delete_chats_prefix(self, path, parsed) -> None:
        conv_id = path.rsplit("/", 1)[-1]
        chatstore.delete_conversation(self.user.id, self._current_kb(), conv_id)
        self._send(200, {"deleted": conv_id})

    def _r_delete_profile_avatar(self, path, parsed) -> None:
        profilemod.clear_avatar()
        self._send(200, _profile_payload())
