"""异步任务：把「大文件解析、批量导入、重建索引」挪到后台，别卡住界面。

三层：

* **状态**放数据库（jobs 表）。SQLite 单机够用，配了 DATABASE_URL 就是
  PostgreSQL —— 多副本部署时每个副本看到的是同一份任务列表。
* **队列**默认用进程内 `queue.Queue`；配了 REDIS_URL 就换成 Redis list，
  这样 A 副本提交、B 副本消费，worker 可以独立扩容。
* **载荷**（文件字节）不进数据库也不进 Redis，写成 `data/jobs/payloads/<id>.json`
  （bytes 走 base64）。执行完立刻删除；Redis 队列里只传 job_id，避免把消息
  中间件当成文件存储用。

入库任务的状态机（`status` 一列直接就是阶段，前端不用再猜 stage）：

    queued 等待 → parsing 解析中 → chunking 切片中 → embedding 向量化中
                                          ↓
                                done 成功 / failed 失败 / dead 转人工

* 小文件走同步上传，不进队列；批量 / 大文件才到这里排队（阈值见 config）。
* 失败先分类（限流 / 超时 / OCR / 文件损坏 / 载荷丢失），环境类按
  `INGEST_RETRY_DELAYS` 冷却后自动重试；文件损坏这类重试一百次也一样，
  直接转人工（dead），不再空转。
* 重试用尽也进 dead，就是死信队列：人工在任务条里「重试」或「已处理」。
* Embedding / OCR 各有并发闸门（src/limits.py），排队再多也不会把模型打满。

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
    INGEST_JOB_TIMEOUT,
    INGEST_MAX_ATTEMPTS,
    INGEST_RETRY_DELAYS,
    JOBS_DIR,
    JOBS_ENABLED,
    JOBS_WORKERS,
    REDIS_PREFIX,
    REDIS_URL,
)
from src.limits import SlotBusy, snapshot as slots_snapshot

_LOCK = threading.RLock()
_QUEUE: "queue.Queue[str]" = queue.Queue()
_workers: list[threading.Thread] = []
_redis_client = None
_redis_state = {"checked": False, "ok": False, "detail": ""}
_retry_thread: threading.Thread | None = None

_PAYLOAD_DIR = JOBS_DIR / "payloads"

# 任务状态：等待 → 解析中 → 切片中 → 向量化中 → 成功/失败
# 失败分两种收口：failed（还能人工重试）、dead（重试用尽或不可重试，进死信等人工）
# resolved 是「人工处理完，关掉这条」的终态，不再参与任何自动动作。
_STATUS_LABEL = {
    "queued": "等待",
    "running": "执行中",
    "parsing": "解析中",
    "chunking": "切片中",
    "embedding": "向量化中",
    "done": "成功",
    "failed": "失败",
    "dead": "转人工",
    "resolved": "已处理",
    "cancelled": "已取消",
}

# 还在跑（或等着跑）的状态：取消、进度展示、进程重启自愈都要认这一组
_ACTIVE_STATUS = ("queued", "running", "parsing", "chunking", "embedding")

# 阶段推进只允许落在这几个状态上，防止把 cancelled 又改回 parsing
_STAGE_STATUS = {"parsing", "chunking", "embedding"}


class JobTimeout(RuntimeError):
    """任务跑太久。按 timeout 分类，可自动重试。"""


class BatchFailed(RuntimeError):
    """批量入库里有文件失败。带上分类，免得重试时只能靠猜消息。

    直接 raise 原始异常会丢掉「另外几个文件成功/失败」的汇总信息，
    只用 RuntimeError 又会把原始的 SlotBusy / 限流类型抹掉，所以把 kind 带出来。
    """

    def __init__(self, message: str, kind: str = "unknown") -> None:
        super().__init__(message)
        self.kind = kind


class PayloadMissing(RuntimeError):
    """任务的载荷文件没了（被清理、磁盘写失败、进程迁移）。

    这种情况重试一百次也没用：手里根本没有原始文件。必须报失败而不是
    「没有文件需要处理」地标成功 —— 那会让用户以为文档进去了。
    """


class UnknownJobType(RuntimeError):
    """worker 不认识这个任务类型（拼写错、版本不一致、旧进程读到新类型）。

    自动重试没有意义（同样的代码不会突然认识它），但「人工重试」有意义：
    重启或升级 worker 之后同一个任务就能跑。所以收口成 failed（可人工重试），
    而不是 dead；消息里必须带上原始类型，否则用户在任务条上只看到「未知错误」。
    """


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
    max_attempts: int | None = None,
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
            "message": "等待调度",
            "detail": "",
            "created": time.time(),
            "started": None,
            "finished": None,
            "stage": "",
            "attempts": 0,
            "max_attempts": int(max_attempts or INGEST_MAX_ATTEMPTS),
            "error_kind": "",
            "next_attempt": None,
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
    _ensure_retry_loop()
    global _workers
    if _workers and all(thread.is_alive() for thread in _workers):
        return
    _workers = []
    for index in range(max(1, JOBS_WORKERS)):
        thread = threading.Thread(target=_loop, name=f"myrag-job-{index}", daemon=True)
        thread.start()
        _workers.append(thread)


def _ensure_retry_loop() -> None:
    """延迟重试的调度线程：只起一个，负责把到点的任务重新投递。

    重试不是立刻重跑 —— 限流和超时都需要一个冷却窗口，否则三次重试会在
    一秒内全部撞在同一堵墙上。所以失败时只写 next_attempt，由这里到点投递。
    """
    global _retry_thread
    if _retry_thread is not None and _retry_thread.is_alive():
        return
    _retry_thread = threading.Thread(target=_retry_loop, name="myrag-job-retry", daemon=True)
    _retry_thread.start()


def _retry_loop() -> None:
    while True:
        try:
            _dispatch_due_retries()
        except Exception:
            pass
        time.sleep(2.0)


def _dispatch_due_retries() -> int:
    now = time.time()
    rows = db.query(
        "SELECT id FROM jobs WHERE status = 'queued' AND next_attempt IS NOT NULL"
        " AND next_attempt <= ? ORDER BY next_attempt ASC LIMIT 20",
        (now,),
    )
    sent = 0
    for row in rows:
        job_id = row["id"]
        # 条件更新兜底：两个副本同时扫到同一条时，只有一个能清掉 next_attempt
        changed = db.execute(
            "UPDATE jobs SET next_attempt = NULL, message = '重试排队中'"
            " WHERE id = ? AND status = 'queued' AND next_attempt IS NOT NULL",
            (job_id,),
        )
        if changed:
            _enqueue(job_id)
            sent += 1
    return sent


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

    同时 attempts +1：这里代表「第几次尝试」，后面失败时不用再加，避免
    重试计数被重复累加导致 3 次上限变成 2 次。
    """
    changed = db.execute(
        "UPDATE jobs SET status = 'running', stage = '', started = ?, finished = NULL,"
        " attempts = attempts + 1, next_attempt = NULL, message = ?"
        " WHERE id = ? AND status = 'queued'",
        (time.time(), "开始处理", job_id),
    )
    if changed == 0:
        return None
    return get(job_id)


def advance(job_id: str, stage: str, message: str = "") -> None:
    """推进到下一阶段：解析中 → 切片中 → 向量化中。

    写成一条条件更新，把 status 和 stage 一起改 —— 前端只看 status 就能
    显示「向量化中」，不用再猜 stage 的含义。cancelled 的任务不会被改回来。
    """
    if stage not in _STAGE_STATUS:
        return
    try:
        db.execute(
            "UPDATE jobs SET status = ?, stage = ?, message = ?"
            " WHERE id = ? AND status IN ('running', 'parsing', 'chunking', 'embedding')",
            (stage, stage, (message or "")[:300], job_id),
        )
    except Exception:
        # 阶段上报失败不能影响入库本身
        pass


# ---------------------------- 失败分类与重试 ----------------------------

# 顺序有意义：先判「环境类」（限流/超时），再判「文件本身」（损坏/OCR）。
# 反过来会把「OCR 服务 429」误判成文件损坏，直接进死信。
_ERROR_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ratelimit", ("429", "rate limit", "ratelimit", "too many requests", "限流",
                   "quota", "额度不足", "并发过高")),
    ("timeout", ("timeout", "timed out", "超时", "deadline exceeded", "排队超时")),
    ("ocr", ("ocr", "tesseract", "识别失败", "识别不出", "无法识别")),
    ("corrupt", ("corrupt", "损坏", "无法解析", "解析失败", "bad zip", "unexpected end",
                 "not a valid", "unsupported", "不支持", "空文件", "过大",
                 "password", "加密")),
)
_ERROR_LABEL = {
    "ratelimit": "模型限流",
    "timeout": "处理超时",
    "ocr": "OCR 失败",
    "corrupt": "文件损坏或不支持",
    "busy": "资源排队超时",
    "payload": "任务载荷丢失",
    "unsupported": "未知任务类型",
    "unknown": "未知错误",
}
# 只有这几种值得再试一次：环境是瞬时的，文件坏了再跑一百次也一样
_RETRYABLE = {"ratelimit", "timeout", "ocr", "busy", "unknown"}


def classify_error(exc: BaseException) -> tuple[str, str]:
    """把异常归到 5 类之一，返回 (kind, 中文标签)。"""
    if isinstance(exc, SlotBusy):
        return "busy", _ERROR_LABEL["busy"]
    if isinstance(exc, JobTimeout):
        return "timeout", _ERROR_LABEL["timeout"]
    if isinstance(exc, PayloadMissing):
        return "payload", _ERROR_LABEL["payload"]
    if isinstance(exc, UnknownJobType):
        # 单独一类：不可自动重试，但可人工重试（见 UnknownJobType 的说明）
        return "unsupported", _ERROR_LABEL["unsupported"]
    kind = getattr(exc, "kind", "")
    if kind in _ERROR_LABEL:
        return kind, _ERROR_LABEL[kind]
    text = f"{type(exc).__name__}: {exc}".lower()
    for kind, hints in _ERROR_RULES:
        if any(hint.lower() in text for hint in hints):
            return kind, _ERROR_LABEL[kind]
    return "unknown", _ERROR_LABEL["unknown"]


def _retry_delay(attempts: int, kind: str) -> int:
    """第 attempts 次失败后的冷却时间。限流单独拉长，避免继续顶着限流打。"""
    index = min(max(0, attempts - 1), len(INGEST_RETRY_DELAYS) - 1)
    delay = INGEST_RETRY_DELAYS[index]
    if kind == "ratelimit":
        delay = max(delay, 15) * 3
    return int(delay)


def _handle_failure(job_id: str, job: dict, exc: BaseException) -> str:
    """失败收口：能重试就排到冷却队列，否则进死信等人工。返回终态。"""
    attempts = max(1, int(job.get("attempts") or 1))
    max_attempts = max(1, int(job.get("max_attempts") or INGEST_MAX_ATTEMPTS))
    kind, label = classify_error(exc)
    detail = "".join(traceback.format_exception_only(type(exc), exc)).strip()[:2000]
    retryable = kind in _RETRYABLE and attempts < max_attempts

    if isinstance(exc, UnknownJobType):
        # 未知类型：不自动重试（同一份代码不会突然认识它），但收口成 failed
        # 而不是 dead —— 重启/升级 worker 后人工重试就能跑起来。
        db.execute(
            "UPDATE jobs SET status = 'failed', stage = '', error_kind = ?, message = ?,"
            " detail = ?, finished = ?, next_attempt = NULL WHERE id = ?",
            (
                kind,
                f"{exc}（不自动重试，可在任务中心手动重试）",
                detail,
                time.time(),
                job_id,
            ),
        )
        return "failed"

    if retryable:
        delay = _retry_delay(attempts, kind)
        db.execute(
            "UPDATE jobs SET status = 'queued', stage = '', error_kind = ?, message = ?,"
            " detail = ?, next_attempt = ?, finished = NULL WHERE id = ?",
            (
                kind,
                f"第 {attempts} 次失败（{label}），{delay} 秒后自动重试",
                detail,
                time.time() + delay,
                job_id,
            ),
        )
        return "queued"

    if kind not in _RETRYABLE:
        message = f"{label}：不自动重试，已转人工处理"
    else:
        message = f"{label}：已尝试 {attempts} 次仍失败，已转人工处理"
    db.execute(
        "UPDATE jobs SET status = 'dead', stage = '', error_kind = ?, message = ?,"
        " detail = ?, finished = ?, next_attempt = NULL WHERE id = ?",
        (kind, message, detail, time.time(), job_id),
    )
    return "dead"


def _execute(job_id: str, kind: str | None = None) -> None:
    job = get(job_id)
    if not job:
        return
    if job.get("status") == "cancelled":
        _drop_payload(job_id)
        return
    if job.get("status") in {"done", "failed", "dead", "resolved"}:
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
    outcome = "failed"
    try:
        handler = _HANDLERS.get(kind)
        if handler is None:
            raise UnknownJobType(f"未知任务类型：{kind}")
        message = handler(job_id, payload) or "完成"
        outcome = "done"
        db.execute(
            "UPDATE jobs SET status = 'done', stage = 'done', message = ?,"
            " error_kind = '', next_attempt = NULL, finished = ? WHERE id = ?",
            (str(message)[:300], time.time(), job_id),
        )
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
        outcome = _handle_failure(job_id, job, exc)
        oplog.log(
            kind,
            target=job.get("title", ""),
            user=user,
            ok=False,
            ms=(time.time() - started) * 1000,
            kb_id=kb_id,
            detail=f"后台任务 {job_id}：{classify_error(exc)[1]}，{exc}",
        )
    finally:
        # 成功 / 取消后删载荷；失败与死信保留在磁盘上，任务中心里还能「重试」
        if outcome in {"done", "cancelled"}:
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
        # 两种情况要分开：载荷文件根本不在 → 真丢了，必须报失败；
        # 载荷在但 files 是空列表 → 空批次，没有可处理的内容，
        # 这不是错误，回一句人话让任务正常收尾。
        if _load_payload(job_id) is None:
            raise PayloadMissing("任务的原始文件已丢失（载荷被清理），需要重新上传")
        return "没有文件需要处理（空批次）"

    total = len(files)
    deadline = time.time() + INGEST_JOB_TIMEOUT
    ok, skipped, failed = 0, 0, 0
    errors: list[str] = []
    first_error: BaseException | None = None

    for index, item in enumerate(files, start=1):
        name, data = item[0], item[1]
        if time.time() > deadline:
            raise JobTimeout(
                f"任务超过 {INGEST_JOB_TIMEOUT} 秒未完成，剩余 {total - index + 1} 个文件未处理"
            )
        prefix = f"[{index}/{total}] {name}"

        def progress(stage: str, message: str, _prefix: str = prefix) -> None:
            """把 ingest 内部的阶段翻译成任务状态。"""
            advance(job_id, stage, f"{_prefix}：{message}")

        advance(job_id, "parsing", f"{prefix}：解析文本与版面")
        try:
            result = ingest_uploaded_file(
                _Blob(name, data), progress=progress
            )
            status = result.get("status")
            if status == "skipped":
                skipped += 1
                _tick(job_id, f"{prefix}：内容重复已跳过")
            else:
                ok += 1
                _tick(job_id, f"{prefix}：已建立 {result.get('chunks', 0)} 个片段")
        except Exception as exc:
            failed += 1
            first_error = first_error or exc
            kind, label = classify_error(exc)
            errors.append(f"{name}（{label}）：{exc}")
            # 失败原因写到 detail，任务中心里可以展开看
            db.execute(
                "UPDATE jobs SET detail = ? WHERE id = ?",
                ("\n".join(errors)[:2000], job_id),
            )
            _tick(job_id, f"{prefix}：失败（{label}）")

    parts = [f"导入 {ok} 份"]
    if skipped:
        parts.append(f"跳过 {skipped} 份（内容重复）")
    if failed:
        parts.append(f"失败 {failed} 份")
    if errors:
        parts.append("；".join(errors[:3]))

    # 有文件失败就把整个任务判失败：这样能进重试 / 死信，用户在任务中心
    # 看得到是哪一份坏、为什么坏。重试是幂等的（已成功的会因为内容一致被跳过）。
    if failed:
        kind = classify_error(first_error)[0] if first_error else "unknown"
        raise BatchFailed("，".join(parts), kind=kind) from first_error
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
    """把 (文件名, 字节) 包装成上传对象，复用同一条导入路径。"""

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
    status = str(item.get("status") or "")
    if status == "done":
        item["progress"] = 100
    elif status in {"failed", "dead", "resolved"}:
        item["progress"] = 0
    else:
        item["progress"] = int(done / total * 100) if total else 0

    item["status_label"] = _STATUS_LABEL.get(status, status)
    stage = str(item.get("stage") or "")
    item["stage_label"] = _STATUS_LABEL.get(stage, "") if stage in _STAGE_STATUS else ""
    item["error_label"] = _ERROR_LABEL.get(str(item.get("error_kind") or ""), "")

    attempts = int(item.get("attempts") or 0)
    max_attempts = int(item.get("max_attempts") or INGEST_MAX_ATTEMPTS)
    item["attempts"] = attempts
    item["max_attempts"] = max_attempts
    # 迁移过来的历史任务没有尝试记录，别显示成「0/3」，那会让人以为一次没跑过
    item["attempts_label"] = f"{attempts}/{max_attempts}" if attempts else "—"

    next_attempt = item.get("next_attempt")
    item["cooling_down"] = bool(
        status == "queued" and next_attempt and float(next_attempt) > time.time()
    )
    item["next_attempt_in"] = (
        max(0, int(float(next_attempt) - time.time()))
        if item["cooling_down"] else 0
    )
    # 能重试的：失败 / 转人工。真正的「载荷还在不在」由 retry() 兜底报错，
    # 列表接口不为了每行 stat 一次磁盘。
    item["can_retry"] = status in {"failed", "dead"}
    item["needs_human"] = status == "dead"
    return item


def list_jobs(
    limit: int = 30,
    user: auth.User | None = None,
    kinds: tuple[str, ...] | None = None,
) -> list[dict]:
    who = user or auth.current_user()
    where: list[str] = []
    params: list = []
    if not who.is_admin:
        where.append("user_id = ?")
        params.append(who.id)
    if kinds:
        where.append(f"kind IN ({', '.join('?' for _ in kinds)})")
        params.extend(kinds)
    clause = f" WHERE {' AND '.join(where)}" if where else ""
    params.append(int(limit))
    rows = db.query(
        f"SELECT * FROM jobs{clause} ORDER BY created DESC LIMIT ?", tuple(params)
    )
    return [_row(row) for row in rows]


def list_ingest_jobs(limit: int = 20, user: auth.User | None = None) -> list[dict]:
    """只取入库类任务：知识管理页的任务条不想混进「生成摘要」这种后台小活。"""
    return list_jobs(limit, user, kinds=("ingest_batch",))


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
    """人工重试：failed（自动重试用尽前的临时失败）和 dead（死信）都能捞回来。

    重置 attempts 而不是继续保持，否则「点了重试还是立刻进死信」。
    权限沿用任务的归属人（user_id），非本人且非管理员不给重试。
    """
    from src import access

    job = get(job_id)
    if not job:
        raise KeyError("任务不存在。")
    if job.get("status") not in {"failed", "dead"}:
        raise ValueError("只有失败或转人工的任务才能重试。")
    if not _payload_path(job_id).exists():
        raise ValueError("任务的原始载荷已清理（进程重启 / 已清理），无法重试。")

    me = access.current_user()
    if not me.is_admin and me.id != job.get("user_id"):
        raise PermissionError("只能重试自己提交的任务。")

    db.execute(
        "UPDATE jobs SET status = 'queued', stage = '', done = 0, attempts = 0,"
        " error_kind = '', next_attempt = NULL, started = NULL, finished = NULL,"
        " message = '已人工重试，等待调度' WHERE id = ?",
        (job_id,),
    )
    _enqueue(job_id)
    _ensure_workers()
    return get(job_id) or {}


def resolve(job_id: str, note: str = "") -> dict:
    """死信结案：人工在别处处理完了（比如把坏文件重新导一遍），把任务关掉。"""
    from src import access

    job = get(job_id)
    if not job:
        raise KeyError("任务不存在。")
    if job.get("status") not in {"failed", "dead"}:
        raise ValueError("只有失败或转人工的任务才能结案。")
    me = access.current_user()
    if not me.is_admin and me.id != job.get("user_id"):
        raise PermissionError("只能处理自己提交的任务。")

    message = f"已人工处理：{note}" if note else "已人工处理"
    db.execute(
        "UPDATE jobs SET status = 'resolved', message = ?, finished = ?,"
        " next_attempt = NULL WHERE id = ?",
        (message[:300], time.time(), job_id),
    )
    _drop_payload(job_id)
    return get(job_id) or {}


def stats() -> dict:
    rows = db.query("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status")
    counts = {row["status"]: int(row["n"]) for row in rows}
    active = sum(counts.get(item, 0) for item in _ACTIVE_STATUS)
    return {
        "enabled": JOBS_ENABLED,
        "workers": JOBS_WORKERS,
        "backend": "redis" if _redis() is not None else "local",
        "queued": counts.get("queued", 0),
        "running": counts.get("running", 0),
        "parsing": counts.get("parsing", 0),
        "chunking": counts.get("chunking", 0),
        "embedding": counts.get("embedding", 0),
        "done": counts.get("done", 0),
        "failed": counts.get("failed", 0),
        "dead": counts.get("dead", 0),
        "resolved": counts.get("resolved", 0),
        "cancelled": counts.get("cancelled", 0),
        "active": active,
        "pending": _QUEUE.qsize() if _redis() is None else 0,
        "slots": slots_snapshot(),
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

    * 停在 running/解析中/切片中/向量化中、且已经超过 INGEST_JOB_TIMEOUT
      的任务 → 大概率是上次进程被杀，按「处理超时」判失败，交给自动重试；
      （多副本时别的副本可能正在跑，所以用完整超时窗口而不是一启动就判死）
    * `queued` 重新入队。Redis / 内存队列重启会丢消息，但载荷文件还在，
      重新投递一次即可；`_claim` 的原子更新保证不会被执行两遍。
      正在冷却（next_attempt 未到）的任务不在这里投，交给重试调度线程。
    * 失败 / 死信的载荷只留 7 天供重试，超期清掉，避免磁盘缓慢增长。
    """
    try:
        db.execute(
            "UPDATE jobs SET status = 'failed', message = ?, error_kind = 'timeout',"
            " detail = '进程重启，任务中断', finished = ?, next_attempt = NULL"
            " WHERE status IN ('running', 'parsing', 'chunking', 'embedding')"
            " AND COALESCE(started, 0) < ?",
            ("进程重启，任务中断", time.time(), time.time() - INGEST_JOB_TIMEOUT),
        )
    except Exception:
        pass
    try:
        rows = db.query(
            "SELECT id FROM jobs WHERE status = 'queued' AND next_attempt IS NULL"
            " ORDER BY created ASC LIMIT 100"
        )
        for row in rows:
            if _payload_path(row["id"]).exists():
                _enqueue(row["id"])
    except Exception:
        pass
    try:
        stale = db.query(
            "SELECT id FROM jobs WHERE status IN ('failed', 'dead')"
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
