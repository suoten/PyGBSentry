from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.api import deps
from app.core.api_key import hash_api_key


def _request(headers=()):
    return Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/protected",
            "raw_path": b"/protected",
            "query_string": b"",
            "headers": list(headers),
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }
    )


class _Scalars:
    def __init__(self, *, all_items=None, first_item=None):
        self._all_items = all_items or []
        self._first_item = first_item

    def all(self):
        return self._all_items

    def first(self):
        return self._first_item


class _Result:
    def __init__(self, *, all_items=None, first_item=None):
        self._scalars = _Scalars(all_items=all_items, first_item=first_item)

    def scalars(self):
        return self._scalars


class _KeyUsageSession:
    def __init__(self):
        self.executed = 0
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def execute(self, statement):
        self.executed += 1

    async def commit(self):
        self.committed = True


class _AuthDB:
    def __init__(self, results):
        self.results = iter(results)
        self.executed = 0

    async def execute(self, statement):
        self.executed += 1
        return next(self.results)


@pytest.mark.asyncio
async def test_api_key_authenticates_when_bearer_token_is_absent(monkeypatch):
    raw_key = "high-entropy-test-secret"
    api_key = f"pgs_testpref.{raw_key}"
    user_api_key = SimpleNamespace(
        id="key-id",
        key_prefix="testpref",
        hashed_key=hash_api_key(raw_key, deps.settings.SECRET_KEY),
        is_active=True,
        revoked_at=None,
        expires_at=None,
        user_id="user-id",
        tenant_id="tenant-a",
    )
    user = SimpleNamespace(id="user-id", is_active=True, username="api-user", tenant_id="tenant-a")
    db = _AuthDB([_Result(all_items=[user_api_key]), _Result(first_item=user)])
    usage_session = _KeyUsageSession()

    async def no_audit(*args, **kwargs):
        return None

    monkeypatch.setattr(deps, "safe_auth_audit", no_audit)
    monkeypatch.setattr("app.db.session.AsyncSessionLocal", lambda: usage_session)

    result = await deps.get_current_user(
        request=_request([(b"x-api-key", api_key.encode())]),
        db=db,
        token=None,
    )

    assert result is user
    assert user.tenant_id == "tenant-a"
    assert db.executed == 2
    assert usage_session.executed == 1
    assert usage_session.committed is True


@pytest.mark.asyncio
async def test_missing_bearer_cookie_and_api_key_is_unauthorized():
    db = _AuthDB([])

    with pytest.raises(HTTPException) as exc_info:
        await deps.get_current_user(request=_request(), db=db, token=None)

    assert exc_info.value.status_code == 401
    assert db.executed == 0


@pytest.mark.asyncio
async def test_invalid_bearer_does_not_fall_back_to_api_key(monkeypatch):
    from jwt import InvalidTokenError

    async def reject_token(token):
        raise InvalidTokenError("invalid token")

    async def no_audit(*args, **kwargs):
        return None

    monkeypatch.setattr(deps.security, "verify_token_async", reject_token)
    monkeypatch.setattr(deps, "safe_auth_audit", no_audit)
    db = _AuthDB([])

    with pytest.raises(HTTPException) as exc_info:
        await deps.get_current_user(
            request=_request([(b"x-api-key", b"pgs_testpref.valid-key")]),
            db=db,
            token="invalid-bearer",
        )

    assert exc_info.value.status_code == 401
    assert db.executed == 0


@pytest.mark.asyncio
async def test_api_key_cannot_override_subject_user_tenant(monkeypatch):
    raw_key = "high-entropy-test-secret"
    api_key = f"pgs_testpref.{raw_key}"
    user_api_key = SimpleNamespace(
        id="key-id",
        key_prefix="testpref",
        hashed_key=hash_api_key(raw_key, deps.settings.SECRET_KEY),
        is_active=True,
        revoked_at=None,
        expires_at=None,
        user_id="user-id",
        tenant_id="tenant-a",
    )
    user = SimpleNamespace(
        id="user-id",
        username="api-user",
        is_active=True,
        tenant_id="tenant-b",
    )
    db = _AuthDB([_Result(all_items=[user_api_key]), _Result(first_item=user)])
    audits = []

    async def capture_audit(*args, **kwargs):
        audits.append(kwargs)

    monkeypatch.setattr(deps, "safe_auth_audit", capture_audit)

    with pytest.raises(HTTPException) as exc_info:
        await deps.get_current_user(
            request=_request([(b"x-api-key", api_key.encode())]),
            db=db,
            token=None,
        )

    assert exc_info.value.status_code == 401
    assert user.tenant_id == "tenant-b"
    assert any(item.get("detail") == "tenant_mismatch" for item in audits)
    assert db.executed == 2
