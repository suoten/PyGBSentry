import hashlib
import hmac
import time

import pytest

from app.sip import handlers


class _ReplayBackend:
    def __init__(self, result=True, error=None):
        self.result = result
        self.error = error
        self.calls = []

    async def check_nonce_nc(self, username, nonce, nonce_count):
        self.calls.append((username, nonce, nonce_count))
        if self.error:
            raise self.error
        return self.result


def _signed_nonce(timestamp=None):
    timestamp = int(time.time()) if timestamp is None else timestamp
    random_part = "0123456789abcdef"
    secret = str(handlers.settings.SIP_NONCE_SECRET or handlers.settings.SECRET_KEY).encode()
    message = f"{timestamp}:{random_part}".encode()
    signature = hmac.new(secret, message, hashlib.sha256).hexdigest()
    return f"{timestamp}:{random_part}:{signature}"


@pytest.fixture
def replay_settings(monkeypatch):
    monkeypatch.setattr(handlers.settings, "SIP_NONCE_SECRET", "sip-replay-test-secret")
    monkeypatch.setattr(handlers.settings, "SIP_AUTH_RELAXED", False)
    monkeypatch.setattr(handlers.settings, "SIP_AUTH_ALLOW_STALE_NONCE", False)
    monkeypatch.setattr(handlers, "_DIGEST_NONCE_TTL_SECONDS", 300)


@pytest.mark.asyncio
async def test_digest_replay_accepts_valid_nonce_and_first_nonce_count(monkeypatch, replay_settings):
    backend = _ReplayBackend()
    monkeypatch.setattr(handlers, "get_sip_state_backend", lambda: backend)

    valid, reason = await handlers._validate_digest_replay(
        {"username": "device-1", "nonce": _signed_nonce(), "nc": "00000001"},
        "fallback-device",
    )

    assert valid is True
    assert reason == ""
    assert backend.calls[0][0] == "device-1"
    assert backend.calls[0][2] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "nonce",
    [
        "",
        "not-a-nonce",
        "1:short:deadbeef",
        "0:0123456789abcdef:" + "0" * 64,
        "not-a-timestamp:0123456789abcdef:" + "0" * 64,
    ],
)
async def test_digest_replay_rejects_malformed_nonce_before_backend(
    monkeypatch, replay_settings, nonce
):
    backend = _ReplayBackend()
    monkeypatch.setattr(handlers, "get_sip_state_backend", lambda: backend)

    valid, reason = await handlers._validate_digest_replay(
        {"username": "device-1", "nonce": nonce, "nc": "00000001"},
        "fallback-device",
    )

    assert valid is False
    assert reason.startswith("invalid nonce")
    assert backend.calls == []


@pytest.mark.asyncio
async def test_digest_replay_rejects_future_nonce_before_backend(monkeypatch, replay_settings):
    backend = _ReplayBackend()
    monkeypatch.setattr(handlers, "get_sip_state_backend", lambda: backend)

    valid, reason = await handlers._validate_digest_replay(
        {
            "username": "device-1",
            "nonce": _signed_nonce(int(time.time()) + 60),
            "nc": "00000001",
        },
        "fallback-device",
    )

    assert valid is False
    assert reason == "nonce timestamp is in the future"
    assert backend.calls == []


@pytest.mark.asyncio
async def test_digest_replay_rejects_stale_nonce_by_default(monkeypatch, replay_settings):
    backend = _ReplayBackend()
    monkeypatch.setattr(handlers, "get_sip_state_backend", lambda: backend)

    valid, reason = await handlers._validate_digest_replay(
        {
            "username": "device-1",
            "nonce": _signed_nonce(int(time.time()) - 600),
            "nc": "00000001",
        },
        "fallback-device",
    )

    assert valid is False
    assert reason == "stale nonce"
    assert backend.calls == []


@pytest.mark.asyncio
async def test_relaxed_mode_does_not_bypass_invalid_nonce_count(monkeypatch, replay_settings):
    monkeypatch.setattr(handlers.settings, "SIP_AUTH_RELAXED", True)
    backend = _ReplayBackend()
    monkeypatch.setattr(handlers, "get_sip_state_backend", lambda: backend)

    valid, reason = await handlers._validate_digest_replay(
        {"username": "device-1", "nonce": _signed_nonce(), "nc": "1"},
        "fallback-device",
    )

    assert valid is False
    assert reason == "invalid nc format"
    assert backend.calls == []


@pytest.mark.asyncio
async def test_relaxed_mode_does_not_bypass_nonce_signature(monkeypatch, replay_settings):
    monkeypatch.setattr(handlers.settings, "SIP_AUTH_RELAXED", True)
    backend = _ReplayBackend()
    monkeypatch.setattr(handlers, "get_sip_state_backend", lambda: backend)
    nonce = _signed_nonce()
    timestamp, random_part, _signature = nonce.split(":")
    forged = f"{timestamp}:{random_part}:" + "0" * 64

    valid, reason = await handlers._validate_digest_replay(
        {"username": "device-1", "nonce": forged, "nc": "00000001"},
        "fallback-device",
    )

    assert valid is False
    assert reason == "nonce signature mismatch"
    assert backend.calls == []


@pytest.mark.asyncio
async def test_relaxed_mode_does_not_bypass_replay_backend_failure(monkeypatch, replay_settings):
    monkeypatch.setattr(handlers.settings, "SIP_AUTH_RELAXED", True)
    backend = _ReplayBackend(error=RuntimeError("redis unavailable"))
    monkeypatch.setattr(handlers, "get_sip_state_backend", lambda: backend)

    valid, reason = await handlers._validate_digest_replay(
        {"username": "device-1", "nonce": _signed_nonce(), "nc": "00000001"},
        "fallback-device",
    )

    assert valid is False
    assert reason == "replay_check_backend_unavailable"
    assert len(backend.calls) == 1


@pytest.mark.asyncio
async def test_stale_nonce_compatibility_switch_still_requires_signature_and_replay_check(
    monkeypatch, replay_settings
):
    monkeypatch.setattr(handlers.settings, "SIP_AUTH_ALLOW_STALE_NONCE", True)
    backend = _ReplayBackend()
    monkeypatch.setattr(handlers, "get_sip_state_backend", lambda: backend)

    valid, reason = await handlers._validate_digest_replay(
        {
            "username": "device-1",
            "nonce": _signed_nonce(int(time.time()) - 301),
            "nc": "00000001",
        },
        "fallback-device",
    )

    assert valid is True
    assert reason == ""
    assert len(backend.calls) == 1


@pytest.mark.asyncio
async def test_digest_replay_rejects_reused_nonce_count_by_default(monkeypatch, replay_settings):
    backend = _ReplayBackend(result=False)
    monkeypatch.setattr(handlers, "get_sip_state_backend", lambda: backend)

    valid, reason = await handlers._validate_digest_replay(
        {"username": "device-1", "nonce": _signed_nonce(), "nc": "00000002"},
        "fallback-device",
    )

    assert valid is False
    assert reason == "replay_detected"
    assert len(backend.calls) == 1


@pytest.mark.asyncio
async def test_relaxed_mode_only_bypasses_confirmed_nonce_count_replay(monkeypatch, replay_settings):
    monkeypatch.setattr(handlers.settings, "SIP_AUTH_RELAXED", True)
    backend = _ReplayBackend(result=False)
    monkeypatch.setattr(handlers, "get_sip_state_backend", lambda: backend)

    valid, reason = await handlers._validate_digest_replay(
        {"username": "device-1", "nonce": _signed_nonce(), "nc": "00000002"},
        "fallback-device",
    )

    assert valid is True
    assert reason == ""
    assert len(backend.calls) == 1


@pytest.mark.asyncio
async def test_digest_replay_uses_fallback_username_when_digest_username_missing(
    monkeypatch, replay_settings
):
    backend = _ReplayBackend()
    monkeypatch.setattr(handlers, "get_sip_state_backend", lambda: backend)

    valid, reason = await handlers._validate_digest_replay(
        {"nonce": _signed_nonce(), "nc": "00000001"},
        "fallback-device",
    )

    assert valid is True
    assert reason == ""
    assert backend.calls[0][0] == "fallback-device"
