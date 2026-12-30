import asyncio
import json
import time

import pytest

from app.core import ws_ticket


@pytest.fixture(autouse=True)
def reset_replay_cache(monkeypatch):
    ws_ticket._replay.clear()
    monkeypatch.setattr(ws_ticket.settings, "SECRET_KEY", "test-ws-ticket-secret")
    monkeypatch.setattr(ws_ticket.settings, "APP_ENV", "test")


@pytest.mark.asyncio
async def test_ticket_is_consumed_exactly_once_without_redis(monkeypatch):
    async def no_redis():
        return None

    monkeypatch.setattr("app.core.redis.get_redis", no_redis)
    ticket, _ = await ws_ticket.issue_ws_ticket({"sub": "user-1"})

    assert await ws_ticket.consume_ws_ticket(ticket) == {"sub": "user-1"}
    assert await ws_ticket.consume_ws_ticket(ticket) is None


@pytest.mark.asyncio
async def test_concurrent_local_consumption_allows_only_one_winner(monkeypatch):
    async def no_redis():
        return None

    monkeypatch.setattr("app.core.redis.get_redis", no_redis)
    ticket, _ = await ws_ticket.issue_ws_ticket({"sub": "user-1"})

    results = await asyncio.gather(*(ws_ticket.consume_ws_ticket(ticket) for _ in range(20)))

    assert results.count({"sub": "user-1"}) == 1
    assert results.count(None) == 19


@pytest.mark.asyncio
async def test_redis_consumption_uses_atomic_set_nx(monkeypatch):
    class FakeRedis:
        def __init__(self):
            self.keys = set()
            self.calls = []

        async def set(self, key, value, *, nx, ex):
            self.calls.append((key, value, nx, ex))
            if nx and key in self.keys:
                return None
            self.keys.add(key)
            return True

    fake = FakeRedis()

    async def get_fake_redis():
        return fake

    monkeypatch.setattr("app.core.redis.get_redis", get_fake_redis)
    ticket, _ = await ws_ticket.issue_ws_ticket({"sub": "user-2"})

    assert await ws_ticket.consume_ws_ticket(ticket) == {"sub": "user-2"}
    assert await ws_ticket.consume_ws_ticket(ticket) is None
    assert len(fake.calls) == 2
    assert all(call[2] is True for call in fake.calls)
    assert all(1 <= call[3] <= ws_ticket._TTL_SECONDS for call in fake.calls)


@pytest.mark.asyncio
async def test_production_refuses_ticket_when_redis_is_unavailable(monkeypatch):
    monkeypatch.setattr(ws_ticket.settings, "APP_ENV", "production")

    async def no_redis():
        return None

    monkeypatch.setattr("app.core.redis.get_redis", no_redis)
    ticket, _ = await ws_ticket.issue_ws_ticket({"sub": "user-3"})

    assert await ws_ticket.consume_ws_ticket(ticket) is None
    assert ws_ticket._replay == {}


@pytest.mark.asyncio
async def test_ticket_rejects_expired_and_tampered_payloads(monkeypatch):
    async def no_redis():
        return None

    monkeypatch.setattr("app.core.redis.get_redis", no_redis)
    expired_body = json.dumps({"payload": {"sub": "user-4"}, "exp": time.time() - 1}).encode()
    expired_payload = ws_ticket._b64encode(expired_body)
    expired_ticket = f"{expired_payload}.{ws_ticket._sign(expired_payload)}"
    valid_ticket, _ = await ws_ticket.issue_ws_ticket({"sub": "user-5"})

    assert await ws_ticket.consume_ws_ticket(expired_ticket) is None
    assert await ws_ticket.consume_ws_ticket(valid_ticket + "tampered") is None


@pytest.mark.asyncio
async def test_issue_rejects_unbounded_ticket_ttl():
    with pytest.raises(ValueError):
        await ws_ticket.issue_ws_ticket({"sub": "user-6"}, ttl=ws_ticket._TTL_SECONDS + 1)
    with pytest.raises(ValueError):
        await ws_ticket.issue_ws_ticket({"sub": "user-6"}, ttl=0)
