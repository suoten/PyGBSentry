from __future__ import annotations

import asyncio
import hashlib
import hmac
from types import SimpleNamespace

import pytest
from starlette.requests import Request

import app.api.v1.endpoints.hook as hook


def _request(body: bytes = b"", content_type: str = "application/json", client_ip: str = "10.0.0.8") -> Request:
    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/hook/on_play",
        "raw_path": b"/hook/on_play",
        "query_string": b"",
        "headers": [(b"content-type", content_type.encode("ascii"))],
        "client": (client_ip, 12345),
        "server": ("testserver", 80),
    }
    return Request(scope, receive)


def test_hash_secret_requires_real_secret_key(monkeypatch):
    monkeypatch.setattr(hook.settings, "SECRET_KEY", "")
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        hook._hash_secret("media-secret")


def test_secret_cache_prunes_expired_entries(monkeypatch):
    now = 100.0
    monkeypatch.setattr(hook.time, "monotonic", lambda: now)
    hook._ZLM_SECRET_CACHE.clear()
    hook._ZLM_SECRET_CACHE["expired"] = (False, now - hook._ZLM_SECRET_CACHE_TTL - 1)
    hook._ZLM_SECRET_CACHE["fresh"] = (True, now - 1)

    hook._prune_secret_cache()

    assert "expired" not in hook._ZLM_SECRET_CACHE
    assert hook._ZLM_SECRET_CACHE["fresh"][0] is True


def test_failed_secret_audit_is_aggregated_per_ip(monkeypatch):
    now = 100.0
    monkeypatch.setattr(hook.time, "monotonic", lambda: now)
    hook._ZLM_FAILURE_AUDIT.clear()
    monkeypatch.setattr(hook, "_ZLM_FAILURE_AUDIT_GLOBAL_WINDOW_START", -1.0)
    monkeypatch.setattr(hook, "_ZLM_FAILURE_AUDIT_GLOBAL_COUNT", 0)

    assert hook._should_audit_failed_secret("10.0.0.8") == (True, 1)
    now += 1
    assert hook._should_audit_failed_secret("10.0.0.8") == (False, 2)
    now += hook._ZLM_FAILURE_AUDIT_WINDOW
    assert hook._should_audit_failed_secret("10.0.0.8") == (True, 3)


def test_global_audit_write_cap_limits_distributed_failures(monkeypatch):
    now = 1000.0
    monkeypatch.setattr(hook.time, "monotonic", lambda: now)
    hook._ZLM_FAILURE_AUDIT.clear()
    monkeypatch.setattr(hook, "_ZLM_FAILURE_AUDIT_GLOBAL_WINDOW_START", -1.0)
    monkeypatch.setattr(hook, "_ZLM_FAILURE_AUDIT_GLOBAL_COUNT", 0)

    for index in range(hook._ZLM_FAILURE_AUDIT_GLOBAL_MAX):
        should_write, _ = hook._should_audit_failed_secret(f"192.0.2.{index + 1}")
        assert should_write is True

    should_write, _ = hook._should_audit_failed_secret("198.51.100.1")
    assert should_write is False


@pytest.mark.asyncio
async def test_node_secret_index_is_cached_and_explicitly_invalidated(monkeypatch):
    monkeypatch.setattr(hook.settings, "SECRET_KEY", "test-secret-key")
    # Simulate process startup: monotonic time can be less than the 30s cache TTL.
    monkeypatch.setattr(hook.time, "monotonic", lambda: 1.0)
    monkeypatch.setattr(hook, "_ZLM_NODE_SECRET_INDEX", {})
    monkeypatch.setattr(hook, "_ZLM_NODE_SECRET_INDEX_UPDATED_AT", 0.0)
    monkeypatch.setattr(hook, "_ZLM_NODE_SECRET_INDEX_LOCK", asyncio.Lock())
    nodes = [SimpleNamespace(id="node-123", decrypted_secret="media-secret")]

    class _Result:
        def scalars(self):
            return self

        def all(self):
            return nodes

    class _Session:
        calls = 0

        async def execute(self, _statement):
            self.calls += 1
            return _Result()

    class _SessionContext:
        def __init__(self, session):
            self.session = session

        async def __aenter__(self):
            return self.session

        async def __aexit__(self, *_args):
            return None

    session = _Session()
    monkeypatch.setattr(hook, "AsyncSessionLocal", lambda: _SessionContext(session))

    assert await hook._refresh_zlm_node_secret_index() is True
    expected = hmac.new(b"test-secret-key", b"media-secret", hashlib.sha256).hexdigest()
    assert hook._ZLM_NODE_SECRET_INDEX[expected] == "node-123"
    assert await hook._refresh_zlm_node_secret_index() is True
    assert session.calls == 1

    hook.invalidate_zlm_secret_cache()
    assert await hook._refresh_zlm_node_secret_index() is True
    assert session.calls == 2


@pytest.mark.asyncio
async def test_find_media_node_uses_primary_key_index_not_full_table_scan(monkeypatch):
    monkeypatch.setattr(hook.settings, "SECRET_KEY", "test-secret-key")
    monkeypatch.setattr(hook, "_refresh_zlm_node_secret_index", _async_true)
    secret_hash = hook._hash_secret("media-secret")
    monkeypatch.setattr(hook, "_ZLM_NODE_SECRET_INDEX", {secret_hash: "node-123"})
    expected_node = SimpleNamespace(id="node-123")

    class _Session:
        async def get(self, model, node_id):
            assert model is hook.MediaNode
            assert node_id == "node-123"
            return expected_node

        async def execute(self, _statement):
            raise AssertionError("node lookup must not scan the MediaNode table")

    assert await hook._find_media_node_by_secret(_Session(), "media-secret") is expected_node


async def _async_true(*_args, **_kwargs):
    return True


@pytest.mark.asyncio
async def test_verify_zlm_secret_accepts_json_body_and_prunes_cache(monkeypatch):
    monkeypatch.setattr(hook.settings, "MEDIA_SERVER_SECRET", "json-secret")
    now = hook.time.monotonic()
    hook._ZLM_SECRET_CACHE.clear()
    hook._ZLM_SECRET_CACHE["expired"] = (False, now - hook._ZLM_SECRET_CACHE_TTL - 1)

    request = _request(b'{"secret":"json-secret"}')
    assert await hook.verify_zlm_secret(request) is True
    assert "expired" not in hook._ZLM_SECRET_CACHE


@pytest.mark.asyncio
async def test_invalidation_during_refresh_discards_stale_node_secret_index(monkeypatch):
    monkeypatch.setattr(hook.settings, "SECRET_KEY", "test-secret-key")
    monkeypatch.setattr(hook, "_ZLM_NODE_SECRET_INDEX", {})
    monkeypatch.setattr(hook, "_ZLM_NODE_SECRET_INDEX_UPDATED_AT", 0.0)
    monkeypatch.setattr(hook, "_ZLM_NODE_SECRET_INDEX_GENERATION", 0)
    monkeypatch.setattr(hook, "_ZLM_NODE_SECRET_INDEX_LOCK", asyncio.Lock())
    query_started = asyncio.Event()
    finish_query = asyncio.Event()
    stale_nodes = [SimpleNamespace(id="old-node", decrypted_secret="revoked-secret")]

    class _Result:
        def scalars(self):
            return self

        def all(self):
            return stale_nodes

    class _Session:
        async def execute(self, _statement):
            query_started.set()
            await finish_query.wait()
            return _Result()

    class _SessionContext:
        async def __aenter__(self):
            return _Session()

        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr(hook, "AsyncSessionLocal", _SessionContext)

    refresh = asyncio.create_task(hook._refresh_zlm_node_secret_index())
    await query_started.wait()
    hook.invalidate_zlm_secret_cache()
    finish_query.set()

    assert await refresh is False
    assert hook._ZLM_NODE_SECRET_INDEX == {}
    assert hook._ZLM_NODE_SECRET_INDEX_UPDATED_AT == -1.0
