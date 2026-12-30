import datetime
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.services import commercial_guard


def _result(*, first=None, scalar=None):
    return SimpleNamespace(
        scalars=lambda: SimpleNamespace(first=lambda: first),
        scalar=lambda: scalar,
    )


@pytest.mark.asyncio
async def test_get_effective_limits_are_unlimited_outside_server_edition(monkeypatch):
    monkeypatch.setattr(settings, "APP_EDITION", "oss")
    db = SimpleNamespace(execute=AsyncMock())

    assert await commercial_guard.get_effective_limits(db, "tenant-a") == (0, 0)
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_effective_limits_use_community_plan_when_subscription_missing(monkeypatch):
    monkeypatch.setattr(settings, "APP_EDITION", "server")
    monkeypatch.setattr(settings, "COMMUNITY_PLAN_CODE", "community")
    plan = SimpleNamespace(max_devices=12, max_channels=34)
    db = SimpleNamespace(execute=AsyncMock(side_effect=[_result(), _result(first=plan)]))

    assert await commercial_guard.get_effective_limits(db, "tenant-a") == (12, 34)
    assert db.execute.await_count == 2


@pytest.mark.asyncio
async def test_get_effective_limits_clamp_negative_plan_limits_and_handle_missing_plan(monkeypatch):
    monkeypatch.setattr(settings, "APP_EDITION", "server")
    monkeypatch.setattr(settings, "COMMUNITY_PLAN_CODE", "community")
    plan = SimpleNamespace(max_devices=-2, max_channels=None)
    db = SimpleNamespace(execute=AsyncMock(side_effect=[_result(first=SimpleNamespace(plan_code="custom")), _result(first=plan)]))

    assert await commercial_guard.get_effective_limits(db, "tenant-a") == (0, 0)

    db = SimpleNamespace(execute=AsyncMock(side_effect=[_result(), _result()]))
    assert await commercial_guard.get_effective_limits(db, "tenant-a") == (0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limit", "current", "expected"),
    [(3, 2, True), (3, 3, False), (0, 20, True)],
)
async def test_check_device_quota(limit, current, expected, monkeypatch):
    monkeypatch.setattr(commercial_guard, "get_effective_limits", AsyncMock(return_value=(limit, 0)))
    db = SimpleNamespace(execute=AsyncMock(return_value=_result(scalar=current)))

    assert await commercial_guard.check_device_quota(db, "tenant-a") == (expected, limit, current)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limit", "current", "expected"),
    [(5, 4, True), (5, 5, False), (0, 50, True)],
)
async def test_check_channel_quota(limit, current, expected, monkeypatch):
    monkeypatch.setattr(commercial_guard, "get_effective_limits", AsyncMock(return_value=(0, limit)))
    db = SimpleNamespace(execute=AsyncMock(return_value=_result(scalar=current)))

    assert await commercial_guard.check_channel_quota(db, "tenant-a") == (expected, limit, current)


def test_default_record_limits_cover_plan_tiers():
    assert commercial_guard._default_record_limits("enterprise") == {
        "max_query_hours": 168,
        "max_concurrent_downloads": 8,
        "max_download_speed": 8,
    }
    assert commercial_guard._default_record_limits("professional") == {
        "max_query_hours": 72,
        "max_concurrent_downloads": 3,
        "max_download_speed": 4,
    }
    assert commercial_guard._default_record_limits("unknown") == {
        "max_query_hours": 24,
        "max_concurrent_downloads": 1,
        "max_download_speed": 2,
    }


def test_parse_record_limits_uses_defaults_for_missing_invalid_and_non_record_entitlements():
    defaults = commercial_guard._default_record_limits("pro")
    assert commercial_guard._parse_record_limits_from_entitlements(None, defaults) == defaults
    assert commercial_guard._parse_record_limits_from_entitlements("not-json", defaults) == defaults
    assert commercial_guard._parse_record_limits_from_entitlements(json.dumps({"other": {}}), defaults) == defaults


def test_parse_record_limits_clamps_values_and_falls_back_for_invalid_fields():
    defaults = commercial_guard._default_record_limits("pro")
    parsed = commercial_guard._parse_record_limits_from_entitlements(
        json.dumps({"record": {
            "max_query_hours": -5,
            "max_concurrent_downloads": "invalid",
            "max_download_speed": "6",
        }}),
        defaults,
    )
    assert parsed == {
        "max_query_hours": 0,
        "max_concurrent_downloads": defaults["max_concurrent_downloads"],
        "max_download_speed": 6,
    }


@pytest.mark.asyncio
async def test_get_record_limits_keeps_oss_unrestricted_contract():
    db = SimpleNamespace(execute=AsyncMock())
    result = await commercial_guard.get_record_limits(db, "tenant-a")
    assert result == {
        "edition": "oss",
        "plan_code": "oss_free",
        "enforced": False,
        "max_query_hours": 0,
        "max_concurrent_downloads": 0,
        "max_download_speed": 0,
    }
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_active_record_download_count_returns_zero_for_empty_result():
    db = SimpleNamespace(execute=AsyncMock(return_value=_result(scalar=None)))
    assert await commercial_guard.get_active_record_download_count(db, "tenant-a") == 0
    db.execute.assert_awaited_once()


def test_subscription_near_expiry_is_disabled_outside_server_edition(monkeypatch):
    monkeypatch.setattr(settings, "APP_EDITION", "oss")
    sub = SimpleNamespace(ends_at=datetime.datetime.now(datetime.timezone.utc))
    assert commercial_guard.is_subscription_near_expiry(sub, 7) == (False, "")


@pytest.mark.parametrize("ends_at", [None, datetime.datetime(2027, 1, 30, tzinfo=datetime.timezone.utc)])
def test_subscription_near_expiry_ignores_missing_or_distant_expiry(ends_at, monkeypatch):
    monkeypatch.setattr(settings, "APP_EDITION", "server")
    assert commercial_guard.is_subscription_near_expiry(SimpleNamespace(ends_at=ends_at), 7) == (False, "")


def test_subscription_near_expiry_reports_expiry_within_requested_days(monkeypatch):
    monkeypatch.setattr(settings, "APP_EDITION", "server")
    ends_at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=3)
    assert commercial_guard.is_subscription_near_expiry(SimpleNamespace(ends_at=ends_at), 7) == (True, "subscription")
    assert commercial_guard.is_subscription_near_expiry(None, 7) == (False, "")
