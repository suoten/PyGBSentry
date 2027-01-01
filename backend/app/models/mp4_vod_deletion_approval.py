import uuid

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.sql import func

from app.db.base import Base


def _new_id() -> str:
    return uuid.uuid4().hex


class Mp4VodDeletionApprovalRequest(Base):
    """A two-person governance request; approval never grants deletion permission."""

    __tablename__ = "mp4_vod_deletion_approval_requests"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'cancelled')",
            name="ck_mp4_vod_deletion_request_status",
        ),
        CheckConstraint("required_approvals = 2", name="ck_mp4_vod_required_approvals"),
        Index("ix_mp4_vod_deletion_request_tenant_created", "tenant_id", "created_at"),
        Index("ix_mp4_vod_deletion_request_candidate_created", "candidate_key", "created_at"),
    )

    id = Column(String(32), primary_key=True, default=_new_id)
    candidate_key = Column(String(64), nullable=False)
    tenant_id = Column(String(64), nullable=False)
    file_name = Column(String(256), nullable=False)
    candidate_snapshot = Column(Text, nullable=False)
    request_reason = Column(Text, nullable=False, default="", server_default="")
    requester_id = Column(String(32), nullable=False)
    requester_username = Column(String(64), nullable=False)
    status = Column(String(16), nullable=False, default="pending", server_default="pending")
    required_approvals = Column(Integer, nullable=False, default=2, server_default="2")
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())


class Mp4VodDeletionApprovalEvent(Base):
    """Append-only approval/rejection evidence, unique per request and actor."""

    __tablename__ = "mp4_vod_deletion_approval_events"
    __table_args__ = (
        CheckConstraint("decision IN ('approve', 'reject')", name="ck_mp4_vod_approval_decision"),
        UniqueConstraint("request_id", "approver_id", name="uq_mp4_vod_approval_request_actor"),
        Index("ix_mp4_vod_approval_event_request_created", "request_id", "created_at"),
        Index("ix_mp4_vod_approval_event_tenant_created", "tenant_id", "created_at"),
    )

    id = Column(String(32), primary_key=True, default=_new_id)
    request_id = Column(
        String(32),
        ForeignKey("mp4_vod_deletion_approval_requests.id", ondelete="RESTRICT"),
        nullable=False,
    )
    tenant_id = Column(String(64), nullable=False)
    approver_id = Column(String(32), nullable=False)
    approver_username = Column(String(64), nullable=False)
    decision = Column(String(8), nullable=False)
    reason = Column(Text, nullable=False)
    created_at = Column(DateTime, nullable=False, server_default=func.now())
