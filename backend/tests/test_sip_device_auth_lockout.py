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
