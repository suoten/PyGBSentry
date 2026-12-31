from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.api import deps
from app.api.v1.endpoints import user_api_keys


def _request(auth_method="api_key", scopes=None):
    request = Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/v1/user-api-keys",
            "raw_path": b"/api/v1/user-api-keys",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }
    )
    request.state.auth_method = auth_method
    request.state.api_key_scopes = scopes or []
    request.state.api_key_id = "parent-key"
    return request


@pytest.mark.asyncio
async def test_management_scope_is_checked_for_api_key(monkeypatch):
    calls = []

    async def capture_scope(request, current_user, db, required_scope):
        calls.append(required_scope)

    monkeypatch.setattr(deps, "_enforce_api_key_scope", capture_scope)
    request = _request()
    user = SimpleNamespace(id="user-1", username="api-user")

    await user_api_keys._enforce_api_key_management_scope(
        request, user, object(), "user_api_keys.create"
    )

    assert calls == ["user_api_keys.create"]


@pytest.mark.asyncio
async def test_restricted_api_key_can_delegate_only_a_subset_of_its_scopes():
    request = _request(scopes=["user_api_keys.create", "records.view"])
    user = SimpleNamespace(id="user-1", username="api-user", tenant_id="tenant-a")

    await user_api_keys._validate_delegated_scopes(
        request, user, object(), ["records.view"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("requested_scopes", [[], ["*"], ["records.manage"]])
async def test_restricted_api_key_cannot_create_more_privileged_child_key(
    monkeypatch, requested_scopes
):
    audits = []

    async def capture_audit(*args, **kwargs):
        audits.append(kwargs)

    monkeypatch.setattr(user_api_keys, "safe_auth_audit", capture_audit)
    request = _request(scopes=["user_api_keys.create", "records.view"])
    user = SimpleNamespace(id="user-1", username="api-user", tenant_id="tenant-a")

    with pytest.raises(HTTPException) as exc_info:
        await user_api_keys._validate_delegated_scopes(
            request, user, object(), requested_scopes
        )

    assert exc_info.value.status_code == 403
    assert any(item.get("detail") == "delegated_scope_escalation" for item in audits)


@pytest.mark.asyncio
async def test_legacy_unrestricted_api_key_can_preserve_existing_delegation_behavior():
    request = _request(scopes=[])
    user = SimpleNamespace(id="user-1", username="legacy-api-user", tenant_id="tenant-a")

    await user_api_keys._validate_delegated_scopes(
        request, user, object(), []
    )


@pytest.mark.asyncio
async def test_jwt_user_scope_delegation_behavior_is_unchanged():
    request = _request(auth_method="jwt", scopes=["records.view"])
    user = SimpleNamespace(id="user-1", username="jwt-user", tenant_id="tenant-a")

    await user_api_keys._validate_delegated_scopes(
        request, user, object(), ["*"]
    )
