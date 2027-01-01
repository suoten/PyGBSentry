import os
import stat
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.api.v1.endpoints import vod


def test_mp4_path_is_confined_to_tenant_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(vod.settings, "VOD_MP4_DIR", str(tmp_path))
    resolved = Path(vod._vod_mp4_abs_path("tenant_01", "tenant_01/0123456789abcdef.mp4"))
    assert resolved == (tmp_path / "tenant_01" / "0123456789abcdef.mp4").resolve()


@pytest.mark.parametrize(
    ("tenant_id", "file_name"),
    [
        ("../outside", "../outside/0123456789abcdef.mp4"),
        ("tenant_01", "../outside/0123456789abcdef.mp4"),
        ("tenant_01", "other/0123456789abcdef.mp4"),
        ("tenant_01", "tenant_01/not-a-generated-name.mp4"),
        ("tenant/01", "tenant/01/0123456789abcdef.mp4"),
        ("tenant_01", r"tenant_01\\..\\outside.mp4"),
    ],
)
def test_mp4_path_rejects_traversal_and_untrusted_names(tmp_path, monkeypatch, tenant_id, file_name):
    monkeypatch.setattr(vod.settings, "VOD_MP4_DIR", str(tmp_path))
    with pytest.raises(HTTPException) as exc:
        vod._vod_mp4_abs_path(tenant_id, file_name)
    assert exc.value.status_code == 400


def test_mp4_path_rejects_symlinked_tenant_directory(tmp_path, monkeypatch):
    root = tmp_path / "vod"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "tenant_01").symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(vod.settings, "VOD_MP4_DIR", str(root))
    with pytest.raises(HTTPException):
        vod._vod_mp4_abs_path("tenant_01", "tenant_01/0123456789abcdef.mp4")


def test_mp4_header_requires_ftyp_box():
    vod._validate_mp4_header(bytes.fromhex("000000106674797069736f6d00000000"))


def test_mp4_header_accepts_extended_size_ftyp_box():
    vod._validate_mp4_header(bytes.fromhex("0000000166747970000000000000001869736f6d00000000"))


@pytest.mark.parametrize(
    "header",
    [
        b"",
        b"not an mp4 file",
        bytes.fromhex("0000000866747970"),
        bytes.fromhex("000000006674797069736f6d00000000"),
        bytes.fromhex("0000000166747970"),
    ],
)
def test_mp4_header_rejects_invalid_files(header):
    with pytest.raises(HTTPException):
        vod._validate_mp4_header(header)



@pytest.mark.skipif(os.name != "posix", reason="POSIX file permission semantics required")
def test_mp4_upload_file_is_created_with_private_permissions(tmp_path):
    path = tmp_path / "private.mp4"
    output = vod._open_vod_mp4_file(str(path))
    try:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    finally:
        output.close()


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="O_NOFOLLOW is unavailable")
def test_mp4_upload_file_rejects_symlink_target(tmp_path):
    target = tmp_path / "target.mp4"
    target.write_bytes(b"existing")
    link = tmp_path / "upload.mp4"
    link.symlink_to(target)

    with pytest.raises(OSError):
        vod._open_vod_mp4_file(str(link))


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory permission semantics required")
def test_mp4_tenant_directory_is_restricted_to_owner(tmp_path):
    directory = tmp_path / "tenant_01"
    directory.mkdir(mode=0o755)
    vod._prepare_vod_mp4_tenant_dir(str(directory))
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_failed_mp4_upload_closes_file_before_removing_it(tmp_path, monkeypatch):
    path = tmp_path / "incomplete.mp4"

    class OpenUpload:
        closed = False

        def close(self):
            self.closed = True

    output = OpenUpload()
    removed = []

    def remove_after_close(target):
        assert output.closed
        removed.append(target)

    monkeypatch.setattr(vod._os, "remove", remove_after_close)
    vod._finish_vod_mp4_upload(output, str(path), remove=True)

    assert removed == [str(path)]



def test_failed_mp4_file_creation_does_not_remove_unowned_path(tmp_path, monkeypatch):
    path = tmp_path / "already-exists.mp4"
    removed = []

    monkeypatch.setattr(vod._os, "remove", lambda target: removed.append(target))
    vod._finish_vod_mp4_upload(None, str(path), remove=True)

    assert removed == []


def test_failed_upload_cleanup_reports_remove_error_without_masking(tmp_path, monkeypatch):
    path = tmp_path / "incomplete.mp4"
    errors = []

    class OpenUpload:
        closed = False

        def close(self):
            self.closed = True

    output = OpenUpload()

    def fail_remove(target):
        assert output.closed
        raise PermissionError("permission denied")

    monkeypatch.setattr(vod._os, "remove", fail_remove)
    monkeypatch.setattr(vod.logger, "exception", lambda *args, **kwargs: errors.append((args, kwargs)))

    assert vod._finish_vod_mp4_upload(output, str(path), remove=True) is False
    assert output.closed is True
    assert len(errors) == 1
    assert "failed to remove incomplete upload file" in errors[0][0][0]


def test_failed_upload_cleanup_attempts_remove_after_close_error(tmp_path, monkeypatch):
    path = tmp_path / "incomplete.mp4"
    removed = []
    errors = []

    class BrokenUpload:
        def close(self):
            raise OSError("close failed")

    def remove_after_close_error(target):
        removed.append(target)

    monkeypatch.setattr(vod._os, "remove", remove_after_close_error)
    monkeypatch.setattr(vod.logger, "exception", lambda *args, **kwargs: errors.append((args, kwargs)))

    assert vod._finish_vod_mp4_upload(BrokenUpload(), str(path), remove=True) is False
    assert removed == [str(path)]
    assert len(errors) == 1


@pytest.mark.asyncio
async def test_mp4_upload_does_not_publish_metadata_when_finalize_fails(tmp_path, monkeypatch):
    from types import SimpleNamespace

    path = tmp_path / "tenant_01" / "upload.mp4"
    removed = []

    class Upload:
        filename = "video.mp4"

        def __init__(self):
            self.chunks = [bytes.fromhex("000000106674797069736f6d00000000"), b""]

        async def read(self, _size):
            return self.chunks.pop(0)

    class Output:
        def write(self, _chunk):
            return None

    class DB:
        added = False

        def add(self, _row):
            self.added = True

    db = DB()
    user = SimpleNamespace(tenant_id="tenant_01", username="operator")
    monkeypatch.setattr(vod, "_vod_mp4_abs_path", lambda *_args: str(path))
    monkeypatch.setattr(
        vod,
        "_prepare_vod_mp4_tenant_dir",
        lambda directory: Path(directory).mkdir(parents=True, exist_ok=True),
    )
    monkeypatch.setattr(vod, "_open_vod_mp4_file", lambda _path: Output())
    monkeypatch.setattr(vod, "_finish_vod_mp4_upload", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(vod._os, "remove", lambda target: removed.append(target))

    with pytest.raises(HTTPException) as exc:
        await vod.create_mp4_vod_channel(
            file=Upload(),
            name="",
            db=db,
            current_user=user,
        )

    assert exc.value.status_code == 500
    assert exc.value.detail == "Failed to finalize MP4 upload"
    assert removed == [str(path)]
    from app.services.mp4_vod_upload_lease import lease_path_for_file

    assert not lease_path_for_file(path).exists()
    assert db.added is False


@pytest.mark.asyncio
async def test_mp4_metadata_failure_logs_file_cleanup_error_without_masking(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    path = tmp_path / "tenant_01" / "upload.mp4"
    errors = []

    class Upload:
        filename = "video.mp4"

        def __init__(self):
            self.chunks = [bytes.fromhex("000000106674797069736f6d00000000"), b""]

        async def read(self, _size):
            return self.chunks.pop(0)

    class Output:
        def write(self, _chunk):
            return None

    class DB:
        added = False

        def add(self, _row):
            self.added = True

        async def commit(self):
            raise RuntimeError("database unavailable")

        async def rollback(self):
            return None

    user = SimpleNamespace(tenant_id="tenant_01", username="operator")
    monkeypatch.setattr(vod, "_vod_mp4_abs_path", lambda *_args: str(path))
    monkeypatch.setattr(
        vod,
        "_prepare_vod_mp4_tenant_dir",
        lambda directory: Path(directory).mkdir(parents=True, exist_ok=True),
    )
    monkeypatch.setattr(vod, "_open_vod_mp4_file", lambda _path: Output())
    monkeypatch.setattr(vod, "_finish_vod_mp4_upload", lambda *_args, **_kwargs: True)

    def fail_remove(_target):
        raise PermissionError("permission denied")

    monkeypatch.setattr(vod._os, "remove", fail_remove)
    monkeypatch.setattr(vod.logger, "exception", lambda *args, **kwargs: errors.append(args))

    with pytest.raises(HTTPException) as exc:
        await vod.create_mp4_vod_channel(
            file=Upload(),
            name="",
            db=DB(),
            current_user=user,
        )

    assert exc.value.status_code == 500
    assert exc.value.detail == "Failed to save MP4 channel metadata"
    assert isinstance(exc.value.__cause__, RuntimeError)
    assert len(errors) == 1
    assert "failed to remove upload after metadata commit failure" in errors[0][0]
    from app.services.mp4_vod_upload_lease import lease_path_for_file

    assert lease_path_for_file(path).exists()


@pytest.mark.asyncio
async def test_mp4_upload_lease_lives_through_metadata_commit_then_releases(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from app.services import mp4_vod_upload_lease

    path = tmp_path / "tenant_01" / "0123456789abcdef.mp4"
    heartbeats = []
    original_heartbeat = mp4_vod_upload_lease.heartbeat_upload_lease

    class Upload:
        filename = "video.mp4"

        def __init__(self):
            self.chunks = [bytes.fromhex("000000106674797069736f6d00000000"), b""]

        async def read(self, _size):
            return self.chunks.pop(0)

    class Output:
        def write(self, _chunk):
            return None

        def close(self):
            return None

    class DB:
        def add(self, row):
            self.row = row

        async def commit(self):
            assert mp4_vod_upload_lease.inspect_upload_lease(path)["state"] == "active"

        async def refresh(self, _row):
            self.row.id = "channel-id"

    def heartbeat(target):
        heartbeats.append(target)
        return original_heartbeat(target)

    monkeypatch.setattr(vod, "_vod_mp4_abs_path", lambda *_args: str(path))
    monkeypatch.setattr(
        vod,
        "_prepare_vod_mp4_tenant_dir",
        lambda directory: Path(directory).mkdir(parents=True, exist_ok=True),
    )
    monkeypatch.setattr(vod, "_open_vod_mp4_file", lambda _path: Output())
    monkeypatch.setattr(mp4_vod_upload_lease, "heartbeat_upload_lease", heartbeat)

    response = await vod.create_mp4_vod_channel(
        file=Upload(),
        name="",
        db=DB(),
        current_user=SimpleNamespace(tenant_id="tenant_01", username="operator"),
    )

    assert response["id"] == "channel-id"
    assert heartbeats == [str(path)]
    assert not mp4_vod_upload_lease.lease_path_for_file(path).exists()
