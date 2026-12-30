import pytest

from app.services import sip_trace_store


class _Scalars:
    def __init__(self, value):
        self.value = value

    def first(self):
        return self.value


class _Result:
    def __init__(self, value):
        self.value = value

    def scalars(self):
        return _Scalars(self.value)


class _Session:
    def __init__(self, *, platform=None, asset=None):
        self.platform = platform
        self.asset = asset

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def execute(self, statement):
        sql = str(statement)
        if "parent_platforms" in sql:
            return _Result(self.platform)
        if "assets" in sql:
            return _Result(self.asset)
        raise AssertionError(f"Unexpected query: {sql}")


@pytest.mark.asyncio
async def test_resolve_tenant_rejects_payload_tenant_conflicting_with_platform(monkeypatch):
    monkeypatch.setattr(
        sip_trace_store,
        "AsyncSessionLocal",
        lambda: _Session(platform=type("Platform", (), {"tenant_id": "tenant-a"})()),
    )

    assert await sip_trace_store._resolve_tenant_id(
        {"tenant_id": "tenant-b", "platform_id": "platform-1"}
    ) is None


@pytest.mark.asyncio
async def test_resolve_tenant_rejects_platform_and_device_tenant_mismatch(monkeypatch):
    monkeypatch.setattr(
        sip_trace_store,
        "AsyncSessionLocal",
        lambda: _Session(
            platform=type("Platform", (), {"tenant_id": "tenant-a"})(),
            asset=type("Asset", (), {"tenant_id": "tenant-b"})(),
        ),
    )

    assert await sip_trace_store._resolve_tenant_id(
        {"platform_id": "platform-1", "device_id": "device-1"}
    ) is None


@pytest.mark.asyncio
async def test_resolve_tenant_uses_matching_authoritative_entities(monkeypatch):
    monkeypatch.setattr(
        sip_trace_store,
        "AsyncSessionLocal",
        lambda: _Session(
            platform=type("Platform", (), {"tenant_id": "tenant-a"})(),
            asset=type("Asset", (), {"tenant_id": "tenant-a"})(),
        ),
    )

    assert await sip_trace_store._resolve_tenant_id(
        {"tenant_id": "tenant-a", "platform_id": "platform-1", "device_id": "device-1"}
    ) == "tenant-a"


@pytest.mark.asyncio
async def test_resolve_tenant_rejects_unresolved_entity_reference(monkeypatch):
    monkeypatch.setattr(sip_trace_store, "AsyncSessionLocal", lambda: _Session())

    assert await sip_trace_store._resolve_tenant_id({"device_id": "unknown-device"}) is None


@pytest.mark.asyncio
async def test_resolve_tenant_preserves_context_only_events():
    assert await sip_trace_store._resolve_tenant_id({"tenant_id": "tenant-a"}) == "tenant-a"
    assert await sip_trace_store._resolve_tenant_id({}) == "default"


@pytest.mark.asyncio
async def test_resolve_tenant_fails_closed_when_database_lookup_raises(monkeypatch):
    class _BrokenSession:
        async def __aenter__(self):
            raise RuntimeError("database unavailable")

        async def __aexit__(self, *_args):
            return False

    monkeypatch.setattr(
        sip_trace_store,
        "AsyncSessionLocal",
        lambda: _BrokenSession(),
    )

    assert await sip_trace_store._resolve_tenant_id(
        {"device_id": "device-1"}
    ) is None
