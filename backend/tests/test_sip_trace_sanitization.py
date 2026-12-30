"""Regression tests for sensitive-data redaction in SIP trace logging."""

from types import SimpleNamespace

from app.sip.handlers import (
    _mask_sensitive_value,
    _sanitize_preview_text,
    _sanitize_sip_header_value,
    _sip_trace_id,
)


def test_mask_sensitive_value_handles_empty_short_and_long_values():
    assert _mask_sensitive_value("") == ""
    assert _mask_sensitive_value("abc123") == "******"
    assert _mask_sensitive_value("sensitive-token") == "sen***ken"


def test_authorization_header_redacts_all_digest_secrets_case_insensitively():
    header = (
        'Digest username="device-01", realm="example", '
        'nonce="nonce-secret-value", response="response-secret-value", '
        'cnonce="client-nonce-secret", opaque="opaque-secret-value"'
    )

    result = _sanitize_sip_header_value("aUtHoRiZaTiOn", header)

    for secret in (
        "nonce-secret-value",
        "response-secret-value",
        "client-nonce-secret",
        "opaque-secret-value",
    ):
        assert secret not in result
    assert 'username="device-01"' in result
    assert 'realm="example"' in result
    assert "nonce=" in result
    assert "response=" in result
    assert "cnonce=" in result
    assert "opaque=" in result


def test_www_authenticate_header_redacts_nonce_and_opaque():
    header = 'Digest realm="example", nonce="server-nonce-secret", opaque="opaque-secret"'

    result = _sanitize_sip_header_value("WWW-Authenticate", header)

    assert "server-nonce-secret" not in result
    assert "opaque-secret" not in result


def test_non_authentication_headers_are_not_modified():
    value = "sip:device@example.invalid;transport=udp"

    assert _sanitize_sip_header_value("Contact", value) == value


def test_preview_flattens_newlines_and_redacts_password_case_insensitively():
    body = "<Query>\r\n<Password>top-secret-password</Password>\n</Query>"

    result = _sanitize_preview_text(body)

    assert "\r" not in result
    assert "\n" not in result
    assert "top-secret-password" not in result
    assert "<Password>" in result
    assert "</Password>" in result


def test_preview_masks_short_password_completely():
    result = _sanitize_preview_text("<Password>abc</Password>")

    assert "<Password>***</Password>" == result


def test_preview_is_bounded_to_two_hundred_characters():
    result = _sanitize_preview_text("x" * 250)

    assert len(result) == 200


def test_sip_trace_id_prefers_call_id_and_falls_back_to_request_identity():
    with_call_id = SimpleNamespace(
        get_header=lambda name: "call-123" if name == "Call-ID" else "9 REGISTER",
        method="REGISTER",
    )
    without_call_id = SimpleNamespace(
        get_header=lambda name: {
            "Call-ID": "",
            "CSeq": "9 REGISTER",
            "From": "<sip:device@example.invalid>",
        }.get(name, ""),
        method="REGISTER",
    )

    assert _sip_trace_id(with_call_id) == "call-123"
    assert _sip_trace_id(without_call_id) == "REGISTER|9 REGISTER|<sip:device@example.invalid>"
    assert _sip_trace_id(None) == ""


def test_fallback_sip_trace_id_is_limited_to_128_characters():
    message = SimpleNamespace(
        get_header=lambda name: {
            "Call-ID": "",
            "CSeq": "x" * 100,
            "From": "y" * 100,
        }.get(name, ""),
        method="REGISTER",
    )

    assert len(_sip_trace_id(message)) == 128
