from types import SimpleNamespace

from app.services.mp4_vod_reconciliation import build_mp4_vod_reconciliation_report
from app.services.mp4_vod_reconciliation_review import build_mp4_review_candidate_key


def _channel(channel_id, tenant_id, file_name, size=123):
    return SimpleNamespace(id=channel_id, tenant_id=tenant_id, file_name=file_name, file_size=size)


def test_reconciliation_reports_consistent_and_missing_metadata_files(tmp_path):
    tenant = tmp_path / "tenant-a"
    tenant.mkdir()
    (tenant / "0123456789abcdef.mp4").write_bytes(b"video")
    rows = [
        _channel("present", "tenant-a", "tenant-a/0123456789abcdef.mp4"),
        _channel("missing", "tenant-a", "tenant-a/fedcba9876543210.mp4"),
    ]

    report = build_mp4_vod_reconciliation_report(rows, str(tmp_path), tenant_id="tenant-a")

    assert report["scan_status"] == "complete"
    assert report["summary"]["consistent"] == 1
    assert report["summary"]["missing_file"] == 1
    assert report["playback_state"] == "not_checked"
    assert report["safe_to_delete"] is False


def test_reconciliation_marks_untracked_mp4_as_non_actionable_orphan(tmp_path):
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

    orphan = next(item for item in report["items"] if item["status"] == "orphan_candidate")
    assert orphan["safe_to_delete"] is False
    assert orphan["file_size"] == 5
    assert orphan["candidate_key"] == build_mp4_review_candidate_key(
        "tenant-a",
        "tenant-a/0123456789abcdef.mp4",
        file_size=orphan["file_size"],
        file_mtime_ns=orphan["file_mtime_ns"],
        file_device=orphan["file_device"],
        file_inode=orphan["file_inode"],
    )
    assert orphan["playback_state"] == "inactive"
    assert "no_active_upload_lease_observed" in orphan["reason"]


def test_reconciliation_does_not_follow_symlinked_tenant_or_file(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "0123456789abcdef.mp4").write_bytes(b"video")
    root = tmp_path / "root"
    root.mkdir()
    (root / "tenant-link").symlink_to(outside, target_is_directory=True)

    report = build_mp4_vod_reconciliation_report([], str(root))

    assert report["scan_status"] == "partial"
    assert report["summary"]["orphan_candidate"] == 0

    tenant = root / "tenant-a"
    tenant.mkdir()
    (tenant / "0123456789abcdef.mp4").symlink_to(outside / "0123456789abcdef.mp4")
    report = build_mp4_vod_reconciliation_report([], str(root), tenant_id="tenant-a")
    assert any(item["reason"] == "non_regular_or_symlink_entry" for item in report["items"])
    assert report["summary"]["orphan_candidate"] == 0


def test_reconciliation_scopes_non_admin_scan_to_requested_tenant(tmp_path):
    for tenant_id in ("tenant-a", "tenant-b"):
        directory = tmp_path / tenant_id
        directory.mkdir()
        (directory / "0123456789abcdef.mp4").write_bytes(b"video")

    report = build_mp4_vod_reconciliation_report([], str(tmp_path), tenant_id="tenant-a")

    assert {item["tenant_id"] for item in report["items"]} == {"tenant-a"}


def test_reconciliation_marks_unexpected_files_uncertain(tmp_path):
    tenant = tmp_path / "tenant-a"
    tenant.mkdir()
    (tenant / "unexpected.txt").write_text("not an mp4")

    report = build_mp4_vod_reconciliation_report([], str(tmp_path), tenant_id="tenant-a")

    assert report["summary"]["uncertain"] == 1
    assert report["summary"]["orphan_candidate"] == 0


def test_reconciliation_reports_unavailable_storage_without_claiming_missing(tmp_path):
    report = build_mp4_vod_reconciliation_report(
        [_channel("channel", "tenant-a", "tenant-a/0123456789abcdef.mp4")],
        str(tmp_path / "does-not-exist"),
        tenant_id="tenant-a",
    )

    assert report["scan_status"] == "unavailable"
    assert report["items"] == []
    assert report["safe_to_delete"] is False
