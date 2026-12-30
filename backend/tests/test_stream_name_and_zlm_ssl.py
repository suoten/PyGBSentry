import pytest

from app.utils.stream_name import normalize_stream_name
from app.utils.zlm_ssl import validate_and_merge_ssl_pem


def test_normalize_stream_name_replaces_unsafe_characters():
    assert normalize_stream_name(" camera/北区 01 ") == "camera____01"


@pytest.mark.parametrize(
    ("value", "fallback", "expected"),
    [
        (None, "fallback", "fallback"),
        ("", "fallback", "fallback"),
        ("   ", "fallback", "fallback"),
        ("///", "fallback", "___"),
        ("safe-Name_01", "fallback", "safe-Name_01"),
        ("", "", "stream"),
    ],
)
def test_normalize_stream_name_fallback_and_safe_values(value, fallback, expected):
    assert normalize_stream_name(value, fallback) == expected


def test_validate_and_merge_ssl_pem_prefers_valid_merged_pem():
    merged = (
        "-----BEGIN PRIVATE KEY-----\\nkey\\n-----END PRIVATE KEY-----\\n"
        "-----BEGIN CERTIFICATE-----\\ncert\\n-----END CERTIFICATE-----"
    )
    assert validate_and_merge_ssl_pem(merged_pem=merged) == merged + "\\n"


def test_validate_and_merge_ssl_pem_assembles_private_key_before_certificate():
    cert = "-----BEGIN CERTIFICATE-----\\ncert\\n-----END CERTIFICATE-----"
    key = "-----BEGIN RSA PRIVATE KEY-----\\nkey\\n-----END RSA PRIVATE KEY-----"
    assert validate_and_merge_ssl_pem(cert_pem=cert, key_pem=key) == key + "\\n" + cert + "\\n"


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"merged_pem": "not pem"}, "BEGIN/END"),
        (
            {"merged_pem": "-----BEGIN CERTIFICATE-----x-----END CERTIFICATE-----"},
            "No private key",
        ),
        (
            {"merged_pem": "-----BEGIN PRIVATE KEY-----x-----END PRIVATE KEY-----"},
            "No certificate",
        ),
        ({}, "Provide"),
        ({"cert_pem": "-----BEGIN CERTIFICATE-----x"}, "both be provided"),
        ({"cert_pem": "invalid", "key_pem": "-----BEGIN PRIVATE KEY-----x"}, "Invalid cert"),
        ({"cert_pem": "-----BEGIN CERTIFICATE-----x", "key_pem": "invalid"}, "Invalid private key"),
    ],
)
def test_validate_and_merge_ssl_pem_rejects_invalid_inputs(kwargs, message):
    with pytest.raises(ValueError, match=message):
        validate_and_merge_ssl_pem(**kwargs)
