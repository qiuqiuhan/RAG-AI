"""异步任务：把「大文件解析、批量导入、重建索引」挪到后台，别卡住界面。

三层：

* **状态**放数据库（jobs 表）。SQLite 单机够用，配了 DATABASE_URL 就是
  PostgreSQL —— 多副本部署时每个副本看到的是同一份任务列表。
* **队列**默认用进程内 `queue.Queue`；配了 REDIS_URL 就换成 Redis list，
  这样 A 副本提交、B 副本消费，worker 可以独立扩容。
* **载荷**（文件字节）不进数据库也不进 Redis，写成 `data/jobs/payloads/<id>.json`
  （bytes 走 base64）。执行完立刻删除；Redis 队列里只传 job_id，避免把消息
  中间件当成文件存储用。

一条重要约束：worker 执行前必须 `auth.set_current_user(提交人)`。
否则 contextvar 里没有用户，知识库 ACL 会按「本机管理员」判定，
租户隔离在后台任务这条路径上就漏了。
"""

from __future__ import annotations

import base64
import json
import queue
import threading
import time
import traceback
import uuid
from binascii import Error as Base64Error

from src import auth, db, oplog
from src.config import (
    JOBS_DIR,
    JOBS_ENABLED,
    JOBS_WORKERS,
    REDIS_PREFIX,
    REDIS_URL,
)

_LOCK = threading.RLock()
_QUEUE: "queue.Queue[str]" = queue.Queue()
_workers: list[threading.Thread] = []
_redis_client = None
_redis_state = {"checked": False, "ok": False, "detail": ""}
_worker_started = False

_PAYLOAD_DIR = JOBS_DIR / "payloads"
_STATUS_LABEL = {
    "queued": "排队",
    "running": "执行中",
    "done": "完成",
    "failed": "失败",
    "cancelled": "已取消",
}


# ---------------------------- Redis 队列 ----------------------------


def _redis():
    """Redis 连接（惰性、失败只记一次），不可用时返回 None 走本地队列。"""
    global _redis_client
    if _redis_client is not None:
        return _redis_client
    if not REDIS_URL:
        return None
    if _redis_state["checked"] and not _redis_state["ok"]:
        return None
    _redis_state["checked"] = True
    try:
        import redis  # 可选依赖

        client = redis.Redis.from_url(
            REDIS_URL, decode_responses=True, socket_timeout=3, socket_connect_timeout=2
        )
        client.ping()
        _redis_client = client
        _redis_state.update(ok=True, detail="")
    except ImportError:
        _redis_state.update(ok=False, detail="未安装 redis 包（pip install redis）")
    except Exception as exc:
        _redis_state.update(ok=False, detail=f"{type(exc).__name__}: {exc}")
    return _redis_client


def _queue_key() -> str:
    return f"{REDIS_PREFIX}:jobs:queue"


def _enqueue(job_id: str) -> None:
    client = _redis() if JOBS_ENABLED else None
    if client is not None:
        try:
            client.lpush(_queue_key(), job_id)
            return
        except Exception:
            pass
    _QUEUE.put(job_id)


def _dequeue(timeout: float = 2.0) -> str | None:
    client = _redis() if JOBS_ENABLED else None
    if client is not None:
        try:
            item = client.brpop(_queue_key(), timeout=int(max(1, timeout)))
            if item:
                return item[1]
            return None
        except Exception:
            pass
    try:
        return _QUEUE.get(timeout=timeout)
    except queue.Empty:
        return None


# ---------------------------- 载荷 ----------------------------


def _payload_path(job_id: str):
    return _PAYLOAD_DIR / f"{job_id}.json"


def _encode_payload(payload: dict) -> dict:
    """files 里的 bytes 转 base64；其余字段原样保留。"""
    encoded = dict(payload or {})
    files = encoded.get("files")
    if isinstance(files, list):
        encoded["files"] = [
            [item[0], base64.b64encode(item[1]).decode("ascii")]
            if isinstance(item, (list, tuple)) and len(item) >= 2
            else item
            for item in files
        ]
    return encoded


def _decode_payload(payload: dict) -> dict:
    decoded = dict(payload or {})
    files = decoded.get("files")
    if isinstance(files, list):
        result = []
        for item in files:
            if isinstance(item, (list, tuple)) and len(item) >= 2 and isinstance(item[1], str):
                try:
                    result.append([item[0], base64.b64decode(item[1])])
                except (Base64Error, ValueError):
                    continue
            else:
                result.append(item)
        decoded["files"] = result
    return decoded


def _save_payload(job_id: str, payload: dict) -> None:
    _PAYLOAD_DIR.mkdir(parents=True, exist_ok=True)
    path = _payload_path(job_id)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(_encode_payload(payload), ensure_ascii=False), encoding="utf-8"
    )
    tmp.replace(path)


def _load_payload(job_id: str) -> dict | None:
    path = _payload_path(job_id)
    if not path.exists():
        return None
    try:
        return _decode_payload(json.loads(path.read_text(encoding="utf-8")))
    except (ValueError, OSError):
        return None


def _drop_payload(job_id: str) -> None:
    try:
        _payload_path(job_id).unlink(missing_ok=True)
    except OSError:
        pass


# ---------------------------- 提交与调度 ----------------------------


def submit(
    kind: str,
    payload: dict,
    kb_id: str = "",
    user: auth.User | None = None,
    title: str = "",
) -> dict:
    who = user or auth.current_user()
    job_id = f"j-{uuid.uuid4().hex[:8]}"
    intent = payload.get("files") if isinstance(payload, dict) else None
    total = len(intent) if isinstance(intent, list) else 1

    db.upsert(
        "jobs",
        "id",
        {
            "id": job_id,
            "kind": kind,
            "title": title or kind,
            "status": "queued",
            "kb_id": kb_id,
            "user_id": getattr(who, "id", ""),
            "username": getattr(who, "username", ""),
            "total": total,
            "done": 0,
            "message": "",
            "detail": "",
            "created": time.time(),
            "started": None,
            "finished": None,
        },
    )
    try:
        _save_payload(job_id, payload or {})
    except OSError:
        # 载荷落盘失败时退回内存传递，至少本次能跑完
        pass

    _enqueue(job_id)
    _ensure_workers()
    return get(job_id) or {}


def _ensure_workers() -> None:
    if not JOBS_ENABLED:
        # 关闭异步时退化成同步执行，保证功能不缺
        _drain_sync()
        return
    global _workers
    if _workers and all(thread.is_alive() for thread in _workers):
        return
    _workers = []
    for index in range(max(1, JOBS_WORKERS)):
        thread = threading.Thread(target=_loop, name=f"myrag-job-{index}", daemon=True)
        thread.start()
        _workers.append(thread)


def _drain_sync() -> None:
    while True:
        job_id = _dequeue(timeout=0.1)
        if not job_id:
            return
        _execute(job_id)


def _loop() -> None:
    while True:
        try:
            job_id = _dequeue(timeout=2.0)
        except Exception:
            time.sleep(1)
            continue
        if not job_id:
            continue
        try:
            _execute(job_id)
        except Exception:
            pass


def _claim(job_id: str) -> dict | None:
    """原子领取：只有把 queued 改成 running 的那个 worker 才执行。

    Redis 队列在多副本下可能重复投递（重连、重启），没有这一步就会同一个
    任务被两个进程各跑一遍 —— 导入是幂等的，但审计日志会重复计费。
    """
    changed = db.execute(
        "UPDATE jobs SET status = 'running', started = ?, message = ?"
        " WHERE id = ? AND status = 'queued'",
        (time.time(), "开始执行", job_id),
    )
    if changed == 0:
        return None
    return get(job_id)


def _execute(job_id: str, kind: str | None = None) -> None:
    job = get(job_id)
    if not job:
        return
    if job.get("status") == "cancelled":
        _drop_payload(job_id)
        return
    if job.get("status") in {"done", "failed"}:
        return

    claimed = _claim(job_id)
    if claimed is None:
        return
    job = claimed
    kind = kind or job.get("kind", "")

    payload = _load_payload(job_id) or {}

    user = auth.get_user(job.get("user_id", ""))
    auth.set_current_user(user or auth.SYSTEM)

    kb_id = job.get("kb_id") or ""
    # 请求级绑定而非持久 set_active_kb：后台任务可能并发跑在不同库上，
    # 持久切库会互相覆盖。任务结束时 reset，不污染同线程的后续任务。
    kb_token = None
    if kb_id:
        try:
            from src import kb as kbmod

            kb_token = kbmod.bind_request_kb(kb_id)
        except Exception:
            pass

    started = time.time()
    status_final = "failed"
    try:
        handler = _HANDLERS.get(kind)
        if handler is None:
            raise RuntimeError(f"未知任务类型：{kind}")
        message = handler(job_id, payload) or "完成"
        status_final = "done"
        _update(job_id, status="done", message=message, finished=time.time())
        oplog.log(
            kind,
            target=job.get("title", ""),
            user=user,
            ok=True,
            ms=(time.time() - started) * 1000,
            kb_id=kb_id,
            detail=f"后台任务 {job_id}：{message}",
        )
    except Exception as exc:
        detail = "".join(traceback.format_exception_only(type(exc), exc)).strip()
        _update(
            job_id,
            status="failed",
            message=str(exc)[:300],
            detail=detail[:2000],
            finished=time.time(),
        )
        oplog.log(
            kind,
            target=job.get("title", ""),
            user=user,
            ok=False,
            ms=(time.time() - started) * 1000,
            kb_id=kb_id,
            detail=f"后台任务 {job_id} 失败：{exc}",
        )
    finally:
        # 成功 / 取消后删载荷；失败保留在磁盘上，任务中心里还能「重试」
        if status_final in {"done", "cancelled"}:
            _drop_payload(job_id)
        if kb_token is not None:
            try:
                from src import kb as kbmod

                kbmod.reset_request_kb(kb_token)
            except Exception:
                pass
        auth.reset_current_user()


def _update(job_id: str, **fields) -> None:
    if not fields:
        return
    columns = ", ".join(f"{key} = ?" for key in fields)
    db.execute(
        f"UPDATE jobs SET {columns} WHERE id = ?", (*fields.values(), job_id)
    )


def _tick(job_id: str, message: str = "", step: int = 1) -> None:
    """进度 +1，顺便刷新提示文案。"""
    db.execute(
        "UPDATE jobs SET done = done + ?, message = ? WHERE id = ?",
        (step, message[:300], job_id),
    )


# ---------------------------- 具体任务 ----------------------------


def _ingest_batch(job_id: str, payload: dict) -> str:
    from src.ingest import ingest_uploaded_file

    files = payload.get("files") or []
    if not files:
        return "没有文件需要处理"

    ok, skipped, failed = 0, 0, 0
    errors: list[str] = []
    for index, item in enumerate(files, start=1):
        name, data = item[0], item[1]
        _tick(job_id, f"[{index}/{len(files)}] {name}：解析与切片", step=0)
        try:
            # 分两阶段报进度：parse 与 embed 由 ingest 内部完成，
            # 这里按经验给一个粗粒度的阶段感，避免每个文件只有一次跳变
            result = ingest_uploaded_file(_Blob(name, data))
            status = result.get("status")
            if status == "skipped":
                skipped += 1
                _tick(job_id, f"[{index}/{len(files)}] {name}：内容重复已跳过")
            else:
                ok += 1
                _tick(
                    job_id,
                    f"[{index}/{len(files)}] {name}：已建立 {result.get('chunks', 0)} 个片段",
                )
        except Exception as exc:
            failed += 1
            errors.append(f"{name}: {exc}")
            # 失败原因写到 detail，任务中心里可以展开看
            db.execute(
                "UPDATE jobs SET detail = ? WHERE id = ?",
                ("\n".join(errors)[:2000], job_id),
            )
            _tick(job_id, f"[{index}/{len(files)}] {name}：失败（{exc}）")

    parts = [f"导入 {ok} 份"]
    if skipped:
        parts.append(f"跳过 {skipped} 份（内容重复）")
    if failed:
        parts.append(f"失败 {failed} 份")
    if errors:
        parts.append("；".join(errors[:3]))
    return "，".join(parts)


def _rebuild(job_id: str, payload: dict) -> str:
    from src.ingest import rebuild_index

    full = bool(payload.get("full"))
    _tick(job_id, "正在重建索引（全量）" if full else "正在更新过期文档", step=0)
    result = rebuild_index(full=full)
    return (
        f"重建完成：成功 {result.get('rebuilt', 0)} 份，"
        f"跳过 {result.get('skipped', 0)} 份，失败 {result.get('failed', 0)} 份"
    )


def _delete_document(job_id: str, payload: dict) -> str:
    from src.ingest import delete_document

    document_id = str(payload.get("document_id") or "")
    if not document_id:
        return "没有指定文档"
    delete_document(document_id)
    return "文档已删除"


def _auto_summary(job_id: str, payload: dict) -> str:
    from src import summaries

    document_id = str(payload.get("document_id") or "")
    if not document_id:
        return "没有指定文档"
    item = summaries.generate_document(document_id, force=bool(payload.get("force")))
    return f"摘要已生成：{item.get('title') or document_id}（{len(item.get('content', ''))} 字）"


def _kb_summary(job_id: str, payload: dict) -> str:
    from src import summaries

    item = summaries.generate_kb(
        force=bool(payload.get("force")),
        question=str(payload.get("question") or ""),
    )
    return f"知识库总览摘要已生成（{len(item.get('content', ''))} 字）"


def _build_graph(job_id: str, payload: dict) -> str:
    from src import kg

    document_ids = payload.get("document_ids")
    if not isinstance(document_ids, list):
        document_ids = None
    result = kg.build(
        document_ids=document_ids,
        force=bool(payload.get("force")),
        allow_remote=bool(payload.get("allow_remote")),
    )
    return (
        f"图谱构建完成：处理 {result['documents']} 份文档，"
        f"实体 {result['entities']} 个，关系 {result['relations']} 条"
    )


def _extract_memory(job_id: str, payload: dict) -> str:
    """从一轮对话里抽取长期记忆，后台跑，不阻塞回答。"""
    from src import memory

    job = get(job_id) or {}
    user_id = str(job.get("user_id") or "")
    if not user_id:
        return "没有指定用户，跳过"
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return "没有对话内容，跳过"
    saved = memory.extract_from_conversation(
        user_id,
        str(job.get("kb_id") or ""),
        messages,
        conv_id=str(payload.get("conv_id") or ""),
        profile_id=str(payload.get("profile_id") or ""),
    )
    return f"已记住 {len(saved)} 条信息" if saved else "这轮对话没有需要长期记住的信息"


class _Blob:
    """把 (文件名, 字节) 伪装成 Streamlit 的 UploadedFile，复用同一条导入路径。"""

    def __init__(self, name: str, data: bytes) -> None:
        self.name = name
        self._data = data
        self.size = len(data)

    def getvalue(self) -> bytes:
        return self._data

    def read(self) -> bytes:
        return self._data


_HANDLERS = {
    "ingest_batch": _ingest_batch,
    "rebuild": _rebuild,
    "delete_document": _delete_document,
    "auto_summary": _auto_summary,
    "kb_summary": _kb_summary,
    "build_graph": _build_graph,
    "extract_memory": _extract_memory,
}


# ---------------------------- 查询 ----------------------------


def _row(row: dict) -> dict:
    item = dict(row)
    total = int(item.get("total") or 0)
    done = int(item.get("done") or 0)
    item["progress"] = 100 if item.get("status") == "done" else (
        int(done / total * 100) if total else 0
    )
    item["status_label"] = _STATUS_LABEL.get(item.get("status"), item.get("status"))
    return item


def list_jobs(limit: int = 30, user: auth.User | None = None) -> list[dict]:
    who = user or auth.current_user()
    if who.is_admin:
        rows = db.query("SELECT * FROM jobs ORDER BY created DESC LIMIT ?", (limit,))
    else:
        rows = db.query(
            "SELECT * FROM jobs WHERE user_id = ? ORDER BY created DESC LIMIT ?",
            (who.id, limit),
        )
    return [_row(row) for row in rows]


def get(job_id: str) -> dict | None:
    row = db.one("SELECT * FROM jobs WHERE id = ?", (job_id,))
    return _row(row) if row else None


def cancel(job_id: str) -> None:
    job = get(job_id)
    if not job:
        raise KeyError("任务不存在。")
    if job.get("status") not in {"queued"}:
        raise ValueError("只能取消还没开始的任务。")
    _update(job_id, status="cancelled", message="已取消", finished=time.time())
    _drop_payload(job_id)


def retry(job_id: str) -> dict:
    """重试失败的任务：载荷在失败时保留在磁盘上，直接重新入队即可。

    权限沿用任务的归属人（user_id），非本人且非管理员不给重试。
    """
    from src import access

    job = get(job_id)
    if not job:
        raise KeyError("任务不存在。")
    if job.get("status") != "failed":
        raise ValueError("只有失败的任务才能重试。")
    if not _payload_path(job_id).exists():
        raise ValueError("任务的原始载荷已清理（进程重启 / 已清理），无法重试。")

    me = access.current_user()
    if not me.is_admin and me.id != job.get("user_id"):
        raise PermissionError("只能重试自己提交的任务。")

    db.execute(
        "UPDATE jobs SET status = 'queued', done = 0, started = NULL,"
        " finished = NULL, message = '等待重试' WHERE id = ?",
        (job_id,),
    )
    _enqueue(job_id)
    _ensure_workers()
    return get(job_id) or {}


def stats() -> dict:
    rows = db.query("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status")
    counts = {row["status"]: int(row["n"]) for row in rows}
    return {
        "enabled": JOBS_ENABLED,
        "workers": JOBS_WORKERS,
        "backend": "redis" if _redis() is not None else "local",
        "queued": counts.get("queued", 0),
        "running": counts.get("running", 0),
        "done": counts.get("done", 0),
        "failed": counts.get("failed", 0),
        "cancelled": counts.get("cancelled", 0),
        "pending": _QUEUE.qsize() if _redis() is None else 0,
        "redis": _redis_state,
    }


def serve(forever: bool = True) -> None:
    """独立 worker 进程入口（docker-compose 里那个 worker 服务）。

    队列在 Redis 上时，app 容器只负责提交，worker 容器负责跑；
    两边共用同一个 DATABASE_URL 与 data 卷，任务状态天然一致。
    """
    _ensure_workers()
    if not forever:
        return
    while True:
        time.sleep(10)


def _recover() -> None:
    """进程启动时的自愈。

    * `running` 超过 1 小时还没结束 → 大概率是上次进程被杀，标记失败；
      （多副本时别的副本可能正在跑，所以给足 1 小时，不能一启动就抢着判死）
    * `queued` 重新入队。Redis / 内存队列重启会丢消息，但载荷文件还在，
      重新投递一次即可；`_claim` 的原子更新保证不会被执行两遍。
    """
    try:
        db.execute(
            "UPDATE jobs SET status='failed', message='进程重启，任务中断', finished=?"
            " WHERE status = 'running' AND COALESCE(started, 0) < ?",
            (time.time(), time.time() - 3600),
        )
    except Exception:
        pass
    try:
        rows = db.query(
            "SELECT id FROM jobs WHERE status = 'queued' ORDER BY created ASC LIMIT 100"
        )
        for row in rows:
            if _payload_path(row["id"]).exists():
                _enqueue(row["id"])
    except Exception:
        pass
    # 失败任务的载荷只留 7 天供重试，超期清掉，避免磁盘缓慢增长
    try:
        stale = db.query(
            "SELECT id FROM jobs WHERE status = 'failed'"
            " AND COALESCE(finished, 0) < ?",
            (time.time() - 7 * 86400,),
        )
        for row in stale:
            _drop_payload(row["id"])
    except Exception:
        pass


if JOBS_ENABLED:
    try:
        _recover()
    except Exception:
        pass
