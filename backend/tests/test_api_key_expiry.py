from datetime import datetime, timedelta, timezone

import pytest

from app.api.v1.endpoints.user_api_keys import _parse_api_key_expiry


def test_api_key_expiry_converts_utc_offset_to_utc_naive():
    now = datetime(2030, 1, 1, tzinfo=timezone.utc)

    result = _parse_api_key_expiry("2030-01-01T10:00:00+09:00", now=now)

    assert result == datetime(2030, 1, 1, 1, tzinfo=timezone.utc).replace(tzinfo=None)
    assert result.tzinfo is None


def test_api_key_expiry_interprets_naive_input_as_utc():
    now = datetime(2030, 1, 1, tzinfo=timezone.utc)

    result = _parse_api_key_expiry("2030-01-02T03:04:05", now=now)

    assert result == datetime(2030, 1, 2, 3, 4, 5)


def test_api_key_expiry_accepts_z_suffix_and_returns_utc_naive():
    now = datetime(2030, 1, 1, tzinfo=timezone.utc)

    result = _parse_api_key_expiry("2030-01-02T03:04:05Z", now=now)

    assert result == datetime(2030, 1, 2, 3, 4, 5)
    assert result.tzinfo is None


@pytest.mark.parametrize(
    "value",
    [
        "2029-12-31T23:59:59Z",
        "2030-01-01T00:00:00Z",
    ],
)
def test_api_key_expiry_rejects_past_or_exact_now(value):
    now = datetime(2030, 1, 1, tzinfo=timezone.utc)

    with pytest.raises(ValueError, match="in the future"):
        _parse_api_key_expiry(value, now=now)


@pytest.mark.parametrize("value", ["not-a-date", "", "2030-13-01T00:00:00Z"])
def test_api_key_expiry_rejects_invalid_iso_datetime(value):
    now = datetime(2030, 1, 1, tzinfo=timezone.utc)

    with pytest.raises(ValueError, match="valid ISO datetime"):
        _parse_api_key_expiry(value, now=now)


def test_api_key_expiry_compares_instants_across_timezones():
    now = datetime(2030, 1, 1, 12, 0, tzinfo=timezone(timedelta(hours=8)))

    result = _parse_api_key_expiry("2030-01-01T05:00:00Z", now=now)

    assert result == datetime(2030, 1, 1, 13, 0)
