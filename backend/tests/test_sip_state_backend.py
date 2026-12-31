import asyncio
import time
import pytest


class TestLocalSipStateBackend:
    @pytest.mark.asyncio
    async def test_register_and_notify_ssrc_waiter(self):
        from app.sip.state_backend import LocalSipStateBackend
        backend = LocalSipStateBackend()
        await backend.register_ssrc_waiter("1234567890")
        await backend.notify_ssrc_registered("1234567890")
        result = await backend.wait_ssrc_stream("1234567890", timeout=0.1)
        assert result is True

    @pytest.mark.asyncio
    async def test_unregister_ssrc_waiter(self):
        from app.sip.state_backend import LocalSipStateBackend
        backend = LocalSipStateBackend()
        await backend.register_ssrc_waiter("1234567890")
        await backend.unregister_ssrc_waiter("1234567890")
        result = await backend.wait_ssrc_stream("1234567890", timeout=0.1)
        assert result is False

    @pytest.mark.asyncio
    async def test_nonce_nc_check(self):
        from app.sip.state_backend import LocalSipStateBackend
        backend = LocalSipStateBackend()
        assert await backend.check_nonce_nc("user1", "nonce1", 1) is True
        assert await backend.check_nonce_nc("user1", "nonce1", 2) is True
        assert await backend.check_nonce_nc("user1", "nonce1", 1) is False

    @pytest.mark.asyncio
    async def test_invite_rate_limit(self):
        from app.sip.state_backend import LocalSipStateBackend
        backend = LocalSipStateBackend()
        allowed, _ = await backend.consume_invite_rate("tenant1", "device1", window=10.0, per_device=5, per_tenant=100)
        assert allowed is True


class TestLocalRegisterCallIdExpiry:
    @pytest.mark.asyncio
    async def test_register_renewal_expires_at_configured_ttl(self, monkeypatch):
        from app.sip.state_backend import LocalSipStateBackend

        now = [100.0]
        monkeypatch.setattr("app.sip.state_backend.time.time", lambda: now[0])
        backend = LocalSipStateBackend()

        await backend.record_register_call_id("device-ttl", "call-ttl", ttl=30)
        assert await backend.check_register_renewal("device-ttl", "call-ttl") is True

        now[0] = 129.999
        assert await backend.check_register_renewal("device-ttl", "call-ttl") is True

        now[0] = 130.0
        assert await backend.check_register_renewal("device-ttl", "call-ttl") is False
        assert "device-ttl" not in backend._register_call_ids
        assert "device-ttl" not in backend._register_call_ids_ts

    @pytest.mark.asyncio
    async def test_successful_renewal_can_extend_call_id_ttl(self, monkeypatch):
        from app.sip.state_backend import LocalSipStateBackend

        now = [200.0]
        monkeypatch.setattr("app.sip.state_backend.time.time", lambda: now[0])
        backend = LocalSipStateBackend()

        await backend.record_register_call_id("device-extend", "call-extend", ttl=90)
        now[0] = 250.0
        assert await backend.check_register_renewal("device-extend", "call-extend") is True

        # The REGISTER handler atomically refreshes the matching identity
        # after accepting a renewal, extending TTL from the latest Expires.
        assert await backend.refresh_register_call_id(
            "device-extend", "call-extend", ttl=180
        ) is True
        now[0] = 429.999
        assert await backend.check_register_renewal("device-extend", "call-extend") is True
        now[0] = 430.0
        assert await backend.check_register_renewal("device-extend", "call-extend") is False


class TestAtomicRegisterCallIdRefresh:
    @pytest.mark.asyncio
    async def test_refresh_only_extends_matching_unexpired_call_id(self, monkeypatch):
        from app.sip.state_backend import LocalSipStateBackend

        now = [500.0]
        monkeypatch.setattr("app.sip.state_backend.time.time", lambda: now[0])
        backend = LocalSipStateBackend()
        await backend.record_register_call_id("atomic-device", "call-a", ttl=30)

        assert await backend.refresh_register_call_id("atomic-device", "call-b", ttl=120) is False
        assert await backend.refresh_register_call_id("atomic-device", "call-a", ttl=120) is True
        now[0] = 619.999
        assert await backend.check_register_renewal("atomic-device", "call-a") is True
        now[0] = 620.0
        assert await backend.refresh_register_call_id("atomic-device", "call-a", ttl=120) is False

    @pytest.mark.asyncio
    async def test_refresh_after_deregistration_does_not_resurrect_call_id(self):
        from app.sip.state_backend import LocalSipStateBackend

        backend = LocalSipStateBackend()
        await backend.record_register_call_id("atomic-device", "call-a", ttl=300)
        await backend.clear_register_call_id("atomic-device")

        assert await backend.refresh_register_call_id("atomic-device", "call-a", ttl=300) is False
        assert await backend.check_register_renewal("atomic-device", "call-a") is False


class TestLocalRegisterCallIdDeregistration:
    @pytest.mark.asyncio
    async def test_deregister_then_reregister_same_call_id_is_not_renewal(self):
        from app.sip.state_backend import LocalSipStateBackend

        backend = LocalSipStateBackend()
        await backend.record_register_call_id("device-reuse", "stable-call-id", ttl=3600)
        assert await backend.check_register_renewal("device-reuse", "stable-call-id") is True

        await backend.clear_register_call_id("device-reuse")
        assert await backend.check_register_renewal("device-reuse", "stable-call-id") is False
        assert "device-reuse" not in backend._register_call_ids
        assert "device-reuse" not in backend._register_call_ids_ts


class TestRedisRegisterCallIdDeregistration:
    @pytest.mark.asyncio
    async def test_clear_register_call_id_deletes_redis_key(self, monkeypatch):
        from app.sip.state_backend_redis import RedisSipStateBackend

        class FakeRedis:
            def __init__(self):
                self.deleted = []

            async def delete(self, key):
                self.deleted.append(key)
                return 1

        backend = RedisSipStateBackend()
        client = FakeRedis()
        monkeypatch.setattr(backend, "_get_client", lambda: client)

        await backend.clear_register_call_id("device-reuse")
        assert client.deleted == [f"{backend._register_call_id_prefix}device-reuse"]

    @pytest.mark.asyncio
    async def test_clear_register_call_id_fails_when_redis_unavailable(self, monkeypatch):
        from app.sip.state_backend_redis import RedisSipStateBackend

        backend = RedisSipStateBackend()
        monkeypatch.setattr(backend, "_get_client", lambda: None)

        with pytest.raises(RuntimeError, match="Redis is unavailable"):
            await backend.clear_register_call_id("device-unavailable")

    @pytest.mark.asyncio
    async def test_clear_register_call_id_propagates_redis_delete_failure(self, monkeypatch):
        from app.sip.state_backend_redis import RedisSipStateBackend

        class BrokenRedis:
            async def delete(self, key):
                raise OSError("connection lost")

        backend = RedisSipStateBackend()
        monkeypatch.setattr(backend, "_get_client", lambda: BrokenRedis())

        with pytest.raises(RuntimeError, match="cleanup is unavailable"):
            await backend.clear_register_call_id("device-delete-failure")

    @pytest.mark.asyncio
    async def test_refresh_register_call_id_uses_atomic_compare_and_expire(self, monkeypatch):
        from app.sip.state_backend_redis import RedisSipStateBackend, _LUA_REFRESH_REGISTER_CALL_ID

        class FakeRedis:
            def __init__(self):
                self.calls = []

            async def eval(self, script, numkeys, key, call_id, ttl):
                self.calls.append((script, numkeys, key, call_id, ttl))
                return 1 if call_id == "call-a" else 0

        backend = RedisSipStateBackend()
        client = FakeRedis()
        monkeypatch.setattr(backend, "_get_client", lambda: client)

        assert await backend.refresh_register_call_id("device-a", "call-a", ttl=180) is True
        assert await backend.refresh_register_call_id("device-a", "call-b", ttl=180) is False
        assert len(client.calls) == 2
        assert all(call[0] == _LUA_REFRESH_REGISTER_CALL_ID for call in client.calls)
        assert client.calls[0][1:] == (
            1, f"{backend._register_call_id_prefix}device-a", "call-a", 180
        )


class TestSipStateBackendFactory:
    def test_get_local_backend(self, monkeypatch):
        from app.sip.state_backend import get_sip_state_backend, LocalSipStateBackend
        # Reset singleton
        import app.sip.state_backend as mod
        from app.core.config import settings
        # FIX: 显式强制 local 后端 — 否则测试结果依赖运行环境的 .env
        # （SIP_STATE_BACKEND=redis 且 Redis 可达时返回 Redis 后端，顺序不稳定）
        monkeypatch.setattr(settings, "SIP_STATE_BACKEND", "local")
        mod._backend_instance = None
        try:
            backend = get_sip_state_backend()
            assert isinstance(backend, LocalSipStateBackend)
        finally:
            # 恢复单例，避免影响后续测试
            mod._backend_instance = None


class TestRedisAuthFailureCleanup:
    @pytest.mark.asyncio
    async def test_cleanup_prunes_and_deletes_empty_keys_atomically(self, monkeypatch):
        import time
        from app.sip.state_backend_redis import (
            RedisSipStateBackend,
            _LUA_CLEANUP_AUTH_FAILURE_KEY,
            _LUA_CLEANUP_AUTH_FAILURE_INDEX,
            _LUA_CLEANUP_DEVICE_AUTH_INDEX,
        )

        now = time.time()

        class FakeRedis:
            def __init__(self):
                self.data = {
                    "pygbsentry:sip:auth_failure:192.0.2.1": [
                        (now - 400, "expired"),
                        (now - 10, "fresh"),
                    ],
                    "pygbsentry:sip:auth_failure:192.0.2.2": [
                        (now - 500, "expired"),
                    ],
                }
                self.index = {
                    "192.0.2.1": now - 10,
                    "192.0.2.2": now - 500,
                }
                self.eval_calls = []

            async def scan_iter(self, match, count):
                for key in list(self.data):
                    yield key

            async def eval(self, script, numkeys, *args):
                if script == _LUA_CLEANUP_DEVICE_AUTH_INDEX:
                    assert numkeys == 1
                    self.eval_calls.append((script, args[0]))
                    return 0
                if script == _LUA_CLEANUP_AUTH_FAILURE_INDEX:
                    assert numkeys == 1
                    index_key, prefix, cutoff = args
                    cutoff = float(cutoff)
                    stale = [ip for ip, score in self.index.items() if score <= cutoff]
                    removed = 0
                    for ip in stale:
                        removed += len(self.data.pop(f"{prefix}{ip}", []))
                        self.index.pop(ip, None)
                    self.eval_calls.append((script, index_key))
                    return removed
                assert script == _LUA_CLEANUP_AUTH_FAILURE_KEY
                assert numkeys == 2
                key, index_key, cutoff, ip, prefix, max_size, key_ttl = args
                cutoff = float(cutoff)
                self.eval_calls.append((script, key))
                expired = [item for item in self.data.get(key, []) if item[0] <= cutoff]
                remaining = [item for item in self.data.get(key, []) if item[0] > cutoff]
                if remaining:
                    self.data[key] = remaining
                    self.index[ip] = max(item[0] for item in remaining)
                else:
                    self.data.pop(key, None)
                    self.index.pop(ip, None)
                return len(expired)

        backend = RedisSipStateBackend()
        client = FakeRedis()
        monkeypatch.setattr(backend, "_get_client", lambda: client)

        cleaned = await backend.cleanup_auth_failures()

        assert cleaned == 2
        assert len(client.eval_calls) == 3
        assert client.data == {
            "pygbsentry:sip:auth_failure:192.0.2.1": [(now - 10, "fresh")]
        }
        assert client.index == {"192.0.2.1": now - 10}

    @pytest.mark.asyncio
    async def test_cleanup_returns_zero_when_redis_is_unavailable(self, monkeypatch):
        from app.sip.state_backend_redis import RedisSipStateBackend

        backend = RedisSipStateBackend()
        monkeypatch.setattr(backend, "_get_client", lambda: None)

        assert await backend.cleanup_auth_failures() == 0


class TestRedisAuthFailureCapacity:
    @pytest.mark.asyncio
    async def test_record_auth_failure_preserves_active_ips_above_soft_limit(self, monkeypatch):
        from app.sip.state_backend_redis import (
            RedisSipStateBackend,
            _LUA_RECORD_AUTH_FAILURE,
        )

        class FakeRedis:
            def __init__(self):
                self.index = {}
                self.failures = {}
                self.record_calls = 0

            async def eval(self, script, numkeys, *args):
                assert script == _LUA_RECORD_AUTH_FAILURE
                assert numkeys == 2
                failure_key, index_key, now, cutoff, ttl, max_size, member, ip, prefix = args
                now = float(now)
                cutoff = float(cutoff)
                max_size = int(max_size)
                self.record_calls += 1
                for stale_ip, last_seen in list(self.index.items()):
                    if last_seen <= cutoff:
                        self.index.pop(stale_ip, None)
                        self.failures.pop(stale_ip, None)
                self.failures.setdefault(ip, [])
                self.failures[ip] = [score for score in self.failures[ip] if score > cutoff]
                self.failures[ip].append(now)
                self.index[ip] = now
                # Active failure windows are retained even above the soft cap.
                return len(self.failures[ip])

        backend = RedisSipStateBackend()
        backend._auth_failure_max_size = 2
        client = FakeRedis()
        monkeypatch.setattr(backend, "_get_client", lambda: client)
        monkeypatch.setattr("app.sip.state_backend_redis.time.time", lambda: 1000.0)

        assert await backend.record_auth_failure("192.0.2.1") == 1
        assert await backend.record_auth_failure("192.0.2.2") == 1
        assert await backend.record_auth_failure("192.0.2.3") == 1

        assert client.record_calls == 3
        assert set(client.index) == {"192.0.2.1", "192.0.2.2", "192.0.2.3"}
        assert set(client.failures) == {"192.0.2.1", "192.0.2.2", "192.0.2.3"}

    @pytest.mark.asyncio
    async def test_clear_auth_failure_removes_ip_from_global_index(self, monkeypatch):
        from app.sip.state_backend_redis import (
            RedisSipStateBackend,
            _LUA_CLEAR_AUTH_FAILURE,
        )

        class FakeRedis:
            def __init__(self):
                self.cleared = None

            async def eval(self, script, numkeys, key, index_key, ip):
                assert script == _LUA_CLEAR_AUTH_FAILURE
                assert numkeys == 2
                self.cleared = (key, index_key, ip)

        backend = RedisSipStateBackend()
        client = FakeRedis()
        monkeypatch.setattr(backend, "_get_client", lambda: client)

        await backend.clear_auth_failure("192.0.2.9")

        assert client.cleared == (
            "pygbsentry:sip:auth_failure:192.0.2.9",
            "pygbsentry:sip:auth_failure_index",
            "192.0.2.9",
        )


class TestRedisAuthFailureLuaIntegration:
    @pytest.mark.asyncio
    async def test_real_redis_lua_preserves_active_ips_and_cleans_expired_index(self, monkeypatch):
        import os
        import uuid

        redis_asyncio = pytest.importorskip("redis.asyncio")
        from app.sip.state_backend_redis import RedisSipStateBackend

        client = redis_asyncio.Redis.from_url(os.getenv("REDIS_URL", "redis://localhost:6379/0"), decode_responses=True)
        try:
            await client.ping()
        except Exception:
            await client.aclose()
            pytest.skip("Redis service is unavailable")

        prefix = f"pygbsentry:test:sip-auth-capacity:{uuid.uuid4().hex}"
        backend = RedisSipStateBackend()
        backend._auth_failure_prefix = f"{prefix}:ip:"
        backend._auth_failure_index_key = f"{prefix}:index"
        backend._auth_failure_ttl = 300
        backend._auth_failure_max_size = 2
        monkeypatch.setattr(backend, "_get_client", lambda: client)
        monkeypatch.setattr("app.sip.state_backend_redis.time.time", lambda: 1000.0)

        try:
            assert await backend.record_auth_failure("192.0.2.1") == 1
            assert await backend.record_auth_failure("192.0.2.2") == 1
            assert await backend.record_auth_failure("192.0.2.3") == 1

            tracked = await client.zrange(backend._auth_failure_index_key, 0, -1)
            assert set(tracked) == {"192.0.2.1", "192.0.2.2", "192.0.2.3"}
            assert await client.zcard(f"{backend._auth_failure_prefix}192.0.2.1") == 1
            assert await client.zcard(f"{backend._auth_failure_prefix}192.0.2.2") == 1
            assert await client.zcard(f"{backend._auth_failure_prefix}192.0.2.3") == 1

            await backend.clear_auth_failure("192.0.2.3")
            assert set(await client.zrange(backend._auth_failure_index_key, 0, -1)) == {"192.0.2.1", "192.0.2.2"}

            stale_ip = "192.0.2.99"
            await client.zadd(backend._auth_failure_index_key, {stale_ip: 699.0})
            await client.zadd(f"{backend._auth_failure_prefix}{stale_ip}", {"old": 699.0})
            assert await backend.cleanup_auth_failures() == 1
            assert await client.exists(f"{backend._auth_failure_prefix}{stale_ip}") == 0
            assert set(await client.zrange(backend._auth_failure_index_key, 0, -1)) == {"192.0.2.1", "192.0.2.2"}

            # A live key created before the global index existed is backfilled
            # without evicting other still-active source-IP windows.
            legacy_ip = "192.0.2.88"
            await client.zadd(f"{backend._auth_failure_prefix}{legacy_ip}", {"legacy": 900.0})
            assert await backend.cleanup_auth_failures() == 0
            assert set(await client.zrange(backend._auth_failure_index_key, 0, -1)) == {
                "192.0.2.1",
                "192.0.2.2",
                legacy_ip,
            }

            concurrent_counts = await asyncio.gather(
                *(backend.record_auth_failure("192.0.2.4") for _ in range(25))
            )
            assert sorted(concurrent_counts) == list(range(1, 26))
            assert await client.zcard(f"{backend._auth_failure_prefix}192.0.2.4") == 25
        finally:
            keys = [key async for key in client.scan_iter(match=f"{prefix}:*")]
            if keys:
                await client.delete(*keys)
            await client.aclose()


class TestRedisDeviceAuthLockout:
    @pytest.mark.asyncio
    async def test_device_lockout_is_shared_atomic_and_clearable(self, monkeypatch):
        import os
        import uuid

        redis_asyncio = pytest.importorskip("redis.asyncio")
        from app.sip.state_backend_redis import RedisSipStateBackend

        client = redis_asyncio.Redis.from_url(os.getenv("REDIS_URL", "redis://localhost:6379/0"), decode_responses=True)
        try:
            await client.ping()
        except Exception:
            await client.aclose()
            pytest.skip("Redis service is unavailable")

        prefix = f"pygbsentry:test:device-auth-lock:{uuid.uuid4().hex}"
        backends = [RedisSipStateBackend(), RedisSipStateBackend()]
        for backend in backends:
            backend._device_auth_failure_prefix = f"{prefix}:failure:"
            backend._device_auth_lock_prefix = f"{prefix}:lock:"
            backend._device_auth_index_key = f"{prefix}:index"
            backend._device_auth_window = 300
            backend._device_auth_max_attempts = 3
            backend._device_auth_lock_duration = 30
            backend._device_auth_max_size = 10
            backend._device_auth_index_ttl = 600
            monkeypatch.setattr(backend, "_get_client", lambda: client)

        first, second = backends
        gb_id = "34020000002000000099"
        try:
            await first.record_device_auth_failure(gb_id)
            await first.record_device_auth_failure(gb_id)
            assert await second.is_device_auth_locked(gb_id) is False

            await first.record_device_auth_failure(gb_id)
            assert await second.is_device_auth_locked(gb_id) is True

            # A late successful REGISTER must not erase a lock created after
            # that request passed its initial lock check.
            await second.clear_device_auth_failures(gb_id)
            assert await first.is_device_auth_locked(gb_id) is True

            # Reset this integration-test fixture directly; production cleanup
            # deliberately cannot remove an active lock.
            await client.delete(f"{first._device_auth_lock_prefix}{gb_id}")
            await client.delete(f"{first._device_auth_failure_prefix}{gb_id}")
            await client.zrem(first._device_auth_index_key, gb_id)

            await asyncio.gather(*(first.record_device_auth_failure(gb_id) for _ in range(3)))
            assert await second.is_device_auth_locked(gb_id) is True
            assert await client.exists(f"{first._device_auth_failure_prefix}{gb_id}") == 0

            # Concurrent successful-auth cleanup and failed attempts must remain
            # serialized by the Lua scripts: either a clean state or a valid lock.
            await asyncio.gather(
                second.clear_device_auth_failures(gb_id),
                *(first.record_device_auth_failure(gb_id) for _ in range(12)),
            )
            locked = await second.is_device_auth_locked(gb_id)
            failure_count = await client.zcard(f"{first._device_auth_failure_prefix}{gb_id}")
            if locked:
                assert failure_count == 0
            else:
                assert failure_count < first._device_auth_max_attempts

            stale_id = "34020000002000000098"
            await client.zadd(first._device_auth_index_key, {stale_id: 0})
            await client.set(f"{first._device_auth_lock_prefix}{stale_id}", "1", ex=60)
            await client.zadd(f"{first._device_auth_failure_prefix}{stale_id}", {"old": 0})
            # Both the write-path stale-index pruning and periodic cleanup must
            # preserve a live lock even if its index score is already stale.
            await first.record_device_auth_failure("cleanup-trigger")
            assert await client.exists(f"{first._device_auth_lock_prefix}{stale_id}") == 1
            assert await client.exists(f"{first._device_auth_failure_prefix}{stale_id}") == 0
            refreshed_score = await client.zscore(first._device_auth_index_key, stale_id)
            assert refreshed_score is not None
            assert refreshed_score > time.time()

            await client.zadd(first._device_auth_index_key, {stale_id: 0})
            await client.zadd(f"{first._device_auth_failure_prefix}{stale_id}", {"old": 0})
            await first.cleanup_auth_failures()
            assert await client.exists(f"{first._device_auth_lock_prefix}{stale_id}") == 1
            assert await client.exists(f"{first._device_auth_failure_prefix}{stale_id}") == 0
            refreshed_score = await client.zscore(first._device_auth_index_key, stale_id)
            assert refreshed_score is not None
            assert refreshed_score > time.time()

            # Once the independent lock TTL has expired, cleanup may remove the
            # stale index entry without touching any active lock.
            await client.delete(f"{first._device_auth_lock_prefix}{stale_id}")
            await client.zadd(first._device_auth_index_key, {stale_id: 0})
            await first.cleanup_auth_failures()
            assert await client.zscore(first._device_auth_index_key, stale_id) is None
        finally:
            keys = [key async for key in client.scan_iter(match=f"{prefix}:*")]
            if keys:
                await client.delete(*keys)
            await client.aclose()


    @pytest.mark.asyncio
    async def test_capacity_eviction_preserves_active_device_lock(self, monkeypatch):
        import os
        import uuid

        redis_asyncio = pytest.importorskip("redis.asyncio")
        from app.sip.state_backend_redis import RedisSipStateBackend

        client = redis_asyncio.Redis.from_url(os.getenv("REDIS_URL", "redis://localhost:6379/0"), decode_responses=True)
        try:
            await client.ping()
        except Exception:
            await client.aclose()
            pytest.skip("Redis service is unavailable")

        prefix = f"pygbsentry:test:device-auth-capacity:{uuid.uuid4().hex}"
        backend = RedisSipStateBackend()
        backend._device_auth_failure_prefix = f"{prefix}:failure:"
        backend._device_auth_lock_prefix = f"{prefix}:lock:"
        backend._device_auth_index_key = f"{prefix}:index"
        backend._device_auth_window = 300
        backend._device_auth_max_attempts = 1
        backend._device_auth_lock_duration = 30
        backend._device_auth_max_size = 1
        backend._device_auth_index_ttl = 600
        monkeypatch.setattr(backend, "_get_client", lambda: client)

        try:
            await backend.record_device_auth_failure("locked-device")
            assert await backend.is_device_auth_locked("locked-device") is True

            await backend.record_device_auth_failure("new-device")

            assert await backend.is_device_auth_locked("locked-device") is True
            assert await client.zcard(backend._device_auth_index_key) == 2
        finally:
            keys = [key async for key in client.scan_iter(match=f"{prefix}:*")]
            if keys:
                await client.delete(*keys)
            await client.aclose()


class TestRedisSourceIpFailureFailClosed:
    @pytest.mark.asyncio
    async def test_record_auth_failure_raises_when_redis_is_unavailable(self, monkeypatch):
        from app.sip.state_backend_redis import RedisSipStateBackend

        backend = RedisSipStateBackend()
        monkeypatch.setattr(backend, "_get_client", lambda: None)

        with pytest.raises(RuntimeError, match="Redis is unavailable"):
            await backend.record_auth_failure("192.0.2.20")

    @pytest.mark.asyncio
    async def test_record_auth_failure_raises_when_redis_eval_fails(self, monkeypatch):
        from app.sip.state_backend_redis import RedisSipStateBackend

        class BrokenRedis:
            async def eval(self, *args):
                raise ConnectionError("redis disconnected")

        backend = RedisSipStateBackend()
        monkeypatch.setattr(backend, "_get_client", lambda: BrokenRedis())

        with pytest.raises(RuntimeError, match="tracking is unavailable"):
            await backend.record_auth_failure("192.0.2.21")

    @pytest.mark.asyncio
    async def test_record_auth_failure_keeps_empty_ip_as_noop(self, monkeypatch):
        from app.sip.state_backend_redis import RedisSipStateBackend

        backend = RedisSipStateBackend()
        monkeypatch.setattr(backend, "_get_client", lambda: None)

        assert await backend.record_auth_failure("") == 0
