import pytest

from app.api.v1.endpoints.logs import _ws_ticket_can_view_logs


@pytest.mark.parametrize(
    "payload,expected",
    [
        ({"sub": "1", "role": "admin"}, True),
        ({"sub": "2", "role": "owner"}, True),
        ({"sub": "3", "role": "ADMIN"}, True),
        ({"sub": "4", "role": "operator"}, False),
        ({"sub": "5", "role": "viewer"}, False),
        ({"sub": "6", "role": "operator", "is_superuser": True}, True),
        ({"sub": "7", "role": "admin", "is_superuser": False}, True),
        ({"sub": "8"}, False),
        (None, False),
        ("invalid", False),
    ],
)
def test_log_websocket_requires_admin_or_owner(payload, expected):
    assert _ws_ticket_can_view_logs(payload) is expected
