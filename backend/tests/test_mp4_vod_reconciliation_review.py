from app.services.mp4_vod_reconciliation_review import (
    build_mp4_review_candidate_key,
    validate_mp4_review_candidate,
)


def test_candidate_key_is_stable_and_tenant_scoped():
    first = build_mp4_review_candidate_key("tenant-a", "tenant-a/0123456789abcdef.mp4")
    assert first == build_mp4_review_candidate_key(
        "tenant-a", "tenant-a/0123456789abcdef.mp4"
    )
    assert first != build_mp4_review_candidate_key(
        "tenant-b", "tenant-a/0123456789abcdef.mp4"
    )


def test_candidate_key_rejects_unsafe_relative_paths():
    import pytest

    with pytest.raises(ValueError):
        build_mp4_review_candidate_key("tenant-a", "../secret.mp4")
    with pytest.raises(ValueError):
        build_mp4_review_candidate_key("tenant-a", "/absolute/file.mp4")


def test_only_current_non_deletable_orphan_candidates_can_be_reviewed():
    key = build_mp4_review_candidate_key("tenant-a", "tenant-a/0123456789abcdef.mp4")
    item = {
        "status": "orphan_candidate",
        "tenant_id": "tenant-a",
        "file_name": "tenant-a/0123456789abcdef.mp4",
        "safe_to_delete": False,
    }
    assert validate_mp4_review_candidate(item, key)
    assert not validate_mp4_review_candidate({**item, "status": "uncertain"}, key)
    assert not validate_mp4_review_candidate({**item, "safe_to_delete": True}, key)
    assert not validate_mp4_review_candidate(item, "0" * 64)
