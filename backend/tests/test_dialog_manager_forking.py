import json

import pytest

from app.sip.dialog_manager import DialogManager, DialogState


@pytest.mark.asyncio
async def test_forked_2xx_responses_create_independent_dialogs():
    manager = DialogManager()

    early = await manager.create_dialog("fork-call", "local-tag", cseq=7)
    first = await manager.confirm_dialog("fork-call", "local-tag", "remote-a", cseq=7)
    second = await manager.confirm_dialog("fork-call", "local-tag", "remote-b", cseq=7)

    assert first is early
    assert second is not None
    assert second is not first
    assert first.to_tag == "remote-a"
    assert second.to_tag == "remote-b"
    assert first.state is DialogState.CONFIRMED
    assert second.state is DialogState.CONFIRMED

    assert await manager.get_dialog("fork-call", "local-tag", "remote-a") is first
    assert await manager.get_dialog("fork-call", "local-tag", "remote-b") is second
    assert len(await manager.find_by_call_id("fork-call")) == 2

    assert await manager.terminate_dialog("fork-call", "local-tag", "remote-a") is first
    assert first.state is DialogState.TERMINATED
    assert second.state is DialogState.CONFIRMED
    assert await manager.get_dialog("fork-call", "local-tag", "remote-b") is second


@pytest.mark.asyncio
async def test_repeated_forked_2xx_confirmation_is_idempotent():
    manager = DialogManager()
    await manager.create_dialog("fork-retry-call", "local-tag")

    first = await manager.confirm_dialog("fork-retry-call", "local-tag", "remote-a")
    retry = await manager.confirm_dialog("fork-retry-call", "local-tag", "remote-a")

    assert first is retry
    assert len(await manager.find_by_call_id("fork-retry-call")) == 1


@pytest.mark.asyncio
async def test_session_timers_are_scoped_to_each_forked_dialog():
    manager = DialogManager()
    await manager.create_dialog("fork-timer-call", "local-tag")
    await manager.confirm_dialog("fork-timer-call", "local-tag", "remote-a")
    await manager.confirm_dialog("fork-timer-call", "local-tag", "remote-b")

    assert await manager.set_session_timer(
        "fork-timer-call", "local-tag", expires=120, refresher="uac", to_tag="remote-a"
    )
    assert await manager.set_session_timer(
        "fork-timer-call", "local-tag", expires=240, refresher="uas", to_tag="remote-b"
    )

    first = await manager.get_dialog("fork-timer-call", "local-tag", "remote-a")
    second = await manager.get_dialog("fork-timer-call", "local-tag", "remote-b")
    assert first.session_data["session_expires"] == 120
    assert second.session_data["session_expires"] == 240
    assert first.session_data["session_refresher"] == "uac"
    assert second.session_data["session_refresher"] == "uas"


@pytest.mark.asyncio
async def test_remote_cseq_validation_is_scoped_to_each_forked_dialog():
    manager = DialogManager()
    await manager.create_dialog("fork-cseq-call", "local-tag")
    await manager.confirm_dialog("fork-cseq-call", "local-tag", "remote-a")
    await manager.confirm_dialog("fork-cseq-call", "local-tag", "remote-b")

    assert await manager.update_remote_seq(
        "fork-cseq-call", "local-tag", 10, to_tag="remote-a"
    )
    assert await manager.update_remote_seq(
        "fork-cseq-call", "local-tag", 7, to_tag="remote-b"
    )
    assert not await manager.update_remote_seq(
        "fork-cseq-call", "local-tag", 9, to_tag="remote-a"
    )

    first = await manager.get_dialog("fork-cseq-call", "local-tag", "remote-a")
    second = await manager.get_dialog("fork-cseq-call", "local-tag", "remote-b")
    assert first.remote_seq == 10
    assert second.remote_seq == 7


@pytest.mark.asyncio
async def test_dialog_locks_are_independent_for_each_fork():
    manager = DialogManager()
    await manager.create_dialog("fork-lock-call", "local-tag")
    await manager.confirm_dialog("fork-lock-call", "local-tag", "remote-a")
    await manager.confirm_dialog("fork-lock-call", "local-tag", "remote-b")

    first_lock = await manager.acquire_dialog_lock(
        "fork-lock-call", "local-tag", "remote-a"
    )
    second_lock = await manager.acquire_dialog_lock(
        "fork-lock-call", "local-tag", "remote-b"
    )
    assert first_lock is not None
    assert second_lock is not None
    assert first_lock is not second_lock


@pytest.mark.asyncio
async def test_redis_restore_reconciles_early_alias_with_confirmed_forks(monkeypatch):
    import json

    manager = DialogManager()
    manager._redis_persist = True
    snapshots = {
        "gb:sip:dialog:restore-call|local-tag": {
            "call_id": "restore-call",
            "from_tag": "local-tag",
            "to_tag": "",
            "state": "early",
        },
        "gb:sip:dialog:restore-call|local-tag|remote-a": {
            "call_id": "restore-call",
            "from_tag": "local-tag",
            "to_tag": "remote-a",
            "state": "confirmed",
        },
        "gb:sip:dialog:restore-call|local-tag|remote-b": {
            "call_id": "restore-call",
            "from_tag": "local-tag",
            "to_tag": "remote-b",
            "state": "confirmed",
        },
    }

    class FakeRedis:
        async def scan(self, cursor, match, count):
            if cursor == 0:
                return 0, list(snapshots)
            return 0, []

        async def get(self, key):
            return json.dumps(snapshots[key])

        async def delete(self, key):
            snapshots.pop(key, None)

    monkeypatch.setattr(manager, "_get_redis", lambda: FakeRedis())
    await manager.restore_from_redis()

    assert len(await manager.find_by_call_id("restore-call")) == 2
    assert await manager.get_dialog("restore-call", "local-tag", "remote-a") is not None
    assert await manager.get_dialog("restore-call", "local-tag", "remote-b") is not None


@pytest.mark.asyncio
async def test_redis_restore_does_not_revive_stale_early_alias_after_all_forks_terminate(monkeypatch):
    import json

    manager = DialogManager()
    manager._redis_persist = True
    snapshots = {
        "gb:sip:dialog:terminated-call|local-tag": {
            "call_id": "terminated-call",
            "from_tag": "local-tag",
            "to_tag": "",
            "state": "early",
        },
        "gb:sip:dialog:terminated-call|local-tag|remote-a": {
            "call_id": "terminated-call",
            "from_tag": "local-tag",
            "to_tag": "remote-a",
            "state": "terminated",
        },
    }

    class FakeRedis:
        async def scan(self, cursor, match, count):
            if cursor == 0:
                return 0, list(snapshots)
            return 0, []

        async def get(self, key):
            return json.dumps(snapshots[key])

        async def delete(self, key):
            snapshots.pop(key, None)

    monkeypatch.setattr(manager, "_get_redis", lambda: FakeRedis())
    await manager.restore_from_redis()

    assert await manager.find_by_call_id("terminated-call") == []
    assert await manager.get_dialog("terminated-call", "local-tag") is None
    # Keep the terminated fork snapshot as a tombstone until its TTL expires.
    assert "gb:sip:dialog:terminated-call|local-tag|remote-a" in snapshots


@pytest.mark.asyncio
async def test_local_cseq_allocation_is_monotonic_and_scoped_to_each_fork():
    manager = DialogManager()
    await manager.create_dialog("fork-local-cseq", "local-tag", cseq=42)
    await manager.confirm_dialog("fork-local-cseq", "local-tag", "remote-a", cseq=42)
    await manager.confirm_dialog("fork-local-cseq", "local-tag", "remote-b", cseq=42)

    first = await manager.next_cseq("fork-local-cseq", "local-tag", "remote-a")
    second = await manager.next_cseq("fork-local-cseq", "local-tag", "remote-a")
    other = await manager.next_cseq("fork-local-cseq", "local-tag", "remote-b")

    assert first == 43
    assert second == 44
    assert other == 43


@pytest.mark.asyncio
async def test_local_cseq_allocation_advances_above_database_session_sequence():
    manager = DialogManager()
    await manager.create_dialog("fork-cseq-minimum", "local-tag", cseq=5)
    await manager.confirm_dialog("fork-cseq-minimum", "local-tag", "remote-a", cseq=5)

    next_value = await manager.next_cseq(
        "fork-cseq-minimum", "local-tag", "remote-a", minimum=19
    )

    dialog = await manager.get_dialog("fork-cseq-minimum", "local-tag", "remote-a")
    assert next_value == 20
    assert dialog.cseq == 20
    assert dialog.local_seq == 20


@pytest.mark.asyncio
async def test_confirmed_dialog_persists_initial_cseq_contact_and_uac_route_set():
    manager = DialogManager()
    await manager.create_dialog("fork-route-state", "local-tag", cseq=23)

    dialog = await manager.confirm_dialog(
        "fork-route-state",
        "local-tag",
        "remote-a",
        cseq=23,
        remote_target="sip:camera.example:5070;transport=tcp",
        route_set=["<sip:edge-b.example;lr>", "<sip:edge-a.example;lr>"],
    )

    assert dialog is not None
    assert dialog.cseq == 23
    assert dialog.local_seq == 23
    assert dialog.remote_target == "sip:camera.example:5070;transport=tcp"
    assert dialog.route_set == [
        "<sip:edge-b.example;lr>",
        "<sip:edge-a.example;lr>",
    ]


@pytest.mark.asyncio
async def test_update_remote_target_changes_only_selected_fork():
    manager = DialogManager()
    await manager.create_dialog("fork-target-update", "local-tag", cseq=7)
    await manager.confirm_dialog(
        "fork-target-update",
        "local-tag",
        "remote-a",
        cseq=7,
        remote_target="sip:old-a.example",
    )
    await manager.confirm_dialog(
        "fork-target-update",
        "local-tag",
        "remote-b",
        cseq=7,
        remote_target="sip:old-b.example",
    )

    updated = await manager.update_remote_target(
        "fork-target-update",
        "local-tag",
        "sip:new-a.example;transport=tcp",
        "remote-a",
    )
    first = await manager.get_dialog("fork-target-update", "local-tag", "remote-a")
    second = await manager.get_dialog("fork-target-update", "local-tag", "remote-b")

    assert updated is True
    assert first.remote_target == "sip:new-a.example;transport=tcp"
    assert second.remote_target == "sip:old-b.example"


@pytest.mark.asyncio
async def test_update_remote_target_rejects_empty_or_missing_dialog():
    manager = DialogManager()
    await manager.create_dialog("fork-target-empty", "local-tag", cseq=1)
    await manager.confirm_dialog("fork-target-empty", "local-tag", "remote-a")

    assert not await manager.update_remote_target(
        "fork-target-empty", "local-tag", "", "remote-a"
    )
    assert not await manager.update_remote_target(
        "missing-call", "local-tag", "sip:target.example", "remote-a"
    )


@pytest.mark.asyncio
async def test_redis_dialog_persistence_rejects_out_of_order_snapshots(monkeypatch):
    import json

    manager = DialogManager()
    manager._redis_persist = True
    stored = {}

    class FakeRedis:
        async def eval(self, script, numkeys, key, ttl, payload, revision):
            current = stored.get(key)
            if current:
                current_revision = json.loads(current).get("persist_revision", 0)
                if current_revision >= int(revision):
                    return 0
            stored[key] = payload
            return 1

    monkeypatch.setattr(manager, "_get_redis", lambda: FakeRedis())
    await manager.create_dialog("revision-call", "local-tag")
    dialog = await manager.confirm_dialog(
        "revision-call", "local-tag", "remote-a", remote_target="sip:old-target.example"
    )
    old_snapshot = manager._snapshot_dialog(dialog)
    dialog.remote_target = "sip:new-target.example"
    new_snapshot = manager._snapshot_dialog(dialog)

    # Simulate the newer write completing before the older fire-and-forget task.
    await manager._persist_snapshot(new_snapshot)
    await manager._persist_snapshot(old_snapshot)

    saved = json.loads(stored["gb:sip:dialog:revision-call|local-tag|remote-a"])
    assert saved["persist_revision"] == new_snapshot["persist_revision"]
    assert saved["remote_target"] == "sip:new-target.example"
    assert saved["state"] == "confirmed"


@pytest.mark.asyncio
async def test_redis_restore_seeds_persist_revision_for_next_write(monkeypatch):
    import json

    manager = DialogManager()
    manager._redis_persist = True
    snapshots = {
        "gb:sip:dialog:revision-restore|local-tag|remote-a": {
            "call_id": "revision-restore",
            "from_tag": "local-tag",
            "to_tag": "remote-a",
            "state": "confirmed",
            "persist_revision": 41,
        }
    }

    class FakeRedis:
        async def scan(self, cursor, match, count):
            return (0, list(snapshots)) if cursor == 0 else (0, [])

        async def get(self, key):
            return json.dumps(snapshots[key])

    monkeypatch.setattr(manager, "_get_redis", lambda: FakeRedis())
    await manager.restore_from_redis()
    dialog = await manager.get_dialog("revision-restore", "local-tag", "remote-a")
    snapshot = manager._snapshot_dialog(dialog)

    assert snapshot["persist_revision"] == 42


@pytest.mark.asyncio
async def test_next_cseq_rejects_terminated_dialog():
    manager = DialogManager()
    await manager.create_dialog("terminated-cseq", "local-tag", cseq=8)
    dialog = await manager.confirm_dialog(
        "terminated-cseq", "local-tag", "remote-a", cseq=8
    )

    assert await manager.next_cseq(
        "terminated-cseq", "local-tag", "remote-a", minimum=8
    ) == 9
    await manager.terminate_dialog("terminated-cseq", "local-tag", "remote-a")

    assert dialog.state is DialogState.TERMINATED
    assert await manager.next_cseq(
        "terminated-cseq", "local-tag", "remote-a", minimum=9
    ) is None


@pytest.mark.asyncio
async def test_outbound_request_locks_are_scoped_to_each_dialog_fork():
    manager = DialogManager()
    await manager.create_dialog("fork-request-lock", "local-tag")
    await manager.confirm_dialog("fork-request-lock", "local-tag", "remote-a")
    await manager.confirm_dialog("fork-request-lock", "local-tag", "remote-b")

    first = await manager.acquire_dialog_request_lock(
        "fork-request-lock", "local-tag", "remote-a"
    )
    first_again = await manager.acquire_dialog_request_lock(
        "fork-request-lock", "local-tag", "remote-a"
    )
    second = await manager.acquire_dialog_request_lock(
        "fork-request-lock", "local-tag", "remote-b"
    )

    assert first is not None
    assert first._local_lock is first_again._local_lock
    assert second is not None
    assert second is not first

    async with first:
        assert first.locked()
        assert not second.locked()


@pytest.mark.asyncio
async def test_outbound_request_lock_is_unavailable_after_dialog_termination():
    manager = DialogManager()
    await manager.create_dialog("terminated-request-lock", "local-tag")
    await manager.confirm_dialog("terminated-request-lock", "local-tag", "remote-a")

    assert await manager.acquire_dialog_request_lock(
        "terminated-request-lock", "local-tag", "remote-a"
    ) is not None
    await manager.terminate_dialog("terminated-request-lock", "local-tag", "remote-a")

    assert await manager.acquire_dialog_request_lock(
        "terminated-request-lock", "local-tag", "remote-a"
    ) is None


@pytest.mark.asyncio
async def test_dialog_termination_waits_for_inflight_outbound_request():
    import asyncio

    manager = DialogManager()
    await manager.create_dialog("request-termination-race", "local-tag")
    dialog = await manager.confirm_dialog(
        "request-termination-race", "local-tag", "remote-a"
    )
    request_lock = await manager.acquire_dialog_request_lock(
        "request-termination-race", "local-tag", "remote-a"
    )
    assert request_lock is not None

    await request_lock.__aenter__()
    termination = asyncio.create_task(
        manager.terminate_dialog(
            "request-termination-race", "local-tag", "remote-a"
        )
    )
    await asyncio.sleep(0)

    assert not termination.done()
    assert dialog.state is DialogState.CONFIRMED

    await request_lock.__aexit__(None, None, None)
    terminated = await asyncio.wait_for(termination, timeout=1)

    assert terminated is dialog
    assert dialog.state is DialogState.TERMINATED


@pytest.mark.asyncio
async def test_device_termination_waits_for_inflight_dialog_request():
    import asyncio

    manager = DialogManager()
    dialog = await manager.create_dialog(
        "device-termination-race",
        "local-tag",
        session_data={"device_id": "34020000001320000001"},
    )
    await manager.confirm_dialog(
        "device-termination-race", "local-tag", "remote-a"
    )
    request_lock = await manager.acquire_dialog_request_lock(
        "device-termination-race", "local-tag", "remote-a"
    )
    assert request_lock is not None

    await request_lock.__aenter__()
    termination = asyncio.create_task(
        manager.terminate_dialogs_by_device("34020000001320000001")
    )
    await asyncio.sleep(0)

    assert not termination.done()
    assert dialog.state is DialogState.CONFIRMED

    await request_lock.__aexit__(None, None, None)
    terminated = await asyncio.wait_for(termination, timeout=1)

    assert terminated == [dialog]
    assert dialog.state is DialogState.TERMINATED


@pytest.mark.asyncio
async def test_redis_dialog_request_lock_serializes_separate_managers(monkeypatch):
    import asyncio

    class SharedRedis:
        def __init__(self):
            self.values = {}

        async def set(self, key, value, nx=False, ex=None):
            if nx and key in self.values:
                return None
            self.values[key] = value
            return True

        async def get(self, key):
            return self.values.get(key)

        async def eval(self, script, numkeys, key, token, *args):
            if self.values.get(key) != token:
                return 0
            if "EXPIRE" in script:
                return 1
            if "DEL" in script:
                del self.values[key]
                return 1
            return 0

    redis = SharedRedis()
    managers = [DialogManager(), DialogManager()]
    for manager in managers:
        manager._redis_persist = True
        monkeypatch.setattr(manager, "_get_redis", lambda redis=redis: redis)
        await manager.create_dialog("shared-lock-call", "local-tag")
        await manager.confirm_dialog("shared-lock-call", "local-tag", "remote-tag")

    first = await managers[0].acquire_dialog_request_lock(
        "shared-lock-call", "local-tag", "remote-tag"
    )
    second = await managers[1].acquire_dialog_request_lock(
        "shared-lock-call", "local-tag", "remote-tag"
    )
    assert first is not None
    assert second is not None

    entered = []

    async def hold_first():
        async with first:
            entered.append("first")
            await asyncio.sleep(0.05)

    async def hold_second():
        async with second:
            entered.append("second")

    first_task = asyncio.create_task(hold_first())
    await asyncio.sleep(0)
    second_task = asyncio.create_task(hold_second())
    await asyncio.sleep(0.02)
    assert entered == ["first"]

    await asyncio.gather(first_task, second_task)
    assert entered == ["first", "second"]
    assert not redis.values


@pytest.mark.asyncio
async def test_redis_dialog_lock_refreshes_remote_tombstone_and_sequence(monkeypatch):
    import json

    class SharedRedis:
        def __init__(self):
            self.values = {}

        async def set(self, key, value, nx=False, ex=None):
            if nx and key in self.values:
                return None
            self.values[key] = value
            return True

        async def get(self, key):
            return self.values.get(key)

        async def eval(self, script, numkeys, key, token, *args):
            if self.values.get(key) != token:
                return 0
            if "DEL" in script:
                del self.values[key]
            return 1

    redis = SharedRedis()
    manager = DialogManager()
    manager._redis_persist = True
    monkeypatch.setattr(manager, "_get_redis", lambda: redis)
    dialog = await manager.create_dialog("remote-tombstone-call", "local-tag")
    await manager.confirm_dialog("remote-tombstone-call", "local-tag", "remote-tag")
    redis.values[
        "gb:sip:dialog:remote-tombstone-call|local-tag|remote-tag"
    ] = json.dumps(
        {
            "call_id": "remote-tombstone-call",
            "from_tag": "local-tag",
            "to_tag": "remote-tag",
            "state": DialogState.TERMINATED.value,
            "persist_revision": 12,
            "local_seq": 19,
            "remote_seq": 7,
            "cseq": 19,
            "remote_target": "sip:device@192.0.2.55",
            "route_set": ["<sip:proxy.example;lr>"],
            "session_data": {"session_expires": 240, "session_refresher": "uas"},
            "updated_at": 1234567890.0,
        }
    )

    request_lock = await manager.acquire_dialog_request_lock(
        "remote-tombstone-call", "local-tag", "remote-tag"
    )
    assert request_lock is not None
    async with request_lock:
        assert dialog.is_terminated()
        assert dialog.local_seq == 19
        assert dialog.remote_seq == 7
        assert dialog.cseq == 19
        assert dialog.remote_target == "sip:device@192.0.2.55"
        assert dialog.route_set == ["<sip:proxy.example;lr>"]
        assert dialog.session_data["session_expires"] == 240
        assert dialog.session_data["session_refresher"] == "uas"
        assert manager._persist_revisions[
            "remote-tombstone-call|local-tag|remote-tag"
        ] == 12


@pytest.mark.asyncio
async def test_redis_dialog_cseq_allocation_fails_closed_when_persistence_unavailable(monkeypatch):
    manager = DialogManager()
    manager._redis_persist = True
    monkeypatch.setattr(manager, "_get_redis", lambda: None)
    dialog = await manager.create_dialog("cseq-persist-failure", "local-tag")
    await manager.confirm_dialog("cseq-persist-failure", "local-tag", "remote-tag")

    with pytest.raises(RuntimeError, match="Redis is unavailable"):
        await manager.next_cseq("cseq-persist-failure", "local-tag", "remote-tag")

    # The unpersisted number is consumed locally and is never returned for use.
    assert dialog.cseq == 2


@pytest.mark.asyncio
async def test_dialog_target_and_session_updates_can_wait_for_redis_persistence(monkeypatch):
    import json

    class SnapshotRedis:
        def __init__(self):
            self.values = {}

        async def eval(self, script, numkeys, key, ttl, payload, revision):
            current = self.values.get(key)
            if current and json.loads(current).get("persist_revision", 0) >= int(revision):
                return 0
            self.values[key] = payload
            return 1

        async def get(self, key):
            return self.values.get(key)

    redis = SnapshotRedis()
    manager = DialogManager()
    manager._redis_persist = True
    monkeypatch.setattr(manager, "_get_redis", lambda: redis)
    dialog = await manager.create_dialog("sync-refresh-call", "local-tag")
    await manager.confirm_dialog("sync-refresh-call", "local-tag", "remote-tag")

    assert await manager.update_remote_target(
        "sync-refresh-call",
        "local-tag",
        "sip:device@192.0.2.20",
        "remote-tag",
        persist_immediately=True,
    )
    target_snapshot = json.loads(
        redis.values["gb:sip:dialog:sync-refresh-call|local-tag|remote-tag"]
    )
    assert target_snapshot["remote_target"] == "sip:device@192.0.2.20"

    await manager.update_session_data(
        "sync-refresh-call",
        "local-tag",
        {"session_expires": 180, "session_refresher": "uac"},
        "remote-tag",
        persist_immediately=True,
    )
    session_snapshot = json.loads(
        redis.values["gb:sip:dialog:sync-refresh-call|local-tag|remote-tag"]
    )
    assert session_snapshot["session_data"]["session_expires"] == 180
    assert session_snapshot["session_data"]["session_refresher"] == "uac"
    assert session_snapshot["persist_revision"] > target_snapshot["persist_revision"]
    assert dialog.remote_target == "sip:device@192.0.2.20"


@pytest.mark.asyncio
async def test_redis_remote_cseq_validation_refreshes_and_persists_across_workers(monkeypatch):
    import asyncio
    import json

    class SharedRedis:
        def __init__(self):
            self.values = {}

        async def set(self, key, value, nx=False, ex=None):
            if nx and key in self.values:
                return None
            self.values[key] = value
            return True

        async def get(self, key):
            return self.values.get(key)

        async def eval(self, script, numkeys, key, *args):
            if "EXPIRE" in script:
                return int(self.values.get(key) == args[0])
            if "DEL" in script:
                if self.values.get(key) == args[0]:
                    del self.values[key]
                    return 1
                return 0
            current = self.values.get(key)
            incoming = json.loads(args[1])
            if current and json.loads(current).get("persist_revision", 0) >= incoming["persist_revision"]:
                return 0
            self.values[key] = args[1]
            return 1

    redis = SharedRedis()
    manager = DialogManager()
    manager._redis_persist = True
    monkeypatch.setattr(manager, "_get_redis", lambda: redis)
    await manager.create_dialog("remote-cseq-call", "local-tag")
    await manager.confirm_dialog("remote-cseq-call", "local-tag", "remote-tag")
    if manager._pending_persist_tasks:
        await asyncio.gather(*manager._pending_persist_tasks)

    redis.values["gb:sip:dialog:remote-cseq-call|local-tag|remote-tag"] = json.dumps(
        {
            "call_id": "remote-cseq-call",
            "from_tag": "local-tag",
            "to_tag": "remote-tag",
            "state": "confirmed",
            "persist_revision": 12,
            "cseq": 4,
            "local_seq": 4,
            "remote_seq": 10,
            "remote_target": "sip:device@192.0.2.77",
            "route_set": [],
            "session_data": {},
        }
    )

    assert not await manager.update_remote_seq(
        "remote-cseq-call", "local-tag", 10, to_tag="remote-tag"
    )
    assert await manager.update_remote_seq(
        "remote-cseq-call", "local-tag", 11, to_tag="remote-tag"
    )
    dialog = await manager.get_dialog("remote-cseq-call", "local-tag", "remote-tag")
    assert dialog.remote_seq == 11
    assert dialog.remote_target == "sip:device@192.0.2.77"
    persisted = json.loads(
        redis.values["gb:sip:dialog:remote-cseq-call|local-tag|remote-tag"]
    )
    assert persisted["remote_seq"] == 11
    assert persisted["persist_revision"] > 12


@pytest.mark.asyncio
async def test_cold_worker_restores_redis_dialog_before_bye_cseq_validation(monkeypatch):
    import json

    class SharedRedis:
        def __init__(self):
            self.values = {
                "gb:sip:dialog:cold-worker-call|local-tag|remote-tag": json.dumps(
                    {
                        "persist_revision": 21,
                        "call_id": "cold-worker-call",
                        "from_tag": "local-tag",
                        "to_tag": "remote-tag",
                        "state": "confirmed",
                        "cseq": 8,
                        "local_seq": 8,
                        "remote_seq": 30,
                        "created_at": 1000.0,
                        "updated_at": 1001.0,
                        "remote_target": "sip:camera@192.0.2.88",
                        "route_set": ["<sip:proxy.example;lr>"],
                        "session_data": {"session_expires": 180},
                        "secure": False,
                    }
                )
            }

        async def get(self, key):
            return self.values.get(key)

        async def set(self, key, value, nx=False, ex=None):
            if nx and key in self.values:
                return None
            self.values[key] = value
            return True

        async def eval(self, script, numkeys, key, *args):
            if "EXPIRE" in script:
                return int(self.values.get(key) == args[0])
            if "DEL" in script:
                if self.values.get(key) == args[0]:
                    del self.values[key]
                    return 1
                return 0
            current = self.values.get(key)
            revision = int(args[2])
            if current and int(json.loads(current).get("persist_revision", 0)) >= revision:
                return 0
            self.values[key] = args[1]
            return 1

    redis = SharedRedis()
    manager = DialogManager()
    manager._redis_persist = True
    monkeypatch.setattr(manager, "_get_redis", lambda: redis)

    # This manager has never seen the dialog locally; it must hydrate from Redis.
    assert await manager.get_dialog("cold-worker-call", "local-tag", "remote-tag") is None
    assert not await manager.update_remote_seq(
        "cold-worker-call", "local-tag", 30, to_tag="remote-tag"
    )
    dialog = await manager.get_dialog("cold-worker-call", "local-tag", "remote-tag")
    assert dialog is not None
    assert dialog.remote_seq == 30
    assert dialog.remote_target == "sip:camera@192.0.2.88"
    assert dialog.route_set == ["<sip:proxy.example;lr>"]

    assert await manager.update_remote_seq(
        "cold-worker-call", "local-tag", 31, to_tag="remote-tag"
    )
    persisted = json.loads(
        redis.values["gb:sip:dialog:cold-worker-call|local-tag|remote-tag"]
    )
    assert persisted["remote_seq"] == 31
    assert persisted["persist_revision"] > 21


@pytest.mark.asyncio
async def test_dialog_request_lock_rejects_completion_after_redis_lease_loss(monkeypatch):
    class LeaseRedis:
        def __init__(self):
            self.values = {}

        async def get(self, key):
            return self.values.get(key)

        async def set(self, key, value, nx=False, ex=None):
            if nx and key in self.values:
                return None
            self.values[key] = value
            return True

        async def eval(self, script, numkeys, key, *args):
            if "EXPIRE" in script:
                return int(self.values.get(key) == args[0])
            if "DEL" in script and self.values.get(key) == args[0]:
                del self.values[key]
                return 1
            return 0

    redis = LeaseRedis()
    manager = DialogManager()
    manager._redis_persist = True
    monkeypatch.setattr(manager, "_get_redis", lambda: redis)
    await manager.create_dialog("lease-loss-call", "local-tag")
    await manager.confirm_dialog("lease-loss-call", "local-tag", "remote-tag")

    request_lock = await manager.acquire_dialog_request_lock(
        "lease-loss-call", "local-tag", "remote-tag"
    )
    with pytest.raises(RuntimeError, match="lease was lost"):
        async with request_lock:
            redis.values[request_lock._redis_key] = "another-worker-token"


@pytest.mark.asyncio
async def test_dialog_request_lock_fails_closed_on_malformed_redis_snapshot(monkeypatch):
    class MalformedSnapshotRedis:
        def __init__(self):
            self.values = {"gb:sip:dialog:malformed-call|local-tag|remote-tag": "{not-json"}

        async def get(self, key):
            return self.values.get(key)

        async def set(self, key, value, nx=False, ex=None):
            if nx and key in self.values:
                return None
            self.values[key] = value
            return True

        async def eval(self, script, numkeys, key, *args):
            if "DEL" in script and self.values.get(key) == args[0]:
                del self.values[key]
                return 1
            return 0

    redis = MalformedSnapshotRedis()
    manager = DialogManager()
    await manager.create_dialog("malformed-call", "local-tag")
    await manager.confirm_dialog("malformed-call", "local-tag", "remote-tag")
    manager._redis_persist = True
    monkeypatch.setattr(manager, "_get_redis", lambda: redis)

    request_lock = await manager.acquire_dialog_request_lock(
        "malformed-call", "local-tag", "remote-tag"
    )
    with pytest.raises(RuntimeError, match="snapshot is invalid"):
        async with request_lock:
            pytest.fail("operation must not run with a malformed persisted snapshot")

    assert not request_lock._local_lock.locked()
    assert request_lock._redis_key not in redis.values


@pytest.mark.asyncio
async def test_dialog_request_lock_rejects_redis_snapshot_for_different_dialog(monkeypatch):
    import json

    class MismatchedSnapshotRedis:
        def __init__(self):
            self.values = {}

        async def get(self, key):
            return self.values.get(key)

        async def set(self, key, value, nx=False, ex=None):
            if nx and key in self.values:
                return None
            self.values[key] = value
            return True

        async def eval(self, script, numkeys, key, *args):
            if "DEL" in script and self.values.get(key) == args[0]:
                del self.values[key]
                return 1
            return 0

    redis = MismatchedSnapshotRedis()
    manager = DialogManager()
    await manager.create_dialog("expected-call", "local-tag")
    await manager.confirm_dialog("expected-call", "local-tag", "remote-tag")
    redis.values[
        "gb:sip:dialog:expected-call|local-tag|remote-tag"
    ] = json.dumps(
        {
            "call_id": "different-call",
            "from_tag": "local-tag",
            "to_tag": "remote-tag",
            "state": "terminated",
            "persist_revision": 99,
            "local_seq": 99,
            "remote_seq": 99,
            "cseq": 99,
            "route_set": [],
            "session_data": {},
        }
    )
    manager._redis_persist = True
    monkeypatch.setattr(manager, "_get_redis", lambda: redis)

    request_lock = await manager.acquire_dialog_request_lock(
        "expected-call", "local-tag", "remote-tag"
    )
    with pytest.raises(RuntimeError, match="identity mismatch"):
        async with request_lock:
            pytest.fail("mismatched snapshot must not be applied")

    dialog = await manager.get_dialog("expected-call", "local-tag", "remote-tag")
    assert dialog is not None
    assert dialog.state.value == "confirmed"
    assert dialog.local_seq < 99
    assert dialog.remote_seq < 99


@pytest.mark.asyncio
async def test_terminate_dialog_propagates_redis_tombstone_persistence_failure(monkeypatch):
    class LeaseRedis:
        def __init__(self):
            self.values = {}

        async def get(self, key):
            return self.values.get(key)

        async def set(self, key, value, nx=False, ex=None):
            if nx and key in self.values:
                return None
            self.values[key] = value
            return True

        async def eval(self, script, numkeys, key, *args):
            if "DEL" in script and self.values.get(key) == args[0]:
                del self.values[key]
                return 1
            return 0

    manager = DialogManager()
    dialog = await manager.create_dialog("tombstone-failure-call", "local-tag")
    await manager.confirm_dialog("tombstone-failure-call", "local-tag", "remote-tag")
    redis = LeaseRedis()
    manager._redis_persist = True
    monkeypatch.setattr(manager, "_get_redis", lambda: redis)

    async def fail_persist(snapshot, *, raise_on_error=False):
        raise RuntimeError("Redis SIP dialog state persistence failed")

    monkeypatch.setattr(manager, "_persist_snapshot", fail_persist)
    with pytest.raises(RuntimeError, match="tombstone persistence failed|state persistence failed"):
        await manager.terminate_dialog(
            "tombstone-failure-call", "local-tag", "remote-tag"
        )
    assert not dialog.is_terminated()
    assert not any("dialog_request_lock" in key for key in redis.values)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("eval_result", "message"),
    [
        (0, "revision was not persisted"),
        (-1, "snapshot is malformed"),
    ],
)
async def test_critical_dialog_persistence_rejects_uncommitted_redis_results(
    monkeypatch, eval_result, message
):
    class RejectingRedis:
        async def eval(self, *args):
            return eval_result

    manager = DialogManager()
    manager._redis_persist = True
    monkeypatch.setattr(manager, "_get_redis", lambda: RejectingRedis())
    snapshot = {
        "persist_revision": 4,
        "call_id": "persist-result-call",
        "from_tag": "local-tag",
        "to_tag": "remote-tag",
        "state": DialogState.TERMINATED.value,
        "cseq": 4,
        "local_seq": 4,
        "remote_seq": 3,
        "updated_at": 1.0,
        "route_set": [],
        "session_data": {},
    }

    with pytest.raises(RuntimeError, match=message):
        await manager._persist_snapshot(snapshot, raise_on_error=True)


@pytest.mark.asyncio
async def test_redis_restore_skips_snapshot_with_mismatched_key_identity(monkeypatch):
    manager = DialogManager()
    manager._redis_persist = True
    snapshots = {
        "gb:sip:dialog:expected-call|local-tag|remote-tag": {
            "call_id": "different-call",
            "from_tag": "local-tag",
            "to_tag": "remote-tag",
            "state": "confirmed",
            "cseq": 77,
        }
    }

    class FakeRedis:
        async def scan(self, cursor, match, count):
            return (0, list(snapshots)) if cursor == 0 else (0, [])

        async def get(self, key):
            return json.dumps(snapshots[key])

    monkeypatch.setattr(manager, "_get_redis", lambda: FakeRedis())
    await manager.restore_from_redis()

    assert await manager.find_by_call_id("expected-call") == []
    assert await manager.find_by_call_id("different-call") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid_fields",
    [
        {"state": "unknown"},
        {"persist_revision": -1},
        {"cseq": True},
        {"updated_at": float("nan")},
        {"route_set": "not-a-list"},
        {"session_data": []},
    ],
)
async def test_redis_restore_skips_malformed_dialog_snapshots(monkeypatch, invalid_fields):
    manager = DialogManager()
    manager._redis_persist = True
    snapshot = {
        "persist_revision": 2,
        "call_id": "malformed-restore-call",
        "from_tag": "local-tag",
        "to_tag": "remote-tag",
        "state": "confirmed",
        "cseq": 9,
        "created_at": 100.0,
        "updated_at": 101.0,
        "local_seq": 9,
        "remote_seq": 8,
        "route_set": [],
        "session_data": {},
        "remote_target": "",
        "secure": False,
    }
    snapshot.update(invalid_fields)

    class FakeRedis:
        async def scan(self, cursor, match, count):
            return (0, ["gb:sip:dialog:malformed-restore-call|local-tag|remote-tag"])

        async def get(self, key):
            return json.dumps(snapshot)

    monkeypatch.setattr(manager, "_get_redis", lambda: FakeRedis())
    await manager.restore_from_redis()

    assert await manager.find_by_call_id("malformed-restore-call") == []


@pytest.mark.asyncio
async def test_redis_restore_does_not_publish_partial_state_on_scan_failure(monkeypatch):
    manager = DialogManager()
    manager._redis_persist = True
    snapshot = {
        "persist_revision": 3,
        "call_id": "partial-restore-call",
        "from_tag": "local-tag",
        "to_tag": "",
        "state": "confirmed",
        "cseq": 5,
        "created_at": 100.0,
        "updated_at": 101.0,
        "local_seq": 5,
        "remote_seq": 4,
        "route_set": [],
        "session_data": {},
        "remote_target": "",
        "secure": False,
    }

    class FailingRedis:
        async def scan(self, cursor, match, count):
            if cursor == 0:
                return (1, ["gb:sip:dialog:partial-restore-call|local-tag"])
            raise RuntimeError("simulated Redis scan interruption")

        async def get(self, key):
            return json.dumps(snapshot)

    monkeypatch.setattr(manager, "_get_redis", lambda: FailingRedis())
    await manager.restore_from_redis()

    assert await manager.find_by_call_id("partial-restore-call") == []
    assert manager._persist_revisions == {}


@pytest.mark.asyncio
async def test_dialog_eviction_persists_newer_tombstone(monkeypatch):
    manager = DialogManager()
    manager._redis_persist = True
    snapshots = []
    monkeypatch.setattr(manager, "_schedule_persist", snapshots.append)

    dialog = await manager.create_dialog("evicted-call", "local-tag")
    assert snapshots[-1]["state"] == DialogState.EARLY.value
    first_revision = snapshots[-1]["persist_revision"]

    dialog.updated_at = 0
    await manager._evict_oldest()

    assert await manager.find_by_call_id("evicted-call") == []
    assert dialog.state is DialogState.TERMINATED
    assert snapshots[-1]["state"] == DialogState.TERMINATED.value
    assert snapshots[-1]["persist_revision"] > first_revision


@pytest.mark.asyncio
async def test_eviction_tombstone_rejects_delayed_older_snapshot(monkeypatch):
    manager = DialogManager()
    manager._redis_persist = True
    pending = []
    stored = {}

    class FakeRedis:
        async def eval(self, script, numkeys, key, ttl, payload, revision):
            current = stored.get(key)
            if current:
                current_revision = json.loads(current).get("persist_revision", 0)
                if current_revision >= int(revision):
                    return 0
            stored[key] = payload
            return 1

    redis = FakeRedis()
    monkeypatch.setattr(manager, "_get_redis", lambda: redis)
    monkeypatch.setattr(manager, "_schedule_persist", pending.append)

    dialog = await manager.create_dialog("eviction-race-call", "local-tag")
    old_snapshot = pending[-1]
    dialog.updated_at = 0
    await manager._evict_oldest()
    tombstone = pending[-1]

    assert tombstone["state"] == DialogState.TERMINATED.value
    assert tombstone["persist_revision"] > old_snapshot["persist_revision"]

    # The eviction tombstone reaches Redis before an older queued snapshot.
    await manager._persist_snapshot(tombstone)
    await manager._persist_snapshot(old_snapshot)

    saved = json.loads(stored["gb:sip:dialog:eviction-race-call|local-tag"])
    assert saved["state"] == DialogState.TERMINATED.value
    assert saved["persist_revision"] == tombstone["persist_revision"]


@pytest.mark.asyncio
async def test_redis_tombstone_fences_other_worker_revisions_and_outlives_dialog_ttl(monkeypatch):
    manager = DialogManager()
    manager._redis_persist = True
    stored = {}

    class FakeRedis:
        async def eval(self, script, numkeys, key, ttl, payload, revision):
            incoming = json.loads(payload)
            current = stored.get(key)
            if current:
                current_payload, current_ttl = current
                decoded = json.loads(current_payload)
                if decoded["state"] == DialogState.TERMINATED.value and incoming["state"] != DialogState.TERMINATED.value:
                    return 0
                if incoming["state"] != DialogState.TERMINATED.value and decoded.get("persist_revision", 0) >= int(revision):
                    return 0
            effective_ttl = max(int(ttl), 86400) if incoming["state"] == DialogState.TERMINATED.value else int(ttl)
            stored[key] = (payload, effective_ttl)
            return 1

    monkeypatch.setattr(manager, "_get_redis", lambda: FakeRedis())
    base = {
        "call_id": "cross-worker-tombstone",
        "from_tag": "local-tag",
        "to_tag": "remote-tag",
        "cseq": 10,
        "created_at": 100.0,
        "updated_at": 101.0,
        "route_set": [],
        "session_data": {},
        "remote_target": "",
        "local_seq": 10,
        "remote_seq": 9,
        "secure": False,
    }
    key = "gb:sip:dialog:cross-worker-tombstone|local-tag|remote-tag"
    newer_active = {**base, "state": DialogState.CONFIRMED.value, "persist_revision": 90}
    tombstone = {**base, "state": DialogState.TERMINATED.value, "persist_revision": 1}
    stale_worker_snapshot = {**base, "state": DialogState.CONFIRMED.value, "persist_revision": 100}

    await manager._persist_snapshot(newer_active)
    await manager._persist_snapshot(tombstone)
    await manager._persist_snapshot(stale_worker_snapshot)

    saved, ttl = stored[key]
    assert json.loads(saved)["state"] == DialogState.TERMINATED.value
    assert json.loads(saved)["persist_revision"] == 1
    assert ttl >= 86400
