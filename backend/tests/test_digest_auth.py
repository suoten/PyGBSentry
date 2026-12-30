"""Tests for Digest Auth replay protection."""
import unittest
import hashlib
import hmac
import sys
import types
import time


def _install_test_settings_stub() -> None:
    settings_obj = types.SimpleNamespace(
        SECRET_KEY="test-secret-key-for-testing",
        APP_ENV="dev",
    )
    existing = sys.modules.get("app.core.config")
    if existing is None:
        m = types.ModuleType("app.core.config")
        m.settings = settings_obj
        sys.modules["app.core.config"] = m
        return
    if not hasattr(existing, "settings") or existing.settings is None:
        existing.settings = settings_obj
        return
    for k, v in settings_obj.__dict__.items():
        if not hasattr(existing.settings, k):
            # Pydantic v2 __setattr__ rejects unknown fields when extra != 'allow'.
            object.__setattr__(existing.settings, k, v)



def _signed_nonce(ts: int, rnd: str = "a" * 16) -> str:
    from app.core.config import settings

    secret = str(getattr(settings, "SIP_NONCE_SECRET", "") or getattr(settings, "SECRET_KEY", ""))
    sig = hmac.new(secret.encode(), f"{ts}:{rnd}".encode(), hashlib.sha256).hexdigest()
    return f"{ts}:{rnd}:{sig}"


def _set_setting(name: str, value) -> None:
    from app.core.config import settings

    object.__setattr__(settings, name, value)


class TestDigestAuth(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        _install_test_settings_stub()

    async def test_issue_nonce_format(self):
        from app.sip.handlers import _issue_digest_nonce

        nonce = _issue_digest_nonce()
        parts = nonce.split(":")
        self.assertEqual(len(parts), 3)
        self.assertTrue(parts[0].isdigit())  # timestamp
        self.assertEqual(len(parts[1]), 16)  # random hex
        self.assertEqual(len(parts[2]), 64)  # hmac sha256

    async def test_validate_nonce_valid(self):
        from app.sip.handlers import _issue_digest_nonce, _validate_digest_replay

        nonce = _issue_digest_nonce()
        params = {"nonce": nonce, "nc": "00000001", "username": "testuser"}
        ok, reason = await _validate_digest_replay(params, "testuser")
        self.assertTrue(ok)
        self.assertEqual(reason, "")

    async def test_validate_nonce_stale(self):
        from app.sip.handlers import _validate_digest_replay

        old_ts = int(time.time()) - 600
        nonce = _signed_nonce(old_ts)
        params = {"nonce": nonce, "nc": "00000001", "username": "testuser"}
        ok, reason = await _validate_digest_replay(params, "testuser")
        # FIXED-P2: stale nonce应返回ok=False，与handlers.py中_validate_digest_replay实际行为一致
        self.assertFalse(ok)
        self.assertEqual(reason, "stale nonce")

    async def test_validate_nonce_invalid_format(self):
        from app.sip.handlers import _validate_digest_replay

        params = {"nonce": "invalid-nonce", "nc": "00000001", "username": "testuser"}
        ok, reason = await _validate_digest_replay(params, "testuser")
        # FIXED-P2: 默认严格模式下无效nonce格式应被拒绝
        self.assertFalse(ok)
        self.assertIn("invalid nonce format", reason)

    async def test_validate_nonce_replay_attack(self):
        from app.sip.handlers import _issue_digest_nonce, _validate_digest_replay

        nonce = _issue_digest_nonce()
        params = {"nonce": nonce, "nc": "00000001", "username": "testuser"}
        ok1, _ = await _validate_digest_replay(params, "testuser")
        self.assertTrue(ok1)

        params2 = {"nonce": nonce, "nc": "00000001", "username": "testuser"}
        ok2, reason = await _validate_digest_replay(params2, "testuser")
        # 严格模式下 nc replay 应被拒绝（ok=False, reason="replay_detected"）
        self.assertFalse(ok2)
        self.assertEqual(reason, "replay_detected")

    async def test_validate_nonce_greater_nc_allowed(self):
        from app.sip.handlers import _issue_digest_nonce, _validate_digest_replay

        nonce = _issue_digest_nonce()
        params1 = {"nonce": nonce, "nc": "00000001", "username": "testuser"}
        ok1, _ = await _validate_digest_replay(params1, "testuser")
        self.assertTrue(ok1)

        params2 = {"nonce": nonce, "nc": "00000002", "username": "testuser"}
        ok2, _ = await _validate_digest_replay(params2, "testuser")
        self.assertTrue(ok2)


class TestDigestAuthStrictMode(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        settings_obj = types.SimpleNamespace(
            SECRET_KEY="test-secret-key-for-testing",
            APP_ENV="prod",
        )
        existing = sys.modules.get("app.core.config")
        if existing is None:
            m = types.ModuleType("app.core.config")
            m.settings = settings_obj
            sys.modules["app.core.config"] = m
        else:
            if not hasattr(existing, "settings") or existing.settings is None:
                existing.settings = settings_obj
            else:
                for k, v in settings_obj.__dict__.items():
                    if not hasattr(existing.settings, k):
                        # Pydantic v2 __setattr__ rejects unknown fields when extra != 'allow'.
                        object.__setattr__(existing.settings, k, v)

    async def test_validate_nonce_stale_strict_rejects(self):
        from app.sip.handlers import _validate_digest_replay

        old_ts = int(time.time()) - 600
        nonce = _signed_nonce(old_ts)
        params = {"nonce": nonce, "nc": "00000001", "username": "testuser"}
        ok, reason = await _validate_digest_replay(params, "testuser")
        self.assertFalse(ok)
        self.assertEqual(reason, "stale nonce")

    async def test_validate_nonce_invalid_format_strict_rejects(self):
        from app.sip.handlers import _validate_digest_replay

        params = {"nonce": "invalid", "nc": "00000001", "username": "testuser"}
        ok, reason = await _validate_digest_replay(params, "testuser")
        self.assertFalse(ok)
        self.assertIn("invalid nonce format", reason)


if __name__ == "__main__":
    unittest.main()


class TestDigestAuthRelaxedMode(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        _install_test_settings_stub()
        _set_setting("SIP_AUTH_RELAXED", False)
        _set_setting("SIP_AUTH_ALLOW_STALE_NONCE", False)

    async def test_relaxed_mode_only_bypasses_nonce_count_replay(self):
        from unittest.mock import patch
        from app.sip.handlers import _issue_digest_nonce, _validate_digest_replay

        class _ReplayBackend:
            async def check_nonce_nc(self, *_args):
                return False

        _set_setting("SIP_AUTH_RELAXED", True)
        nonce = _issue_digest_nonce()
        with patch("app.sip.handlers.get_sip_state_backend", return_value=_ReplayBackend()):
            ok, reason = await _validate_digest_replay(
                {"nonce": nonce, "nc": "00000001", "username": "testuser"},
                "testuser",
            )
        self.assertTrue(ok)
        self.assertEqual(reason, "")

    async def test_relaxed_mode_does_not_bypass_invalid_hmac(self):
        from app.sip.handlers import _validate_digest_replay

        _set_setting("SIP_AUTH_RELAXED", True)
        ts = int(time.time())
        nonce = f"{ts}:{'a' * 16}:{'0' * 64}"
        ok, reason = await _validate_digest_replay(
            {"nonce": nonce, "nc": "00000001", "username": "testuser"},
            "testuser",
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "nonce signature mismatch")

    async def test_relaxed_mode_does_not_bypass_stale_nonce(self):
        from app.sip.handlers import _validate_digest_replay

        _set_setting("SIP_AUTH_RELAXED", True)
        nonce = _signed_nonce(int(time.time()) - 600)
        ok, reason = await _validate_digest_replay(
            {"nonce": nonce, "nc": "00000001", "username": "testuser"},
            "testuser",
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "stale nonce")

    async def test_stale_nonce_requires_separate_explicit_switch(self):
        from unittest.mock import patch
        from app.sip.handlers import _validate_digest_replay

        class _Backend:
            async def check_nonce_nc(self, *_args):
                return True

        _set_setting("SIP_AUTH_ALLOW_STALE_NONCE", True)
        nonce = _signed_nonce(int(time.time()) - 600)
        with patch("app.sip.handlers.get_sip_state_backend", return_value=_Backend()):
            ok, reason = await _validate_digest_replay(
                {"nonce": nonce, "nc": "00000001", "username": "testuser"},
                "testuser",
            )
        self.assertTrue(ok)
        self.assertEqual(reason, "")

    async def test_invalid_nc_format_is_never_relaxed(self):
        from app.sip.handlers import _issue_digest_nonce, _validate_digest_replay

        _set_setting("SIP_AUTH_RELAXED", True)
        ok, reason = await _validate_digest_replay(
            {"nonce": _issue_digest_nonce(), "nc": "1", "username": "testuser"},
            "testuser",
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "invalid nc format")

    async def test_future_nonce_timestamp_is_rejected(self):
        from app.sip.handlers import _validate_digest_replay

        nonce = _signed_nonce(int(time.time()) + 60)
        ok, reason = await _validate_digest_replay(
            {"nonce": nonce, "nc": "00000001", "username": "testuser"},
            "testuser",
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "nonce timestamp is in the future")

    async def test_replay_backend_failure_is_fail_closed_even_in_relaxed_mode(self):
        from unittest.mock import patch
        from app.sip.handlers import _issue_digest_nonce, _validate_digest_replay

        class _BrokenBackend:
            async def check_nonce_nc(self, *_args):
                raise RuntimeError("backend unavailable")

        _set_setting("SIP_AUTH_RELAXED", True)
        with patch("app.sip.handlers.get_sip_state_backend", return_value=_BrokenBackend()):
            ok, reason = await _validate_digest_replay(
                {"nonce": _issue_digest_nonce(), "nc": "00000001", "username": "testuser"},
                "testuser",
            )
        self.assertFalse(ok)
        self.assertEqual(reason, "replay_check_backend_unavailable")
