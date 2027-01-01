import pytest

from app.api.v1.endpoints import vod


def test_mp4_file_removal_returns_false_when_file_is_already_missing(monkeypatch):
    def missing(_path):
        raise FileNotFoundError

    monkeypatch.setattr(vod._os, "remove", missing)

    assert vod._remove_vod_mp4_file("/vod/tenant/channel.mp4") is False


def test_mp4_file_removal_returns_true_after_success(monkeypatch):
    removed = []
    monkeypatch.setattr(vod._os, "remove", lambda path: removed.append(path))

    assert vod._remove_vod_mp4_file("/vod/tenant/channel.mp4") is True
    assert removed == ["/vod/tenant/channel.mp4"]


def test_mp4_file_removal_propagates_permission_errors(monkeypatch):
    def denied(_path):
        raise PermissionError("permission denied")

    monkeypatch.setattr(vod._os, "remove", denied)

    with pytest.raises(PermissionError):
        vod._remove_vod_mp4_file("/vod/tenant/channel.mp4")


@pytest.mark.asyncio
async def test_delete_endpoint_retains_channel_metadata_when_file_removal_fails(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    import sys

    from fastapi import HTTPException

    row = SimpleNamespace(
        id="channel-1",
        tenant_id="tenant-1",
        file_name="tenant-1/0123456789abcdef.mp4",
    )

    class _Scalars:
        def first(self):
            return row

    class _Result:
        def scalars(self):
            return _Scalars()

    class _DB:
        deleted = False
        committed = False

        async def execute(self, _statement):
            return _Result()

        async def delete(self, _row):
            self.deleted = True

        async def commit(self):
            self.committed = True

    db = _DB()
    user = SimpleNamespace(is_superuser=False, tenant_id="tenant-1")
    monkeypatch.setattr(vod, "_vod_mp4_abs_path", lambda *_args: "/vod/tenant-1/file.mp4")
    monkeypatch.setattr(
        vod,
        "_remove_vod_mp4_file",
        lambda _path: (_ for _ in ()).throw(PermissionError("permission denied")),
    )
    monkeypatch.setitem(
        sys.modules,
        "app.services.stream_session_service",
        SimpleNamespace(close_stream=AsyncMock()),
    )

    with pytest.raises(HTTPException) as exc:
        await vod.delete_mp4_vod_channel("channel-1", db, user)

    assert exc.value.status_code == 500
    assert db.deleted is False
    assert db.committed is False
