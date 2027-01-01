# fmt: off
from __future__ import annotations

import asyncio
import json
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.core.config import settings
from app.db.session import get_db
from app.models.mp4_vod_review import Mp4VodReconciliationReview
from app.models.mp4_vod_deletion_approval import (
    Mp4VodDeletionApprovalEvent,
    Mp4VodDeletionApprovalRequest,
)
from app.services.mp4_vod_deletion_approval import (
    ApprovalConflict,
    record_mp4_deletion_approval,
)
from app.models.user import User
from app.services.mp4_vod_reconciliation_review import (
    ALLOWED_REVIEW_DECISIONS,
    validate_mp4_review_candidate,
)

router = APIRouter()


class Mp4VodReviewCreate(BaseModel):
    candidate_key: str = Field(..., min_length=64, max_length=64)
    decision: Literal["confirmed_orphan", "not_orphan", "needs_investigation"]
    reason: str = Field(..., min_length=8, max_length=2000)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        normalized = value.strip()
        if len(normalized) < 8:
            raise ValueError("reason must contain at least 8 non-whitespace characters")
        return normalized


def _review_to_dict(row: Mp4VodReconciliationReview) -> dict:
    return {
        "id": row.id,
        "candidate_key": row.candidate_key,
        "tenant_id": row.tenant_id,
        "file_name": row.file_name,
        "candidate_status": row.candidate_status,
        "decision": row.decision,
        "reason": row.reason,
        "reviewer_id": row.reviewer_id,
        "reviewer_username": row.reviewer_username,
        "candidate_snapshot": json.loads(row.candidate_snapshot or "{}"),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "deletion_authorized": False,
    }
# fmt: on


async def _current_report(db: AsyncSession, current_user: User) -> dict:
    from app.core.media_nodes_db import filter_mp4_storage_nodes, list_db_media_nodes
    from app.models.mp4_vod import Mp4VodChannel
    from app.services.mp4_vod_playback import collect_mp4_playback_inventory
    from app.services.mp4_vod_reconciliation import build_mp4_vod_reconciliation_report

    tenant_id = None if current_user.is_superuser else (current_user.tenant_id or "default")
    stmt = select(Mp4VodChannel)
    if tenant_id is not None:
        stmt = stmt.where(Mp4VodChannel.tenant_id == tenant_id)
    channels = (await db.execute(stmt)).scalars().all()

    configured_nodes = await list_db_media_nodes(db)
    eligible_nodes = filter_mp4_storage_nodes(configured_nodes, settings.VOD_MP4_STORAGE_GROUP)
    inventory = await collect_mp4_playback_inventory(
        eligible_nodes,
        str(settings.VOD_MP4_APP),
        max_concurrency=settings.VOD_MP4_PLAYBACK_QUERY_CONCURRENCY,
    )
    inventory["app"] = str(settings.VOD_MP4_APP)
    return await asyncio.to_thread(
        build_mp4_vod_reconciliation_report,
        channels,
        settings.VOD_MP4_DIR,
        tenant_id=tenant_id,
        playback_inventory=inventory,
        upload_lease_ttl_seconds=settings.VOD_MP4_UPLOAD_LEASE_TTL_SECONDS,
    )


@router.post("/reviews", status_code=201)
async def create_review(
    payload: Mp4VodReviewCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(deps.require_permission("devices.manage")),
):
    if payload.decision not in ALLOWED_REVIEW_DECISIONS:
        raise HTTPException(status_code=422, detail="Unsupported review decision")

    report = await _current_report(db, current_user)
    if report.get("scan_status") != "complete" or report.get("playback_state") != "complete":
        raise HTTPException(
            status_code=409,
            detail="Reconciliation is incomplete; candidate review cannot be recorded",
        )

    candidate = None
    for item in report.get("items", []):
        if validate_mp4_review_candidate(item, payload.candidate_key):
            candidate = item
            break
    if candidate is None:
        raise HTTPException(
            status_code=409,
            detail="Candidate is no longer an actionable orphan candidate in the latest report",
        )

    tenant_id = str(candidate["tenant_id"])
    if not current_user.is_superuser and tenant_id != (current_user.tenant_id or "default"):
        raise HTTPException(status_code=404, detail="Candidate not found")

    snapshot_fields = (
        "status",
        "tenant_id",
        "file_name",
        "file_size",
        "file_mtime_ns",
        "file_device",
        "file_inode",
        "reason",
        "playback_state",
        "upload_state",
    )
    snapshot = {key: candidate[key] for key in snapshot_fields if key in candidate}
    row = Mp4VodReconciliationReview(
        candidate_key=payload.candidate_key,
        tenant_id=tenant_id,
        file_name=str(candidate["file_name"]),
        candidate_status="orphan_candidate",
        decision=payload.decision,
        reason=payload.reason.strip(),
        reviewer_id=str(current_user.id),
        reviewer_username=str(current_user.username),
        candidate_snapshot=json.dumps(snapshot, ensure_ascii=False, sort_keys=True),
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return _review_to_dict(row)


@router.get("/reviews")
async def list_reviews(
    tenant_id: str | None = Query(default=None, min_length=1, max_length=64),
    candidate_key: str | None = Query(default=None, min_length=64, max_length=64),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(deps.require_permission("devices.manage")),
):
    stmt = select(Mp4VodReconciliationReview)
    if current_user.is_superuser:
        if tenant_id:
            stmt = stmt.where(Mp4VodReconciliationReview.tenant_id == tenant_id)
    else:
        stmt = stmt.where(
            Mp4VodReconciliationReview.tenant_id == (current_user.tenant_id or "default")
        )
    if candidate_key:
        stmt = stmt.where(Mp4VodReconciliationReview.candidate_key == candidate_key)

    count_result = await db.execute(
        select(func.count()).select_from(stmt.subquery())
    )
    total = int(count_result.scalar() or 0)
    rows_result = await db.execute(
        stmt.order_by(desc(Mp4VodReconciliationReview.created_at))
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    rows = rows_result.scalars().all()
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [_review_to_dict(row) for row in rows],
        "deletion_authorized": False,
    }
# fmt: on


class Mp4VodDeletionApprovalRequestCreate(BaseModel):
    candidate_key: str = Field(..., min_length=64, max_length=64)
    reason: str = Field(..., min_length=8, max_length=2000)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        normalized = value.strip()
        if len(normalized) < 8:
            raise ValueError("reason must contain at least 8 non-whitespace characters")
        return normalized


class Mp4VodDeletionApprovalDecision(BaseModel):
    decision: Literal["approve", "reject"]
    reason: str = Field(..., min_length=8, max_length=2000)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        normalized = value.strip()
        if len(normalized) < 8:
            raise ValueError("reason must contain at least 8 non-whitespace characters")
        return normalized


def _approval_request_to_dict(row: Mp4VodDeletionApprovalRequest, events=None) -> dict:
    return {
        "id": row.id,
        "candidate_key": row.candidate_key,
        "tenant_id": row.tenant_id,
        "file_name": row.file_name,
        "candidate_snapshot": json.loads(row.candidate_snapshot or "{}"),
        "request_reason": row.request_reason,
        "requester_id": row.requester_id,
        "requester_username": row.requester_username,
        "status": row.status,
        "required_approvals": row.required_approvals,
        "approvals": [
            {
                "approver_id": event.approver_id,
                "approver_username": event.approver_username,
                "decision": event.decision,
                "reason": event.reason,
                "created_at": (event.created_at.isoformat() if event.created_at else None),
            }
            for event in (events or [])
        ],
        "deletion_authorized": False,
    }


@router.post("/deletion-approval-requests", status_code=201)
async def create_deletion_approval_request(
    payload: Mp4VodDeletionApprovalRequestCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(deps.require_permission("devices.manage")),
):
    report = await _current_report(db, current_user)
    if report.get("scan_status") != "complete" or report.get("playback_state") != "complete":
        raise HTTPException(status_code=409, detail="Reconciliation is incomplete")

    candidate = next(
        (item for item in report.get("items", []) if validate_mp4_review_candidate(item, payload.candidate_key)),
        None,
    )
    if candidate is None:
        raise HTTPException(
            status_code=409,
            detail="Candidate is no longer a verified orphan candidate",
        )

    tenant_id = str(candidate["tenant_id"])
    if not current_user.is_superuser and tenant_id != (current_user.tenant_id or "default"):
        raise HTTPException(status_code=404, detail="Candidate not found")

    latest_review_result = await db.execute(
        select(Mp4VodReconciliationReview)
        .where(
            Mp4VodReconciliationReview.candidate_key == payload.candidate_key,
            Mp4VodReconciliationReview.tenant_id == tenant_id,
        )
        .order_by(desc(Mp4VodReconciliationReview.created_at))
        .limit(1)
    )
    latest_review = latest_review_result.scalar_one_or_none()
    if latest_review is None or latest_review.decision != "confirmed_orphan":
        raise HTTPException(
            status_code=409,
            detail=("A latest confirmed_orphan human review is required before requesting approval"),
        )

    snapshot_fields = (
        "status",
        "tenant_id",
        "file_name",
        "file_size",
        "file_mtime_ns",
        "file_device",
        "file_inode",
        "reason",
        "playback_state",
        "upload_state",
    )
    snapshot = {key: candidate[key] for key in snapshot_fields if key in candidate}
    row = Mp4VodDeletionApprovalRequest(
        candidate_key=payload.candidate_key,
        tenant_id=tenant_id,
        file_name=str(candidate["file_name"]),
        candidate_snapshot=json.dumps(snapshot, ensure_ascii=False, sort_keys=True),
        request_reason=payload.reason,
        requester_id=str(current_user.id),
        requester_username=str(current_user.username),
        status="pending",
        required_approvals=2,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return _approval_request_to_dict(row)


@router.post("/deletion-approval-requests/{request_id}/approvals")
async def decide_deletion_approval_request(
    request_id: str,
    payload: Mp4VodDeletionApprovalDecision,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(deps.require_permission("devices.manage")),
):
    tenant_id = None if current_user.is_superuser else (current_user.tenant_id or "default")
    request_stmt = select(Mp4VodDeletionApprovalRequest).where(Mp4VodDeletionApprovalRequest.id == request_id)
    if tenant_id is not None:
        request_stmt = request_stmt.where(Mp4VodDeletionApprovalRequest.tenant_id == tenant_id)
    request_result = await db.execute(request_stmt)
    request = request_result.scalar_one_or_none()
    if request is None:
        raise HTTPException(status_code=404, detail="Approval request not found")

    report = await _current_report(db, current_user)
    if report.get("scan_status") != "complete" or report.get("playback_state") != "complete":
        raise HTTPException(
            status_code=409,
            detail="Reconciliation is incomplete; approval is blocked",
        )

    candidate = next(
        (
            item
            for item in report.get("items", [])
            if validate_mp4_review_candidate(item, request.candidate_key) and str(item.get("tenant_id")) == request.tenant_id
        ),
        None,
    )
    if candidate is None:
        raise HTTPException(
            status_code=409,
            detail="Candidate identity or orphan state has changed",
        )

    latest_review_result = await db.execute(
        select(Mp4VodReconciliationReview)
        .where(
            Mp4VodReconciliationReview.candidate_key == request.candidate_key,
            Mp4VodReconciliationReview.tenant_id == request.tenant_id,
        )
        .order_by(desc(Mp4VodReconciliationReview.created_at))
        .limit(1)
    )
    latest_review = latest_review_result.scalar_one_or_none()
    if latest_review is None or latest_review.decision != "confirmed_orphan":
        raise HTTPException(
            status_code=409,
            detail="Latest human review no longer confirms this orphan candidate",
        )

    try:
        updated = await record_mp4_deletion_approval(
            db,
            request_id,
            tenant_id=request.tenant_id,
            approver_id=str(current_user.id),
            approver_username=str(current_user.username),
            decision=payload.decision,
            reason=payload.reason,
        )
    except ApprovalConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    events_result = await db.execute(
        select(Mp4VodDeletionApprovalEvent)
        .where(Mp4VodDeletionApprovalEvent.request_id == updated.id)
        .order_by(Mp4VodDeletionApprovalEvent.created_at.asc())
    )
    return _approval_request_to_dict(updated, events_result.scalars().all())


# fmt: off
@router.get("/deletion-approval-requests")
async def list_deletion_approval_requests(
    tenant_id: str | None = Query(default=None, min_length=1, max_length=64),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(deps.require_permission("devices.manage")),
):
    stmt = select(Mp4VodDeletionApprovalRequest)
    if current_user.is_superuser:
        if tenant_id:
            stmt = stmt.where(Mp4VodDeletionApprovalRequest.tenant_id == tenant_id)
    else:
        stmt = stmt.where(
            Mp4VodDeletionApprovalRequest.tenant_id == (current_user.tenant_id or "default")
        )

    count_result = await db.execute(select(func.count()).select_from(stmt.subquery()))
    total = int(count_result.scalar() or 0)
    stmt = stmt.order_by(desc(Mp4VodDeletionApprovalRequest.created_at))
    stmt = stmt.offset((page - 1) * page_size)
    stmt = stmt.limit(page_size)
    rows_result = await db.execute(stmt)
    rows = rows_result.scalars().all()

    events_by_request: dict[str, list[Mp4VodDeletionApprovalEvent]] = {}
    if rows:
        event_stmt = select(Mp4VodDeletionApprovalEvent).where(
            Mp4VodDeletionApprovalEvent.request_id.in_([row.id for row in rows])
        )
        event_stmt = event_stmt.order_by(
            Mp4VodDeletionApprovalEvent.request_id.asc(),
            Mp4VodDeletionApprovalEvent.created_at.asc(),
        )
        events_result = await db.execute(event_stmt)
        for event in events_result.scalars().all():
            events_by_request.setdefault(event.request_id, []).append(event)

    items = [
        _approval_request_to_dict(row, events_by_request.get(row.id, []))
        for row in rows
    ]
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": items,
        "deletion_authorized": False,
    }
# fmt: on
