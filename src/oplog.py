"""操作日志：谁、在什么时候、对哪个对象、做了什么、成没成。

和 `src/agent/permissions.py` 里的工具审计是两层东西：
- 工具审计（audit.jsonl）关心「模型调了什么工具、参数是什么」，是安全审计；
- 操作日志（operations.jsonl）关心「人做了什么业务操作」，是合规与追溯。

两者都写 JSONL 并按大小轮转，但字段和用途不同，所以不合并。
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime
from pathlib import Path

from src import auth, tracing
from src.auth import User
from src.config import OPLOG_FILE, OPLOG_MAX_BYTES

_LOCK = threading.RLock()

ACTION_LABEL = {
    "login": "登录",
    "logout": "退出",
    "login_failed": "登录失败",
    "register": "注册",
    "upload": "上传文档",
    "delete_document": "删除文档",
    "rebuild": "重建索引",
    "query": "提问",
    "search": "检索",
    "agent": "Agent 调用",
    "skill": "运行技能",
    "tool_call": "插件调用",
    "kb_create": "新建知识库",
    "kb_delete": "删除知识库",
    "kb_grant": "授权知识库",
    "kb_revoke": "取消授权",
    "kb_visibility": "修改可见性",
    "user_create": "新建用户",
    "user_update": "修改用户",
    "user_delete": "删除用户",
    "key_create": "创建 API Key",
    "key_revoke": "吊销 API Key",
    "eval": "运行评估",
    "model_switch": "切换模型",
    "version_restore": "回滚文档版本",
    "version_delete": "删除文档版本",
    "auto_summary": "生成知识摘要",
    "kg_build": "构建知识图谱",
    "extract_memory": "抽取长期记忆",
    "memory_add": "新增长期记忆",
    "memory_delete": "删除长期记忆",
    "workflow": "运行工作流",
    "model_compare": "模型对比",
    "key_rotate": "轮转 API Key",
    "quota_set": "设置用量配额",
    "role_update": "修改角色权限",
}


def _rotate(path: Path) -> None:
    try:
        if path.exists() and path.stat().st_size >= OPLOG_MAX_BYTES:
            backup = path.with_name(f"{path.stem}-{int(time.time())}{path.suffix}")
            path.rename(backup)
    except OSError:
        pass


def log(
    action: str,
    target: str = "",
    user: User | None = None,
    ok: bool = True,
    detail: str = "",
    ms: float | None = None,
    ip: str = "",
    kb_id: str = "",
) -> None:
    """写一条操作日志。任何异常都不能影响主流程，所以整体兜住。"""
    try:
        who = user or auth.current_user()
        row = {
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "action": action,
            "action_label": ACTION_LABEL.get(action, action),
            "user_id": getattr(who, "id", ""),
            "username": getattr(who, "username", ""),
            "kb_id": kb_id,
            "target": str(target)[:200],
            "ok": bool(ok),
            "ms": round(ms, 1) if ms is not None else None,
            "ip": ip,
            "detail": str(detail)[:500],
            "trace": tracing.current(),
        }
        with _LOCK:
            OPLOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            _rotate(OPLOG_FILE)
            with OPLOG_FILE.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


def recent(
    limit: int = 200,
    action: str | None = None,
    user_id: str | None = None,
    kb_id: str | None = None,
    only_failed: bool = False,
    trace: str | None = None,
) -> list[dict]:
    """倒序取最近的日志（只看当前文件，轮转后的历史文件不再回读）。"""
    if not OPLOG_FILE.exists():
        return []
    rows: list[dict] = []
    try:
        with OPLOG_FILE.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []

    if action:
        rows = [r for r in rows if r.get("action") == action]
    if user_id:
        rows = [r for r in rows if r.get("user_id") == user_id]
    if kb_id:
        rows = [r for r in rows if r.get("kb_id") == kb_id]
    if only_failed:
        rows = [r for r in rows if not r.get("ok")]
    if trace:
        # 按 trace_id 回捞：日志是「先读全量再过滤」，因为当前文件本来就要整读一遍
        rows = [r for r in rows if str(r.get("trace") or "") == str(trace)]
    return list(reversed(rows))[:limit]


def stats(days: int = 1) -> dict:
    rows = recent(limit=5000)
    today = datetime.now().strftime("%Y-%m-%d")
    today_rows = [r for r in rows if str(r.get("ts", "")).startswith(today)]
    by_action: dict[str, int] = {}
    for row in today_rows:
        label = row.get("action_label") or row.get("action") or "?"
        by_action[label] = by_action.get(label, 0) + 1
    return {
        "today": len(today_rows),
        "failed": sum(1 for r in today_rows if not r.get("ok")),
        "users": len({r.get("user_id") for r in today_rows if r.get("user_id")}),
        "by_action": dict(sorted(by_action.items(), key=lambda kv: -kv[1])[:6]),
        "file_mb": round(OPLOG_FILE.stat().st_size / 1024 / 1024, 2)
        if OPLOG_FILE.exists()
        else 0.0,
    }
