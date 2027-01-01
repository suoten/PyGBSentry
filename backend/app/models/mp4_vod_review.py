import uuid

from sqlalchemy import CheckConstraint, Column, DateTime, Index, String, Text
from sqlalchemy.sql import func

from app.db.base import Base


try:
    from uuid7 import uuid7 as _uuid7_impl
except ImportError:
    _uuid7_impl = uuid.uuid4


def generate_uuid() -> str:
    return _uuid7_impl().hex


class Mp4VodReconciliationReview(Base):
    """Append-only human review events for MP4 reconciliation candidates.

    A review is evidence for later governance, never permission to delete a file.
    """

    __tablename__ = "mp4_vod_reconciliation_reviews"
    __table_args__ = (
        CheckConstraint(
            "decision IN ('confirmed_orphan', 'not_orphan', 'needs_investigation')",
            name="ck_mp4_vod_review_decision",
        ),
        CheckConstraint(
            "candidate_status = 'orphan_candidate'",
            name="ck_mp4_vod_review_candidate_status",
        ),
        Index("ix_mp4_vod_review_tenant_created", "tenant_id", "created_at"),
        Index("ix_mp4_vod_review_candidate_created", "candidate_key", "created_at"),
    )

    id = Column(String(32), primary_key=True, default=generate_uuid)
    candidate_key = Column(String(64), nullable=False)
    tenant_id = Column(String(64), nullable=False, index=True)
    file_name = Column(String(256), nullable=False)
    candidate_status = Column(String(32), nullable=False)
    decision = Column(String(32), nullable=False)
    reason = Column(Text, nullable=False)
    reviewer_id = Column(String(32), nullable=False)
    reviewer_username = Column(String(64), nullable=False)
    candidate_snapshot = Column(Text, nullable=False, default="{}")
    created_at = Column(DateTime, nullable=False, server_default=func.now(), index=True)
