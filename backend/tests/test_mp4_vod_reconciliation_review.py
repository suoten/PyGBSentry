from app.models.mp4_vod_review import Mp4VodReconciliationReview

from app.services.mp4_vod_reconciliation_review import (
    build_mp4_review_candidate_key,
    validate_mp4_review_candidate,
)


FILE_IDENTITY = {
    "file_size": 123,
    "file_mtime_ns": 456,
    "file_device": 7,
    "file_inode": 890,
}


def _candidate_key(tenant_id="tenant-a", file_name="tenant-a/0123456789abcdef.mp4", **identity):
    return build_mp4_review_candidate_key(
        tenant_id, file_name, **(identity or FILE_IDENTITY)
    )


def test_candidate_key_is_stable_and_tenant_scoped():
    first = _candidate_key()
    assert first == _candidate_key()
    assert first != _candidate_key(tenant_id="tenant-b")
    assert first != _candidate_key(**{**FILE_IDENTITY, "file_size": 124})
    assert first != _candidate_key(**{**FILE_IDENTITY, "file_inode": 891})


def test_candidate_key_rejects_unsafe_relative_paths_and_identity():
    import pytest

    with pytest.raises(ValueError):
        _candidate_key(file_name="../secret.mp4")
    with pytest.raises(ValueError):
        _candidate_key(file_name="/absolute/file.mp4")
    with pytest.raises(ValueError):
        _candidate_key(**{**FILE_IDENTITY, "file_inode": -1})


def test_only_current_non_deletable_orphan_candidates_can_be_reviewed():
    key = _candidate_key()
    item = {
        "status": "orphan_candidate",
        "tenant_id": "tenant-a",
        "file_name": "tenant-a/0123456789abcdef.mp4",
        "safe_to_delete": False,
        **FILE_IDENTITY,
    }
    assert validate_mp4_review_candidate(item, key)
    assert not validate_mp4_review_candidate({**item, "status": "uncertain"}, key)
    assert not validate_mp4_review_candidate({**item, "safe_to_delete": True}, key)
    assert not validate_mp4_review_candidate({**item, "file_inode": 891}, key)
    assert not validate_mp4_review_candidate(
        {key: value for key, value in item.items() if key != "file_inode"}, key
    )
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


async def test_review_list_is_tenant_scoped(db_session):
    import uuid
    from types import SimpleNamespace

    from app.api.v1.endpoints.mp4_vod_review import list_reviews
    from app.models.mp4_vod_review import Mp4VodReconciliationReview

    candidate_key = uuid.uuid4().hex * 2
    for tenant in ("tenant-a", "tenant-b"):
        db_session.add(
            Mp4VodReconciliationReview(
                candidate_key=candidate_key,
                tenant_id=tenant,
                file_name=f"{tenant}/0123456789abcdef.mp4",
                candidate_status="orphan_candidate",
                decision="needs_investigation",
                reason="Awaiting second review",
                reviewer_id="reviewer-1",
                reviewer_username="reviewer",
                candidate_snapshot="{}",
            )
        )
    await db_session.commit()

    response = await list_reviews(
        tenant_id=None,
        candidate_key=candidate_key,
        page=1,
        page_size=50,
        db=db_session,
        current_user=SimpleNamespace(
            is_superuser=False, tenant_id="tenant-a"
        ),
    )
    assert response["total"] == 1
    assert {item["tenant_id"] for item in response["items"]} == {"tenant-a"}
    assert response["deletion_authorized"] is False

    admin_response = await list_reviews(
        tenant_id=None,
        candidate_key=candidate_key,
        page=1,
        page_size=50,
        db=db_session,
        current_user=SimpleNamespace(is_superuser=True, tenant_id=None),
    )
    assert admin_response["total"] == 2


async def test_review_submission_revalidates_candidate_and_records_reviewer(
    db_session, monkeypatch
):
    from types import SimpleNamespace

    from app.api.v1.endpoints import mp4_vod_review
    from app.api.v1.endpoints.mp4_vod_review import Mp4VodReviewCreate, create_review
    tenant_id = "tenant-a"
    file_name = "tenant-a/0123456789abcdef.mp4"
    candidate_key = _candidate_key(tenant_id, file_name)

    async def fake_current_report(db, user):
        return _completed_report(tenant_id, file_name)

    monkeypatch.setattr(mp4_vod_review, "_current_report", fake_current_report)
    response = await create_review(
        Mp4VodReviewCreate(
            candidate_key=candidate_key,
            decision="confirmed_orphan",
            reason="Storage and playback checks completed",
        ),
        db=db_session,
        current_user=SimpleNamespace(
            is_superuser=False,
            tenant_id=tenant_id,
            id="reviewer-id",
            username="reviewer",
        ),
    )
    assert response["decision"] == "confirmed_orphan"
    assert response["reviewer_id"] == "reviewer-id"
    assert response["deletion_authorized"] is False


def _completed_report(tenant_id, file_name):
    return {
        "scan_status": "complete",
        "playback_state": "complete",
        "items": [
            {
                "status": "orphan_candidate",
                "tenant_id": tenant_id,
                "file_name": file_name,
                "safe_to_delete": False,
                **FILE_IDENTITY,
                "playback_state": "inactive",
                "reason": "no active lease or playback",
            }
        ],
    }


def test_review_request_rejects_whitespace_only_reason():
    import pytest
    from pydantic import ValidationError

    from app.api.v1.endpoints.mp4_vod_review import Mp4VodReviewCreate

    with pytest.raises(ValidationError):
        Mp4VodReviewCreate(
            candidate_key="a" * 64,
            decision="needs_investigation",
            reason="        ",
        )


async def test_review_submission_fails_closed_when_inventory_is_incomplete(
    db_session, monkeypatch
):
    from types import SimpleNamespace

    import pytest
    from fastapi import HTTPException

    from app.api.v1.endpoints import mp4_vod_review
    from app.api.v1.endpoints.mp4_vod_review import Mp4VodReviewCreate, create_review

    async def incomplete_report(db, user):
        return {
            "scan_status": "partial",
            "playback_state": "complete",
            "items": [],
        }

    monkeypatch.setattr(mp4_vod_review, "_current_report", incomplete_report)
    with pytest.raises(HTTPException) as exc:
        await create_review(
            Mp4VodReviewCreate(
                candidate_key="a" * 64,
                decision="needs_investigation",
                reason="Waiting for complete inventory",
            ),
            db=db_session,
            current_user=SimpleNamespace(
                is_superuser=False,
                tenant_id="tenant-a",
                id="reviewer-id",
                username="reviewer",
            ),
        )
    assert exc.value.status_code == 409
