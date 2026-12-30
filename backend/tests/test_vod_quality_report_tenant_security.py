from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api.v1.endpoints import vod


class _Result:
    def __init__(self, row):
        self.row = row

    def first(self):
        return self.row


class _DB:
    def __init__(self, row):
        self.row = row
        self.execute = AsyncMock(side_effect=self._execute)

    async def _execute(self, statement):
        tenant_filters = [
            value
            for key, value in statement.compile().params.items()
            if key.startswith("tenant_id")
        ]
        if self.row and tenant_filters:
            record, asset = self.row
            if [record.tenant_id, asset.tenant_id] != tenant_filters:
                return _Result(None)
        return _Result(self.row)


def _session(record_id="record-1"):
    return SimpleNamespace(
        record_id=record_id,
        current_source_index=0,
        quality_metrics=SimpleNamespace(
            source_url="https://media.example/video.mp4",
            quality_level=SimpleNamespace(value="good"),
            score=90.0,
            buffer_state=SimpleNamespace(value="healthy"),
        ),
    )


def _report():
    return vod.VodQualityReport(
        session_id="session-1",
        current_time=12.0,
        buffer_duration_ms=1500.0,
        bitrate_kbps=2048.0,
        fps=25.0,
        dropped_frames=0,
        error_count=0,
    )


@pytest.mark.asyncio
async def test_quality_report_updates_session_owned_by_current_tenant(monkeypatch):
    session = _session()
    db = _DB((SimpleNamespace(tenant_id="tenant-a"), SimpleNamespace(tenant_id="tenant-a")))
    get_session = AsyncMock(side_effect=[session, session])
    update_metrics = AsyncMock()
    monkeypatch.setattr(vod.vod_quality_monitor, "get_session", get_session)
    monkeypatch.setattr(vod.vod_quality_monitor, "update_metrics", update_metrics)

    response = await vod.vod_quality_report(
        _report(), db, SimpleNamespace(is_superuser=False, tenant_id="tenant-a")
    )

    assert response["received"] is True
    assert response["suggestion"]["quality_level"] == "good"
    update_metrics.assert_awaited_once()
    metrics = update_metrics.await_args.args[1]
    assert metrics.record_id == "record-1"
    assert metrics.source_url == "https://media.example/video.mp4"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "record_tenant,asset_tenant",
    [("tenant-b", "tenant-a"), ("tenant-a", "tenant-b"), ("tenant-b", "tenant-b")],
)
async def test_quality_report_rejects_foreign_tenant_session(
    monkeypatch, record_tenant, asset_tenant
):
    session = _session()
    db = _DB((SimpleNamespace(tenant_id=record_tenant), SimpleNamespace(tenant_id=asset_tenant)))
    get_session = AsyncMock(return_value=session)
    update_metrics = AsyncMock()
    monkeypatch.setattr(vod.vod_quality_monitor, "get_session", get_session)
    monkeypatch.setattr(vod.vod_quality_monitor, "update_metrics", update_metrics)

    with pytest.raises(HTTPException) as exc:
        await vod.vod_quality_report(
            _report(), db, SimpleNamespace(is_superuser=False, tenant_id="tenant-a")
        )

    assert exc.value.status_code == 404
    update_metrics.assert_not_awaited()


@pytest.mark.asyncio
async def test_quality_report_rejects_unknown_session_without_database_lookup(monkeypatch):
    db = _DB(None)
    get_session = AsyncMock(return_value=None)
    update_metrics = AsyncMock()
    monkeypatch.setattr(vod.vod_quality_monitor, "get_session", get_session)
    monkeypatch.setattr(vod.vod_quality_monitor, "update_metrics", update_metrics)

    with pytest.raises(HTTPException) as exc:
        await vod.vod_quality_report(
            _report(), db, SimpleNamespace(is_superuser=False, tenant_id="tenant-a")
        )

    assert exc.value.status_code == 404
    db.execute.assert_not_awaited()
    update_metrics.assert_not_awaited()


@pytest.mark.asyncio
async def test_quality_report_allows_superuser_for_existing_session(monkeypatch):
    session = _session()
    db = _DB((SimpleNamespace(tenant_id="tenant-b"), SimpleNamespace(tenant_id="tenant-b")))
    get_session = AsyncMock(side_effect=[session, session])
    update_metrics = AsyncMock()
    monkeypatch.setattr(vod.vod_quality_monitor, "get_session", get_session)
    monkeypatch.setattr(vod.vod_quality_monitor, "update_metrics", update_metrics)

    response = await vod.vod_quality_report(
        _report(), db, SimpleNamespace(is_superuser=True, tenant_id="tenant-a")
    )

    assert response["received"] is True
    update_metrics.assert_awaited_once()


@pytest.mark.asyncio
async def test_quality_report_rejects_session_closed_during_update(monkeypatch):
    session = _session()
    db = _DB((SimpleNamespace(tenant_id="tenant-a"), SimpleNamespace(tenant_id="tenant-a")))
    get_session = AsyncMock(side_effect=[session, None])
    update_metrics = AsyncMock()
    monkeypatch.setattr(vod.vod_quality_monitor, "get_session", get_session)
    monkeypatch.setattr(vod.vod_quality_monitor, "update_metrics", update_metrics)

    with pytest.raises(HTTPException) as exc:
        await vod.vod_quality_report(
            _report(), db, SimpleNamespace(is_superuser=False, tenant_id="tenant-a")
        )

    assert exc.value.status_code == 404
    update_metrics.assert_awaited_once()
