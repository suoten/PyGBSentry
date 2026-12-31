"""Unit tests for the standalone API smoke-test helper."""

from pathlib import Path
import sys
from urllib.error import URLError

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from scripts import smoke_test  # noqa: E402


class _Response:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False


def test_wait_for_server_caps_probe_to_remaining_startup_budget(monkeypatch):
    observed = {}

    monkeypatch.setattr(smoke_test.time, "monotonic", lambda: 10.0)

    def fake_urlopen(request, timeout):
        observed["timeout"] = timeout
        return _Response()

    monkeypatch.setattr(smoke_test, "urlopen", fake_urlopen)

    assert smoke_test.wait_for_server("http://127.0.0.1:8000", timeout=1) is True
    assert observed["timeout"] == 1


def test_wait_for_server_does_not_probe_after_deadline(monkeypatch):
    monkeypatch.setattr(smoke_test.time, "monotonic", lambda: 5.0)

    def unexpected_urlopen(*args, **kwargs):
        pytest.fail("No request should be made after the startup deadline")

    monkeypatch.setattr(smoke_test, "urlopen", unexpected_urlopen)

    assert smoke_test.wait_for_server("http://127.0.0.1:8000", timeout=0) is False


def test_wait_for_server_caps_retry_sleep_to_remaining_budget(monkeypatch):
    ticks = iter((0.0, 0.0, 0.75, 1.0))
    observed_timeouts = []
    sleeps = []

    monkeypatch.setattr(smoke_test.time, "monotonic", lambda: next(ticks))

    def failing_urlopen(request, timeout):
        observed_timeouts.append(timeout)
        raise URLError("backend is not ready")

    monkeypatch.setattr(smoke_test, "urlopen", failing_urlopen)
    monkeypatch.setattr(smoke_test.time, "sleep", sleeps.append)

    assert smoke_test.wait_for_server("http://127.0.0.1:8000", timeout=1) is False
    assert observed_timeouts == [1.0]
    assert sleeps == [0.25]
