"""Fail-closed two-person approval workflow for MP4 orphan deletion requests.

This module records governance decisions only. It deliberately exposes no file
deletion operation and never turns an approved request into deletion authority.
"""
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.models.mp4_vod_deletion_approval import (
    Mp4VodDeletionApprovalEvent,
    Mp4VodDeletionApprovalRequest,
)


class ApprovalConflict(ValueError):
    pass


async def record_mp4_deletion_approval(
    db,
    request_id: str,
    *,
    tenant_id: str,
    approver_id: str,
    approver_username: str,
    decision: str,
    reason: str,
) -> Mp4VodDeletionApprovalRequest:
    """Record one independent actor decision under a row lock."""
    if decision not in {"approve", "reject"}:
        raise ApprovalConflict("Unsupported approval decision")

    normalized_reason = str(reason or "").strip()
    if len(normalized_reason) < 8:
        raise ApprovalConflict("Approval reason must contain at least 8 characters")

    result = await db.execute(
        select(Mp4VodDeletionApprovalRequest)
        .where(Mp4VodDeletionApprovalRequest.id == request_id)
        .with_for_update()
    )
    request = result.scalar_one_or_none()
    if request is None or request.tenant_id != tenant_id:
        raise ApprovalConflict("Approval request not found")
    if request.status != "pending":
        raise ApprovalConflict("Approval request is no longer pending")
    if str(approver_id) == str(request.requester_id):
        raise ApprovalConflict("The requester cannot approve their own request")

    event = Mp4VodDeletionApprovalEvent(
        request_id=request.id,
        tenant_id=request.tenant_id,
        approver_id=str(approver_id),
        approver_username=str(approver_username),
        decision=decision,
        reason=normalized_reason,
    )
    db.add(event)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise ApprovalConflict(
            "This user has already reviewed the request"
        ) from exc

    if decision == "reject":
        request.status = "rejected"
    else:
        count_result = await db.execute(
            select(func.count())
            .select_from(Mp4VodDeletionApprovalEvent)
            .where(
                Mp4VodDeletionApprovalEvent.request_id == request.id,
                Mp4VodDeletionApprovalEvent.decision == "approve",
            )
        )
        if int(count_result.scalar() or 0) >= request.required_approvals:
            request.status = "approved"

    await db.commit()
    await db.refresh(request)
    return request
