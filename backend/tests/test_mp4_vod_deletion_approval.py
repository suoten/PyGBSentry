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
    row = Mp4VodDeletionApprovalRequest(
        candidate_key="a" * 64,
        tenant_id="tenant-a",
        file_name="tenant-a/video.mp4",
        candidate_snapshot='{"file_inode": 10}',
        request_reason="Original cleanup justification",
        requester_id="requester",
        requester_username="requester",
        **overrides,
    )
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
