from __future__ import annotations

# fmt: off

import os
import re
import stat
from pathlib import Path
from typing import Iterable
from urllib.parse import unquote, urlparse

from app.services.mp4_vod_upload_lease import inspect_upload_lease
from app.services.mp4_vod_reconciliation_review import build_mp4_review_candidate_key

_TENANT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_FILE_RE = re.compile(r"^[A-Fa-f0-9]{16}\.mp4$")

def _normalise_media_origin_path(value: str) -> str | None:
    """Return a canonical absolute path for a file-backed ZLM media origin."""
    raw = str(value or "").strip()
    if not raw:
        return None
    parsed = urlparse(raw)
    if parsed.scheme:
        if parsed.scheme.lower() != "file" or parsed.netloc not in {"", "localhost"}:
            return None
        raw = unquote(parsed.path)
    path = Path(raw)
    if not path.is_absolute():
        return None
    try:
        return str(path.resolve(strict=False))
    except OSError:
        return None


def build_mp4_vod_reconciliation_report(
    channels: Iterable[object],
    storage_root: str,
    *,
    tenant_id: str | None = None,
    playback_inventory: dict | None = None,
    upload_lease_ttl_seconds: int = 900,
) -> dict:
    """Build a read-only inventory of MP4 metadata, files, and playback state.

    Orphan candidates remain non-actionable: legacy upload history may be unknown,
    and this report never authorizes deletion.
    """
    root = Path(storage_root).expanduser().resolve()

    def _inspect_lease(relative_name: str) -> dict:
        lease = inspect_upload_lease(
            root / relative_name,
            ttl_seconds=max(1, int(upload_lease_ttl_seconds)),
        )
        if lease.get("state") != "none" and (
            lease.get("tenant_id") != relative_name.split("/", 1)[0]
            or lease.get("file_name") != relative_name
        ):
            return {"state": "uncertain", "reason": "lease_identity_mismatch", "safe_to_delete": False}
        return lease

    items: list[dict] = []
    inventory = playback_inventory or {}
    playback_status = str(inventory.get("status") or "not_checked")
    playback_app = str(inventory.get("app") or "")
    active_media = inventory.get("media") if isinstance(inventory.get("media"), list) else []
    active_streams = {
        (str(item.get("app") or ""), str(item.get("stream") or ""))
        for item in active_media
        if isinstance(item, dict) and item.get("stream")
    }
    active_paths = {
        path
        for item in active_media
        if isinstance(item, dict)
        for path in [_normalise_media_origin_path(item.get("origin_url", ""))]
        if path
    }
    unknown_mp4_origin = any(
        isinstance(item, dict)
        and not _normalise_media_origin_path(item.get("origin_url", ""))
        and (
            not str(item.get("origin_url") or "").strip()
            or "mp4" in str(item.get("origin_type") or "").lower()
        )
        for item in active_media
    )
    empty_summary = {
        "consistent": 0,
        "missing_file": 0,
        "orphan_candidate": 0,
        "active_playback": 0,
        "active_upload": 0,
        "uncertain": 0,
    }
    if not root.exists() or not root.is_dir():
        return {
            "scan_status": "unavailable",
            "playback_state": playback_status,
            "safe_to_delete": False,
            "summary": empty_summary,
            "items": [],
            "playback_nodes": inventory.get("nodes", []),
            "warning": "MP4 storage root is missing or is not a directory",
        }

    channel_by_file: dict[str, object] = {}
    for row in channels:
        row_tenant = str(getattr(row, "tenant_id", None) or "default")
        file_name = str(getattr(row, "file_name", None) or "").replace("\\", "/")
        parts = file_name.split("/")
        if (
            not _TENANT_RE.fullmatch(row_tenant)
            or len(parts) != 2
            or parts[0] != row_tenant
            or not _FILE_RE.fullmatch(parts[1])
            or (tenant_id is not None and row_tenant != tenant_id)
        ):
            items.append(
                {
                    "status": "uncertain",
                    "channel_id": str(getattr(row, "id", "")),
                    "tenant_id": row_tenant,
                    "file_name": file_name,
                    "safe_to_delete": False,
                    "reason": "metadata_path_failed_validation",
                }
            )
            continue
        channel_by_file[file_name] = row

    if tenant_id is not None:
        tenant_names = [tenant_id]
    else:
        try:
            with os.scandir(root) as entries:
                disk_tenants = {
                    entry.name
                    for entry in entries
                    if _TENANT_RE.fullmatch(entry.name)
                    and (entry.is_dir(follow_symlinks=False) or entry.is_symlink())
                }
            metadata_tenants = {relative.split("/", 1)[0] for relative in channel_by_file}
            tenant_names = sorted(disk_tenants | metadata_tenants)
        except OSError as exc:
            return {
                "scan_status": "unavailable",
                "playback_state": "not_checked",
                "safe_to_delete": False,
                "summary": empty_summary,
                "items": [],
                "playback_nodes": inventory.get("nodes", []),
                "warning": (
                    f"Unable to enumerate MP4 storage root: {type(exc).__name__}"
                ),
            }

    scanned_tenants: set[str] = set()
    scan_errors = False
    for name in tenant_names:
        if not _TENANT_RE.fullmatch(name):
            items.append(
                {
                    "status": "uncertain",
                    "tenant_id": name,
                    "file_name": "",
                    "safe_to_delete": False,
                    "reason": "tenant_directory_name_failed_validation",
                }
            )
            scan_errors = True
            continue

        tenant_dir = root / name
        try:
            if tenant_dir.is_symlink() or not tenant_dir.is_dir():
                items.append(
                    {
                        "status": "uncertain",
                        "tenant_id": name,
                        "file_name": "",
                        "safe_to_delete": False,
                        "reason": "tenant_directory_missing_or_symlinked",
                    }
                )
                scan_errors = True
                continue

            with os.scandir(tenant_dir) as entries:
                disk_names = []
                lease_names = []
                for entry in entries:
                    if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                        items.append(
                            {
                                "status": "uncertain",
                                "tenant_id": name,
                                "file_name": f"{name}/{entry.name}",
                                "safe_to_delete": False,
                                "reason": "non_regular_or_symlink_entry",
                            }
                        )
                        scan_errors = True
                        continue
                    if entry.name.endswith(".mp4.uploading"):
                        lease_names.append(entry.name)
                        continue
                    disk_names.append(entry.name)
            scanned_tenants.add(name)
        except OSError as exc:
            scan_errors = True
            items.append(
                {
                    "status": "uncertain",
                    "tenant_id": name,
                    "file_name": "",
                    "safe_to_delete": False,
                    "reason": f"tenant_directory_scan_failed:{type(exc).__name__}",
                }
            )
            continue

        def _lease_fields(relative_name: str) -> dict:
            lease = _inspect_lease(relative_name)
            return {
                "upload_state": lease.get("state", "uncertain"),
                "upload_lease_age_seconds": lease.get("age_seconds"),
                "upload_lease_reason": lease.get("reason"),
            }

        for disk_name in disk_names:
            relative = f"{name}/{disk_name}"
            lease_fields = _lease_fields(relative)
            lease_state = lease_fields["upload_state"]
            if not _FILE_RE.fullmatch(disk_name):
                items.append(
                    {
                        "status": "uncertain",
                        "tenant_id": name,
                        "file_name": relative,
                        "safe_to_delete": False,
                        "reason": "unexpected_file_name",
                    }
                )
            elif relative not in channel_by_file:
                abs_file = str((root / relative).resolve(strict=False))
                try:
                    file_stat = os.stat(root / relative, follow_symlinks=False)
                    if not stat.S_ISREG(file_stat.st_mode):
                        raise OSError("candidate is no longer a regular file")
                except OSError as exc:
                    items.append(
                        {
                            "status": "uncertain",
                            "tenant_id": name,
                            "file_name": relative,
                            "safe_to_delete": False,
                            "reason": f"candidate_file_identity_unavailable:{type(exc).__name__}",
                        }
                    )
                    scan_errors = True
                    continue
                if lease_state == "active":
                    status = "active_upload"
                    item_playback_state = "unknown"
                    reason = "upload_lease_is_active"
                elif lease_state in {"expired", "uncertain"}:
                    status = "uncertain"
                    item_playback_state = "unknown"
                    reason = "upload_lease_requires_review"
                elif abs_file in active_paths:
                    status = "active_playback"
                    item_playback_state = "active"
                    reason = "file_path_is_referenced_by_active_media"
                elif unknown_mp4_origin or playback_status in {"partial", "unavailable", "not_checked"}:
                    status = "uncertain"
                    item_playback_state = "unknown"
                    reason = "playback_inventory_incomplete_or_mp4_origin_unmapped"
                else:
                    status = "orphan_candidate"
                    item_playback_state = "inactive"
                    reason = "no_channel_metadata_or_active_media_path_match; no_active_upload_lease_observed"
                candidate_item = {
                    "status": status,
                    "tenant_id": name,
                    "file_name": relative,
                    "playback_state": item_playback_state,
                    **lease_fields,
                    "safe_to_delete": False,
                    "reason": reason,
                }
                if status == "orphan_candidate":
                    candidate_item.update(
                        {
                            "file_size": int(file_stat.st_size),
                            "file_mtime_ns": int(file_stat.st_mtime_ns),
                            "file_device": int(file_stat.st_dev),
                            "file_inode": int(file_stat.st_ino),
                        }
                    )
                    candidate_item["candidate_key"] = build_mp4_review_candidate_key(
                        name,
                        relative,
                        file_size=file_stat.st_size,
                        file_mtime_ns=file_stat.st_mtime_ns,
                        file_device=file_stat.st_dev,
                        file_inode=file_stat.st_ino,
                    )
                items.append(candidate_item)
            else:
                row = channel_by_file[relative]
                abs_file = str((root / relative).resolve(strict=False))
                is_active = (
                    (playback_app, f"mp4_{getattr(row, 'id', '')}") in active_streams
                    or abs_file in active_paths
                )
                channel_status = (
                    "active_upload"
                    if lease_state == "active"
                    else ("uncertain" if lease_state in {"expired", "uncertain"} else "consistent")
                )
                items.append(
                    {
                        "status": channel_status,
                        "channel_id": str(getattr(row, "id", "")),
                        "tenant_id": name,
                        "file_name": relative,
                        "file_size": int(getattr(row, "file_size", 0) or 0),
                        "playback_state": (
                            "active"
                            if is_active
                            else ("inactive" if playback_status == "complete" else "unknown")
                        ),
                        **lease_fields,
                        "safe_to_delete": False,
                        "reason": (
                            "upload_lease_is_active"
                            if lease_state == "active"
                            else (
                                "upload_lease_requires_review"
                                if lease_state in {"expired", "uncertain"}
                                else "metadata_and_regular_file_present"
                            )
                        ),
                    }
                )

        for lease_name in lease_names:
            target_name = lease_name.removesuffix(".uploading")
            target_relative = f"{name}/{target_name}"
            if target_name in disk_names or target_relative in channel_by_file:
                continue
            lease = _inspect_lease(target_relative)
            lease_state = lease.get("state", "uncertain")
            items.append(
                {
                    "status": "active_upload" if lease_state == "active" else "uncertain",
                    "tenant_id": name,
                    "file_name": target_relative,
                    "upload_state": lease_state,
                    "upload_lease_age_seconds": lease.get("age_seconds"),
                    "safe_to_delete": False,
                    "reason": (
                        "upload_lease_is_active"
                        if lease_state == "active"
                        else "upload_lease_requires_review"
                    ),
                }
            )

    for relative, row in channel_by_file.items():
        name = relative.split("/", 1)[0]
        if name not in scanned_tenants:
            continue
        if not (root / relative).is_file():
            abs_file = str((root / relative).resolve(strict=False))
            is_active = (
                (playback_app, f"mp4_{getattr(row, 'id', '')}") in active_streams
                or abs_file in active_paths
            )
            lease = _inspect_lease(relative)
            lease_state = lease.get("state", "uncertain")
            status = (
                "active_upload"
                if lease_state == "active"
                else ("uncertain" if lease_state in {"expired", "uncertain"} else "missing_file")
            )
            items.append(
                {
                    "status": status,
                    "channel_id": str(getattr(row, "id", "")),
                    "tenant_id": name,
                    "file_name": relative,
                    "playback_state": (
                        "active"
                        if is_active
                        else ("inactive" if playback_status == "complete" else "unknown")
                    ),
                    "upload_state": lease_state,
                    "upload_lease_age_seconds": lease.get("age_seconds"),
                    "safe_to_delete": False,
                    "reason": (
                        "upload_lease_is_active"
                        if lease_state == "active"
                        else (
                            "upload_lease_requires_review"
                            if lease_state in {"expired", "uncertain"}
                            else "metadata_exists_but_file_is_missing"
                        )
                    ),
                }
            )

    counts = {
        key: sum(item["status"] == key for item in items)
        for key in ("consistent", "missing_file", "orphan_candidate", "active_playback", "active_upload", "uncertain")
    }
    return {
        "scan_status": "partial" if scan_errors else "complete",
        "playback_state": playback_status,
        "playback_nodes": inventory.get("nodes", []),
        "active_media_count": len(active_media),
        "safe_to_delete": False,
        "summary": counts,
        "items": items,
        "warning": (
            "Upload leases are checked, but expired or legacy upload state still requires review; no files may be deleted."
            if playback_status == "complete"
            else "Active uploads and playback state are incomplete; no files may be deleted."
        ),
    }

# fmt: on
