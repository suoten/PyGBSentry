"""Regression tests for safe SIP trace identifiers in log output."""

from types import SimpleNamespace

from app.sip.handlers import _sip_trace_id


def _message(call_id: str = "", cseq: str = "", from_header: str = ""):
    headers = {"Call-ID": call_id, "CSeq": cseq, "From": from_header}
    return SimpleNamespace(
        get_header=lambda name: headers.get(name, ""),
        method="REGISTER",
    )


def test_call_id_control_characters_cannot_forge_log_lines():
    trace_id = _sip_trace_id(_message("device-1\\r\\nERROR forged-entry"))

    assert trace_id == "device-1_ERROR forged-entry"
    assert "\\r" not in trace_id
    assert "\\n" not in trace_id


def test_call_id_is_bounded_to_128_characters():
    assert len(_sip_trace_id(_message("x" * 200))) == 128


def test_fallback_trace_id_control_characters_are_sanitized():
    trace_id = _sip_trace_id(_message(cseq="1\\r\\nFORGED", from_header="sip:device"))

    assert "\\r" not in trace_id
    assert "\\n" not in trace_id
    assert "FORGED" in trace_id
