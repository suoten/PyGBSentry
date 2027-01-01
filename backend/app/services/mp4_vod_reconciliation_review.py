# fmt: off
import hashlib


ALLOWED_REVIEW_DECISIONS = frozenset(
    {"confirmed_orphan", "not_orphan", "needs_investigation"}
)


def build_mp4_review_candidate_key(
    tenant_id: str,
    file_name: str,
    *,
    file_size: int,
    file_mtime_ns: int,
    file_device: int,
    file_inode: int,
) -> str:
    """Fingerprint a tenant-owned path and the observed filesystem object."""
    tenant = str(tenant_id or "").strip()
    relative_name = str(file_name or "").strip()
    if not tenant or not relative_name or relative_name.startswith("/"):
        raise ValueError("tenant_id and a relative file_name are required")
    if "\\" in relative_name or ".." in relative_name.split("/"):
        raise ValueError("file_name must be a normalized relative path")
    identity = {
        "file_device": int(file_device),
        "file_inode": int(file_inode),
        "file_mtime_ns": int(file_mtime_ns),
        "file_size": int(file_size),
    }
    if any(value < 0 for value in identity.values()):
        raise ValueError("file identity values must be non-negative")
    material = "\0".join(
        [
            tenant,
            relative_name,
            str(identity["file_size"]),
            str(identity["file_mtime_ns"]),
            str(identity["file_device"]),
            str(identity["file_inode"]),
        ]
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def validate_mp4_review_candidate(item: dict, candidate_key: str) -> bool:
    """Only a currently observed orphan with the same filesystem identity can be reviewed."""
    if not isinstance(item, dict) or item.get("status") != "orphan_candidate":
        return False
    if item.get("safe_to_delete") is not False:
        return False
    try:
        expected = build_mp4_review_candidate_key(
            str(item.get("tenant_id") or ""),
            str(item.get("file_name") or ""),
            file_size=item["file_size"],
            file_mtime_ns=item["file_mtime_ns"],
            file_device=item["file_device"],
            file_inode=item["file_inode"],
        )
    except (KeyError, TypeError, ValueError):
        return False
    return expected == candidate_key
# fmt: on
