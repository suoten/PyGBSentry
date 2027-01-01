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


async def test_review_history_keeps_each_decision_as_a_separate_event(db_session):
    from sqlalchemy import select

    from app.models.mp4_vod_review import Mp4VodReconciliationReview

    common = {
        "candidate_key": "a" * 64,
        "tenant_id": "tenant-a",
        "file_name": "tenant-a/0123456789abcdef.mp4",
        "candidate_status": "orphan_candidate",
        "reason": "Verified storage and upload state",
        "reviewer_id": "reviewer-1",
        "reviewer_username": "reviewer",
        "candidate_snapshot": "{}",
    }
    db_session.add(
        Mp4VodReconciliationReview(**common, decision="needs_investigation")
    )
    db_session.add(
        Mp4VodReconciliationReview(**common, decision="not_orphan")
    )
    await db_session.commit()

    result = await db_session.execute(
        select(Mp4VodReconciliationReview).where(
            Mp4VodReconciliationReview.candidate_key == "a" * 64
        )
    )
    events = result.scalars().all()
    assert len(events) == 2
    assert {event.decision for event in events} == {
        "needs_investigation",
        "not_orphan",
    }
    assert len({event.id for event in events}) == 2


async def test_review_table_rejects_non_candidate_status(db_session):
    import pytest
    from sqlalchemy.exc import IntegrityError

    from app.models.mp4_vod_review import Mp4VodReconciliationReview

    db_session.add(
        Mp4VodReconciliationReview(
            candidate_key="b" * 64,
            tenant_id="tenant-a",
            file_name="tenant-a/0123456789abcdef.mp4",
            candidate_status="uncertain",
            decision="needs_investigation",
            reason="Needs further verification",
            reviewer_id="reviewer-1",
            reviewer_username="reviewer",
            candidate_snapshot="{}",
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()
