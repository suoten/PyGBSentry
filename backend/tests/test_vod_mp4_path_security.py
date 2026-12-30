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
    vod._validate_mp4_header(bytes.fromhex("000000186674797069736f6d00000000"))


@pytest.mark.parametrize("header", [b"", b"not an mp4 file", bytes.fromhex("0000000866747970")])
def test_mp4_header_rejects_invalid_files(header):
    with pytest.raises(HTTPException):
        vod._validate_mp4_header(header)
