import pytest

from app.sip.message import SipMessage
from app.sip.transactions import SipServerTransactionManager


@pytest.mark.asyncio
async def test_retransmission_is_absorbed_while_register_transaction_is_trying():
    manager = SipServerTransactionManager()
    request = SipMessage()
    request.method = "REGISTER"
    request.uri = "sip:34020000002000000001@3402000000"
    request.headers["Via"] = "SIP/2.0/UDP 192.0.2.10:5060;branch=z9hG4bK-register-1"
    request.headers["Call-ID"] = "register-call-1"
    request.headers["CSeq"] = "1 REGISTER"

    tx, is_new = await manager.get_or_create(request)
    assert is_new is True
    assert tx.state == "Trying"
    assert tx.last_response is None

    class Transport:
        def __init__(self):
            self.sent = []

        def sendto(self, data, addr):
            self.sent.append((data, addr))

    transport = Transport()
    handled = await manager.handle_retransmission(
        tx, ("192.0.2.10", 5060), "UDP", transport
    )

    assert handled is True
    assert transport.sent == []
    existing, is_new_again = await manager.get_or_create(request)
    assert is_new_again is False
    assert existing is tx

@pytest.mark.asyncio
async def test_retransmission_replays_existing_provisional_response():
    manager = SipServerTransactionManager()
    request = SipMessage()
    request.method = "REGISTER"
    request.uri = "sip:34020000002000000001@3402000000"
    request.headers["Via"] = "SIP/2.0/UDP 192.0.2.10:5060;branch=z9hG4bK-register-2"
    request.headers["Call-ID"] = "register-call-2"
    request.headers["CSeq"] = "2 REGISTER"

    tx, is_new = await manager.get_or_create(request)
    assert is_new is True

    response = SipMessage()
    response.status_code = 180
    response.reason_phrase = "Ringing"
    response.headers["Via"] = request.get_header("Via")
    response.headers["Call-ID"] = request.get_header("Call-ID")
    response.headers["CSeq"] = request.get_header("CSeq")
    await manager.update_state(tx.key, response)

    class Transport:
        def __init__(self):
            self.sent = []

        def sendto(self, data, addr):
            self.sent.append((data, addr))

    transport = Transport()
    handled = await manager.handle_retransmission(
        tx, ("192.0.2.10", 5060), "UDP", transport
    )

    assert handled is True
    assert len(transport.sent) == 1
    assert transport.sent[0][0] == response.to_bytes()
    assert transport.sent[0][1] == ("192.0.2.10", 5060)

def test_cseq_parser_accepts_horizontal_tab_whitespace():
    from app.sip.transactions import _extract_cseq_parts

    assert _extract_cseq_parts("17\tREGISTER") == (17, "REGISTER")


def test_request_and_response_transaction_keys_match_with_tabbed_cseq():
    from app.sip.transactions import tx_key_from_request, tx_key_from_response

    request = SipMessage()
    request.method = "REGISTER"
    request.headers["Via"] = "SIP/2.0/UDP 192.0.2.20:5060;branch=z9hG4bK-tabbed"
    request.headers["Call-ID"] = "tabbed-call"
    request.headers["CSeq"] = "17\tREGISTER"

    response = SipMessage()
    response.status_code = 200
    response.headers["Via"] = request.get_header("Via")
    response.headers["Call-ID"] = request.get_header("Call-ID")
    response.headers["CSeq"] = request.get_header("CSeq")

    assert tx_key_from_request(request) == tx_key_from_response(response)

def test_legacy_via_without_branch_matches_request_and_response_keys():
    from app.sip.transactions import tx_key_from_request, tx_key_from_response

    request = SipMessage()
    request.method = "REGISTER"
    request.headers["Via"] = "SIP/2.0/UDP device.example:5060"
    request.headers["Call-ID"] = "legacy-call"
    request.headers["CSeq"] = "23 REGISTER"

    response = SipMessage()
    response.status_code = 200
    response.headers["Via"] = request.get_header("Via")
    response.headers["Call-ID"] = request.get_header("Call-ID")
    response.headers["CSeq"] = request.get_header("CSeq")

    assert tx_key_from_request(request) == tx_key_from_response(response)


def test_transaction_keys_distinguish_different_via_sent_by_values():
    from app.sip.transactions import tx_key_from_request

    first = SipMessage()
    first.method = "REGISTER"
    first.headers["Via"] = "SIP/2.0/UDP device-a.example:5060;branch=z9hG4bK-shared"
    first.headers["Call-ID"] = "shared-call"
    first.headers["CSeq"] = "1 REGISTER"

    second = SipMessage()
    second.method = "REGISTER"
    second.headers["Via"] = "SIP/2.0/UDP device-b.example:5060;branch=z9hG4bK-shared"
    second.headers["Call-ID"] = "shared-call"
    second.headers["CSeq"] = "1 REGISTER"

    assert tx_key_from_request(first) != tx_key_from_request(second)

@pytest.mark.asyncio
async def test_2xx_ack_does_not_confirm_original_invite_server_transaction():
    from app.sip.transactions import tx_key_from_request

    manager = SipServerTransactionManager()
    invite = SipMessage()
    invite.method = "INVITE"
    invite.headers["Via"] = "SIP/2.0/UDP 192.0.2.30:5060;branch=z9hG4bK-invite"
    invite.headers["Call-ID"] = "invite-ack-call"
    invite.headers["CSeq"] = "42 INVITE"

    tx, is_new = await manager.get_or_create(invite)
    assert is_new is True

    response = SipMessage()
    response.status_code = 200
    response.headers["Via"] = invite.get_header("Via")
    response.headers["Call-ID"] = invite.get_header("Call-ID")
    response.headers["CSeq"] = invite.get_header("CSeq")
    await manager.update_state(tx.key, response)
    assert tx.state == "Accepted"

    ack = SipMessage()
    ack.method = "ACK"
    ack.headers["Via"] = "SIP/2.0/UDP 192.0.2.30:5060;branch=z9hG4bK-ack"
    ack.headers["Call-ID"] = invite.get_header("Call-ID")
    ack.headers["CSeq"] = invite.get_header("CSeq")

    # 2xx ACK is a separate transaction and must not confirm the INVITE
    # server transaction; it remains Accepted until Timer L expires.
    assert tx_key_from_request(ack) != tx.key
    await manager.confirm_transaction(tx_key_from_request(invite))
    assert tx.state == "Accepted"


@pytest.mark.parametrize(
    ("cancel_via", "cancel_cseq", "expected"),
    [
        (
            "SIP/2.0/UDP 192.0.2.30:5060;branch=z9hG4bK-invite",
            "42 CANCEL",
            True,
        ),
        (
            "SIP/2.0/UDP 192.0.2.30:5060;branch=z9hG4bK-other",
            "42 CANCEL",
            False,
        ),
        (
            "SIP/2.0/UDP 192.0.2.31:5060;branch=z9hG4bK-invite",
            "42 CANCEL",
            False,
        ),
        (
            "SIP/2.0/UDP 192.0.2.30:5060;branch=z9hG4bK-invite",
            "43 CANCEL",
            False,
        ),
        (
            "SIP/2.0/UDP 192.0.2.30:5060;branch=z9hG4bK-invite",
            "42 INVITE",
            False,
        ),
    ],
)
def test_cancel_matches_only_its_original_invite_transaction(
    cancel_via, cancel_cseq, expected
):
    from app.sip.transactions import cancel_matches_invite

    invite = SipMessage()
    invite.method = "INVITE"
    invite.uri = "sip:34020000002000000001@3402000000"
    invite.headers["Via"] = "SIP/2.0/UDP 192.0.2.30:5060;branch=z9hG4bK-invite"
    invite.headers["Call-ID"] = "cancel-match-call"
    invite.headers["CSeq"] = "42 INVITE"
    invite.headers["From"] = "<sip:caller@example.com>;tag=from-tag"
    invite.headers["To"] = "<sip:callee@example.com>"

    cancel = SipMessage()
    cancel.method = "CANCEL"
    cancel.uri = invite.uri
    cancel.headers["Via"] = cancel_via
    cancel.headers["Call-ID"] = invite.get_header("Call-ID")
    cancel.headers["CSeq"] = cancel_cseq
    cancel.headers["From"] = invite.get_header("From")
    cancel.headers["To"] = invite.get_header("To")

    assert cancel_matches_invite(cancel, invite) is expected


def test_legacy_cancel_matching_requires_original_request_headers():
    from app.sip.transactions import cancel_matches_invite

    invite = SipMessage()
    invite.method = "INVITE"
    invite.uri = "sip:device@example.com"
    invite.headers["Via"] = "SIP/2.0/UDP device.example:5060"
    invite.headers["Call-ID"] = "legacy-cancel-call"
    invite.headers["CSeq"] = "7 INVITE"
    invite.headers["From"] = "<sip:caller@example.com>;tag=a"
    invite.headers["To"] = "<sip:device@example.com>"

    cancel = SipMessage()
    cancel.method = "CANCEL"
    cancel.uri = invite.uri
    cancel.headers["Via"] = "SIP/2.0/UDP device.example:5060"
    cancel.headers["Call-ID"] = invite.get_header("Call-ID")
    cancel.headers["CSeq"] = "7 CANCEL"
    cancel.headers["From"] = invite.get_header("From")
    cancel.headers["To"] = invite.get_header("To")

    assert cancel_matches_invite(cancel, invite) is True
    cancel.headers["To"] = "<sip:other@example.com>"
    assert cancel_matches_invite(cancel, invite) is False



def _make_ack_match_fixture():
    invite = SipMessage()
    invite.method = "INVITE"
    invite.uri = "sip:device@example.com"
    invite.headers["Via"] = "SIP/2.0/UDP caller.example:5060;branch=z9hG4bK-invite-ack"
    invite.headers["Call-ID"] = "ack-match-call"
    invite.headers["CSeq"] = "51 INVITE"
    invite.headers["From"] = "<sip:caller@example.com>;tag=caller-tag"
    invite.headers["To"] = "<sip:device@example.com>"

    response = SipMessage()
    response.status_code = 200
    response.headers["Call-ID"] = invite.get_header("Call-ID")
    response.headers["CSeq"] = "51 INVITE"
    response.headers["To"] = "<sip:device@example.com>;tag=callee-tag"

    ack = SipMessage()
    ack.method = "ACK"
    ack.uri = invite.uri
    ack.headers["Via"] = "SIP/2.0/UDP caller.example:5060;branch=z9hG4bK-ack-own-branch"
    ack.headers["Call-ID"] = invite.get_header("Call-ID")
    ack.headers["CSeq"] = "51 ACK"
    ack.headers["From"] = invite.get_header("From")
    ack.headers["To"] = response.get_header("To")
    return invite, response, ack


def test_2xx_ack_matches_dialog_not_its_own_via_branch():
    from app.sip.transactions import ack_matches_invite

    invite, response, ack = _make_ack_match_fixture()
    assert ack_matches_invite(ack, invite, response) is True

    ack.headers["CSeq"] = "52 ACK"
    assert ack_matches_invite(ack, invite, response) is False


def test_2xx_ack_rejects_wrong_dialog_tags():
    from app.sip.transactions import ack_matches_invite

    invite, response, ack = _make_ack_match_fixture()
    ack.headers["To"] = "<sip:device@example.com>;tag=wrong-tag"
    assert ack_matches_invite(ack, invite, response) is False

    ack.headers["To"] = response.get_header("To")
    ack.headers["From"] = "<sip:caller@example.com>;tag=wrong-caller"
    assert ack_matches_invite(ack, invite, response) is False


def test_non_2xx_ack_must_reuse_invite_transaction_branch():
    from app.sip.transactions import ack_matches_invite

    invite, response, ack = _make_ack_match_fixture()
    response.status_code = 486
    response.headers["To"] = "<sip:device@example.com>;tag=callee-tag"
    ack.headers["Via"] = invite.get_header("Via")
    ack.headers["To"] = response.get_header("To")
    assert ack_matches_invite(ack, invite, response) is True

    ack.headers["Via"] = "SIP/2.0/UDP caller.example:5060;branch=z9hG4bK-wrong"
    assert ack_matches_invite(ack, invite, response) is False


@pytest.mark.asyncio
async def test_non_2xx_ack_confirms_completed_invite_transaction():
    manager = SipServerTransactionManager()
    invite = SipMessage()
    invite.method = "INVITE"
    invite.headers["Via"] = "SIP/2.0/UDP caller.example:5060;branch=z9hG4bK-completed"
    invite.headers["Call-ID"] = "completed-ack-call"
    invite.headers["CSeq"] = "8 INVITE"

    tx, is_new = await manager.get_or_create(invite)
    assert is_new is True
    response = SipMessage()
    response.status_code = 486
    await manager.update_state(tx.key, response)
    assert tx.state == "Completed"

    await manager.confirm_transaction(tx.key)
    assert tx.state == "Confirmed"


@pytest.mark.asyncio
async def test_invite_2xx_transaction_uses_timer_l_and_terminates(monkeypatch):
    import asyncio

    manager = SipServerTransactionManager()
    invite = SipMessage()
    invite.method = "INVITE"
    invite.headers["Via"] = "SIP/2.0/UDP caller.example:5060;branch=z9hG4bK-timer-l"
    invite.headers["Call-ID"] = "timer-l-call"
    invite.headers["CSeq"] = "9 INVITE"

    tx, is_new = await manager.get_or_create(invite)
    assert is_new is True
    response = SipMessage()
    response.status_code = 200

    await manager.update_state(tx.key, response)
    assert tx.state == "Accepted"
    assert len(tx.timers) == 1

    # A retransmitted 2xx must not restart or duplicate Timer L.
    await manager.update_state(tx.key, response)
    assert len(tx.timers) == 1

    for timer in tx.timers:
        timer.cancel()
    tx.timers.clear()
    await manager.start_timer_l(tx.key, timeout=0)
    await asyncio.sleep(0.01)

    assert await manager.get_transaction(tx.key) is None


@pytest.mark.asyncio
async def test_2xx_ack_does_not_confirm_accepted_invite_transaction():
    manager = SipServerTransactionManager()
    invite = SipMessage()
    invite.method = "INVITE"
    invite.headers["Via"] = "SIP/2.0/UDP caller.example:5060;branch=z9hG4bK-accepted-ack"
    invite.headers["Call-ID"] = "accepted-ack-call"
    invite.headers["CSeq"] = "10 INVITE"

    tx, is_new = await manager.get_or_create(invite)
    assert is_new is True
    response = SipMessage()
    response.status_code = 200
    await manager.update_state(tx.key, response)
    assert tx.state == "Accepted"

    await manager.confirm_transaction(tx.key)

    assert tx.state == "Accepted"
