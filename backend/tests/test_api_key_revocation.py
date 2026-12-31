from types import SimpleNamespace

import pytest

from app.api.v1.endpoints.user_api_keys import _revoke_api_key_record


class _RevokeSession:
    def __init__(self, rowcounts):
        self.rowcounts = iter(rowcounts)
        self.statements = []
        self.commits = 0

    async def execute(self, statement):
        self.statements.append(statement)
        return SimpleNamespace(rowcount=next(self.rowcounts))

    async def commit(self):
        self.commits += 1


@pytest.mark.asyncio
async def test_api_key_revoke_updates_only_once_and_is_idempotent():
    db = _RevokeSession([1, 0])

    first = await _revoke_api_key_record(db, "key-123")
    second = await _revoke_api_key_record(db, "key-123")

    assert first is True
    assert second is False
    assert len(db.statements) == 2
    assert db.commits == 2


@pytest.mark.asyncio
async def test_api_key_revoke_treats_already_inactive_key_as_noop():
    db = _RevokeSession([0])

    revoked = await _revoke_api_key_record(db, "key-already-revoked")

    assert revoked is False
    assert db.commits == 1
