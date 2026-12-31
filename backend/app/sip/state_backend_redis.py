"""Redis-backed implementation of SipStateBackend.

FIX [2026-07-13]: 此文件此前缺失，导致 SIP_STATE_BACKEND=redis 时：
  1. get_sip_state_backend() 抛 ImportError 后降级为 local（单进程）
  2. 服务器上手装了不完整版本，缺少 cleanup_auth_failures 方法，
     导致 server._prune_loop 定期报错：
     'RedisSipStateBackend' object has no attribute 'cleanup_auth_failures'

本实现完整实现 SipStateBackend Protocol 的所有 11 个方法，支持多实例部署
（CLUSTER_ENABLED=True 时跨节点共享 SIP 状态）。

设计要点：
  - SSRC 等待/通知：用 Redis List + BLPOP 实现跨进程事件通知（单等待者模式）
  - INVITE 速率限制：用 Sorted Set + Lua 脚本实现原子滑动窗口
  - nonce/nc 防重放：用 Redis key + Lua 脚本实现原子比较-设置
  - 鉴权失败记录：用 Sorted Set + 全局索引限制来源 IP 数量，并通过 Lua 原子更新
  - 设备 Digest 锁定：用 Sorted Set + TTL 锁键 + 全局索引实现跨节点失败计数和锁定
  - 注册 call_id：用 Redis key + TTL 实现跨节点注册续约检测

容错策略（fail-open）：
  - Redis 不可用时，安全降级：速率限制放行、nonce 放行、SSRC 等待返回 False
  - 避免 Redis 故障导致 SIP 服务完全不可用
  - 所有异常被 catch 并 log warning，不向上抛出
"""

import asyncio
import math
import time
import uuid

from loguru import logger


# ---------------------------------------------------------------------------
# Lua 脚本（保证原子性）
# ---------------------------------------------------------------------------

# consume_invite_rate: 原子滑动窗口速率限制
# KEYS[1] = device_key, KEYS[2] = tenant_key
# ARGV[1] = now, ARGV[2] = window, ARGV[3] = per_device, ARGV[4] = per_tenant, ARGV[5] = member
_LUA_CONSUME_INVITE_RATE = """
local device_key = KEYS[1]
local tenant_key = KEYS[2]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local per_device = tonumber(ARGV[3])
local per_tenant = tonumber(ARGV[4])
local member = ARGV[5]
local cutoff = now - window
redis.call('ZREMRANGEBYSCORE', device_key, 0, cutoff)
redis.call('ZREMRANGEBYSCORE', tenant_key, 0, cutoff)
local device_count = redis.call('ZCARD', device_key)
local tenant_count = redis.call('ZCARD', tenant_key)
if device_count >= per_device then
    return {0, 'device_rate_limited (' .. device_count .. '/' .. per_device .. ' per ' .. window .. 's)'}
end
if tenant_count >= per_tenant then
    return {0, 'tenant_rate_limited (' .. tenant_count .. '/' .. per_tenant .. ' per ' .. window .. 's)'}
end
redis.call('ZADD', device_key, now, member)
redis.call('ZADD', tenant_key, now, member)
redis.call('EXPIRE', device_key, math.ceil(window * 2))
redis.call('EXPIRE', tenant_key, math.ceil(window * 2))
return {1, ''}
"""

# check_nonce_nc: 原子比较-设置 nonce/nc 防重放
# KEYS[1] = nonce_nc key
# ARGV[1] = new_nc, ARGV[2] = ttl
_LUA_CHECK_NONCE_NC = """
local key = KEYS[1]
local new_nc = tonumber(ARGV[1])
local ttl = tonumber(ARGV[2])
local old_val = redis.call('GET', key)
local old_nc = old_val and tonumber(old_val) or -1
if new_nc <= old_nc then
    return 0
end
redis.call('SET', key, ARGV[1], 'EX', ttl)
return 1
"""


# cleanup_auth_failures: prune expired entries and delete an empty key atomically.
# This must be one Lua operation so a concurrent record_auth_failure cannot be
# lost between ZCARD and DEL on another application instance.
_LUA_RECORD_AUTH_FAILURE = """
local failure_key = KEYS[1]
local index_key = KEYS[2]
local now = tonumber(ARGV[1])
local cutoff = tonumber(ARGV[2])
local key_ttl = tonumber(ARGV[3])
local max_size = math.max(1, tonumber(ARGV[4]) or 5000)
local member = ARGV[5]
local ip = ARGV[6]
local prefix = ARGV[7]

-- Remove IPs whose sliding failure window has expired.
local stale_ips = redis.call('ZRANGEBYSCORE', index_key, '-inf', cutoff)
for _, stale_ip in ipairs(stale_ips) do
    redis.call('DEL', prefix .. stale_ip)
end
redis.call('ZREMRANGEBYSCORE', index_key, '-inf', cutoff)

redis.call('ZADD', failure_key, now, member)
redis.call('ZREMRANGEBYSCORE', failure_key, '-inf', cutoff)
redis.call('EXPIRE', failure_key, key_ttl)
redis.call('ZADD', index_key, now, ip)
redis.call('EXPIRE', index_key, key_ttl)

-- Active source-IP windows are security state. Never evict them merely
-- to satisfy max_size: an attacker could otherwise flush another source's
-- counter by generating many distinct IP entries. max_size is a soft bound;
-- expired entries are pruned above and by periodic cleanup.
return redis.call('ZCARD', failure_key)
"""

_LUA_REFRESH_REGISTER_CALL_ID = """
local key = KEYS[1]
if redis.call('GET', key) ~= ARGV[1] then
    return 0
end
redis.call('EXPIRE', key, tonumber(ARGV[2]))
return 1
"""

_LUA_CLEAR_AUTH_FAILURE = """
redis.call('DEL', KEYS[1])
redis.call('ZREM', KEYS[2], ARGV[1])
return 1
"""

_LUA_CLEANUP_AUTH_FAILURE_INDEX = """
local index_key = KEYS[1]
local prefix = ARGV[1]
local cutoff = tonumber(ARGV[2])
local stale_ips = redis.call('ZRANGEBYSCORE', index_key, '-inf', cutoff)
local removed_records = 0
for _, ip in ipairs(stale_ips) do
    removed_records = removed_records + redis.call('ZCARD', prefix .. ip)
    redis.call('DEL', prefix .. ip)
end
redis.call('ZREMRANGEBYSCORE', index_key, '-inf', cutoff)
if redis.call('ZCARD', index_key) == 0 then
    redis.call('DEL', index_key)
end
return removed_records
"""

_LUA_CLEANUP_AUTH_FAILURE_KEY = """
local key = KEYS[1]
local index_key = KEYS[2]
local cutoff = tonumber(ARGV[1])
local ip = ARGV[2]
local prefix = ARGV[3]
local max_size = math.max(1, tonumber(ARGV[4]) or 5000)
local key_ttl = tonumber(ARGV[5])
local removed = redis.call('ZREMRANGEBYSCORE', key, '-inf', cutoff)
local latest = redis.call('ZREVRANGE', key, 0, 0, 'WITHSCORES')
if #latest == 0 then
    redis.call('DEL', key)
    redis.call('ZREM', index_key, ip)
else
    -- Backfill the index for keys created before the bounded index was deployed.
    redis.call('ZADD', index_key, latest[2], ip)
    redis.call('EXPIRE', index_key, key_ttl)
    -- Backfilled active windows are security state; retain them above the soft cap.
end
return removed
"""

_LUA_RECORD_DEVICE_AUTH_FAILURE = """
local failure_key = KEYS[1]
local lock_key = KEYS[2]
local index_key = KEYS[3]
local now = tonumber(ARGV[1])
local cutoff = tonumber(ARGV[2])
local failure_ttl = tonumber(ARGV[3])
local index_ttl = tonumber(ARGV[4])
local max_size = math.max(1, tonumber(ARGV[5]) or 50000)
local member = ARGV[6]
local gb_id = ARGV[7]
local failure_prefix = ARGV[8]
local lock_prefix = ARGV[9]
local max_attempts = tonumber(ARGV[10])
local lock_duration = tonumber(ARGV[11])

if redis.call('EXISTS', lock_key) == 1 then
    return max_attempts
end

local stale_ids = redis.call('ZRANGEBYSCORE', index_key, '-inf', cutoff)
for _, stale_id in ipairs(stale_ids) do
    redis.call('DEL', failure_prefix .. stale_id)
    local stale_lock_key = lock_prefix .. stale_id
    if redis.call('EXISTS', stale_lock_key) == 1 then
        -- Legacy or stale index scores must not invalidate a still-live lock.
        local ttl = redis.call('TTL', stale_lock_key)
        if ttl < 1 then
            ttl = math.max(1, tonumber(index_ttl) or 1)
        end
        redis.call('ZADD', index_key, now + ttl, stale_id)
    else
        redis.call('ZREM', index_key, stale_id)
    end
end

redis.call('ZADD', failure_key, now, member)
redis.call('ZREMRANGEBYSCORE', failure_key, '-inf', cutoff)
redis.call('EXPIRE', failure_key, failure_ttl)
local count = redis.call('ZCARD', failure_key)
local index_score = now
if count >= max_attempts then
    redis.call('SET', lock_key, '1', 'EX', lock_duration)
    redis.call('DEL', failure_key)
    -- Keep locked devices in the bounded index until their lock expires.
    index_score = now + lock_duration
end
redis.call('ZADD', index_key, index_score, gb_id)
redis.call('EXPIRE', index_key, index_ttl)

local tracked = redis.call('ZCARD', index_key)
if tracked > max_size then
    local candidates = redis.call('ZRANGE', index_key, 0, tracked - 1)
    for _, old_id in ipairs(candidates) do
        if old_id ~= gb_id and tracked > max_size then
            local old_lock_key = lock_prefix .. old_id
            -- Active lock keys are security state, never capacity-eviction candidates.
            -- If all entries are locked, temporarily allow the index to exceed max_size.
            if redis.call('EXISTS', old_lock_key) == 0 then
                redis.call('DEL', failure_prefix .. old_id)
                redis.call('ZREM', index_key, old_id)
                tracked = tracked - 1
            end
        end
    end
end
return count
"""

_LUA_CHECK_DEVICE_AUTH_LOCK = """
return redis.call('EXISTS', KEYS[1])
"""

_LUA_CLEAR_DEVICE_AUTH_FAILURES = """
-- A request that passed the lock check before a concurrent failure must not
-- erase a lock established by that failure while digest verification ran.
if redis.call('EXISTS', KEYS[2]) == 1 then
    return 0
end
redis.call('DEL', KEYS[1])
redis.call('ZREM', KEYS[3], ARGV[1])
return 1
"""

_LUA_CLEANUP_DEVICE_AUTH_INDEX = """
local index_key = KEYS[1]
local failure_prefix = ARGV[1]
local lock_prefix = ARGV[2]
local cutoff = tonumber(ARGV[3])
local now = tonumber(ARGV[4])
local fallback_ttl = math.max(1, tonumber(ARGV[5]) or 1)
local stale_ids = redis.call('ZRANGEBYSCORE', index_key, '-inf', cutoff)
local removed = 0
for _, gb_id in ipairs(stale_ids) do
    redis.call('DEL', failure_prefix .. gb_id)
    local lock_key = lock_prefix .. gb_id
    if redis.call('EXISTS', lock_key) == 1 then
        -- The index can become stale independently of the lock key. Preserve
        -- active security state and move its index score beyond lock expiry.
        local ttl = redis.call('TTL', lock_key)
        if ttl < 1 then
            ttl = fallback_ttl
        end
        redis.call('ZADD', index_key, now + ttl, gb_id)
    else
        removed = removed + redis.call('ZREM', index_key, gb_id)
    end
end
if redis.call('ZCARD', index_key) == 0 then
    redis.call('DEL', index_key)
end
return removed
"""


class RedisSipStateBackend:
    """Redis-backed SipStateBackend for multi-instance deployments.

    所有 SIP 状态（SSRC 等待、速率限制、nonce/nc、鉴权失败、注册续约）
    存储在 Redis 中，支持多节点共享。适用于 CLUSTER_ENABLED=True 场景。
    """

    def __init__(self):
        from app.core.config import settings

        # 配置项（与 LocalSipStateBackend 保持一致）
        try:
            self._nonce_nc_ttl = settings.SIP_NONCE_NC_TTL_SECONDS
        except Exception:
            self._nonce_nc_ttl = 300
        self._auth_failure_ttl = 300
        try:
            self._auth_failure_max_size = max(1, int(settings.SIP_AUTH_FAILURE_MAX_SIZE))
        except Exception:
            self._auth_failure_max_size = 5000
        try:
            self._device_auth_window = max(1, int(settings.SIP_DIGEST_FAIL_WINDOW_SECONDS))
            self._device_auth_max_attempts = max(1, int(settings.SIP_DIGEST_FAIL_MAX_ATTEMPTS))
            self._device_auth_lock_duration = max(1, int(settings.SIP_DIGEST_FAIL_LOCK_DURATION))
            self._device_auth_max_size = max(1, int(settings.SIP_DIGEST_FAIL_TRACKER_MAX_SIZE))
        except Exception:
            self._device_auth_window = 300
            self._device_auth_max_attempts = 10
            self._device_auth_lock_duration = 300
            self._device_auth_max_size = 50000
        self._device_auth_index_ttl = max(self._device_auth_window * 2, self._device_auth_lock_duration * 2)
        self._ssrc_wait_ttl = 60
        self._ssrc_notify_ttl = 10
        self._register_call_id_ttl = 3660

        # Key 前缀
        self._prefix = "pygbsentry:sip"
        self._ssrc_wait_prefix = f"{self._prefix}:ssrc_wait:"
        self._ssrc_notify_prefix = f"{self._prefix}:ssrc_notify:"
        self._invite_rate_prefix = f"{self._prefix}:invite_rate:"
        self._nonce_nc_prefix = f"{self._prefix}:nonce_nc:"
        self._auth_failure_prefix = f"{self._prefix}:auth_failure:"
        self._auth_failure_index_key = f"{self._prefix}:auth_failure_index"
        self._device_auth_failure_prefix = f"{self._prefix}:device_auth_failure:"
        self._device_auth_lock_prefix = f"{self._prefix}:device_auth_lock:"
        self._device_auth_index_key = f"{self._prefix}:device_auth_index"
        self._register_call_id_prefix = f"{self._prefix}:register_call_id:"

    def _get_client(self):
        """获取当前 Redis 客户端（每次调用获取最新引用，避免初始化时序问题）。"""
        try:
            from app.core.redis import redis_client

            return redis_client
        except ImportError:
            return None

    # -------------------------------------------------------------------
    # SSRC 等待/通知（跨进程事件通知，单等待者模式）
    # -------------------------------------------------------------------

    async def register_ssrc_waiter(self, ssrc: str) -> None:
        """标记 SSRC 等待者存在。"""
        key = str(ssrc or "").strip()
        if not key:
            return
        client = self._get_client()
        if not client:
            return
        try:
            await client.set(f"{self._ssrc_wait_prefix}{key}", "1", ex=self._ssrc_wait_ttl)
        except Exception as e:
            logger.warning(f"RedisSipStateBackend.register_ssrc_waiter error: {e}")

    async def wait_ssrc_stream(self, ssrc: str, timeout: float = 8.0) -> bool:
        """阻塞等待 SSRC 流就绪通知。

        用 BLPOP 实现：notify 端 LPUSH 消息，wait 端 BLPOP 消费。
        超时返回 False，收到消息返回 True。

        FIX [2026-09-01 P0]: 单次 BLPOP 的阻塞秒数若超过 redis 客户端的
        socket_timeout（默认 3s，见 app/core/redis.py），redis-py 会在
        3s 时抛出 "Timeout reading from ..." 异常，导致等待必然失败、
        GB28181 点播永远走轮询兜底并误判 UDP 失败。改为 ≤1s 的分片
        BLPOP 轮询，总时长仍由 timeout 控制。
        """
        key = str(ssrc or "").strip()
        if not key:
            return False
        client = self._get_client()
        if not client:
            return False
        notify_key = f"{self._ssrc_notify_prefix}{key}"
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, float(timeout))
        try:
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return False
                # 分片 ≤1s，保证单次阻塞读小于 redis socket_timeout（≥3s）
                blpop_timeout = max(1, min(1, int(math.ceil(remaining))))
                try:
                    result = await client.blpop(notify_key, timeout=blpop_timeout)
                except asyncio.TimeoutError:
                    result = None
                if result is not None:
                    return True
        except Exception as e:
            logger.warning(f"RedisSipStateBackend.wait_ssrc_stream error: {e}")
            return False

    async def notify_ssrc_registered(self, ssrc: str) -> None:
        """通知 SSRC 流已就绪。LPUSH 消息到通知 list。"""
        key = str(ssrc or "").strip()
        if not key:
            return
        client = self._get_client()
        if not client:
            return
        notify_key = f"{self._ssrc_notify_prefix}{key}"
        try:
            pipe = client.pipeline()
            pipe.lpush(notify_key, "1")
            pipe.expire(notify_key, self._ssrc_notify_ttl)
            await pipe.execute()
        except Exception as e:
            logger.warning(f"RedisSipStateBackend.notify_ssrc_registered error: {e}")

    async def unregister_ssrc_waiter(self, ssrc: str) -> None:
        """清理 SSRC 等待/通知 key。"""
        key = str(ssrc or "").strip()
        if not key:
            return
        client = self._get_client()
        if not client:
            return
        try:
            await client.delete(
                f"{self._ssrc_wait_prefix}{key}",
                f"{self._ssrc_notify_prefix}{key}",
            )
        except Exception as e:
            logger.warning(f"RedisSipStateBackend.unregister_ssrc_waiter error: {e}")

    # -------------------------------------------------------------------
    # INVITE 速率限制（原子滑动窗口）
    # -------------------------------------------------------------------

    async def consume_invite_rate(
        self, tenant_id: str, device_id: str, window: float = 10.0, per_device: int = 30, per_tenant: int = 300
    ) -> tuple[bool, str]:
        """消耗一次 INVITE 配额，基于滑动窗口速率限制。

        用 Lua 脚本保证 ZREMRANGEBYSCORE + ZCARD + ZADD 的原子性。
        fail-open: Redis 不可用时放行（避免阻塞 SIP 服务）。
        """
        t_id = str(tenant_id or "").strip()
        d_id = str(device_id or "").strip()
        if not t_id or not d_id:
            return True, ""
        client = self._get_client()
        if not client:
            # fail-open: Redis 不可用时放行
            return True, ""
        device_key = f"{self._invite_rate_prefix}{t_id}:{d_id}"
        tenant_key = f"{self._invite_rate_prefix}{t_id}:__tenant__"
        now = time.time()
        member = f"{now}:{uuid.uuid4().hex[:8]}"
        try:
            result = await client.eval(
                _LUA_CONSUME_INVITE_RATE,
                2,
                device_key,
                tenant_key,
                str(now),
                str(window),
                str(per_device),
                str(per_tenant),
                member,
            )
            if result and len(result) >= 2:
                allowed = bool(result[0])
                reason = str(result[1]) if result[1] else ""
                return allowed, reason
            return True, ""
        except Exception as e:
            logger.warning(f"RedisSipStateBackend.consume_invite_rate error: {e}")
            # fail-open
            return True, ""

    # -------------------------------------------------------------------
    # nonce/nc 防重放（原子比较-设置）
    # -------------------------------------------------------------------

    async def check_nonce_nc(self, user: str, nonce: str, nc: int) -> bool:
        """检查 nonce/nc 是否有效（递增），并记录新 nc。

        用 Lua 脚本保证 GET + 比较比较 + SET 的原子性。
        fail-open: Redis 不可用时放行（避免阻塞 SIP 注册）。
        """
        u = str(user or "").strip()
        n = str(nonce or "").strip()
        if not u or not n:
            return True
        try:
            nc_int = int(nc)
        except (TypeError, ValueError):
            return True
        client = self._get_client()
        if not client:
            return True
        key = f"{self._nonce_nc_prefix}{u}:{n}"
        try:
            result = await client.eval(
                _LUA_CHECK_NONCE_NC,
                1,
                key,
                str(nc_int),
                str(self._nonce_nc_ttl),
            )
            return bool(result)
        except Exception as e:
            logger.warning(f"RedisSipStateBackend.check_nonce_nc error: {e}")
            # fail-open
            return True

    # -------------------------------------------------------------------
    # 鉴权失败记录（Sorted Set + TTL）
    # -------------------------------------------------------------------

    async def record_auth_failure(self, ip: str) -> int:
        """记录一次鉴权失败，返回该 IP 在 TTL 窗口内的失败次数。"""
        key_ip = str(ip or "").strip()
        if not key_ip:
            return 0
        client = self._get_client()
        if not client:
            raise RuntimeError("Redis is unavailable while recording source-IP auth failure")
        key = f"{self._auth_failure_prefix}{key_ip}"
        now = time.time()
        member = f"{now}:{uuid.uuid4().hex[:8]}"
        try:
            return int(
                await client.eval(
                    _LUA_RECORD_AUTH_FAILURE,
                    2,
                    key,
                    self._auth_failure_index_key,
                    str(now),
                    str(now - self._auth_failure_ttl),
                    str(self._auth_failure_ttl * 2),
                    str(self._auth_failure_max_size),
                    member,
                    key_ip,
                    self._auth_failure_prefix,
                )
                or 0
            )
        except Exception as e:
            logger.warning(f"RedisSipStateBackend.record_auth_failure error: {e}")
            raise RuntimeError("Redis source-IP auth failure tracking is unavailable") from e

    async def clear_auth_failure(self, ip: str) -> None:
        """清除指定 IP 的鉴权失败记录。"""
        key_ip = str(ip or "").strip()
        if not key_ip:
            return
        client = self._get_client()
        if not client:
            return
        try:
            await client.eval(
                _LUA_CLEAR_AUTH_FAILURE,
                2,
                f"{self._auth_failure_prefix}{key_ip}",
                self._auth_failure_index_key,
                key_ip,
            )
        except Exception as e:
            logger.warning(f"RedisSipStateBackend.clear_auth_failure error: {e}")

    async def cleanup_auth_failures(self) -> int:
        """定期清理过期的鉴权失败记录。

        遍历所有 auth_failure key，用 ZREMRANGEBYSCORE 清理过期 score，
        删除空 key。返回被清理的记录总数。

        注意：record_auth_failure 已在写入时清理该 IP 的过期记录并设置 TTL，
        此方法主要清理"孤立" key（有 key 但长时间未被 record_auth_failure 触及）。
        """
        client = self._get_client()
        if not client:
            return 0
        now = time.time()
        cutoff = now - self._auth_failure_ttl
        cleaned = 0
        try:
            # Prune the global IP index first so idle source addresses cannot
            # accumulate even when their per-IP sorted-set keys have expired.
            removed_from_index = await client.eval(
                _LUA_CLEANUP_AUTH_FAILURE_INDEX,
                1,
                self._auth_failure_index_key,
                self._auth_failure_prefix,
                str(cutoff),
            )
            cleaned += int(removed_from_index or 0)
            removed_devices = await client.eval(
                _LUA_CLEANUP_DEVICE_AUTH_INDEX,
                1,
                self._device_auth_index_key,
                self._device_auth_failure_prefix,
                self._device_auth_lock_prefix,
                str(time.time() - self._device_auth_window),
                str(time.time()),
                str(self._device_auth_index_ttl),
            )
            cleaned += int(removed_devices or 0)
            async for key in client.scan_iter(match=f"{self._auth_failure_prefix}*", count=200):
                try:
                    key_text = key.decode() if isinstance(key, bytes) else str(key)
                    ip_key = key_text[len(self._auth_failure_prefix) :]
                    # Atomic with record_auth_failure writes across all app instances.
                    removed = await client.eval(
                        _LUA_CLEANUP_AUTH_FAILURE_KEY,
                        2,
                        key,
                        self._auth_failure_index_key,
                        str(cutoff),
                        ip_key,
                        self._auth_failure_prefix,
                        str(self._auth_failure_max_size),
                        str(self._auth_failure_ttl * 2),
                    )
                    cleaned += int(removed or 0)
                except Exception as e:
                    logger.debug(f"cleanup_auth_failures: key {key} skipped: {e}")
                    continue
        except Exception as e:
            logger.warning(f"RedisSipStateBackend.cleanup_auth_failures error: {e}")
        return cleaned

    # -------------------------------------------------------------------
    # 注册续约检测（跨节点共享 call_id）
    # -------------------------------------------------------------------

    async def record_device_auth_failure(self, gb_id: str) -> int:
        """Atomically record a known device digest failure and establish its lock."""
        key_id = str(gb_id or "").strip()
        if not key_id:
            return 0
        client = self._get_client()
        if not client:
            raise RuntimeError("Redis is unavailable while recording SIP device authentication failure")
        now = time.time()
        failure_key = f"{self._device_auth_failure_prefix}{key_id}"
        lock_key = f"{self._device_auth_lock_prefix}{key_id}"
        member = f"{now}:{uuid.uuid4().hex}"
        try:
            return int(
                await client.eval(
                    _LUA_RECORD_DEVICE_AUTH_FAILURE,
                    3,
                    failure_key,
                    lock_key,
                    self._device_auth_index_key,
                    str(now),
                    str(now - self._device_auth_window),
                    str(self._device_auth_window * 2),
                    str(self._device_auth_index_ttl),
                    str(self._device_auth_max_size),
                    member,
                    key_id,
                    self._device_auth_failure_prefix,
                    self._device_auth_lock_prefix,
                    str(self._device_auth_max_attempts),
                    str(self._device_auth_lock_duration),
                )
                or 0
            )
        except Exception as e:
            logger.warning(f"RedisSipStateBackend.record_device_auth_failure error: {e}")
            raise RuntimeError("Redis device authentication failure tracking is unavailable") from e

    async def is_device_auth_locked(self, gb_id: str) -> bool:
        key_id = str(gb_id or "").strip()
        if not key_id:
            return False
        client = self._get_client()
        if not client:
            raise RuntimeError("Redis is unavailable while checking SIP device authentication lock")
        try:
            return bool(
                await client.eval(
                    _LUA_CHECK_DEVICE_AUTH_LOCK,
                    1,
                    f"{self._device_auth_lock_prefix}{key_id}",
                )
            )
        except Exception as e:
            logger.warning(f"RedisSipStateBackend.is_device_auth_locked error: {e}")
            raise RuntimeError("Redis device authentication lock check is unavailable") from e

    async def clear_device_auth_failures(self, gb_id: str) -> None:
        key_id = str(gb_id or "").strip()
        if not key_id:
            return
        client = self._get_client()
        if not client:
            raise RuntimeError("Redis is unavailable while clearing SIP device authentication failures")
        try:
            await client.eval(
                _LUA_CLEAR_DEVICE_AUTH_FAILURES,
                3,
                f"{self._device_auth_failure_prefix}{key_id}",
                f"{self._device_auth_lock_prefix}{key_id}",
                self._device_auth_index_key,
                key_id,
            )
        except Exception as e:
            logger.warning(f"RedisSipStateBackend.clear_device_auth_failures error: {e}")
            raise RuntimeError("Redis device authentication failure cleanup is unavailable") from e

    async def check_register_renewal(self, gb_id: str, call_id: str) -> bool:
        """检查是否为注册续约（同一 gb_id 的 call_id 未变）。

        fail-closed: Redis 不可用时返回 False（强制重新注册，更安全）。
        """
        g = str(gb_id or "").strip()
        c = str(call_id or "").strip()
        if not g or not c:
            return False
        client = self._get_client()
        if not client:
            return False
        try:
            existing = await client.get(f"{self._register_call_id_prefix}{g}")
            return existing == c
        except Exception as e:
            logger.warning(f"RedisSipStateBackend.check_register_renewal error: {e}")
            return False

    async def refresh_register_call_id(self, gb_id: str, call_id: str, ttl: int = 3660) -> bool:
        """Atomically refresh TTL only if the current Call-ID still matches."""
        g = str(gb_id or "").strip()
        cid = str(call_id or "").strip()
        if not g or not cid:
            return False
        client = self._get_client()
        if not client:
            return False
        try:
            effective_ttl = int(ttl) if ttl and int(ttl) > 0 else self._register_call_id_ttl
            result = await client.eval(
                _LUA_REFRESH_REGISTER_CALL_ID,
                1,
                f"{self._register_call_id_prefix}{g}",
                cid,
                effective_ttl,
            )
            return bool(result)
        except Exception as e:
            logger.warning(f"RedisSipStateBackend.refresh_register_call_id error: {e}")
            return False

    async def clear_register_call_id(self, gb_id: str) -> None:
        """Clear renewal identity after a device deregisters."""
        g = str(gb_id or "").strip()
        if not g:
            return
        client = self._get_client()
        if not client:
            raise RuntimeError("Redis is unavailable while clearing REGISTER identity")
        try:
            await client.delete(f"{self._register_call_id_prefix}{g}")
        except Exception as e:
            logger.warning(f"RedisSipStateBackend.clear_register_call_id error: {e}")
            raise RuntimeError("Redis REGISTER identity cleanup is unavailable") from e

    async def record_register_call_id(self, gb_id: str, call_id: str, ttl: int = 3660) -> None:
        """记录注册 call_id，用于续约检测。"""
        g = str(gb_id or "").strip()
        c = str(call_id or "").strip()
        if not g or not c:
            return
        client = self._get_client()
        if not client:
            return
        try:
            effective_ttl = int(ttl) if ttl and ttl > 0 else self._register_call_id_ttl
            await client.set(
                f"{self._register_call_id_prefix}{g}",
                c,
                ex=effective_ttl,
            )
        except Exception as e:
            logger.warning(f"RedisSipStateBackend.record_register_call_id error: {e}")
