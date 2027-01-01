import json
import os

import pytest

from app.services.mp4_vod_upload_lease import (
    create_upload_lease,
    heartbeat_upload_lease,
    inspect_upload_lease,
    lease_path_for_file,
    release_upload_lease,
)


def test_create_and_inspect_active_upload_lease(tmp_path):
    media = tmp_path / "video.mp4"
    marker = create_upload_lease(media, tenant_id="tenant-a", file_name="tenant-a/video.mp4", now=100)

    result = inspect_upload_lease(media, now=110)

    assert marker == lease_path_for_file(media)
    assert result["state"] == "active"
    assert result["tenant_id"] == "tenant-a"
    assert result["file_name"] == "tenant-a/video.mp4"
    assert result["safe_to_delete"] is False


def test_lease_creation_is_exclusive(tmp_path):
    media = tmp_path / "video.mp4"
    create_upload_lease(media, tenant_id="tenant-a", file_name="tenant-a/video.mp4")

    with pytest.raises(FileExistsError):
        create_upload_lease(media, tenant_id="tenant-a", file_name="tenant-a/video.mp4")


def test_heartbeat_refreshes_lease_atomically(tmp_path):
    media = tmp_path / "video.mp4"
    create_upload_lease(media, tenant_id="tenant-a", file_name="tenant-a/video.mp4", now=100)
    heartbeat_upload_lease(media, now=200)

    result = inspect_upload_lease(media, ttl_seconds=30, now=210)

    assert result["state"] == "active"
    assert result["heartbeat_at"] == 200
    assert not list(tmp_path.glob("*.tmp"))


def test_expired_lease_is_review_only_and_never_deletable(tmp_path):
    media = tmp_path / "video.mp4"
    create_upload_lease(media, tenant_id="tenant-a", file_name="tenant-a/video.mp4", now=100)

    result = inspect_upload_lease(media, ttl_seconds=30, now=200)

    assert result["state"] == "expired"
    assert result["safe_to_delete"] is False
    assert lease_path_for_file(media).exists()


def test_malformed_or_symlink_lease_is_uncertain(tmp_path):
    media = tmp_path / "video.mp4"
    marker = lease_path_for_file(media)
    marker.write_text("{broken", encoding="utf-8")

    assert inspect_upload_lease(media)["state"] == "uncertain"

    marker.unlink()
    target = tmp_path / "target"
    target.write_text("{}", encoding="utf-8")
    try:
        marker.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable")
    assert inspect_upload_lease(media)["state"] == "uncertain"


def test_release_lease_is_idempotent(tmp_path):
    media = tmp_path / "video.mp4"
    create_upload_lease(media, tenant_id="tenant-a", file_name="tenant-a/video.mp4")

    assert release_upload_lease(media) is True
    assert release_upload_lease(media) is False
    assert inspect_upload_lease(media)["state"] == "none"
