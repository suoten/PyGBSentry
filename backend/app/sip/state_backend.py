import asyncio
import threading
import time
from loguru import logger
from typing import Protocol, runtime_checkable


@runtime_checkable
class SipStateBackend(Protocol):
    async def register_ssrc_waiter(self, ssrc: str) -> None: ...
    async def wait_ssrc_stream(self, ssrc: str, timeout: float) -> bool: ...
    async def notify_ssrc_registered(self, ssrc: str) -> None: ...
    async def unregister_ssrc_waiter(self, ssrc: str) -> None: ...
    async def consume_invite_rate(self, tenant_id: str, device_id: str, window: float, per_device: int, per_tenant: int) -> tuple[bool, str]: ...
    async def check_nonce_nc(self, user: str, nonce: str, nc: int) -> bool: ...
    async def record_auth_failure(self, ip: str) -> int: ...
    async def clear_auth_failure(self, ip: str) -> None: ...
    async def record_device_auth_failure(self, gb_id: str) -> int: ...
    async def is_device_auth_locked(self, gb_id: str) -> bool: ...
    async def clear_device_auth_failures(self, gb_id: str) -> None: ...
    async def cleanup_auth_failures(self) -> int: ...
    async def check_register_renewal(self, gb_id: str, call_id: str) -> bool: ...
    async def record_register_call_id(self, gb_id: str, call_id: str, ttl: int = 3660) -> None: ...
    async def clear_register_call_id(self, gb_id: str) -> None: ...
    async def refresh_register_call_id(self, gb_id: str, call_id: str, ttl: int = 3660) -> bool: ...


class LocalSipStateBackend:
    def __init__(self):
        # P2-6: 硬编码上限配置化 — 通过 settings 覆盖默认值
        try:
            from app.core.config import settings

            _ssrc_waiters_max = settings.SIP_SSRC_WAITERS_MAX_SIZE
            _nonce_nc_max = settings.SIP_NONCE_NC_MAX_SIZE
            _nonce_nc_ttl = settings.SIP_NONCE_NC_TTL_SECONDS
            _auth_failure_max = settings.SIP_AUTH_FAILURE_MAX_SIZE
        except Exception:
            _ssrc_waiters_max = 5000
            _nonce_nc_max = 10000
            _nonce_nc_ttl = 300
            _auth_failure_max = 5000

        self._ssrc_waiters: dict[str, asyncio.Event] = {}
        self._ssrc_waiters_lock = asyncio.Lock()
        self._ssrc_waiters_max_size = _ssrc_waiters_max
        self._invite_rate_buckets: dict[str, list[float]] = {}
        self._invite_rate_lock = asyncio.Lock()
        self._nonce_nc_tracker: dict[tuple[str, str], tuple[int, float]] = {}
        self._nonce_nc_max_size = _nonce_nc_max
        self._nonce_nc_ttl = _nonce_nc_ttl
        # P1-fix [2026-07-17]: _nonce_nc_tracker 读写需要原子性，否则并发请求可能同时通过重放检查
        # 原问题：两个并发请求同时读到旧 nc，都通过检查，都写入新 nc，导致 nonce 重放攻击绕过防御
        self._nonce_nc_lock = asyncio.Lock()
        self._auth_failure_tracker: dict[str, list[float]] = {}
        # FIX-LEAK: 使用 asyncio.Lock 保护 _auth_failure_tracker 并发访问，消除竞态条件
        self._auth_failure_lock = asyncio.Lock()
        self._auth_failure_ttl = 300
        self._auth_failure_max_size = _auth_failure_max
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
        self._device_auth_failures: dict[str, list[float]] = {}
        self._device_auth_locked: dict[str, float] = {}
        self._device_auth_lock = asyncio.Lock()
        self._register_call_ids: dict[str, str] = {}
        self._register_call_ids_ts: dict[str, float] = {}  # 记录call_id写入时间戳，支持TTL过期
        # P2-fix [2026-07-17]: _register_call_ids 双字典操作需要原子性，避免并发竞态
        self._register_call_ids_lock = asyncio.Lock()

    async def register_ssrc_waiter(self, ssrc: str) -> None:
        key = str(ssrc or "").strip()
        if not key:
            return
        async with self._ssrc_waiters_lock:
            if key not in self._ssrc_waiters:
                if len(self._ssrc_waiters) >= self._ssrc_waiters_max_size:
                    stale_keys = list(self._ssrc_waiters.keys())[: self._ssrc_waiters_max_size // 10]
                    for k in stale_keys:
                        self._ssrc_waiters.pop(k, None)
                self._ssrc_waiters[key] = asyncio.Event()

    async def wait_ssrc_stream(self, ssrc: str, timeout: float = 8.0) -> bool:
        key = str(ssrc or "").strip()
        if not key:
            return False
        async with self._ssrc_waiters_lock:
            event = self._ssrc_waiters.get(key)
        if event is None:
            return False
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False

    async def notify_ssrc_registered(self, ssrc: str) -> None:
        key = str(ssrc or "").strip()
        if not key:
            return
        async with self._ssrc_waiters_lock:
            event = self._ssrc_waiters.get(key)
        if event and not event.is_set():
            event.set()

    async def unregister_ssrc_waiter(self, ssrc: str) -> None:
        key = str(ssrc or "").strip()
        if not key:
            return
        async with self._ssrc_waiters_lock:
            self._ssrc_waiters.pop(key, None)

    async def consume_invite_rate(
        self, tenant_id: str, device_id: str, window: float = 10.0, per_device: int = 30, per_tenant: int = 300
    ) -> tuple[bool, str]:
        now = time.time()
        device_key = f"{tenant_id}:{device_id}"
        tenant_key = f"{tenant_id}:__tenant__"
        async with self._invite_rate_lock:
            # 全局过期清理，防止 _invite_rate_buckets 字典无限增长
            if len(self._invite_rate_buckets) > 10000:
                expired_keys = [k for k, bucket in self._invite_rate_buckets.items() if not bucket or all(now - t >= window for t in bucket)]
                for k in expired_keys:
                    self._invite_rate_buckets.pop(k, None)
            for key in (device_key, tenant_key):
                bucket = self._invite_rate_buckets.get(key, [])
                filtered = [t for t in bucket if now - t < window]
                if filtered:
                    self._invite_rate_buckets[key] = filtered
                else:
                    self._invite_rate_buckets.pop(key, None)
            device_count = len(self._invite_rate_buckets.get(device_key, []))
            tenant_count = len(self._invite_rate_buckets.get(tenant_key, []))
            if device_count >= per_device:
                return False, f"device_rate_limited ({device_count}/{per_device} per {window}s)"
            if tenant_count >= per_tenant:
                return False, f"tenant_rate_limited ({tenant_count}/{per_tenant} per {window}s)"
            self._invite_rate_buckets.setdefault(device_key, []).append(now)
            self._invite_rate_buckets.setdefault(tenant_key, []).append(now)
            return True, ""

    async def check_nonce_nc(self, user: str, nonce: str, nc: int) -> bool:
        # P1-fix [2026-07-17]: 加锁保护 _nonce_nc_tracker 读写，消除 nonce 重放竞态
        # 原问题：两个并发请求可能同时读到旧 nc，都通过检查，都写入新 nc
        key = (str(user or ""), str(nonce or ""))
        now = time.time()
        cutoff = now - self._nonce_nc_ttl
        async with self._nonce_nc_lock:
            self._nonce_nc_tracker = {k: v for k, v in self._nonce_nc_tracker.items() if v[1] > cutoff}
            last_nc_ts = self._nonce_nc_tracker.get(key)
            last_nc = last_nc_ts[0] if last_nc_ts else -1
            if nc <= last_nc:
                return False
            self._nonce_nc_tracker[key] = (nc, now)
            # Size-based cleanup as fallback
            if len(self._nonce_nc_tracker) > self._nonce_nc_max_size:
                sorted_items = sorted(self._nonce_nc_tracker.items(), key=lambda x: x[1][1])
                over = len(self._nonce_nc_tracker) - self._nonce_nc_max_size + 100
                for i in range(min(over, len(sorted_items))):
                    self._nonce_nc_tracker.pop(sorted_items[i][0], None)
            return True

    async def record_auth_failure(self, ip: str) -> int:
        # FIX-LEAK: 所有 _auth_failure_tracker 读写操作在 _auth_failure_lock 保护下完成，
        # 消除并发场景下 list[float] 追加/过滤/弹出导致的竞态条件
        now = time.time()
        key = str(ip or "")
        async with self._auth_failure_lock:
            if key not in self._auth_failure_tracker:
                self._auth_failure_tracker[key] = []
            self._auth_failure_tracker[key] = [t for t in self._auth_failure_tracker[key] if now - t < self._auth_failure_ttl]
            self._auth_failure_tracker[key].append(now)
            # Active source-IP windows are security state and must not be evicted
            # under cardinality pressure: doing so lets distributed sources flush
            # another attacker's counter before its five-minute window expires.
            # The configured maximum is therefore a soft bound; expired entries
            # are reclaimed by this write path and cleanup_auth_failures().
            return len(self._auth_failure_tracker[key])

    async def clear_auth_failure(self, ip: str) -> None:
        # FIX-LEAK: 加锁保护，避免与 record_auth_failure 并发写入竞态
        async with self._auth_failure_lock:
            self._auth_failure_tracker.pop(str(ip or ""), None)

    async def cleanup_auth_failures(self) -> int:
        """Remove expired source-IP and device-auth failure state without clearing active locks."""
        cleaned = 0
        now = time.time()
        async with self._auth_failure_lock:
            expired_keys: list[str] = []
            for ip_key, timestamps in self._auth_failure_tracker.items():
                fresh = [stamp for stamp in timestamps if now - stamp < self._auth_failure_ttl]
                if fresh:
                    self._auth_failure_tracker[ip_key] = fresh
                else:
                    expired_keys.append(ip_key)
            for key in expired_keys:
                self._auth_failure_tracker.pop(key, None)
            cleaned += len(expired_keys)

        # Device lock timestamps use monotonic time, independently of wall-clock
        # source-IP failure timestamps. Never expire an active lock here.
        device_now = time.monotonic()
        async with self._device_auth_lock:
            for device_id, locked_until in list(self._device_auth_locked.items()):
                if device_now >= locked_until:
                    self._device_auth_locked.pop(device_id, None)
                    self._device_auth_failures.pop(device_id, None)
                    cleaned += 1

            for device_id, timestamps in list(self._device_auth_failures.items()):
                if device_id in self._device_auth_locked:
                    continue
                fresh = [stamp for stamp in timestamps if device_now - stamp < self._device_auth_window]
                if fresh:
                    self._device_auth_failures[device_id] = fresh
                else:
                    self._device_auth_failures.pop(device_id, None)
                    cleaned += 1
        return cleaned

    async def record_device_auth_failure(self, gb_id: str) -> int:
        """Record a known device's digest failure and apply its sliding-window lockout."""
        key = str(gb_id or "").strip()
        if not key:
            return 0
        now = time.monotonic()
        async with self._device_auth_lock:
            locked_until = self._device_auth_locked.get(key)
            if locked_until is not None:
                if now < locked_until:
                    return self._device_auth_max_attempts
                # Clear the old window when a lock expires so the next failure
                # does not immediately lock the device again.
                self._device_auth_locked.pop(key, None)
                self._device_auth_failures.pop(key, None)

            failures = [stamp for stamp in self._device_auth_failures.get(key, []) if now - stamp < self._device_auth_window]
            failures.append(now)
            self._device_auth_failures[key] = failures
            if len(failures) >= self._device_auth_max_attempts:
                self._device_auth_locked[key] = now + self._device_auth_lock_duration
                # Match Redis semantics: the active lock is the security state;
                # the rolling failure window is no longer needed while locked.
                self._device_auth_failures.pop(key, None)

            if len(self._device_auth_failures) > self._device_auth_max_size:
                # Never evict an active lock: doing so would turn capacity pressure
                # into an authentication bypass. If every candidate is locked, the
                # tracker may temporarily exceed its soft limit.
                candidates = sorted(
                    (
                        (device_id, stamps[0] if stamps else now)
                        for device_id, stamps in self._device_auth_failures.items()
                        if device_id != key and self._device_auth_locked.get(device_id, 0) <= now
                    ),
                    key=lambda item: item[1],
                )
                excess = len(self._device_auth_failures) - self._device_auth_max_size
                for device_id, _ in candidates[:excess]:
                    self._device_auth_failures.pop(device_id, None)
                    self._device_auth_locked.pop(device_id, None)
            return len(failures)

    async def is_device_auth_locked(self, gb_id: str) -> bool:
        key = str(gb_id or "").strip()
        if not key:
            return False
        now = time.monotonic()
        async with self._device_auth_lock:
            locked_until = self._device_auth_locked.get(key)
            if locked_until is None:
                return False
            if now >= locked_until:
                self._device_auth_locked.pop(key, None)
                self._device_auth_failures.pop(key, None)
                return False
            return True

    async def clear_device_auth_failures(self, gb_id: str) -> None:
        key = str(gb_id or "").strip()
        if not key:
            return
        async with self._device_auth_lock:
            now = time.monotonic()
            locked_until = self._device_auth_locked.get(key)
            if locked_until is not None and now < locked_until:
                # A REGISTER that passed the lock check before a concurrent
                # failure must not erase the newly established active lock.
                return
            self._device_auth_locked.pop(key, None)
            self._device_auth_failures.pop(key, None)

    async def check_register_renewal(self, gb_id: str, call_id: str) -> bool:
        # The local backend must honor the same TTL semantics as Redis GET/EX.
        key = str(gb_id or "").strip()
        cid = str(call_id or "").strip()
        if not key or not cid:
            return False
        now = time.time()
        async with self._register_call_ids_lock:
            existing = self._register_call_ids.get(key)
            expires_at = self._register_call_ids_ts.get(key, 0.0)
            if existing is None:
                return False
            if now >= expires_at:
                self._register_call_ids.pop(key, None)
                self._register_call_ids_ts.pop(key, None)
                return False
            return existing == cid

    async def refresh_register_call_id(self, gb_id: str, call_id: str, ttl: int = 3660) -> bool:
        """Atomically extend TTL only while the stored Call-ID still matches."""
        key = str(gb_id or "").strip()
        cid = str(call_id or "").strip()
        if not key or not cid:
            return False
        try:
            effective_ttl = int(ttl) if ttl and int(ttl) > 0 else 3660
        except (TypeError, ValueError):
            effective_ttl = 3660
        async with self._register_call_ids_lock:
            existing = self._register_call_ids.get(key)
            expires_at = self._register_call_ids_ts.get(key, 0.0)
            if existing != cid or time.time() >= expires_at:
                if existing is not None and time.time() >= expires_at:
                    self._register_call_ids.pop(key, None)
                    self._register_call_ids_ts.pop(key, None)
                return False
            self._register_call_ids_ts[key] = time.time() + effective_ttl
            return True

    async def clear_register_call_id(self, gb_id: str) -> None:
        key = str(gb_id or "").strip()
        if not key:
            return
        async with self._register_call_ids_lock:
            self._register_call_ids.pop(key, None)
            self._register_call_ids_ts.pop(key, None)

    async def record_register_call_id(self, gb_id: str, call_id: str, ttl: int = 3660) -> None:
        # Keep the value and its expiry timestamp atomic with readers.
        key = str(gb_id or "").strip()
        cid = str(call_id or "").strip()
        if not key or not cid:
            return
        try:
            effective_ttl = int(ttl) if ttl and int(ttl) > 0 else 3660
        except (TypeError, ValueError):
            effective_ttl = 3660
        async with self._register_call_ids_lock:
            expires_at = time.time() + effective_ttl
            self._register_call_ids[key] = cid
            self._register_call_ids_ts[key] = expires_at
            if len(self._register_call_ids) > 10000:
                expired_keys = [k for k, expiry in self._register_call_ids_ts.items() if expiry <= time.time()]
                for expired_key in expired_keys:
                    self._register_call_ids.pop(expired_key, None)
                    self._register_call_ids_ts.pop(expired_key, None)


_backend_instance: SipStateBackend | None = None
_backend_lock = threading.Lock()
# FIX [2026-07-19 P1-5]: Redis 降级 WARNING 去重标志——首次降级输出 WARNING，后续 DEBUG
_redis_fallback_warned: bool = False


def get_sip_state_backend() -> SipStateBackend:
    global _backend_instance, _redis_fallback_warned
    if _backend_instance is not None:
        return _backend_instance
    with _backend_lock:
        if _backend_instance is not None:
            return _backend_instance
        from app.core.config import settings

        # FIX [2026-07-19 P1]: 移除 getattr 动态兜底——SIP_STATE_BACKEND 已在
        # Settings 类明确定义（config.py:365），违反硬约束 #41。
        # conftest.py 预加载真实 settings + 测试桩仅注入缺失字段，不会移除该属性。
        try:
            backend_type = (settings.SIP_STATE_BACKEND or "local").strip().lower()
        except AttributeError:
            logger.error(
                "get_sip_state_backend: settings object missing SIP_STATE_BACKEND attribute "
                "(possibly replaced by test stub). Falling back to 'local' backend. "
                "Check if test code polluted sys.modules['app.core.config']."
            )
            backend_type = "local"
        if backend_type == "redis":
            try:
                from app.core.redis import redis_client

                if not redis_client:
                    # FIX [2026-07-19 P1-5]: 首次降级输出 WARNING，后续降级改为 DEBUG，
                    # 避免 Redis 不可用时每次调用 get_sip_state_backend 都刷屏（aa.txt P1-5）。
                    if not _redis_fallback_warned:
                        logger.warning(
                            "SIP_STATE_BACKEND=redis but redis_client is not available. "
                            "Falling back to local backend. Check INIT_REDIS_ON_STARTUP and Redis connection. "
                            "(This warning will be logged once; subsequent fallbacks will be DEBUG-level.)"
                        )
                        _redis_fallback_warned = True
                    else:
                        logger.debug("SIP_STATE_BACKEND=redis fallback to local (already warned): redis_client not available")
                else:
                    from app.sip.state_backend_redis import RedisSipStateBackend

                    _backend_instance = RedisSipStateBackend()
                    # FIX [2026-07-19 P1-5]: Redis 恢复后重置警告标志，下次故障可再次 WARNING
                    _redis_fallback_warned = False
                    logger.info("SipStateBackend: using Redis implementation")
                    return _backend_instance
            except Exception as e:
                logger.warning(f"Failed to initialize RedisSipStateBackend, falling back to local: {e}")
        _backend_instance = LocalSipStateBackend()
        logger.info("SipStateBackend: using local (single-process) implementation")
        # 多实例部署检测告警 — CLUSTER_ENABLED但使用local后端时发出ERROR
        if settings.CLUSTER_ENABLED:
            logger.error(
                "CLUSTER_ENABLED=True but SIP_STATE_BACKEND=local. "
                "Multi-instance deployment requires SIP_STATE_BACKEND=redis "
                "to avoid SSRC conflicts, nonce replay detection failures, "
                "and rate limit inconsistencies across instances. "
                "Set SIP_STATE_BACKEND=redis and INIT_REDIS_ON_STARTUP=true in .env."
            )
        return _backend_instance
