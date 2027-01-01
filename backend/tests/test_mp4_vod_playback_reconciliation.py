import asyncio
from types import SimpleNamespace

import pytest

from app.services import mp4_vod_playback
from app.services.mp4_vod_reconciliation import build_mp4_vod_reconciliation_report


class _Response:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {"code": 0, "data": []}

    def json(self):
        return self._payload


class _Client:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    async def post(self, url, *, data, timeout):
        self.calls.append((url, data, timeout))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def _node(node_id):
    return SimpleNamespace(id=node_id, host="127.0.0.1", http_port=8080, secret="node-secret")


@pytest.mark.asyncio
async def test_playback_inventory_collects_mp4_app_streams_without_leaking_secret(monkeypatch):
    client = _Client(
        [
            _Response(
                payload={
                    "code": 0,
                    "data": [
                        {
                            "app": "vod",
                            "stream": "mp4_channel-1",
                            "originUrl": "file:///srv/vod/tenant-a/video.mp4",
                            "originTypeStr": "mp4",
                            "readerCount": 1,
                        },
                        {"app": "live", "stream": "unrelated"},
                    ],
                }
            )
        ]
    )

    async def get_client():
        return client

    monkeypatch.setattr(mp4_vod_playback, "_get_zlm_client", get_client)
    result = await mp4_vod_playback.collect_mp4_playback_inventory([_node("node-1")], "vod")

    assert result["status"] == "complete"
    assert result["media"] == [
        {
            "node_id": "node-1",
            "app": "vod",
            "stream": "mp4_channel-1",
            "origin_url": "file:///srv/vod/tenant-a/video.mp4",
            "origin_type": "mp4",
            "reader_count": 1,
        }
    ]
    assert client.calls == [
        (
            "http://127.0.0.1:8080/index/api/getMediaList",
            {"secret": "node-secret"},
            3.0,
        )
    ]
    assert "node-secret" not in client.calls[0][0]


@pytest.mark.asyncio
async def test_playback_inventory_does_not_treat_failed_node_as_empty(monkeypatch):
    client = _Client([TimeoutError("node timed out")])

    async def get_client():
        return client

    monkeypatch.setattr(mp4_vod_playback, "_get_zlm_client", get_client)
    result = await mp4_vod_playback.collect_mp4_playback_inventory([_node("node-1")], "vod")

    assert result["status"] == "unavailable"
    assert result["nodes"][0]["status"] == "unavailable"
    assert result["media"] == []


@pytest.mark.asyncio
async def test_playback_inventory_marks_partial_when_one_storage_node_is_unreachable(monkeypatch):
    client = _Client(
        [
            _Response(payload={"code": 0, "data": []}),
            TimeoutError("node timed out"),
        ]
    )

    async def get_client():
        return client

    monkeypatch.setattr(mp4_vod_playback, "_get_zlm_client", get_client)
    result = await mp4_vod_playback.collect_mp4_playback_inventory(
        [_node("node-1"), _node("node-2")],
        "vod",
    )

    assert result["status"] == "partial"
    assert [item["status"] for item in result["nodes"]] == ["complete", "unavailable"]


@pytest.mark.asyncio
async def test_playback_inventory_bounds_node_query_concurrency(monkeypatch):
    active = 0
    maximum_active = 0

    class SlowClient:
        async def post(self, _url, *, data, timeout):
            nonlocal active, maximum_active
            active += 1
            maximum_active = max(maximum_active, active)
            await asyncio.sleep(0.01)
            active -= 1
            return _Response()

    async def get_client():
        return SlowClient()

    monkeypatch.setattr(mp4_vod_playback, "_get_zlm_client", get_client)
    result = await mp4_vod_playback.collect_mp4_playback_inventory(
        [_node(f"node-{index}") for index in range(6)],
        "vod",
        max_concurrency=2,
    )

    assert result["status"] == "complete"
    assert maximum_active == 2


@pytest.mark.asyncio
async def test_playback_inventory_rejects_invalid_zlm_payload(monkeypatch):
    client = _Client([_Response(payload={"code": 0, "data": {}})])

    async def get_client():
        return client

    monkeypatch.setattr(mp4_vod_playback, "_get_zlm_client", get_client)
    result = await mp4_vod_playback.collect_mp4_playback_inventory([_node("node-1")], "vod")

    assert result["status"] == "unavailable"
    assert result["nodes"][0]["reason"] == "invalid_media_list"


def test_reconciliation_marks_file_active_when_zlm_origin_path_matches(tmp_path):
    tenant = tmp_path / "tenant-a"
    tenant.mkdir()
    media_file = tenant / "0123456789abcdef.mp4"
    media_file.write_bytes(b"video")

    report = build_mp4_vod_reconciliation_report(
        [],
        str(tmp_path),
        tenant_id="tenant-a",
        playback_inventory={
            "status": "complete",
            "app": "vod",
            "nodes": [{"node_id": "node-1", "status": "complete"}],
            "media": [
                {
                    "app": "vod",
                    "stream": "mp4_orphan",
                    "origin_url": media_file.as_uri(),
                    "origin_type": "mp4",
                }
            ],
        },
    )

    item = report["items"][0]
    assert item["status"] == "active_playback"
    assert item["playback_state"] == "active"
    assert item["safe_to_delete"] is False
    assert report["summary"]["active_playback"] == 1


def test_reconciliation_keeps_orphan_uncertain_when_any_node_is_unavailable(tmp_path):
    tenant = tmp_path / "tenant-a"
    tenant.mkdir()
    (tenant / "0123456789abcdef.mp4").write_bytes(b"video")

    report = build_mp4_vod_reconciliation_report(
        [],
        str(tmp_path),
        tenant_id="tenant-a",
        playback_inventory={
            "status": "partial",
            "app": "vod",
            "nodes": [
                {"node_id": "node-1", "status": "complete"},
                {"node_id": "node-2", "status": "unavailable"},
            ],
            "media": [],
        },
    )

    assert report["items"][0]["status"] == "uncertain"
    assert report["items"][0]["playback_state"] == "unknown"
    assert report["safe_to_delete"] is False


def test_reconciliation_marks_orphan_only_after_complete_playback_scan(tmp_path):
    tenant = tmp_path / "tenant-a"
    tenant.mkdir()
    (tenant / "0123456789abcdef.mp4").write_bytes(b"video")

    report = build_mp4_vod_reconciliation_report(
        [],
        str(tmp_path),
        tenant_id="tenant-a",
        playback_inventory={
            "status": "complete",
            "app": "vod",
            "nodes": [{"node_id": "node-1", "status": "complete"}],
            "media": [],
        },
    )

    assert report["items"][0]["status"] == "orphan_candidate"
    assert report["items"][0]["playback_state"] == "inactive"
    assert report["items"][0]["safe_to_delete"] is False


def test_reconciliation_marks_channel_playback_by_full_channel_stream_id(tmp_path):
    tenant = tmp_path / "tenant-a"
    tenant.mkdir()
    (tenant / "0123456789abcdef.mp4").write_bytes(b"video")
    channel_id = "0123456789abcdef0123456789abcdef"

    report = build_mp4_vod_reconciliation_report(
        [
            SimpleNamespace(
                id=channel_id,
                tenant_id="tenant-a",
                file_name="tenant-a/0123456789abcdef.mp4",
                file_size=5,
            )
        ],
        str(tmp_path),
        tenant_id="tenant-a",
        playback_inventory={
            "status": "complete",
            "app": "vod",
            "nodes": [{"node_id": "node-1", "status": "complete"}],
            "media": [{"app": "vod", "stream": f"mp4_{channel_id}", "origin_url": "", "origin_type": "mp4"}],
        },
    )

    assert report["items"][0]["playback_state"] == "active"


def test_reconciliation_keeps_unmapped_mp4_origin_uncertain(tmp_path):
    tenant = tmp_path / "tenant-a"
    tenant.mkdir()
    (tenant / "0123456789abcdef.mp4").write_bytes(b"video")

    report = build_mp4_vod_reconciliation_report(
        [],
        str(tmp_path),
        tenant_id="tenant-a",
        playback_inventory={
            "status": "complete",
            "app": "vod",
            "nodes": [{"node_id": "node-1", "status": "complete"}],
            "media": [{"app": "vod", "stream": "other", "origin_url": "", "origin_type": "mp4"}],
        },
    )

    assert report["items"][0]["status"] == "uncertain"


def test_reconciliation_marks_orphan_with_active_upload_lease(tmp_path):
    from app.services.mp4_vod_upload_lease import create_upload_lease

    tenant = tmp_path / "tenant-a"
    tenant.mkdir()
    media_file = tenant / "0123456789abcdef.mp4"
    media_file.write_bytes(b"partial")
    create_upload_lease(
        media_file,
        tenant_id="tenant-a",
        file_name="tenant-a/0123456789abcdef.mp4",
    )

    report = build_mp4_vod_reconciliation_report(
        [],
        str(tmp_path),
        tenant_id="tenant-a",
        playback_inventory={
            "status": "complete",
            "app": "vod",
            "nodes": [{"node_id": "node-1", "status": "complete"}],
            "media": [],
        },
    )

    item = report["items"][0]
    assert item["status"] == "active_upload"
    assert item["upload_state"] == "active"
    assert item["safe_to_delete"] is False
    assert report["summary"]["active_upload"] == 1


def test_reconciliation_reports_upload_lease_before_first_file_chunk(tmp_path):
    from app.services.mp4_vod_upload_lease import create_upload_lease

    tenant = tmp_path / "tenant-a"
    tenant.mkdir()
    media_file = tenant / "0123456789abcdef.mp4"
    create_upload_lease(
        media_file,
        tenant_id="tenant-a",
        file_name="tenant-a/0123456789abcdef.mp4",
    )

    report = build_mp4_vod_reconciliation_report(
        [],
        str(tmp_path),
        tenant_id="tenant-a",
        playback_inventory={"status": "complete", "app": "vod", "nodes": [], "media": []},
    )

    assert report["items"][0]["status"] == "active_upload"
    assert report["items"][0]["file_name"] == "tenant-a/0123456789abcdef.mp4"
    assert report["safe_to_delete"] is False


def test_reconciliation_keeps_expired_upload_lease_uncertain(tmp_path):
    from app.services.mp4_vod_upload_lease import create_upload_lease

    tenant = tmp_path / "tenant-a"
    tenant.mkdir()
    media_file = tenant / "0123456789abcdef.mp4"
    media_file.write_bytes(b"partial")
    create_upload_lease(
        media_file,
        tenant_id="tenant-a",
        file_name="tenant-a/0123456789abcdef.mp4",
        now=100,
    )

    report = build_mp4_vod_reconciliation_report(
        [],
        str(tmp_path),
        tenant_id="tenant-a",
        playback_inventory={"status": "complete", "app": "vod", "nodes": [], "media": []},
    )
    # Make the marker stale without relying on wall-clock timing.
    from app.services.mp4_vod_upload_lease import inspect_upload_lease

    assert inspect_upload_lease(media_file, ttl_seconds=1, now=200)["state"] == "expired"
    assert report["items"][0]["status"] == "uncertain"
    assert report["items"][0]["upload_state"] == "expired"
    assert report["items"][0]["safe_to_delete"] is False


def test_reconciliation_uses_configured_upload_lease_ttl(tmp_path):
    import time

    from app.services.mp4_vod_upload_lease import create_upload_lease

    tenant = tmp_path / "tenant-a"
    tenant.mkdir()
    media_file = tenant / "0123456789abcdef.mp4"
    media_file.write_bytes(b"partial")
    create_upload_lease(
        media_file,
        tenant_id="tenant-a",
        file_name="tenant-a/0123456789abcdef.mp4",
        now=time.time() - 10,
    )

    report = build_mp4_vod_reconciliation_report(
        [],
        str(tmp_path),
        tenant_id="tenant-a",
        playback_inventory={
            "status": "complete",
            "app": "vod",
            "nodes": [{"node_id": "node-1", "status": "complete"}],
            "media": [],
        },
        upload_lease_ttl_seconds=5,
    )

    assert report["items"][0]["status"] == "uncertain"
    assert report["items"][0]["upload_state"] == "expired"
    assert report["items"][0]["safe_to_delete"] is False


def test_reconciliation_rejects_upload_lease_for_another_file(tmp_path):
    import json

    from app.services.mp4_vod_upload_lease import create_upload_lease

    tenant = tmp_path / "tenant-a"
    tenant.mkdir()
    media_file = tenant / "0123456789abcdef.mp4"
    media_file.write_bytes(b"partial")
    marker = create_upload_lease(
        media_file,
        tenant_id="tenant-a",
        file_name="tenant-a/0123456789abcdef.mp4",
    )
    payload = json.loads(marker.read_text(encoding="utf-8"))
    payload["file_name"] = "tenant-a/ffffffffffffffff.mp4"
    marker.write_text(json.dumps(payload), encoding="utf-8")

    report = build_mp4_vod_reconciliation_report(
        [],
        str(tmp_path),
        tenant_id="tenant-a",
        playback_inventory={"status": "complete", "app": "vod", "nodes": [], "media": []},
    )

    assert report["items"][0]["status"] == "uncertain"
    assert report["items"][0]["upload_state"] == "uncertain"
    assert report["items"][0]["safe_to_delete"] is False
