"""Tests ensuring REGISTER authentication diagnostics never expose digest secrets."""

from app.sip.handlers import _format_auth_failure_diag


def test_auth_failure_diagnostics_omit_digest_secrets_and_password_material():
    secrets = {
        "nonce": "nonce-secret-value",
        "response": "digest-response-secret",
        "cnonce": "client-nonce-secret",
    }
    diagnostic = _format_auth_failure_diag(
        {
            "username": "device-001",
            "realm": "example.invalid",
            "uri": "sip:server.example.invalid",
            "algorithm": "SHA-256",
            "qop": "auth",
            "nc": "00000001",
            **secrets,
        },
        sip_domain="example.invalid",
        sip_realm="example.invalid",
        sip_id="34020000002000000001",
        auth_relaxed=False,
        default_password="default-password-secret",
        challenge_realm="example.invalid",
        algorithm="SHA-256",
        entity_body_len=0,
        expected_match=True,
        expected_match_server_realm=False,
    )

    for secret in (*secrets.values(), "default-password-secret"):
        assert secret not in diagnostic

    assert "auth.nonce_present=True" in diagnostic
    assert "auth.response_present=True" in diagnostic
    assert "auth.cnonce_present=True" in diagnostic
    assert "server.SIP_DEFAULT_PASSWORD_configured=True" in diagnostic
    assert "server.SIP_DEFAULT_PASSWORD_len=23" in diagnostic
    assert "server.expected_resp_match_default_pwd=True" in diagnostic


def test_auth_failure_diagnostics_sanitize_untrusted_control_characters():
    diagnostic = _format_auth_failure_diag(
        {
            "username": "device-1\\r\\nFORGED",
            "realm": "realm",
            "uri": "sip:server",
            "algorithm": "MD5",
            "qop": "auth",
            "nc": "00000001",
        },
        sip_domain="example.invalid",
        sip_realm="example.invalid",
        sip_id="server-id",
        auth_relaxed=False,
        default_password="",
        challenge_realm="example.invalid",
        algorithm="MD5",
        entity_body_len=0,
        expected_match=False,
        expected_match_server_realm=False,
    )

    assert "\\r" not in diagnostic
    assert "\\n" not in diagnostic
    assert "device-1_FORGED" in diagnostic
