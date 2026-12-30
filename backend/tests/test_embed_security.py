from __future__ import annotations

import base64

import pytest

from app.core.embed_security import (
    embed_script_json,
    validated_embed_frame_ancestors,
    validated_embed_public_base,
    validated_embed_script_asset,
)


def _sri(algorithm: str = "sha384") -> str:
    size = {"sha256": 32, "sha384": 48, "sha512": 64}[algorithm]
    return f"{algorithm}-{base64.b64encode(b'x' * size).decode('ascii')}"


def test_embed_script_allows_same_origin_asset_without_sri():
    assert validated_embed_script_asset("/js/flv.min.js", "") == ("/js/flv.min.js", "", "")


def test_embed_script_allows_https_cdn_only_with_valid_sri():
    sri = _sri()
    assert validated_embed_script_asset(
        "https://cdn.example.com/player.min.js",
        sri,
    ) == ("https://cdn.example.com/player.min.js", sri, "https://cdn.example.com")


@pytest.mark.parametrize(
    ("url", "integrity"),
    [
        ("javascript:alert(1)", ""),
        ("http://cdn.example.com/player.js", _sri()),
        ("//evil.example/player.js", _sri()),
        ("https://cdn.example.com/player.js", ""),
        ("https://cdn.example.com/player.js", "sha384-invalid"),
        ("/js/%2e%2e/private.js", ""),
        (r"/js/..\\private.js", ""),
    ],
)
def test_embed_script_rejects_unsafe_urls_or_missing_integrity(url, integrity):
    assert validated_embed_script_asset(url, integrity) == ("", "", "")


def test_embed_script_json_escapes_script_termination():
    encoded = embed_script_json('</script><img src=x onerror="alert(1)">')
    assert "</script>" not in encoded
    assert "\\u003c/script\\u003e" in encoded


def test_frame_ancestors_accepts_only_explicit_https_sources():
    assert validated_embed_frame_ancestors("'self' https://portal.example.com https://*.trusted.example") == (
        "'self' https://portal.example.com https://*.trusted.example"
    )
    assert validated_embed_frame_ancestors("'none'") == "'none'"


@pytest.mark.parametrize(
    "value",
    [
        "*",
        "https://example.com https://",
        "http://portal.example.com",
        "'unsafe-inline'",
        "'none' https://portal.example.com",
        "https://user:pass@example.com",
        "https://example.com:99999",
        "https://example.com/path",
    ],
)
def test_frame_ancestors_rejects_unsafe_sources(value):
    with pytest.raises(ValueError):
        validated_embed_frame_ancestors(value)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://embed.example.com/prefix/", "https://embed.example.com/prefix"),
        ("http://localhost:8080/", "http://localhost:8080"),
    ],
)
def test_public_embed_base_accepts_http_s_origins_and_paths(value, expected):
    assert validated_embed_public_base(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "javascript:alert(1)",
        "https://user:pass@example.com",
        "https://example.com/?next=https://evil.example",
        "https://example.com/#fragment",
        "https://example.com/%2e%2e/evil",
        'https://example.com/"><script>',
        "https://example.com/\\\\evil",
    ],
)
def test_public_embed_base_rejects_injection_and_unsafe_url_forms(value):
    with pytest.raises(ValueError):
        validated_embed_public_base(value)
