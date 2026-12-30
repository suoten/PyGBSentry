from sqlalchemy import Column, DateTime, Index, String
from sqlalchemy.sql import func

from app.db.base import Base


class EmbedTokenRevocation(Base):
    """Persistent revocation records for long-lived embed bearer tokens."""

    __tablename__ = "embed_token_revocations"

    jti = Column(String(64), primary_key=True)
    tenant_id = Column(String(64), nullable=False, index=True)
    channel_id = Column(String(64), nullable=False, index=True)
    expires_at = Column(DateTime(timezone=True), nullable=False, index=True)
    revoked_by = Column(String(64), nullable=True)
    revoked_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (Index("ix_embed_token_revocations_expires_tenant", "expires_at", "tenant_id"),)
