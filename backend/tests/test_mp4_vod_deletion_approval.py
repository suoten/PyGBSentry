import pytest
from sqlalchemy import select

from app.models.mp4_vod_deletion_approval import (
    Mp4VodDeletionApprovalEvent,
    Mp4VodDeletionApprovalRequest,
)
from app.services.mp4_vod_deletion_approval import (
    ApprovalConflict,
    record_mp4_deletion_approval,
)


async def _request(db, **overrides):
    values = {
        "candidate_key": "a" * 64,
        "tenant_id": "tenant-a",
        "file_name": "tenant-a/video.mp4",
        "candidate_snapshot": '{"file_inode": 10}',
        "request_reason": "Original cleanup justification",
        "requester_id": "requester",
        "requester_username": "requester",
    }
    values.update(overrides)
    row = Mp4VodDeletionApprovalRequest(**values)
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


async def test_two_distinct_non_requesters_are_required_and_never_authorize_deletion(db_session):
    request = await _request(db_session)
    assert request.request_reason == "Original cleanup justification"
    first = await record_mp4_deletion_approval(
        db_session, request.id, tenant_id="tenant-a", approver_id="reviewer-a",
        approver_username="Reviewer A", decision="approve", reason="Verified current evidence",
    )
    assert first.status == "pending"
    second = await record_mp4_deletion_approval(
        db_session, request.id, tenant_id="tenant-a", approver_id="reviewer-b",
        approver_username="Reviewer B", decision="approve", reason="Independently verified evidence",
    )
    assert second.status == "approved"
    assert not hasattr(second, "deletion_authorized")
    events = (await db_session.execute(
        select(Mp4VodDeletionApprovalEvent).where(Mp4VodDeletionApprovalEvent.request_id == request.id)
    )).scalars().all()
    assert len(events) == 2
    assert len({event.approver_id for event in events}) == 2


async def test_requester_cannot_approve_own_request(db_session):
    request = await _request(db_session)
    with pytest.raises(ApprovalConflict, match="requester"):
        await record_mp4_deletion_approval(
            db_session, request.id, tenant_id="tenant-a", approver_id="requester",
            approver_username="Requester", decision="approve", reason="Attempt self approval",
        )


async def test_same_actor_cannot_vote_twice(db_session):
    request = await _request(db_session)
    await record_mp4_deletion_approval(
        db_session, request.id, tenant_id="tenant-a", approver_id="reviewer-a",
        approver_username="Reviewer A", decision="approve", reason="First approval evidence",
    )
    with pytest.raises(ApprovalConflict, match="already reviewed"):
        await record_mp4_deletion_approval(
            db_session, request.id, tenant_id="tenant-a", approver_id="reviewer-a",
            approver_username="Reviewer A", decision="approve", reason="Duplicate approval evidence",
        )


async def test_rejection_is_terminal(db_session):
    request = await _request(db_session)
    rejected = await record_mp4_deletion_approval(
        db_session, request.id, tenant_id="tenant-a", approver_id="reviewer-a",
        approver_username="Reviewer A", decision="reject", reason="Evidence is insufficient",
    )
    assert rejected.status == "rejected"
    with pytest.raises(ApprovalConflict, match="no longer pending"):
        await record_mp4_deletion_approval(
            db_session, request.id, tenant_id="tenant-a", approver_id="reviewer-b",
            approver_username="Reviewer B", decision="approve", reason="Attempt after rejection",
        )


async def test_tenant_mismatch_does_not_reveal_request(db_session):
    request = await _request(db_session)
    with pytest.raises(ApprovalConflict, match="not found"):
        await record_mp4_deletion_approval(
            db_session, request.id, tenant_id="tenant-b", approver_id="reviewer-b",
            approver_username="Reviewer B", decision="approve", reason="Wrong tenant attempt",
        )


async def test_approval_reason_must_be_meaningful(db_session):
    request = await _request(db_session)
    with pytest.raises(ApprovalConflict, match="at least 8"):
        await record_mp4_deletion_approval(
            db_session, request.id, tenant_id="tenant-a", approver_id="reviewer-a",
            approver_username="Reviewer A", decision="approve", reason="   ",
        )


async def test_request_reason_round_trips_through_approval_api_handlers(db_session, monkeypatch):
    from types import SimpleNamespace

    from sqlalchemy import select

    from app.api.v1.endpoints import mp4_vod_review
    from app.api.v1.endpoints.mp4_vod_review import (
        Mp4VodDeletionApprovalDecision,
        Mp4VodDeletionApprovalRequestCreate,
        create_deletion_approval_request,
        decide_deletion_approval_request,
        list_deletion_approval_requests,
    )
    from app.models.mp4_vod_review import Mp4VodReconciliationReview
    from app.services.mp4_vod_reconciliation_review import build_mp4_review_candidate_key

    tenant_id = "tenant-a"
    file_name = "tenant-a/0123456789abcdef.mp4"
    identity = {
        "file_size": 123,
        "file_mtime_ns": 456,
        "file_device": 7,
        "file_inode": 890,
    }
    candidate_key = build_mp4_review_candidate_key(
        tenant_id, file_name, **identity
    )

    async def fake_current_report(db, user):
        return {
            "scan_status": "complete",
            "playback_state": "complete",
            "items": [
                {
                    "status": "orphan_candidate",
                    "safe_to_delete": False,
                    "tenant_id": tenant_id,
                    "file_name": file_name,
                    **identity,
                }
            ],
        }

    monkeypatch.setattr(mp4_vod_review, "_current_report", fake_current_report)
    db_session.add(
        Mp4VodReconciliationReview(
            candidate_key=candidate_key,
            tenant_id=tenant_id,
            file_name=file_name,
            candidate_status="orphan_candidate",
            decision="confirmed_orphan",
            reason="Verified storage and playback state",
            reviewer_id="reviewer-existing",
            reviewer_username="Existing reviewer",
            candidate_snapshot="{}",
        )
    )
    await db_session.commit()

    requester = SimpleNamespace(
        is_superuser=False,
        tenant_id=tenant_id,
        id="requester-id",
        username="requester",
    )
    original_reason = "Retain original justification for audit review"
    created = await create_deletion_approval_request(
        Mp4VodDeletionApprovalRequestCreate(
            candidate_key=candidate_key,
            reason=original_reason,
        ),
        db=db_session,
        current_user=requester,
    )

    assert created["request_reason"] == original_reason
    assert created["deletion_authorized"] is False

    stored = await db_session.execute(
        select(Mp4VodDeletionApprovalRequest).where(
            Mp4VodDeletionApprovalRequest.id == created["id"]
        )
    )
    assert stored.scalar_one().request_reason == original_reason

    listed = await list_deletion_approval_requests(
        tenant_id=None,
        page=1,
        page_size=50,
        db=db_session,
        current_user=requester,
    )
    listed_item = next(item for item in listed["items"] if item["id"] == created["id"])
    assert listed_item["request_reason"] == original_reason
    assert listed["deletion_authorized"] is False

    first_decision = await decide_deletion_approval_request(
        created["id"],
        Mp4VodDeletionApprovalDecision(
            decision="approve",
            reason="First independent approval evidence",
        ),
        db=db_session,
        current_user=SimpleNamespace(
            is_superuser=False,
            tenant_id=tenant_id,
            id="reviewer-a",
            username="Reviewer A",
        ),
    )
    assert first_decision["status"] == "pending"
    assert first_decision["request_reason"] == original_reason
    assert first_decision["deletion_authorized"] is False

    second_decision = await decide_deletion_approval_request(
        created["id"],
        Mp4VodDeletionApprovalDecision(
            decision="approve",
            reason="Second independent approval evidence",
        ),
        db=db_session,
        current_user=SimpleNamespace(
            is_superuser=False,
            tenant_id=tenant_id,
            id="reviewer-b",
            username="Reviewer B",
        ),
    )
    assert second_decision["status"] == "approved"
    assert second_decision["request_reason"] == original_reason
    assert second_decision["deletion_authorized"] is False
    assert len(second_decision["approvals"]) == 2


async def test_legacy_request_without_reason_remains_listable(db_session):
    from types import SimpleNamespace

    from app.api.v1.endpoints.mp4_vod_review import list_deletion_approval_requests

    request = await _request(db_session, request_reason="")
    response = await list_deletion_approval_requests(
        tenant_id=None,
        page=1,
        page_size=50,
        db=db_session,
        current_user=SimpleNamespace(
            is_superuser=False,
            tenant_id="tenant-a",
        ),
    )

    item = next(item for item in response["items"] if item["id"] == request.id)
    assert item["request_reason"] == ""
    assert item["deletion_authorized"] is False


async def test_listing_multiple_requests_includes_ordered_approval_events(db_session):
    from types import SimpleNamespace

    from app.api.v1.endpoints.mp4_vod_review import list_deletion_approval_requests

    first = await _request(
        db_session,
        candidate_key="1" * 64,
        file_name="tenant-a/first.mp4",
        requester_id="requester-first",
        request_reason="First request justification",
    )
    second = await _request(
        db_session,
        candidate_key="2" * 64,
        file_name="tenant-a/second.mp4",
        requester_id="requester-second",
        request_reason="Second request justification",
    )
    await record_mp4_deletion_approval(
        db_session,
        first.id,
        tenant_id="tenant-a",
        approver_id="reviewer-first",
        approver_username="Reviewer First",
        decision="approve",
        reason="First independent approval evidence",
    )
    await record_mp4_deletion_approval(
        db_session,
        second.id,
        tenant_id="tenant-a",
        approver_id="reviewer-second",
        approver_username="Reviewer Second",
        decision="reject",
        reason="Second independent rejection evidence",
    )

    response = await list_deletion_approval_requests(
        tenant_id=None,
        page=1,
        page_size=50,
        db=db_session,
        current_user=SimpleNamespace(
            is_superuser=False,
            tenant_id="tenant-a",
        ),
    )

    items = {item["id"]: item for item in response["items"]}
    assert items[first.id]["approvals"] == [
        {
            "approver_id": "reviewer-first",
            "approver_username": "Reviewer First",
            "decision": "approve",
            "reason": "First independent approval evidence",
            "created_at": items[first.id]["approvals"][0]["created_at"],
        }
    ]
    assert items[second.id]["approvals"][0]["approver_id"] == "reviewer-second"
    assert items[second.id]["approvals"][0]["decision"] == "reject"
    assert items[first.id]["request_reason"] == "First request justification"
    assert items[second.id]["request_reason"] == "Second request justification"
    assert response["deletion_authorized"] is False
