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
