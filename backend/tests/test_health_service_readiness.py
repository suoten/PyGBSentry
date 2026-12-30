import asyncio
import datetime
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.services import health_service as health_module


def _service():
    return health_module.HealthService()


def test_readiness_ignores_only_zlm_failure_by_default(monkeypatch):
    monkeypatch.setattr(settings, "READINESS_FAIL_ON_ZLM_DOWN", False)
    service = _service()

    service.mark_degraded("zlm_down")
    assert service.is_ready is True

    service.mark_degraded("db_disconnected")
    assert service.is_ready is False


def test_readiness_can_be_configured_to_fail_when_zlm_is_down(monkeypatch):
    monkeypatch.setattr(settings, "READINESS_FAIL_ON_ZLM_DOWN", True)
    service = _service()

    service.mark_degraded("zlm_down")
    assert service.is_ready is False


def test_degraded_reasons_are_idempotent_and_return_a_copy():
    service = _service()

    service.mark_degraded("redis_disconnected")
    service.mark_degraded("redis_disconnected")
    reasons = service.degraded_reasons
    reasons.append("external_mutation")

    assert service.degraded_reasons == ["redis_disconnected"]

    service.clear_degraded("missing")
    service.clear_degraded("redis_disconnected")
    assert service.degraded_reasons == []


@pytest.mark.parametrize(
    ("value", "expected_tz"),
    [
        (datetime.datetime(2026, 12, 30, 12, 0), datetime.timezone.utc),
        (
            datetime.datetime(2026, 12, 30, 12, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=8))),
            datetime.timezone(datetime.timedelta(hours=8)),
        ),
    ],
)
def test_ensure_aware_adds_utc_only_to_naive_values(value, expected_tz):
    result = health_module._ensure_aware(value)
    assert result.tzinfo == expected_tz


@pytest.mark.asyncio
async def test_start_is_idempotent_and_stop_cancels_the_background_loop():
    service = _service()
    started = asyncio.Event()
    blocker = asyncio.Event()

    async def run_loop():
        started.set()
        await blocker.wait()

    service._run_loop = run_loop

    await service.start()
    await started.wait()
    first_task = service._task

    await service.start()
    assert service._task is first_task
    assert service.running is True

    await service.stop()
    assert service.running is False
    assert service._task is None
    assert first_task.cancelled()


@pytest.mark.asyncio
async def test_stop_without_a_started_task_is_safe():
    service = _service()
    await service.stop()
    assert service.running is False
    assert service._task is None


@pytest.mark.asyncio
async def test_disk_monitor_disabled_skips_database_and_filesystem_access(monkeypatch):
    service = _service()
    monkeypatch.setattr(settings, "DISK_SPACE_MONITOR_ENABLED", False)
    db_factory = AsyncMock()
    disk_usage = AsyncMock()
    monkeypatch.setattr(health_module, "AsyncSessionLocal", db_factory)
    monkeypatch.setattr(health_module.shutil, "disk_usage", disk_usage)

    await service._check_disk_space()

    db_factory.assert_not_called()
    disk_usage.assert_not_called()


@pytest.mark.asyncio
async def test_memory_probe_failure_is_non_fatal(monkeypatch):
    service = _service()
    monkeypatch.setitem(sys.modules, "psutil", SimpleNamespace(Process=lambda _pid: (_ for _ in ()).throw(OSError("no process"))))

    await service._check_memory_growth()

    assert service._memory_check_history == []
    assert service._memory_last_mb == 0.0


@pytest.mark.asyncio
async def test_memory_history_is_bounded_and_absolute_threshold_marks_degraded(monkeypatch):
    service = _service()
    memory_bytes = int(150 * 1024 * 1024)
    fake_process = SimpleNamespace(memory_info=lambda: SimpleNamespace(rss=memory_bytes))
    monkeypatch.setitem(sys.modules, "psutil", SimpleNamespace(Process=lambda _pid: fake_process))
    monkeypatch.setattr(health_module.os, "getpid", lambda: 123)
    monkeypatch.setattr(health_module.time, "time", lambda: 999.0)
    monkeypatch.setattr(settings, "MEMORY_GROWTH_ALERT_THRESHOLD_MB", 1000)
    monkeypatch.setattr(settings, "MEMORY_ABSOLUTE_ALERT_THRESHOLD_MB", 140)

    service._memory_baseline_mb = 100.0
    service._memory_check_history = [(float(i), 100.0) for i in range(120)]

    await service._check_memory_growth()

    assert service._memory_last_mb == 150.0
    assert len(service._memory_check_history) == 120
    assert service._memory_check_history[-1] == (999.0, 150.0)
    assert "memory_high" in service.degraded_reasons


@pytest.mark.asyncio
async def test_memory_probe_clears_degraded_state_after_recovery(monkeypatch):
    service = _service()
    fake_process = SimpleNamespace(memory_info=lambda: SimpleNamespace(rss=80 * 1024 * 1024))
    monkeypatch.setitem(sys.modules, "psutil", SimpleNamespace(Process=lambda _pid: fake_process))
    monkeypatch.setattr(health_module.os, "getpid", lambda: 123)
    monkeypatch.setattr(settings, "MEMORY_GROWTH_ALERT_THRESHOLD_MB", 1000)
    monkeypatch.setattr(settings, "MEMORY_ABSOLUTE_ALERT_THRESHOLD_MB", 100)
    service.mark_degraded("memory_high")

    await service._check_memory_growth()

    assert "memory_high" not in service.degraded_reasons
