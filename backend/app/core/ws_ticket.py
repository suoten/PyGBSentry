"""Short-lived, single-use WebSocket tickets.

Tickets are signed by the application secret and consumed atomically. In
production, Redis provides cross-worker replay protection; development and
test environments may use a bounded process-local fallback.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import math
import time
from collections import OrderedDict
from typing import Any, Optional

from loguru import logger

from app.core.config import settings

_TTL_SECONDS = 120
_REPLAY_CACHE_MAX = 10_000
_replay: "OrderedDict[str, float]" = OrderedDict()
_replay_lock = asyncio.Lock()


def _secret() -> bytes:
    return str(settings.SECRET_KEY or "").encode("utf-8")


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    pad = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode((value + pad).encode("ascii"))


def _sign(payload_b64: str) -> str:
    return _b64encode(hmac.new(_secret(), payload_b64.encode("ascii"), hashlib.sha256).digest())


async def issue_ws_ticket(payload: Any, ttl: int = _TTL_SECONDS) -> tuple[str, int]:
    """Issue a signed ticket with a bounded lifetime."""
    ttl = int(ttl)
    if not 1 <= ttl <= _TTL_SECONDS:
        raise ValueError(f"WebSocket ticket TTL must be between 1 and {_TTL_SECONDS} seconds")
    if not _secret():
        raise ValueError("SECRET_KEY is not configured; cannot issue WebSocket ticket")
    body = {"payload": payload, "exp": int(time.time()) + ttl}
    raw = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
    payload_b64 = _b64encode(raw)
    return f"{payload_b64}.{_sign(payload_b64)}", ttl


def _consume_local_once(ticket_id: str, expires_at: float, now: float) -> bool:
    """Consume once in this process; caller must hold _replay_lock."""
    expired = [key for key, expiry in _replay.items() if expiry <= now]
    for key in expired:
        _replay.pop(key, None)
    if ticket_id in _replay:
        return False
    _replay[ticket_id] = expires_at
    while len(_replay) > _REPLAY_CACHE_MAX:
        _replay.popitem(last=False)
    return True


async def _consume_once(ticket_id: str, expires_at: float, now: float) -> bool:
    ttl = max(1, math.ceil(expires_at - now))
    env = (settings.APP_ENV or "dev").lower()
    try:
        from app.core.redis import get_redis

        redis = await get_redis()
        if redis is not None:
            result = await redis.set(
                f"pygbsentry:ws-ticket:used:{ticket_id}",
                "1",
                nx=True,
                ex=ttl,
            )
            return bool(result)
        if env in {"prod", "production"}:
            logger.error("ws_ticket: Redis unavailable; refusing ticket consumption in production")
            return False
    except Exception as exc:
        logger.warning(f"ws_ticket: atomic Redis consume failed: {exc}")
        if env in {"prod", "production"}:
            return False

    # A local fallback keeps development/test environments usable without
    # Redis. Production never relies on this per-process cache.
    async with _replay_lock:
        return _consume_local_once(ticket_id, expires_at, now)


async def consume_ws_ticket(ticket: str) -> Optional[Any]:
    """Validate and atomically consume a ticket exactly once."""
    if not ticket or "." not in ticket:
        return None
    payload_b64, _, signature = ticket.rpartition(".")
    if not payload_b64 or not signature:
        return None
    expected = _sign(payload_b64)
    if not hmac.compare_digest(expected, signature):
        logger.warning("ws_ticket: invalid signature")
        return None
    try:
        raw = _b64decode(payload_b64)
        body = json.loads(raw.decode("utf-8"))
        if not isinstance(body, dict):
            return None
        expires_at = float(body.get("exp", 0))
        payload = body.get("payload")
    except (TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning(f"ws_ticket: decode failed: {exc}")
        return None

    now = time.time()
    if expires_at <= now:
        logger.warning("ws_ticket: expired")
        return None
    if not await _consume_once(hashlib.sha256(payload_b64.encode("ascii")).hexdigest(), expires_at, now):
        logger.warning("ws_ticket: replay detected or atomic consume unavailable")
        return None
    return payload
