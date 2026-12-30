from __future__ import annotations

import base64
import binascii
import json
import re
from urllib.parse import unquote, urlsplit


_SRI_RE = re.compile(r"^(sha256|sha384|sha512)-([A-Za-z0-9+/]+={0,2})$")
_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def _valid_sri(value: str) -> bool:
    match = _SRI_RE.fullmatch(value)
    if not match:
        return False
    algorithm, encoded = match.groups()
    expected_length = {"sha256": 32, "sha384": 48, "sha512": 64}[algorithm]
    try:
        return len(base64.b64decode(encoded, validate=True)) == expected_length
    except (ValueError, binascii.Error):
        return False


def validated_embed_script_asset(raw_url: str, raw_integrity: str) -> tuple[str, str, str]:
    """Allow same-origin paths, or HTTPS CDN scripts protected by valid SRI."""
    url = str(raw_url or "").strip()
    integrity = str(raw_integrity or "").strip()
    if not url or len(url) > 2048 or any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in url) or "\\" in url:
        return "", "", ""
    sri_ok = _valid_sri(integrity)
    try:
        parsed = urlsplit(url)
        _ = parsed.port
    except ValueError:
        return "", "", ""
    if parsed.fragment:
        return "", "", ""
    if url.startswith("/") and not url.startswith("//"):
        if parsed.scheme or parsed.netloc or not parsed.path.startswith("/"):
            return "", "", ""
        decoded_path = unquote(parsed.path)
        if "\\" in decoded_path or "\x00" in decoded_path or any(part == ".." for part in decoded_path.split("/")):
            return "", "", ""
        if integrity and not sri_ok:
            return "", "", ""
        return url, integrity if sri_ok else "", ""
    if parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username or parsed.password or not sri_ok:
        return "", "", ""
    return url, integrity, f"https://{parsed.netloc}"


def validated_embed_frame_ancestors(value: str) -> str:
    """Restrict frame-ancestors to self/none and explicit HTTPS host sources."""
    tokens = str(value or "'self'").strip().split()
    if not tokens:
        return "'self'"
    if "'none'" in tokens and len(tokens) != 1:
        raise ValueError("STREAM_EMBED_FRAME_ANCESTORS cannot combine 'none' with other sources")
    for token in tokens:
        if token in {"'self'", "'none'"}:
            continue
        try:
            parsed = urlsplit(token)
            _ = parsed.port
        except ValueError as exc:
            raise ValueError("Invalid HTTPS frame ancestor origin") from exc
        host = (parsed.hostname or "").lower()
        if host.startswith("*."):
            host = host[2:]
        labels = host.split(".")
        if (
            parsed.scheme.lower() != "https"
            or not host
            or parsed.username
            or parsed.password
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or any(not _LABEL_RE.fullmatch(label) for label in labels)
        ):
            raise ValueError("STREAM_EMBED_FRAME_ANCESTORS accepts only 'self', 'none' or HTTPS origins")
    return " ".join(tokens)


def validated_embed_public_base(raw_base: str) -> str:
    """Validate the public origin/path used to construct embed links."""
    base = str(raw_base or "").strip()
    if (
        not base
        or any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in base)
        or any(ch in base for ch in '<>"\\\\')
    ):
        raise ValueError("Invalid embed public base URL")
    try:
        parsed = urlsplit(base)
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid embed public base URL") from exc
    decoded_path = unquote(parsed.path)
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or "\\\\" in decoded_path
        or "\\x00" in decoded_path
        or any(part == ".." for part in decoded_path.split("/"))
    ):
        raise ValueError("Embed public base URL must be an HTTP(S) origin/path")
    return base.rstrip("/")


def embed_script_json(value: str) -> str:
    """Encode a string for a script element without allowing </script> termination."""
    return (
        json.dumps(value, ensure_ascii=True)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
