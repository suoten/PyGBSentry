import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api.v1.endpoints import vod


class _Scalars:
    def __init__(self, row):
        self.row = row

    def first(self):
        return self.row


class _Result:
    def __init__(self, row):
        self.row = row

    def scalars(self):
        return _Scalars(self.row)


class _DB:
    def __init__(self, row):
        self.row = row
        self.statements = []
        self.events = []

    async def execute(self, statement):
        self.statements.append(statement)
        return _Result(self.row)

    async def delete(self, row):
        self.events.append(("delete", row))

    async def commit(self):
        self.events.append(("commit", None))


def _channel(tenant_id="tenant-b"):
    return SimpleNamespace(
        id="channel-foreign",
        tenant_id=tenant_id,
        file_name=f"{tenant_id}/0123456789abcdef.mp4",
    )


@pytest.mark.asyncio
async def test_mp4_delete_hides_foreign_tenant_channel_before_side_effects(monkeypatch):
    db = _DB(None)
    remove_file = AsyncMock()
    close_stream = AsyncMock()
    monkeypatch.setattr(vod, "_remove_vod_mp4_file", remove_file)
    monkeypatch.setitem(
        sys.modules,
        "app.services.stream_session_service",
        SimpleNamespace(close_stream=close_stream),
    )

    with pytest.raises(HTTPException) as exc:
        await vod.delete_mp4_vod_channel(
            "channel-foreign",
            db,
            SimpleNamespace(is_superuser=False, tenant_id="tenant-a"),
        )

    assert exc.value.status_code == 404
    params = db.statements[0].compile().params
    assert "tenant_id_1" in params.values()
    assert "tenant-a" in params.values()
    remove_file.assert_not_awaited()
    close_stream.assert_not_awaited()
    assert db.events == []


@pytest.mark.asyncio
async def test_mp4_delete_allows_superuser_and_removes_file_before_metadata(monkeypatch):
    row = _channel()
    db = _DB(row)
    events = []
    close_stream = AsyncMock()
    monkeypatch.setattr(vod, "_vod_mp4_abs_path", lambda tenant, name: f"/vod/{tenant}/{name}")
    monkeypatch.setattr(
        vod,
        "_remove_vod_mp4_file",
        lambda path: events.append(("remove_file", path)),
    )
    monkeypatch.setitem(
        sys.modules,
        "app.services.stream_session_service",
        SimpleNamespace(close_stream=close_stream),
    )
    original_delete = db.delete

    async def record_delete(channel):
        events.append(("delete_row", channel))
        await original_delete(channel)

    monkeypatch.setattr(db, "delete", record_delete)

    result = await vod.delete_mp4_vod_channel(
        "channel-foreign",
        db,
        SimpleNamespace(is_superuser=True, tenant_id="tenant-a"),
    )

    assert result == {"ok": True}
    assert not any("tenant_id" in key for key in db.statements[0].compile().params)
    assert events[0] == ("remove_file", "/vod/tenant-b/tenant-b/0123456789abcdef.mp4")
    assert events[1] == ("delete_row", row)
    assert [event[0] for event in db.events] == ["delete", "commit"]
    close_stream.assert_awaited_once()
