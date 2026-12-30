from __future__ import annotations

import json
import re
from urllib.parse import unquote, urlsplit


_SRI_RE = re.compile(r"sha(?:256|384|512)-[A-Za-z0-9+/]+={0,2}")
_FRAME_HOST_RE = re.compile(r"^https://(?:\*\.)?[A-Za-z0-9.-]+(?::[0-9]{1,5})?$")


def validated_embed_script_asset(raw_url: str, raw_integrity: str) -> tuple[str, str, str]:
    """Allow same-origin paths, or HTTPS CDN scripts protected by valid SRI."""
    url = str(raw_url or "").strip()
    integrity = str(raw_integrity or "").strip()
    if not url or len(url) > 2048 or any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in url) or "\\" in url:
        return "", "", ""
    sri_ok = bool(_SRI_RE.fullmatch(integrity))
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
        if not _FRAME_HOST_RE.fullmatch(token):
            raise ValueError("STREAM_EMBED_FRAME_ANCESTORS accepts only 'self', 'none' or HTTPS origins")
    return " ".join(tokens)


def embed_script_json(value: str) -> str:
    """Encode a string for a script element without allowing </script> termination."""
    return (
        json.dumps(value, ensure_ascii=True)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
