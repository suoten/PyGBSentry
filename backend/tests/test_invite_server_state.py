import asyncio

import pytest

from app.sip.invite_server_state import InviteServerState
from app.sip.message import SipMessage


def _invite(branch: str) -> SipMessage:
    message = SipMessage()
    message.method = "INVITE"
    message.uri = "sip:device@example.com"
    message.headers["Via"] = f"SIP/2.0/UDP caller.example:5060;branch={branch}"
    message.headers["Call-ID"] = "shared-dialog-call"
    message.headers["CSeq"] = "1 INVITE"
    message.headers["From"] = "<sip:caller@example.com>;tag=caller"
    message.headers["To"] = "<sip:device@example.com>"
    return message


@pytest.mark.asyncio
async def test_invite_server_state_keeps_distinct_transactions_for_same_call_id():
    state = InviteServerState()
    first = _invite("z9hG4bK-first")
    second = _invite("z9hG4bK-second")

    first_key = state.key_for_message(first)
    second_key = state.key_for_message(second)
    assert first_key != second_key

    assert await state.put(first.call_id, first, ("192.0.2.1", 5060), "UDP", None) is None
    assert await state.put(second.call_id, second, ("192.0.2.2", 5060), "UDP", None) is None

    assert set(state._items) == {first_key, second_key}
    # Legacy Call-ID lookups must fail closed when more than one context exists.
    assert await state.get_stats(first.call_id) is None

    await state.pop(first_key)
    assert set(state._items) == {second_key}
    assert (await state.get_stats(second_key))["call_id"] == second.call_id


@pytest.mark.asyncio
async def test_invite_server_state_retransmission_reuses_same_transaction_context():
    state = InviteServerState()
    first = _invite("z9hG4bK-repeat")

    await state.put(first.call_id, first, ("192.0.2.1", 5060), "UDP", None)
    key = state.key_for_message(first)
    original = state._items[key]

    retransmission = _invite("z9hG4bK-repeat")
    result = await state.put(retransmission.call_id, retransmission, ("192.0.2.1", 5060), "UDP", None)
    assert result == "retransmitted_processing"

    assert len(state._items) == 1
    assert state._items[key] is original


@pytest.mark.asyncio
async def test_find_context_selects_matching_transaction_among_shared_call_id():
    state = InviteServerState()
    first = _invite("z9hG4bK-one")
    second = _invite("z9hG4bK-two")
    await state.put(first.call_id, first, ("192.0.2.1", 5060), "UDP", None)
    await state.put(second.call_id, second, ("192.0.2.2", 5060), "UDP", None)

    selected_key, selected = await state.find_context(
        first.call_id,
        lambda ctx: "branch=z9hG4bK-two" in ctx.message.get_header("Via"),
    )

    assert selected_key == state.key_for_message(second)
    assert selected.message is second


@pytest.mark.asyncio
async def test_pop_by_call_id_removes_all_transactions_for_terminated_dialog():
    state = InviteServerState()
    first = _invite("z9hG4bK-bye-one")
    second = _invite("z9hG4bK-bye-two")
    other = _invite("z9hG4bK-other-dialog")
    other.headers["Call-ID"] = "other-dialog-call"

    await state.put(first.call_id, first, ("192.0.2.1", 5060), "UDP", None)
    await state.put(second.call_id, second, ("192.0.2.2", 5060), "UDP", None)
    await state.put(other.call_id, other, ("192.0.2.3", 5060), "UDP", None)

    assert await state.pop_by_call_id(first.call_id) == 2
    assert set(state._items) == {state.key_for_message(other)}


@pytest.mark.asyncio
async def test_mark_cancelled_does_not_override_acked_or_final_invite():
    state = InviteServerState()
    acked = _invite("z9hG4bK-acked")
    final = _invite("z9hG4bK-final")
    await state.put(acked.call_id, acked, ("192.0.2.1", 5060), "UDP", None)
    await state.put(final.call_id, final, ("192.0.2.2", 5060), "UDP", None)

    acked_key = state.key_for_message(acked)
    final_key = state.key_for_message(final)
    state._items[acked_key].acked = True
    state._items[final_key].final_response = object()

    assert await state.mark_cancelled(acked_key) is None
    assert await state.mark_cancelled(final_key) is None
    assert state._items[acked_key].cancelled is False
    assert state._items[final_key].cancelled is False


@pytest.mark.asyncio
async def test_invite_final_response_claim_wins_atomically_against_cancel():
    from types import SimpleNamespace

    state = InviteServerState()
    invite = _invite("z9hG4bK-final-claim")
    await state.put(invite.call_id, invite, ("192.0.2.1", 5060), "UDP", None)
    key = state.key_for_message(invite)
    ok = SimpleNamespace(status_code=200)
    cancelled = SimpleNamespace(status_code=487)

    assert await state.claim_final_response(key, ok) is True
    assert await state.mark_cancelled(key) is None
    assert await state.claim_final_response(key, cancelled) is False
    assert (await state.get_stats(key))["final_response_sent"] is True


@pytest.mark.asyncio
async def test_cancel_claim_prevents_later_invite_200_response():
    from types import SimpleNamespace

    state = InviteServerState()
    invite = _invite("z9hG4bK-cancel-claim")
    await state.put(invite.call_id, invite, ("192.0.2.1", 5060), "UDP", None)
    key = state.key_for_message(invite)
    ok = SimpleNamespace(status_code=200)
    terminated = SimpleNamespace(status_code=487)

    assert await state.mark_cancelled(key) is not None
    assert await state.claim_final_response(key, ok) is False
    assert await state.claim_final_response(key, terminated) is True
    # The CANCEL handler and INVITE handler must not both send 487.
    assert await state.claim_final_response(key, terminated) is False


@pytest.mark.asyncio
async def test_non_2xx_timer_h_expiry_terminates_without_sending_bye(monkeypatch):
    from types import SimpleNamespace
    import app.sip.invite_server_state as invite_state_module

    state = InviteServerState()
    invite = _invite("z9hG4bK-487-timeout")
    await state.put(invite.call_id, invite, ("192.0.2.1", 5060), "TCP", None)
    key = state.key_for_message(invite)
    state._items[key].final_response = SimpleNamespace(status_code=487)
    bye_calls = []

    async def no_sleep(_seconds):
        return None

    async def record_bye(call_id):
        bye_calls.append(call_id)

    monkeypatch.setattr(invite_state_module.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(state, "_send_bye_on_timeout", record_bye)

    await state._timer_h_only_loop(key)

    assert bye_calls == []
    assert key not in state._items


@pytest.mark.asyncio
async def test_2xx_timer_h_expiry_keeps_dialog_cleanup_behavior(monkeypatch):
    from types import SimpleNamespace
    import app.sip.invite_server_state as invite_state_module

    state = InviteServerState()
    invite = _invite("z9hG4bK-200-timeout")
    await state.put(invite.call_id, invite, ("192.0.2.1", 5060), "TCP", None)
    key = state.key_for_message(invite)
    state._items[key].final_response = SimpleNamespace(status_code=200)
    bye_calls = []

    async def no_sleep(_seconds):
        return None

    async def record_bye(call_id):
        bye_calls.append(call_id)

    monkeypatch.setattr(invite_state_module.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(state, "_send_bye_on_timeout", record_bye)

    await state._timer_h_only_loop(key)

    assert bye_calls == [key]
    assert key not in state._items


@pytest.mark.asyncio
async def test_udp_non_2xx_timer_h_expiry_does_not_send_bye(monkeypatch):
    from types import SimpleNamespace
    import app.sip.invite_server_state as invite_state_module

    state = InviteServerState()
    invite = _invite("z9hG4bK-udp-487-timeout")
    await state.put(invite.call_id, invite, ("192.0.2.1", 5060), "UDP", None)
    key = state.key_for_message(invite)
    state._items[key].final_response = SimpleNamespace(status_code=487)
    bye_calls = []

    async def no_sleep(_seconds):
        return None

    async def record_bye(call_id):
        bye_calls.append(call_id)

    monkeypatch.setattr(invite_state_module.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(invite_state_module, "_T1X64", 0)
    monkeypatch.setattr(state, "_send_bye_on_timeout", record_bye)

    await state._retransmit_loop(key)

    assert bye_calls == []
    assert key not in state._items


@pytest.mark.asyncio
async def test_timer_h_bye_uses_dialog_target_tags_route_and_new_via():
    state = InviteServerState()
    invite = _invite("z9hG4bK-dialog-bye")
    invite.headers["Call-ID"] = "timer-h-route-call"
    invite.headers["Contact"] = "<sip:caller@192.0.2.10:5070;transport=udp>"
    invite.headers["Record-Route"] = "<sip:proxy-a@192.0.2.10:5060;lr>, <sip:proxy-b@192.0.2.20:5060;lr>"
    response = SipMessage()
    response.status_code = 200
    response.headers["To"] = "<sip:device@example.com>;tag=local-tag"

    await state.put(invite.call_id, invite, ("192.0.2.10", 5070), "UDP", object())
    key = state.key_for_message(invite)
    state._items[key].final_response = response
    sent = []

    async def capture_sender(transport, proto, addr, message):
        sent.append((transport, proto, addr, message))

    state.set_sender(capture_sender)
    await state._send_bye_on_timeout(key)

    assert len(sent) == 1
    bye = sent[0][3]
    assert bye.method == "BYE"
    assert bye.uri == "sip:caller@192.0.2.10:5070;transport=udp"
    assert bye.get_header("From") == "<sip:device@example.com>;tag=local-tag"
    assert bye.get_header("To") == "<sip:caller@example.com>;tag=caller"
    cseq_parts = bye.get_header("CSeq").split()
    assert int(cseq_parts[0]) == 2
    assert cseq_parts[1] == "BYE"
    assert "branch=z9hG4bK" in bye.get_header("Via")
    assert bye.get_header("Via") != invite.get_header("Via")
    assert bye.get_header("Route") == "<sip:proxy-b@192.0.2.20:5060;lr>, <sip:proxy-a@192.0.2.10:5060;lr>"
    assert sent[0][2] == ("192.0.2.20", 5060)


@pytest.mark.asyncio
async def test_timer_h_bye_is_not_sent_without_dialog_contact_or_tags():
    state = InviteServerState()
    invite = _invite("z9hG4bK-incomplete-bye")
    response = SipMessage()
    response.status_code = 200
    response.headers["To"] = "<sip:device@example.com>;tag=local-tag"

    await state.put(invite.call_id, invite, ("192.0.2.1", 5060), "UDP", object())
    key = state.key_for_message(invite)
    state._items[key].final_response = response
    sent = []

    async def capture_sender(transport, proto, addr, message):
        sent.append(message)

    state.set_sender(capture_sender)
    await state._send_bye_on_timeout(key)

    assert sent == []


@pytest.mark.asyncio
async def test_timer_h_bye_applies_strict_route_set_routing():
    state = InviteServerState()
    invite = _invite("z9hG4bK-strict-route-bye")
    invite.headers["Contact"] = "<sip:caller@192.0.2.10:5070>"
    invite.headers["Record-Route"] = "<sip:proxy-loose@192.0.2.30:5060;lr>, <sip:proxy-strict@192.0.2.40:5060>"
    response = SipMessage()
    response.status_code = 200
    response.headers["To"] = "<sip:device@example.com>;tag=local-tag"

    await state.put(invite.call_id, invite, ("192.0.2.10", 5070), "UDP", object())
    key = state.key_for_message(invite)
    state._items[key].final_response = response
    sent = []

    async def capture_sender(transport, proto, addr, message):
        sent.append((addr, message))

    state.set_sender(capture_sender)
    await state._send_bye_on_timeout(key)

    assert len(sent) == 1
    assert sent[0][0] == ("192.0.2.40", 5060)
    bye = sent[0][1]
    assert bye.uri == "sip:proxy-strict@192.0.2.40:5060"
    assert bye.get_header("Route") == "<sip:proxy-loose@192.0.2.30:5060;lr>, <sip:caller@192.0.2.10:5070>"


@pytest.mark.asyncio
async def test_invite_server_sender_reports_explicit_transport_failure():
    state = InviteServerState()

    async def failed_sender(transport, proto, addr, message):
        return False

    state.set_sender(failed_sender)
    assert await state._do_send(object(), "UDP", ("192.0.2.1", 5060), SipMessage()) is False


@pytest.mark.asyncio
async def test_invite_server_sender_treats_legacy_none_result_as_success():
    state = InviteServerState()

    async def legacy_sender(transport, proto, addr, message):
        return None

    state.set_sender(legacy_sender)
    assert await state._do_send(object(), "UDP", ("192.0.2.1", 5060), SipMessage()) is True


@pytest.mark.asyncio
async def test_invite_server_sender_without_callback_reports_failure():
    state = InviteServerState()
    assert await state._do_send(object(), "UDP", ("192.0.2.1", 5060), SipMessage()) is False


@pytest.mark.asyncio
async def test_timer_h_bye_uses_invite_cseq_when_dialog_manager_has_no_dialog():
    state = InviteServerState()
    invite = _invite("z9hG4bK-cseq-fallback")
    invite.headers["Call-ID"] = "timer-h-cseq-fallback-call"
    invite.headers["CSeq"] = "42 INVITE"
    invite.headers["Contact"] = "<sip:caller@192.0.2.10:5070>"
    response = SipMessage()
    response.status_code = 200
    response.headers["To"] = "<sip:device@example.com>;tag=local-tag"

    await state.put(invite.call_id, invite, ("192.0.2.10", 5070), "UDP", object())
    key = state.key_for_message(invite)
    state._items[key].final_response = response
    sent = []

    async def capture_sender(transport, proto, addr, message):
        sent.append(message)

    state.set_sender(capture_sender)
    await state._send_bye_on_timeout(key)

    assert len(sent) == 1
    assert sent[0].get_header("CSeq") == "43 BYE"


@pytest.mark.asyncio
async def test_timer_h_claim_wins_race_against_late_ack():
    from types import SimpleNamespace

    state = InviteServerState()
    invite = _invite("z9hG4bK-timer-h-claim")
    await state.put(invite.call_id, invite, ("192.0.2.1", 5060), "UDP", None)
    key = state.key_for_message(invite)
    state._items[key].final_response = SimpleNamespace(status_code=200)

    assert await state._claim_timer_h_expiry(key) == 200
    assert state._items[key].timer_h_expired is True
    assert await state.mark_acked(key) is False


@pytest.mark.asyncio
async def test_ack_wins_before_timer_h_claim():
    from types import SimpleNamespace

    state = InviteServerState()
    invite = _invite("z9hG4bK-ack-before-timer-h")
    await state.put(invite.call_id, invite, ("192.0.2.1", 5060), "UDP", None)
    key = state.key_for_message(invite)
    state._items[key].final_response = SimpleNamespace(status_code=200)

    assert await state.mark_acked(key) is True
    assert await state._claim_timer_h_expiry(key) is None


@pytest.mark.asyncio
async def test_ack_can_update_state_while_retransmit_sender_is_blocked(monkeypatch):
    import app.sip.invite_server_state as invite_state_module

    monkeypatch.setattr(invite_state_module, "_T1", 0.001)
    monkeypatch.setattr(invite_state_module, "_T1X64", 1.0)
    state = InviteServerState()
    invite = _invite("z9hG4bK-blocked-retransmit")
    await state.put(invite.call_id, invite, ("192.0.2.1", 5060), "UDP", object())
    key = state.key_for_message(invite)
    sender_started = asyncio.Event()
    release_sender = asyncio.Event()

    async def blocked_sender(transport, proto, addr, message):
        sender_started.set()
        await release_sender.wait()
        return True

    state.set_sender(blocked_sender)
    response = SipMessage()
    response.status_code = 200
    await state.start_2xx_retransmit(key, response)
    try:
        await asyncio.wait_for(sender_started.wait(), timeout=0.5)
        assert await asyncio.wait_for(state.mark_acked(key), timeout=0.1) is True
    finally:
        release_sender.set()
        async with state._lock:
            ctx = state._items.get(key)
            task = ctx.retransmit_task if ctx else None
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=0.5)
            except asyncio.CancelledError:
                pass
