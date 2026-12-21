"""限流：令牌桶，按 Key / 用户 / IP 三个维度各自计数。

单机部署用进程内字典就够；配了 `REDIS_URL`（多副本部署）会自动把
计数搬到 Redis：一个 Lua 脚本原子完成「补水 + 扣减」，多实例共享
同一个桶。Redis 连不上时静默回落进程内——限流是保护罩，
不能因为它把请求全打挂。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from src.config import RATE_LIMIT_BURST, RATE_LIMIT_ENABLED, RATE_LIMIT_RPM

_LOCK = threading.RLock()


@dataclass
class Bucket:
    capacity: float
    refill_per_sec: float
    tokens: float = field(default=0.0)
    updated: float = field(default_factory=time.monotonic)
    rejected: int = 0

    def take(self, amount: float = 1.0) -> bool:
        now = time.monotonic()
        elapsed = now - self.updated
        if elapsed > 0:
            self.tokens = min(self.capacity, self.tokens + elapsed * self.refill_per_sec)
            self.updated = now
        if self.tokens >= amount:
            self.tokens -= amount
            return True
        self.rejected += 1
        return False

    @property
    def retry_after(self) -> float:
        if self.refill_per_sec <= 0:
            return 1.0
        return max(0.2, round((1 - self.tokens) / self.refill_per_sec, 2))


_BUCKETS: dict[str, Bucket] = {}


class RateLimited(RuntimeError):
    def __init__(self, retry_after: float, scope: str) -> None:
        super().__init__(f"请求过于频繁（{scope}），请 {retry_after:.0f} 秒后再试。")
        self.retry_after = retry_after
        self.scope = scope


# ---------------------------- Redis 后端 ----------------------------

# 原子令牌桶：HMGET 旧值 → 按时间差补水 → 尝试扣一个 → 写回并续期。
_LUA_BUCKET = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local capacity = tonumber(ARGV[2])
local refill = tonumber(ARGV[3])
local data = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(data[1])
local ts = tonumber(data[2])
if tokens == nil then tokens = capacity end
if ts == nil then ts = now end
local elapsed = now - ts
if elapsed > 0 then
  tokens = math.min(capacity, tokens + elapsed * refill)
end
local allowed = 0
if tokens >= 1 then
  tokens = tokens - 1
  allowed = 1
end
redis.call('HMSET', key, 'tokens', tokens, 'ts', now)
redis.call('EXPIRE', key, 900)
return tostring(allowed) .. ' ' .. tostring(tokens)
"""

_redis_client = None
_redis_state = ""


def _redis():
    """惰性连接；连接失败记一次状态，之后走内存桶。"""
    global _redis_client, _redis_state
    if _redis_state == "off":
        return None
    if _redis_client is not None:
        return _redis_client
    from src.config import REDIS_URL

    if not REDIS_URL:
        _redis_state = "off"
        return None
    try:
        import redis

        _redis_client = redis.Redis.from_url(
            REDIS_URL, socket_timeout=1, socket_connect_timeout=1
        )
        _redis_client.ping()
        _redis_state = "redis"
    except Exception as exc:
        _redis_client = None
        _redis_state = f"fallback: {type(exc).__name__}"
    return _redis_client


def _redis_key(name: str) -> str:
    from src.config import REDIS_PREFIX

    return f"{REDIS_PREFIX}:rl:{name}"


def _redis_take(name: str, capacity: float, refill: float) -> bool | None:
    """Redis 扣一个令牌；None 表示 Redis 不可用，让调用方回落内存桶。"""
    client = _redis()
    if client is None:
        return None
    try:
        out = client.eval(_LUA_BUCKET, 1, _redis_key(name),
                          f"{time.time():.6f}", f"{capacity:.6f}", f"{refill:.6f}")
        allowed = str(out).split()[0] == "1"
        return allowed
    except Exception:
        return None


def _bucket(key: str, rpm: int | None = None, burst: int | None = None) -> Bucket:
    limit = int(rpm or RATE_LIMIT_RPM)
    if limit <= 0:
        limit = RATE_LIMIT_RPM
    capacity = float(max(int(burst or RATE_LIMIT_BURST), 1))
    name = f"{key}:{limit}:{int(capacity)}"
    bucket = _BUCKETS.get(name)
    if bucket is None:
        bucket = Bucket(
            capacity=capacity,
            refill_per_sec=limit / 60.0,
            tokens=capacity,
        )
        _BUCKETS[name] = bucket
    return bucket


def allow(
    key: str, rpm: int | None = None, scope: str = "", burst: int | None = None
) -> bool:
    """消耗一个令牌。未启用限流时永远放行。"""
    if not RATE_LIMIT_ENABLED or not key:
        return True
    limit = int(rpm or RATE_LIMIT_RPM)
    if limit <= 0:
        limit = RATE_LIMIT_RPM
    capacity = float(max(int(burst or RATE_LIMIT_BURST), 1))
    name = f"{key}:{limit}:{int(capacity)}"

    allowed = _redis_take(name, capacity, limit / 60.0)
    if allowed is None:
        # Redis 不可用：回落进程内令牌桶
        return _bucket(key, rpm, burst).take(1.0)
    if not allowed:
        # Redis 侧拒绝了：本地记一笔，方便 snapshot 看趋势
        bucket = _bucket(key, rpm, burst)
        bucket.rejected += 1
    return allowed


def check(
    key: str, rpm: int | None = None, scope: str = "", burst: int | None = None
) -> None:
    """不放行就抛 RateLimited，接口层据此回 429 + Retry-After。"""
    if not allow(key, rpm, scope, burst):
        raise RateLimited(_bucket(key, rpm, burst).retry_after, scope or key)


def snapshot() -> list[dict]:
    """当前各维度的余量与拒绝次数，管理面板用。"""
    rows = []
    for name, bucket in list(_BUCKETS.items()):
        key, _, rest = name.partition(":")
        limit = rest.split(":")[0]
        rows.append(
            {
                "key": key,
                "rpm": int(limit or 0),
                "tokens": round(bucket.tokens, 1),
                "capacity": bucket.capacity,
                "rejected": bucket.rejected,
            }
        )
    return sorted(rows, key=lambda r: r["rejected"], reverse=True)


def reset() -> None:
    global _redis_client, _redis_state
    with _LOCK:
        _BUCKETS.clear()
    if _redis_client is not None:
        try:
            keys = list(_redis_client.scan_iter(f"{_redis_key('*')}"))
            if keys:
                _redis_client.delete(*keys)
        except Exception:
            pass
    _redis_client = None
    _redis_state = ""


def stats() -> dict:
    return {
        "enabled": RATE_LIMIT_ENABLED,
        "rpm": RATE_LIMIT_RPM,
        "burst": RATE_LIMIT_BURST,
        "buckets": len(_BUCKETS),
        "rejected": sum(b.rejected for b in _BUCKETS.values()),
        "backend": _redis_state or "memory",
    }
