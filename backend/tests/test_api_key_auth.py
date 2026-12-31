from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.api import deps
from app.core.api_key import hash_api_key


def _request(headers=(), client=("127.0.0.1", 12345)):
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
            "client": client,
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



@pytest.mark.asyncio
async def test_api_key_ip_allowlist_accepts_matching_client(monkeypatch):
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
        allowed_ips='["192.0.2.0/24"]',
        scopes='["records.view"]',
    )
    user = SimpleNamespace(id="user-id", is_active=True, username="api-user", tenant_id="tenant-a")
    db = _AuthDB([_Result(all_items=[user_api_key]), _Result(first_item=user)])
    usage_session = _KeyUsageSession()

    async def no_audit(*args, **kwargs):
        return None

    monkeypatch.setattr(deps, "safe_auth_audit", no_audit)
    monkeypatch.setattr("app.db.session.AsyncSessionLocal", lambda: usage_session)

    result = await deps.get_current_user(
        request=_request([(b"x-api-key", api_key.encode())], client=("192.0.2.42", 12345)),
        db=db,
        token=None,
    )

    assert result is user
    assert user.tenant_id == "tenant-a"


@pytest.mark.asyncio
async def test_api_key_ip_allowlist_rejects_non_matching_client(monkeypatch):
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
        allowed_ips='["192.0.2.0/24"]',
        scopes="[]",
    )
    user = SimpleNamespace(id="user-id", is_active=True, username="api-user", tenant_id="tenant-a")
    db = _AuthDB([_Result(all_items=[user_api_key]), _Result(first_item=user)])
    audits = []

    async def capture_audit(*args, **kwargs):
        audits.append(kwargs)

    monkeypatch.setattr(deps, "safe_auth_audit", capture_audit)

    with pytest.raises(HTTPException) as exc_info:
        await deps.get_current_user(
            request=_request([(b"x-api-key", api_key.encode())], client=("198.51.100.10", 12345)),
            db=db,
            token=None,
        )

    assert exc_info.value.status_code == 401
    assert any(item.get("detail") == "ip_not_allowed" for item in audits)


@pytest.mark.asyncio
async def test_api_key_ip_allowlist_invalid_configuration_fails_closed(monkeypatch):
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
        allowed_ips='["not-an-ip"]',
        scopes="[]",
    )
    user = SimpleNamespace(id="user-id", is_active=True, username="api-user", tenant_id="tenant-a")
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
    assert any(item.get("detail") == "invalid_ip_allowlist" for item in audits)


@pytest.mark.asyncio
async def test_api_key_scope_limits_superuser_permission_dependency(monkeypatch):
    from app.api.deps import require_permission

    async def no_audit(*args, **kwargs):
        return None

    monkeypatch.setattr(deps, "safe_auth_audit", no_audit)
    request = _request()
    request.state.auth_method = "api_key"
    request.state.api_key_id = "key-id"
    request.state.api_key_scopes = ["records.view"]
    superuser = SimpleNamespace(is_superuser=True, tenant_id="tenant-a", username="root")

    checker = require_permission("records.manage")
    with pytest.raises(HTTPException) as exc_info:
        await checker(request=request, current_user=superuser, db=_AuthDB([]))

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_api_key_scope_allows_matching_superuser_permission():
    from app.api.deps import require_permission

    request = _request()
    request.state.auth_method = "api_key"
    request.state.api_key_id = "key-id"
    request.state.api_key_scopes = ["records.view"]
    superuser = SimpleNamespace(is_superuser=True, tenant_id="tenant-a", username="root")

    result = await require_permission("records.view")(
        request=request,
        current_user=superuser,
        db=_AuthDB([]),
    )

    assert result is superuser



@pytest.mark.asyncio
async def test_empty_api_key_scopes_preserve_legacy_unrestricted_permissions():
    from app.api.deps import require_permission

    request = _request()
    request.state.auth_method = "api_key"
    request.state.api_key_id = "legacy-key"
    request.state.api_key_scopes = []
    superuser = SimpleNamespace(is_superuser=True, tenant_id="tenant-a", username="root")

    result = await require_permission("records.manage")(
        request=request,
        current_user=superuser,
        db=_AuthDB([]),
    )

    assert result is superuser



@pytest.mark.asyncio
async def test_restricted_api_key_scope_cannot_bypass_legacy_role_guard(monkeypatch):
    async def no_audit(*args, **kwargs):
        return None

    monkeypatch.setattr(deps, "safe_auth_audit", no_audit)
    request = _request()
    request.state.auth_method = "api_key"
    request.state.api_key_id = "scoped-key"
    request.state.api_key_scopes = ["records.view"]
    superuser = SimpleNamespace(is_superuser=True, tenant_id="tenant-a", username="root")

    with pytest.raises(HTTPException) as exc_info:
        await deps.require_roles(["admin"])(request=request, current_user=superuser, db=_AuthDB([]))

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_wildcard_api_key_scope_can_use_legacy_role_guard():
    request = _request()
    request.state.auth_method = "api_key"
    request.state.api_key_id = "wildcard-key"
    request.state.api_key_scopes = ["*"]
    superuser = SimpleNamespace(is_superuser=True, tenant_id="tenant-a", username="root")

    result = await deps.require_roles(["admin"])(request=request, current_user=superuser, db=_AuthDB([]))

    assert result is superuser


@pytest.mark.asyncio
async def test_restricted_api_key_scope_cannot_bypass_superuser_guard(monkeypatch):
    async def no_audit(*args, **kwargs):
        return None

    monkeypatch.setattr(deps, "safe_auth_audit", no_audit)
    request = _request()
    request.state.auth_method = "api_key"
    request.state.api_key_id = "scoped-key"
    request.state.api_key_scopes = ["records.view"]
    superuser = SimpleNamespace(is_superuser=True, tenant_id="tenant-a", username="root")

    with pytest.raises(HTTPException) as exc_info:
        await deps.get_current_active_superuser(request=request, current_user=superuser, db=_AuthDB([]))

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_wildcard_api_key_scope_can_use_superuser_guard():
    request = _request()
    request.state.auth_method = "api_key"
    request.state.api_key_id = "wildcard-key"
    request.state.api_key_scopes = ["*"]
    superuser = SimpleNamespace(is_superuser=True, tenant_id="tenant-a", username="root")

    result = await deps.get_current_active_superuser(request=request, current_user=superuser, db=_AuthDB([]))

    assert result is superuser


@pytest.mark.asyncio
async def test_api_key_invalid_expiry_fails_closed_and_is_audited(monkeypatch):
    from app.api import deps

    raw_key = "high-entropy-test-secret"
    api_key = f"pgs_testpref.{raw_key}"
    user_api_key = SimpleNamespace(
        id="key-id",
        key_prefix="testpref",
        hashed_key=hash_api_key(raw_key, deps.settings.SECRET_KEY),
        is_active=True,
        revoked_at=None,
        expires_at="not-a-valid-datetime",
        user_id="user-id",
        tenant_id="tenant-a",
        allowed_ips="[]",
        scopes="[]",
    )
    db = _AuthDB([_Result(all_items=[user_api_key])])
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
    assert db.executed == 1
    assert any(item.get("detail") == "invalid_expiry" for item in audits)


@pytest.mark.asyncio
async def test_api_key_expired_naive_datetime_is_rejected(monkeypatch):
    from datetime import datetime
    from app.api import deps

    raw_key = "high-entropy-test-secret"
    api_key = f"pgs_testpref.{raw_key}"
    user_api_key = SimpleNamespace(
        id="key-id",
        key_prefix="testpref",
        hashed_key=hash_api_key(raw_key, deps.settings.SECRET_KEY),
        is_active=True,
        revoked_at=None,
        expires_at=datetime(2000, 1, 1),
        user_id="user-id",
        tenant_id="tenant-a",
        allowed_ips="[]",
        scopes="[]",
    )
    db = _AuthDB([_Result(all_items=[user_api_key])])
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
    assert db.executed == 1
    assert any(item.get("detail") == "expired" for item in audits)
