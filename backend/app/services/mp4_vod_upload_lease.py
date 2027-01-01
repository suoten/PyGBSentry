"""Crash-visible upload leases for local MP4 virtual-channel uploads.

Lease files are deliberately conservative: an expired lease is evidence for
operator review, never authorization to delete the corresponding media file.
"""
from __future__ import annotations

# fmt: off

import json
import os
import secrets
import stat
import time
from pathlib import Path
from typing import Any


LEASE_SUFFIX = ".uploading"
DEFAULT_LEASE_TTL_SECONDS = 15 * 60


def lease_path_for_file(file_path: str | os.PathLike[str]) -> Path:
    """Return the adjacent marker path for a media file."""
    return Path(f"{Path(file_path)}{LEASE_SUFFIX}")


def _read_regular_lease(path: Path) -> dict[str, Any]:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags)
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("lease_not_regular_file")
        raw = stream.read(16_385)
    if len(raw) > 16_384:
        raise ValueError("lease_payload_too_large")
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("lease_payload_invalid")
    required = ("upload_id", "tenant_id", "file_name", "created_at", "heartbeat_at")
    if (
        payload.get("version") != 1
        or any(not isinstance(payload.get(key), str) or not payload[key] for key in required)
    ):
        raise ValueError("lease_payload_invalid")
    return payload


def create_upload_lease(
    file_path: str | os.PathLike[str],
    *,
    tenant_id: str,
    file_name: str,
    now: float | None = None,
) -> Path:
    """Create a marker exclusively so concurrent uploads cannot share a lease."""
    path = lease_path_for_file(file_path)
    timestamp = time.time() if now is None else float(now)
    payload = {
        "version": 1,
        "upload_id": secrets.token_hex(16),
        "tenant_id": str(tenant_id),
        "file_name": str(file_name),
        "created_at": str(timestamp),
        "heartbeat_at": str(timestamp),
    }
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, separators=(",", ":"), sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        try:
            path.unlink()
        except OSError:
            pass
        raise
    return path


def heartbeat_upload_lease(
    file_path: str | os.PathLike[str],
    *,
    now: float | None = None,
) -> None:
    """Atomically refresh a valid lease without following symlinks."""
    path = lease_path_for_file(file_path)
    payload = _read_regular_lease(path)
    payload["heartbeat_at"] = str(time.time() if now is None else float(now))
    temp_path = path.with_name(f"{path.name}.{secrets.token_hex(8)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(temp_path, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, separators=(",", ":"), sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
    except BaseException:
        try:
            temp_path.unlink()
        except OSError:
            pass
        raise


def release_upload_lease(file_path: str | os.PathLike[str]) -> bool:
    """Remove the lease marker; missing markers are an idempotent success."""
    path = lease_path_for_file(file_path)
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def inspect_upload_lease(
    file_path: str | os.PathLike[str],
    *,
    ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
    now: float | None = None,
) -> dict[str, Any]:
    """Classify a lease without modifying it or authorizing file deletion."""
    path = lease_path_for_file(file_path)
    try:
        payload = _read_regular_lease(path)
    except FileNotFoundError:
        return {"state": "none", "safe_to_delete": False}
    except (OSError, ValueError, json.JSONDecodeError):
        return {"state": "uncertain", "reason": "lease_unreadable", "safe_to_delete": False}

    current = time.time() if now is None else float(now)
    try:
        heartbeat = float(payload["heartbeat_at"])
        created = float(payload["created_at"])
        if heartbeat < created or heartbeat > current + 60:
            raise ValueError("lease_timestamp_invalid")
    except (TypeError, ValueError):
        return {"state": "uncertain", "reason": "lease_timestamp_invalid", "safe_to_delete": False}

    age = max(0.0, current - heartbeat)
    state = "active" if age <= max(1, int(ttl_seconds)) else "expired"
    return {
        "state": state,
        "upload_id": payload["upload_id"],
        "tenant_id": payload["tenant_id"],
        "file_name": payload["file_name"],
        "heartbeat_at": heartbeat,
        "age_seconds": age,
        "safe_to_delete": False,
    }
# fmt: on
