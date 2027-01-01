from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Iterable

_TENANT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_FILE_RE = re.compile(r"^[A-Fa-f0-9]{16}\.mp4$")


# fmt: off\n\ndef build_mp4_vod_reconciliation_report(
    channels: Iterable[object],
    storage_root: str,
    *,
    tenant_id: str | None = None,
) -> dict:
    """Build a read-only inventory of MP4 metadata and tenant-scoped files.

    This deliberately does not query media nodes. Orphan candidates therefore
    remain non-actionable until a later playback-state reconciliation phase.
    """
    root = Path(storage_root).expanduser().resolve()
    items: list[dict] = []
    empty_summary = {
        "consistent": 0,
        "missing_file": 0,
        "orphan_candidate": 0,
        "uncertain": 0,
    }
    if not root.exists() or not root.is_dir():
        return {
            "scan_status": "unavailable",
            "playback_state": "not_checked",
            "safe_to_delete": False,
            "summary": empty_summary,
            "items": [],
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

        for disk_name in disk_names:
            relative = f"{name}/{disk_name}"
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
                items.append(
                    {
                        "status": "orphan_candidate",
                        "tenant_id": name,
                        "file_name": relative,
                        "safe_to_delete": False,
                        "reason": (
                            "no_channel_metadata; "
                            "upload_and_playback_state_not_checked"
                        ),
                    }
                )
            else:
                row = channel_by_file[relative]
                items.append(
                    {
                        "status": "consistent",
                        "channel_id": str(getattr(row, "id", "")),
                        "tenant_id": name,
                        "file_name": relative,
                        "file_size": int(getattr(row, "file_size", 0) or 0),
                        "safe_to_delete": False,
                        "reason": "metadata_and_regular_file_present",
                    }
                )

    for relative, row in channel_by_file.items():
        name = relative.split("/", 1)[0]
        if name not in scanned_tenants:
            continue
        if not (root / relative).is_file():
            items.append(
                {
                    "status": "missing_file",
                    "channel_id": str(getattr(row, "id", "")),
                    "tenant_id": name,
                    "file_name": relative,
                    "safe_to_delete": False,
                    "reason": "metadata_exists_but_file_is_missing",
                }
            )

    counts = {
        key: sum(item["status"] == key for item in items)
        for key in ("consistent", "missing_file", "orphan_candidate", "uncertain")
    }
    return {
        "scan_status": "partial" if scan_errors else "complete",
        "playback_state": "not_checked",
        "safe_to_delete": False,
        "summary": counts,
        "items": items,
        "warning": (
            "Orphan candidates are informational only. "
            "Active uploads, upload leases, and ZLMediaKit playback have not been checked; "
            "no files may be deleted."
        ),
    }
\n# fmt: on\n