"""问答缓存：同一个库、同一个问题、同一套参数，直接复用上次的答案。

四个关键决定：

1. **键里带 kb_id**。不同库的同名问题答案完全不同，漏了它就是数据串库。
2. **键里带 user_id**。同一库里 private 文档只给授权用户看，
   两个用户问同一个问题不能共享答案，否则撤权后仍能命中旧答案。
   调用方还要在命中前自行 `assert_read` —— 键隔离只防住「看到别人的答案」，
   权限校验才防住「自己被撤权后继续看」。
3. **键里带参数与模型**。top_k / 阈值 / 模型变了，答案也会变，不能混用。
4. **写入/删除/重建后整库失效**。文档一变，旧答案就是错的，
   宁可重算也不能给用户一个已经过期的引用。

两种后端：

* **Redis**（配了 REDIS_URL）：多副本共享、原生 TTL，横向扩容必选；
* **SQLite**（默认）：单机零依赖，并发量本来就由限流挡在前面。

Redis 连不上时静默回落到 SQLite —— 缓存是加速器，不是关键路径，
不能因为它挂了就让整个问答不可用。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time

from src.config import (
    CACHE_DB,
    CACHE_ENABLED,
    CACHE_MAX_ENTRIES,
    CACHE_TTL,
    REDIS_PREFIX,
    REDIS_URL,
    RETRIEVAL_CACHE_VERSION,
)

_LOCK = threading.RLock()
_ready = False
_redis_client = None
_redis_state = {"checked": False, "ok": False, "detail": ""}


def _redis():
    global _redis_client
    if _redis_client is not None:
        return _redis_client
    if not REDIS_URL:
        return None
    if _redis_state["checked"] and not _redis_state["ok"]:
        return None
    _redis_state["checked"] = True
    try:
        import redis

        client = redis.Redis.from_url(
            REDIS_URL, decode_responses=True, socket_timeout=2, socket_connect_timeout=2
        )
        client.ping()
        _redis_client = client
        _redis_state.update(ok=True, detail="")
    except ImportError:
        _redis_state.update(ok=False, detail="未安装 redis 包（pip install redis）")
    except Exception as exc:
        _redis_state.update(ok=False, detail=f"{type(exc).__name__}: {exc}")
    return _redis_client


def backend() -> str:
    return "redis" if _redis() is not None else "sqlite"


def _redis_key(kb_id: str, key: str) -> str:
    return f"{REDIS_PREFIX}:qa:{kb_id}:{key}"


def _hits_key() -> str:
    return f"{REDIS_PREFIX}:qa:hits"


def _connect() -> sqlite3.Connection:
    global _ready
    CACHE_DB.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(CACHE_DB, timeout=5)
    conn.row_factory = sqlite3.Row
    if not _ready:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS qa_cache (
                k          TEXT PRIMARY KEY,
                kb_id      TEXT NOT NULL,
                question   TEXT NOT NULL,
                answer     TEXT NOT NULL,
                sources    TEXT NOT NULL DEFAULT '[]',
                artifacts  TEXT NOT NULL DEFAULT '[]',
                model      TEXT NOT NULL DEFAULT '',
                created    REAL NOT NULL,
                hits       INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_kb ON qa_cache(kb_id)")
        conn.commit()
        _ready = True
    return conn


def key_for(
    kb_id: str,
    question: str,
    params: dict | None = None,
    model: str = "",
    user_id: str = "",
) -> str:
    # user_id 进 payload，不进 Redis 前缀：invalidate(kb_id) 仍能用一条
    # scan 模式清掉整库所有用户的缓存，不必知道有哪些用户问过。
    payload = json.dumps(
        {
            "kb": kb_id,
            "u": str(user_id or ""),
            "q": " ".join(str(question or "").split()),
            "p": params or {},
            "m": model,
            # 检索管线版本：换了召回/融合/重排/过滤逻辑，旧答案就不再可信，
            # 靠它让整批旧条目自然失效，而不是等 TTL 过期或手动清库。
            "v": RETRIEVAL_CACHE_VERSION,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def get(
    kb_id: str,
    question: str,
    params: dict | None = None,
    model: str = "",
    user_id: str = "",
) -> dict | None:
    if not CACHE_ENABLED or not str(question or "").strip():
        return None
    key = key_for(kb_id, question, params, model, user_id)

    client = _redis()
    if client is not None:
        try:
            raw = client.get(_redis_key(kb_id, key))
            if not raw:
                return None
            client.incr(_hits_key())
            item = json.loads(raw)
            return {
                "answer": item.get("answer", ""),
                "sources": item.get("sources") or [],
                "artifacts": item.get("artifacts") or [],
                "created": item.get("created", 0),
                "hits": -1,
            }
        except Exception:
            pass

    try:
        with _LOCK:
            conn = _connect()
            row = conn.execute(
                "SELECT * FROM qa_cache WHERE k = ?", (key,)
            ).fetchone()
            if row is None:
                return None
            if time.time() - float(row["created"]) > CACHE_TTL:
                conn.execute("DELETE FROM qa_cache WHERE k = ?", (key,))
                conn.commit()
                return None
            conn.execute("UPDATE qa_cache SET hits = hits + 1 WHERE k = ?", (key,))
            conn.commit()
            return {
                "answer": row["answer"],
                "sources": json.loads(row["sources"] or "[]"),
                "artifacts": json.loads(row["artifacts"] or "[]"),
                "created": row["created"],
                "hits": row["hits"] + 1,
            }
    except sqlite3.Error:
        return None


def put(
    kb_id: str,
    question: str,
    answer: str,
    sources: list | None = None,
    artifacts: list | None = None,
    params: dict | None = None,
    model: str = "",
    user_id: str = "",
) -> None:
    if not CACHE_ENABLED or not str(answer or "").strip():
        return
    key = key_for(kb_id, question, params, model, user_id)

    client = _redis()
    if client is not None:
        try:
            client.setex(
                _redis_key(kb_id, key),
                CACHE_TTL,
                json.dumps(
                    {
                        "question": str(question)[:1000],
                        "answer": answer,
                        "sources": sources or [],
                        "artifacts": artifacts or [],
                        "model": model,
                        "created": time.time(),
                    },
                    ensure_ascii=False,
                ),
            )
            return
        except Exception:
            pass

    try:
        with _LOCK:
            conn = _connect()
            conn.execute(
                "INSERT OR REPLACE INTO qa_cache"
                " (k, kb_id, question, answer, sources, artifacts, model, created, hits)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (
                    key,
                    kb_id,
                    str(question)[:1000],
                    answer,
                    json.dumps(sources or [], ensure_ascii=False),
                    json.dumps(artifacts or [], ensure_ascii=False),
                    model,
                    time.time(),
                ),
            )
            conn.execute(
                "DELETE FROM qa_cache WHERE k IN ("
                "  SELECT k FROM qa_cache ORDER BY created DESC LIMIT -1 OFFSET ?)",
                (CACHE_MAX_ENTRIES,),
            )
            conn.commit()
    except sqlite3.Error:
        pass


def invalidate(kb_id: str) -> int:
    """知识库内容变了：整库缓存作废，返回清掉的条数。"""
    client = _redis()
    if client is not None:
        try:
            pattern = f"{REDIS_PREFIX}:qa:{kb_id}:*"
            keys = [key for key in client.scan_iter(match=pattern, count=500)]
            if keys:
                client.delete(*keys)
            return len(keys)
        except Exception:
            pass
    try:
        with _LOCK:
            conn = _connect()
            cursor = conn.execute("DELETE FROM qa_cache WHERE kb_id = ?", (kb_id,))
            conn.commit()
            return cursor.rowcount or 0
    except sqlite3.Error:
        return 0


def clear() -> int:
    client = _redis()
    if client is not None:
        try:
            keys = [key for key in client.scan_iter(match=f"{REDIS_PREFIX}:qa:*", count=500)]
            if keys:
                client.delete(*keys)
            return len(keys)
        except Exception:
            pass
    try:
        with _LOCK:
            conn = _connect()
            cursor = conn.execute("DELETE FROM qa_cache")
            conn.commit()
            return cursor.rowcount or 0
    except sqlite3.Error:
        return 0


def stats() -> dict:
    client = _redis()
    if client is not None:
        try:
            entries = sum(1 for _ in client.scan_iter(match=f"{REDIS_PREFIX}:qa:*", count=500))
            hits = int(client.get(_hits_key()) or 0)
            return {
                "enabled": CACHE_ENABLED,
                "backend": "redis",
                "entries": entries,
                "hits": hits,
                "ttl": CACHE_TTL,
                "hit_rate": round(hits / (hits + entries) * 100, 1)
                if hits + entries
                else 0.0,
                "db_mb": 0.0,
                "redis": _redis_state,
            }
        except Exception:
            pass
    try:
        with _LOCK:
            conn = _connect()
            row = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(hits),0) AS hits FROM qa_cache"
            ).fetchone()
            total = int(row["n"] or 0)
            hits = int(row["hits"] or 0)
            return {
                "enabled": CACHE_ENABLED,
                "backend": "sqlite",
                "entries": total,
                "hits": hits,
                "ttl": CACHE_TTL,
                # 命中率：命中数 / (命中 + 存量条目数)，只作趋势参考
                "hit_rate": round(hits / (hits + total) * 100, 1) if hits + total else 0.0,
                "db_mb": round(CACHE_DB.stat().st_size / 1024 / 1024, 2)
                if CACHE_DB.exists()
                else 0.0,
            }
    except sqlite3.Error:
        return {
            "enabled": CACHE_ENABLED,
            "backend": "sqlite",
            "entries": 0,
            "hits": 0,
            "hit_rate": 0.0,
        }
