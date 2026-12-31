from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.v1.endpoints.user_api_keys import _validate_delegated_scopes


class _Request:
    def __init__(self, auth_method=None, scopes=None):
        self.state = SimpleNamespace(
            auth_method=auth_method,
            api_key_scopes=scopes or [],
        )


@pytest.mark.asyncio
async def test_non_api_key_caller_can_create_key_with_requested_scopes():
    await _validate_delegated_scopes(
        _Request(auth_method="bearer"),
        SimpleNamespace(id="user-1", username="admin", tenant_id="tenant-1"),
        object(),
        ["records.view", "records.manage"],
    )


@pytest.mark.asyncio
async def test_restricted_api_key_can_delegate_subset_of_its_scopes():
    await _validate_delegated_scopes(
        _Request(auth_method="api_key", scopes=["records.view", "devices.view"]),
        SimpleNamespace(id="user-1", username="api-user", tenant_id="tenant-1"),
        object(),
        ["records.view"],
    )


@pytest.mark.asyncio
async def test_wildcard_api_key_can_delegate_requested_scopes():
    await _validate_delegated_scopes(
        _Request(auth_method="api_key", scopes=["*"]),
        SimpleNamespace(id="user-1", username="api-user", tenant_id="tenant-1"),
        object(),
        ["records.manage"],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("requested_scopes", [[], ["*"], ["records.view", "users.manage"]])
async def test_restricted_api_key_cannot_delegate_unrestricted_or_broader_scopes(
    requested_scopes, monkeypatch
):
    audits = []

    async def capture_audit(db, **kwargs):
        audits.append(kwargs)

    monkeypatch.setattr(
        "app.api.v1.endpoints.user_api_keys.safe_auth_audit",
        capture_audit,
    )

    with pytest.raises(HTTPException) as exc_info:
        await _validate_delegated_scopes(
            _Request(auth_method="api_key", scopes=["records.view"]),
            SimpleNamespace(id="user-1", username="api-user", tenant_id="tenant-1"),
            object(),
            requested_scopes,
        )

    assert exc_info.value.status_code == 403
    assert len(audits) == 1
    assert audits[0]["detail"] == "delegated_scope_escalation"
    assert audits[0]["status_code"] == 403
