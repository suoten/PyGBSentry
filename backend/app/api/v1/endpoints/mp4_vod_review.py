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
