from __future__ import annotations

import io
from unittest.mock import Mock

import pytest

from app.core.config import settings
import app.services.ffmpeg_proxy_manager as ffmpeg_module


class _FakeProcess:
    def __init__(self):
        self.stdout = io.StringIO("")
        self.returncode = None
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = 0

    def wait(self, timeout=None):
        self.returncode = 0
        return 0

    def kill(self):
        self.killed = True
        self.returncode = -9


@pytest.fixture
def ffmpeg_runtime(tmp_path, monkeypatch):
    binary = tmp_path / "ffmpeg"
    binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setattr(settings, "FFMPEG_BIN", str(binary))
    process = _FakeProcess()
    popen = Mock(return_value=process)
    monkeypatch.setattr(ffmpeg_module.subprocess, "Popen", popen)
    return process, popen


def test_network_start_builds_fixed_allowlisted_argv(ffmpeg_runtime):
    process, popen = ffmpeg_runtime
    manager = ffmpeg_module.FfmpegProxyManager()

    info = manager.start_network(
        "camera_01",
        "rtsp://camera.internal:554/live/main",
        "rtmp://media.internal:1935/live/camera_01",
        profile="h264_baseline",
        expected_input_host="camera.internal",
        expected_output_host="media.internal",
    )

    args = popen.call_args.args[0]
    kwargs = popen.call_args.kwargs
    assert info.proc is process
    assert args[0].endswith("/ffmpeg")
    assert "-protocol_whitelist" in args
    whitelist = args[args.index("-protocol_whitelist") + 1]
    assert "file" not in whitelist.split(",")
    assert "rtsp" in whitelist and "rtmp" in whitelist
    assert "-profile:v" in args and "baseline" in args
    assert kwargs["shell"] is False
    assert kwargs["stdin"] is ffmpeg_module.subprocess.DEVNULL
    assert manager.is_running("camera_01")


@pytest.mark.parametrize(
    ("input_url", "expected_host"),
    [
        ("file:///etc/passwd", "camera.internal"),
        ("concat:/etc/passwd", "camera.internal"),
        ("rtsp://127.0.0.1:554/live", "camera.internal"),
        ("rtsp://camera.internal:99999/live", "camera.internal"),
        ("rtsp://camera.internal/live\n-malicious", "camera.internal"),
    ],
)
def test_network_start_rejects_unsafe_input_urls(ffmpeg_runtime, input_url, expected_host):
    _, popen = ffmpeg_runtime
    manager = ffmpeg_module.FfmpegProxyManager()

    with pytest.raises(ValueError):
        manager.start_network(
            "camera_01",
            input_url,
            "rtmp://media.internal:1935/live/camera_01",
            expected_input_host=expected_host,
            expected_output_host="media.internal",
        )
    popen.assert_not_called()


def test_network_start_rejects_unconfigured_output_host(ffmpeg_runtime):
    _, popen = ffmpeg_runtime
    manager = ffmpeg_module.FfmpegProxyManager()

    with pytest.raises(ValueError, match="configured host"):
        manager.start_network(
            "camera_01",
            "rtsp://camera.internal:554/live/main",
            "rtmp://169.254.169.254:1935/live/camera_01",
            expected_input_host="camera.internal",
            expected_output_host="media.internal",
        )
    popen.assert_not_called()


def test_network_start_rejects_arbitrary_profile(ffmpeg_runtime):
    _, popen = ffmpeg_runtime
    manager = ffmpeg_module.FfmpegProxyManager()

    with pytest.raises(ValueError, match="Unsupported FFmpeg profile"):
        manager.start_network(
            "camera_01",
            "rtsp://camera.internal:554/live/main",
            "rtmp://media.internal:1935/live/camera_01",
            profile="-y -f file",
            expected_input_host="camera.internal",
            expected_output_host="media.internal",
        )
    popen.assert_not_called()


def test_file_start_allows_only_mp4_inside_configured_root(ffmpeg_runtime, tmp_path):
    process, popen = ffmpeg_runtime
    root = tmp_path / "records"
    root.mkdir()
    media = root / "record.mp4"
    media.write_bytes(b"mp4")
    manager = ffmpeg_module.FfmpegProxyManager()

    manager.start_file(
        "playback_01",
        str(media),
        "rtsp://media.internal:554/live/playback_01",
        allowed_file_root=str(root),
        expected_output_host="media.internal",
        seek_seconds=2.5,
    )

    args = popen.call_args.args[0]
    whitelist = args[args.index("-protocol_whitelist") + 1]
    assert "file" in whitelist.split(",")
    assert str(media.resolve()) in args
    assert "-ss" in args and "2.500" in args
    assert process is not None


def test_file_start_rejects_path_escape_and_symlink(ffmpeg_runtime, tmp_path):
    _, popen = ffmpeg_runtime
    root = tmp_path / "records"
    root.mkdir()
    outside = tmp_path / "secret.mp4"
    outside.write_bytes(b"not really a media file")
    link = root / "escape.mp4"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable on this platform")
    manager = ffmpeg_module.FfmpegProxyManager()

    with pytest.raises(ValueError, match="inside the configured"):
        manager.start_file(
            "playback_01",
            str(link),
            "rtsp://media.internal:554/live/playback_01",
            allowed_file_root=str(root),
            expected_output_host="media.internal",
        )
    popen.assert_not_called()


def test_fixed_binary_requires_absolute_executable_path(monkeypatch):
    monkeypatch.setattr(settings, "FFMPEG_BIN", "ffmpeg")
    manager = ffmpeg_module.FfmpegProxyManager()

    with pytest.raises(ValueError, match="absolute path"):
        manager._binary()


def test_stop_waits_without_holding_registry_lock(ffmpeg_runtime):
    process, _ = ffmpeg_runtime
    manager = ffmpeg_module.FfmpegProxyManager()
    manager.start_network(
        "camera_01",
        "rtsp://camera.internal:554/live/main",
        "rtmp://media.internal:1935/live/camera_01",
        expected_input_host="camera.internal",
        expected_output_host="media.internal",
    )

    def wait_without_registry_lock(timeout=None):
        assert manager.get("camera_01") is None
        return 0

    process.wait = wait_without_registry_lock
    assert manager.stop("camera_01") is True


def test_stop_removes_process(ffmpeg_runtime):
    process, _ = ffmpeg_runtime
    manager = ffmpeg_module.FfmpegProxyManager()
    manager.start_network(
        "camera_01",
        "rtsp://camera.internal:554/live/main",
        "rtmp://media.internal:1935/live/camera_01",
        expected_input_host="camera.internal",
        expected_output_host="media.internal",
    )

    assert manager.stop("camera_01") is True
    assert process.terminated is True
    assert manager.get("camera_01") is None
