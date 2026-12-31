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
