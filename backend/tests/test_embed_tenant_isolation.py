from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.v1.endpoints import embed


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


class _DB:
    def __init__(self, value=None):
        self.value = value
        self.statement = None

    async def execute(self, statement):
        self.statement = statement
        return _Result(self.value)


@pytest.mark.asyncio
async def test_resolve_embed_link_scopes_channel_lookup_to_token_tenant(monkeypatch):
    monkeypatch.setattr(
        embed,
        "verify_embed_token",
        lambda _token: {"tenant": "tenant-a", "channel": "channel-1", "exp": 2_000_000_000},
    )
    db = _DB()

    with pytest.raises(HTTPException) as exc_info:
        await embed.resolve_embed_link(SimpleNamespace(token="signed-token"), db)

    assert exc_info.value.status_code == 404
    assert "resources.tenant_id" in str(db.statement)
    assert "tenant-a" in db.statement.compile().params.values()


@pytest.mark.asyncio
async def test_superuser_embed_link_uses_channel_tenant_in_token(monkeypatch):
    resource = SimpleNamespace(gb_id="channel-1", tenant_id="tenant-b")
    db = _DB(resource)
    issued = {}

    def _issue_embed_token(tenant_id, channel_id, ttl_hours, issued_by=""):
        issued.update(
            tenant_id=tenant_id,
            channel_id=channel_id,
            ttl_hours=ttl_hours,
            issued_by=issued_by,
        )
        return "signed-token", 2_000_000_000

    monkeypatch.setattr(embed, "issue_embed_token", _issue_embed_token)
    monkeypatch.setattr(embed.settings, "STREAM_EMBED_MAX_TTL_HOURS", 168)
    user = SimpleNamespace(tenant_id="default", is_superuser=True, username="root")

    response = await embed.create_embed_link(
        SimpleNamespace(channel_id="channel-1", ttl_hours=24),
        SimpleNamespace(base_url="https://example.test/"),
        db,
        user,
    )

    assert issued["tenant_id"] == "tenant-b"
    assert response["embed_url"].startswith("https://example.test/embed/play#token=")
    assert "?token=" not in response["embed_url"]
    assert issued["channel_id"] == "channel-1"


@pytest.mark.asyncio
async def test_revoke_embed_token_persists_jti_for_same_tenant(monkeypatch):
    claims = {
        "tenant": "tenant-a",
        "channel": "channel-1",
        "jti": "embed-jti-123",
        "exp": 2_000_000_000,
    }
    monkeypatch.setattr(embed, "verify_embed_token", lambda _token: claims)
    resource = SimpleNamespace(gb_id="channel-1", tenant_id="tenant-a")

    class _RevocationDB(_DB):
        def __init__(self):
            super().__init__(resource)
            self.added = None
            self.committed = False

        async def get(self, model, jti):
            assert model is embed.EmbedTokenRevocation
            assert jti == "embed-jti-123"
            return None

        def add(self, row):
            self.added = row

        async def commit(self):
            self.committed = True

    db = _RevocationDB()
    user = SimpleNamespace(is_superuser=False, tenant_id="tenant-a", id="user-123")
    result = await embed.revoke_embed_link(SimpleNamespace(token="signed-token"), db, user)

    assert result == {"revoked": True, "already_revoked": False}
    assert db.committed is True
    assert db.added.jti == "embed-jti-123"
    assert db.added.tenant_id == "tenant-a"
    assert db.added.channel_id == "channel-1"
    assert db.added.revoked_by == "user-123"
    assert "tenant-a" in db.statement.compile().params.values()


@pytest.mark.asyncio
async def test_revoke_embed_token_rejects_other_tenant(monkeypatch):
    monkeypatch.setattr(
        embed,
        "verify_embed_token",
        lambda _token: {
            "tenant": "tenant-a",
            "channel": "channel-1",
            "jti": "embed-jti-123",
            "exp": 2_000_000_000,
        },
    )
    db = _DB()
    user = SimpleNamespace(is_superuser=False, tenant_id="tenant-b", id="user-456")

    with pytest.raises(HTTPException) as exc_info:
        await embed.revoke_embed_link(SimpleNamespace(token="signed-token"), db, user)

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_revoked_embed_token_is_rejected_during_resolve():
    class _RevokedDB:
        async def get(self, model, jti):
            assert model is embed.EmbedTokenRevocation
            assert jti == "revoked-jti"
            return SimpleNamespace(jti=jti)

    with pytest.raises(HTTPException) as exc_info:
        await embed._ensure_embed_token_not_revoked(_RevokedDB(), {"jti": "revoked-jti"})

    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_legacy_embed_token_without_jti_remains_compatible():
    class _LegacyDB:
        async def get(self, *_args):
            raise AssertionError("legacy token must not perform revocation lookup")

    await embed._ensure_embed_token_not_revoked(_LegacyDB(), {"tenant": "tenant-a", "channel": "channel-1"})
