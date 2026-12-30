from types import SimpleNamespace

from sqlalchemy import select

from app.api.v1.endpoints.vod import _scope_vod_record_to_tenant
from app.models.asset import Asset
from app.models.record import Record


def _tenant_params(statement):
    return {
        value
        for key, value in statement.compile().params.items()
        if key.startswith("tenant_id")
    }


def test_vod_scope_requires_record_and_asset_to_belong_to_current_tenant():
    statement = select(Record, Asset).join(Asset, Asset.id == Record.asset_id)

    user = SimpleNamespace(is_superuser=False, tenant_id="tenant-a")
    scoped = _scope_vod_record_to_tenant(statement, user)

    assert _tenant_params(scoped) == {"tenant-a"}
    sql = str(scoped.compile())
    assert "records.tenant_id" in sql
    assert "assets.tenant_id" in sql


def test_vod_scope_uses_default_tenant_when_user_tenant_is_empty():
    statement = select(Record, Asset).join(Asset, Asset.id == Record.asset_id)

    user = SimpleNamespace(is_superuser=False, tenant_id=None)
    scoped = _scope_vod_record_to_tenant(statement, user)

    assert _tenant_params(scoped) == {"default"}


def test_vod_scope_does_not_restrict_superusers():
    statement = select(Record, Asset).join(Asset, Asset.id == Record.asset_id)

    user = SimpleNamespace(is_superuser=True, tenant_id="tenant-a")
    scoped = _scope_vod_record_to_tenant(statement, user)

    assert _tenant_params(scoped) == set()
