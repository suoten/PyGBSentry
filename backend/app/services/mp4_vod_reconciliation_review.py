# fmt: off
import hashlib


ALLOWED_REVIEW_DECISIONS = frozenset(
    {"confirmed_orphan", "not_orphan", "needs_investigation"}
)


def build_mp4_review_candidate_key(tenant_id: str, file_name: str) -> str:
    """Return a stable opaque key scoped to one tenant-owned relative path."""
    tenant = str(tenant_id or "").strip()
    relative_name = str(file_name or "").strip()
    if not tenant or not relative_name or relative_name.startswith("/"):
        raise ValueError("tenant_id and a relative file_name are required")
    if "\\" in relative_name or ".." in relative_name.split("/"):
        raise ValueError("file_name must be a normalized relative path")
    return hashlib.sha256(f"{tenant}\0{relative_name}".encode("utf-8")).hexdigest()


def validate_mp4_review_candidate(item: dict, candidate_key: str) -> bool:
    """Only a currently observed orphan_candidate can enter human review."""
    if not isinstance(item, dict) or item.get("status") != "orphan_candidate":
        return False
    if item.get("safe_to_delete") is not False:
        return False
    try:
        expected = build_mp4_review_candidate_key(
            str(item.get("tenant_id") or ""),
            str(item.get("file_name") or ""),
        )
    except ValueError:
        return False
    return expected == candidate_key
# fmt: on
