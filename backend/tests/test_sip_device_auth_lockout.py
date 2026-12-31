"""Fail-closed behavior for SIP device authentication lockout state."""

import pytest


@pytest.mark.asyncio
async def test_redis_lockout_check_raises_when_client_is_unavailable(monkeypatch):
    from app.sip.state_backend_redis import RedisSipStateBackend

    backend = RedisSipStateBackend()
    monkeypatch.setattr(backend, "_get_client", lambda: None)

    with pytest.raises(RuntimeError, match="Redis is unavailable"):
        await backend.is_device_auth_locked("34020000002000000001")


@pytest.mark.asyncio
async def test_redis_lockout_check_raises_when_eval_fails(monkeypatch):
    from app.sip.state_backend_redis import RedisSipStateBackend

    class BrokenRedis:
        async def eval(self, *args):
            raise ConnectionError("redis disconnected")

    backend = RedisSipStateBackend()
    monkeypatch.setattr(backend, "_get_client", lambda: BrokenRedis())

    with pytest.raises(RuntimeError, match="lock check is unavailable"):
        await backend.is_device_auth_locked("34020000002000000001")


@pytest.mark.asyncio
async def test_redis_failure_recording_raises_when_client_is_unavailable(monkeypatch):
    from app.sip.state_backend_redis import RedisSipStateBackend

    backend = RedisSipStateBackend()
    monkeypatch.setattr(backend, "_get_client", lambda: None)

    with pytest.raises(RuntimeError, match="Redis is unavailable"):
        await backend.record_device_auth_failure("34020000002000000001")


@pytest.mark.asyncio
async def test_handler_fails_closed_when_lockout_backend_check_raises(monkeypatch):
    from app.sip import handlers

    class BrokenBackend:
        async def is_device_auth_locked(self, gb_id):
            raise ConnectionError("redis disconnected")

    monkeypatch.setattr(handlers, "get_sip_state_backend", lambda: BrokenBackend())

    assert await handlers._check_device_auth_locked("34020000002000000001") is True


@pytest.mark.asyncio
async def test_handler_keeps_unknown_device_unlocked_without_backend_lookup(monkeypatch):
    from app.sip import handlers

    def unexpected_backend_lookup():
        raise AssertionError("backend must not be queried for an empty device id")

    monkeypatch.setattr(handlers, "get_sip_state_backend", unexpected_backend_lookup)

    assert await handlers._check_device_auth_locked("") is False


@pytest.mark.asyncio
async def test_redis_failure_recording_raises_when_eval_fails(monkeypatch):
    from app.sip.state_backend_redis import RedisSipStateBackend

    class BrokenRedis:
        async def eval(self, *args):
            raise ConnectionError("redis disconnected")

    backend = RedisSipStateBackend()
    monkeypatch.setattr(backend, "_get_client", lambda: BrokenRedis())

    with pytest.raises(RuntimeError, match="failure tracking is unavailable"):
        await backend.record_device_auth_failure("34020000002000000001")


@pytest.mark.asyncio
async def test_local_lockout_expiry_clears_failure_window(monkeypatch):
    from app.sip import state_backend

    backend = state_backend.LocalSipStateBackend()
    backend._device_auth_max_attempts = 3
    backend._device_auth_window = 60
    backend._device_auth_lock_duration = 30
    backend._device_auth_max_size = 100
    clock = {"now": 1000.0}
    monkeypatch.setattr(state_backend.time, "monotonic", lambda: clock["now"])

    assert await backend.record_device_auth_failure("device-1") == 1
    assert await backend.record_device_auth_failure("device-1") == 2
    assert await backend.is_device_auth_locked("device-1") is False

    assert await backend.record_device_auth_failure("device-1") == 3
    assert await backend.is_device_auth_locked("device-1") is True
    # Once locked, the lock key is the source of truth; no rolling failure
    # window should remain to cause an immediate relock after expiry.
    assert "device-1" not in backend._device_auth_failures

    clock["now"] += 31
    assert await backend.is_device_auth_locked("device-1") is False
    assert await backend.record_device_auth_failure("device-1") == 1
    assert await backend.is_device_auth_locked("device-1") is False


@pytest.mark.asyncio
async def test_local_lockout_threshold_is_atomic_under_concurrency(monkeypatch):
    from app.sip import state_backend

    backend = state_backend.LocalSipStateBackend()
    backend._device_auth_max_attempts = 5
    backend._device_auth_window = 60
    backend._device_auth_lock_duration = 30
    backend._device_auth_max_size = 100
    monkeypatch.setattr(state_backend.time, "monotonic", lambda: 2000.0)

    counts = await __import__("asyncio").gather(
        *(backend.record_device_auth_failure("device-concurrent") for _ in range(12))
    )

    assert max(counts) == 5
    assert await backend.is_device_auth_locked("device-concurrent") is True


@pytest.mark.asyncio
async def test_local_capacity_eviction_never_removes_active_lock(monkeypatch):
    from app.sip import state_backend

    backend = state_backend.LocalSipStateBackend()
    backend._device_auth_max_attempts = 1
    backend._device_auth_window = 60
    backend._device_auth_lock_duration = 30
    backend._device_auth_max_size = 1
    monkeypatch.setattr(state_backend.time, "monotonic", lambda: 3000.0)

    await backend.record_device_auth_failure("locked-device")
    assert await backend.is_device_auth_locked("locked-device") is True

    await backend.record_device_auth_failure("new-device")

    assert await backend.is_device_auth_locked("locked-device") is True
    assert "locked-device" not in backend._device_auth_failures
    assert "new-device" not in backend._device_auth_failures
    assert "locked-device" in backend._device_auth_locked


@pytest.mark.asyncio
async def test_local_cleanup_prunes_expired_failures_but_preserves_active_locks(monkeypatch):
    from app.sip import state_backend

    backend = state_backend.LocalSipStateBackend()
    backend._device_auth_window = 60
    backend._device_auth_max_attempts = 1
    backend._device_auth_lock_duration = 30
    clock = {"now": 5000.0}
    monkeypatch.setattr(state_backend.time, "monotonic", lambda: clock["now"])

    await backend.record_device_auth_failure("active-lock")
    backend._device_auth_failures["expired-failure"] = [clock["now"] - 61]
    backend._device_auth_locked["expired-lock"] = clock["now"] - 1
    backend._device_auth_failures["expired-lock"] = [clock["now"] - 10]

    cleaned = await backend.cleanup_auth_failures()

    assert cleaned >= 2
    assert await backend.is_device_auth_locked("active-lock") is True
    assert "expired-failure" not in backend._device_auth_failures
    assert "expired-lock" not in backend._device_auth_locked
    assert "expired-lock" not in backend._device_auth_failures


@pytest.mark.asyncio
async def test_local_concurrent_success_clear_and_failures_preserve_lockout_invariants(monkeypatch):
    import asyncio
    from app.sip import state_backend

    backend = state_backend.LocalSipStateBackend()
    backend._device_auth_max_attempts = 3
    backend._device_auth_window = 60
    backend._device_auth_lock_duration = 30
    backend._device_auth_max_size = 100
    monkeypatch.setattr(state_backend.time, "monotonic", lambda: 6000.0)

    await backend.record_device_auth_failure("racing-device")
    await backend.record_device_auth_failure("racing-device")

    await asyncio.gather(
        backend.clear_device_auth_failures("racing-device"),
        *(backend.record_device_auth_failure("racing-device") for _ in range(12)),
    )

    async with backend._device_auth_lock:
        locked_until = backend._device_auth_locked.get("racing-device")
        failures = backend._device_auth_failures.get("racing-device", [])
        if locked_until is not None:
            assert locked_until > 6000.0
            assert failures == []
        else:
            assert len(failures) < backend._device_auth_max_attempts


@pytest.mark.asyncio
async def test_redis_clear_failure_raises_when_client_is_unavailable(monkeypatch):
    from app.sip.state_backend_redis import RedisSipStateBackend

    backend = RedisSipStateBackend()
    monkeypatch.setattr(backend, "_get_client", lambda: None)

    with pytest.raises(RuntimeError, match="unavailable while clearing"):
        await backend.clear_device_auth_failures("device-1")


@pytest.mark.asyncio
async def test_redis_clear_failure_raises_when_eval_fails(monkeypatch):
    from app.sip.state_backend_redis import RedisSipStateBackend

    class BrokenRedis:
        async def eval(self, *args):
            raise ConnectionError("redis disconnected")

    backend = RedisSipStateBackend()
    monkeypatch.setattr(backend, "_get_client", lambda: BrokenRedis())

    with pytest.raises(RuntimeError, match="failure cleanup is unavailable"):
        await backend.clear_device_auth_failures("device-1")


@pytest.mark.asyncio
async def test_local_success_cleanup_does_not_clear_new_active_lock(monkeypatch):
    from app.sip import state_backend

    backend = state_backend.LocalSipStateBackend()
    backend._device_auth_window = 60
    backend._device_auth_max_attempts = 1
    backend._device_auth_lock_duration = 30
    monkeypatch.setattr(state_backend.time, "monotonic", lambda: 7000.0)

    await backend.record_device_auth_failure("late-success")
    await backend.clear_device_auth_failures("late-success")

    assert await backend.is_device_auth_locked("late-success") is True
    assert "late-success" not in backend._device_auth_failures


@pytest.mark.asyncio
async def test_rejected_digest_replay_counts_failure_only_for_known_identity(monkeypatch):
    from app.sip import handlers

    calls = []

    async def record(gb_id):
        calls.append(gb_id)

    monkeypatch.setattr(handlers, "_record_auth_failure", record)

    await handlers._record_known_device_auth_failure("known-device", True)
    await handlers._record_known_device_auth_failure("unknown-device", False)

    assert calls == ["known-device"]


@pytest.mark.asyncio
async def test_register_ip_failure_helper_counts_digest_replay_failures(monkeypatch):
    from app.sip import handlers

    class Backend:
        def __init__(self):
            self.recorded = []

        async def record_auth_failure(self, ip):
            self.recorded.append(ip)
            return 1

    class Session:
        async def scalar(self, query):
            raise AssertionError("blacklist lookup is not expected below threshold")

    backend = Backend()
    monkeypatch.setattr(handlers, "get_sip_state_backend", lambda: backend)

    await handlers._record_register_ip_auth_failure("192.0.2.10", Session(), object())

    assert backend.recorded == ["192.0.2.10"]


@pytest.mark.asyncio
async def test_register_ip_failure_helper_applies_existing_blacklist_threshold(monkeypatch):
    from app.sip import handlers

    class Backend:
        def __init__(self):
            self.cleared = []

        async def record_auth_failure(self, ip):
            return 5

        async def clear_auth_failure(self, ip):
            self.cleared.append(ip)

    class Session:
        async def scalar(self, query):
            return object()  # Existing blacklist entry; avoid duplicate insertion.

    backend = Backend()
    monkeypatch.setattr(handlers, "get_sip_state_backend", lambda: backend)
    monkeypatch.setattr(handlers, "_log_with_trace", lambda *args, **kwargs: None)

    await handlers._record_register_ip_auth_failure("192.0.2.11", Session(), object())

    assert backend.cleared == ["192.0.2.11"]


@pytest.mark.asyncio
async def test_register_ip_failure_helper_blacklists_when_counter_backend_fails(monkeypatch):
    from app.sip import handlers

    class BrokenBackend:
        def __init__(self):
            self.clear_calls = []

        async def record_auth_failure(self, ip):
            raise RuntimeError("Redis source-IP auth failure tracking is unavailable")

        async def clear_auth_failure(self, ip):
            self.clear_calls.append(ip)

    class Session:
        def __init__(self):
            self.queries = 0

        async def scalar(self, query):
            self.queries += 1
            return object()  # Existing entry: no DB insert is needed in this test.

    backend = BrokenBackend()
    session = Session()
    monkeypatch.setattr(handlers, "get_sip_state_backend", lambda: backend)
    monkeypatch.setattr(handlers, "_log_with_trace", lambda *args, **kwargs: None)

    await handlers._record_register_ip_auth_failure("192.0.2.22", session, object())

    assert session.queries == 1
    assert backend.clear_calls == ["192.0.2.22"]
