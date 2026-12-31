import asyncio
import pytest


class TestLocalSipStateBackend:
    @pytest.mark.asyncio
    async def test_register_and_notify_ssrc_waiter(self):
        from app.sip.state_backend import LocalSipStateBackend
        backend = LocalSipStateBackend()
        await backend.register_ssrc_waiter("1234567890")
        await backend.notify_ssrc_registered("1234567890")
        result = await backend.wait_ssrc_stream("1234567890", timeout=0.1)
        assert result is True

    @pytest.mark.asyncio
    async def test_unregister_ssrc_waiter(self):
        from app.sip.state_backend import LocalSipStateBackend
        backend = LocalSipStateBackend()
        await backend.register_ssrc_waiter("1234567890")
        await backend.unregister_ssrc_waiter("1234567890")
        result = await backend.wait_ssrc_stream("1234567890", timeout=0.1)
        assert result is False

    @pytest.mark.asyncio
    async def test_nonce_nc_check(self):
        from app.sip.state_backend import LocalSipStateBackend
        backend = LocalSipStateBackend()
        assert await backend.check_nonce_nc("user1", "nonce1", 1) is True
        assert await backend.check_nonce_nc("user1", "nonce1", 2) is True
        assert await backend.check_nonce_nc("user1", "nonce1", 1) is False

    @pytest.mark.asyncio
    async def test_invite_rate_limit(self):
        from app.sip.state_backend import LocalSipStateBackend
        backend = LocalSipStateBackend()
        allowed, _ = await backend.consume_invite_rate("tenant1", "device1", window=10.0, per_device=5, per_tenant=100)
        assert allowed is True


class TestSipStateBackendFactory:
    def test_get_local_backend(self, monkeypatch):
        from app.sip.state_backend import get_sip_state_backend, LocalSipStateBackend
        # Reset singleton
        import app.sip.state_backend as mod
        from app.core.config import settings
        # FIX: 显式强制 local 后端 — 否则测试结果依赖运行环境的 .env
        # （SIP_STATE_BACKEND=redis 且 Redis 可达时返回 Redis 后端，顺序不稳定）
        monkeypatch.setattr(settings, "SIP_STATE_BACKEND", "local")
        mod._backend_instance = None
        try:
            backend = get_sip_state_backend()
            assert isinstance(backend, LocalSipStateBackend)
        finally:
            # 恢复单例，避免影响后续测试
            mod._backend_instance = None


class TestRedisAuthFailureCleanup:
    @pytest.mark.asyncio
    async def test_cleanup_prunes_and_deletes_empty_keys_atomically(self, monkeypatch):
        import time
        from app.sip.state_backend_redis import (
            RedisSipStateBackend,
            _LUA_CLEANUP_AUTH_FAILURE_KEY,
        )

        now = time.time()

        class FakeRedis:
            def __init__(self):
                self.data = {
                    "pygbsentry:sip:auth_failure:192.0.2.1": [
                        (now - 400, "expired"),
                        (now - 10, "fresh"),
                    ],
                    "pygbsentry:sip:auth_failure:192.0.2.2": [
                        (now - 500, "expired"),
                    ],
                }
                self.eval_calls = []

            async def scan_iter(self, match, count):
                for key in list(self.data):
                    yield key

            async def eval(self, script, numkeys, key, cutoff):
                # Redis executes each Lua script without interleaving another command.
                assert script == _LUA_CLEANUP_AUTH_FAILURE_KEY
                assert numkeys == 1
                self.eval_calls.append((key, float(cutoff)))
                expired = [item for item in self.data.get(key, []) if item[0] <= float(cutoff)]
                remaining = [item for item in self.data.get(key, []) if item[0] > float(cutoff)]
                if remaining:
                    self.data[key] = remaining
                else:
                    self.data.pop(key, None)
                return len(expired)

        backend = RedisSipStateBackend()
        client = FakeRedis()
        monkeypatch.setattr(backend, "_get_client", lambda: client)

        cleaned = await backend.cleanup_auth_failures()

        assert cleaned == 2
        assert len(client.eval_calls) == 2
        assert client.data == {
            "pygbsentry:sip:auth_failure:192.0.2.1": [(now - 10, "fresh")]
        }

    @pytest.mark.asyncio
    async def test_cleanup_returns_zero_when_redis_is_unavailable(self, monkeypatch):
        from app.sip.state_backend_redis import RedisSipStateBackend

        backend = RedisSipStateBackend()
        monkeypatch.setattr(backend, "_get_client", lambda: None)

        assert await backend.cleanup_auth_failures() == 0
