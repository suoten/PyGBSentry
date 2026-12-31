import ipaddress
import json
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from pydantic import BaseModel

from app.db.session import get_db
from app.api import deps
from app.models.user import User
from app.models.user_api_key import UserApiKey
from app.core.api_key import generate_api_key, hash_api_key
from app.core.config import settings
from app.core.ratelimit import limiter
from app.services.auth_audit import safe_auth_audit

router = APIRouter()


class ApiKeyCreateRequest(BaseModel):
    name: str
    user_id: str | None = None
    tenant_id: str | None = None
    expires_at: str | None = None
    allowed_scopes: list[str] | None = None
    allowed_ips: list[str] | None = None


def _audit_tid(user: User) -> str:
    return (user.tenant_id or "default").strip() or "default"


async def _enforce_api_key_management_scope(
    request: Request,
    current_user: User,
    db: AsyncSession,
    required_scope: str,
) -> None:
    """Apply explicit scopes to API-key management endpoints."""
    await deps._enforce_api_key_scope(request, current_user, db, required_scope)


async def _validate_delegated_scopes(
    request: Request,
    current_user: User,
    db: AsyncSession,
    requested_scopes: list[str],
) -> None:
    """Prevent a restricted API key from minting a more privileged child key."""
    if getattr(request.state, "auth_method", None) != "api_key":
        return

    caller_scopes = getattr(request.state, "api_key_scopes", [])
    if not caller_scopes or "*" in caller_scopes:
        return

    requested = set(requested_scopes)
    if requested and "*" not in requested and requested.issubset(set(caller_scopes)):
        return

    await safe_auth_audit(
        db,
        module="users",
        action="api_key_create",
        source="api_key",
        operator=current_user.username or "unknown",
        result="failed",
        tenant_id=_audit_tid(current_user),
        status_code=403,
        detail="delegated_scope_escalation",
        extra_summary=(f"subject_user_id={current_user.id}; caller_scopes={','.join(caller_scopes)}; requested_scopes={','.join(requested_scopes)}"),
    )
    raise HTTPException(
        status_code=403,
        detail="API key cannot grant scopes it does not possess",
    )


async def _revoke_api_key_record(
    db: AsyncSession,
    key_id: str,
) -> bool:
    """Atomically revoke an active key; return False when it was already inactive."""
    result = await db.execute(
        update(UserApiKey)
        .where(
            UserApiKey.id == key_id,
            UserApiKey.is_active.is_(True),
            UserApiKey.revoked_at.is_(None),
        )
        .values(is_active=False, revoked_at=datetime.now(timezone.utc))
    )
    await db.commit()
    return result.rowcount != 0


def _parse_api_key_expiry(value: str, *, now: datetime | None = None) -> datetime:
    """Parse an expiry as UTC and return UTC-naive for the DateTime database column.

    Naive input is interpreted as UTC, matching API-key authentication's
    legacy handling of naive database timestamps.
    """
    try:
        expires_at = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError("expires_at must be a valid ISO datetime") from exc

    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    else:
        expires_at = expires_at.astimezone(timezone.utc)

    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    else:
        current = current.astimezone(timezone.utc)

    if expires_at <= current:
        raise ValueError("expires_at must be in the future")

    # UserApiKey.expires_at is a timezone-naive SQLAlchemy DateTime column.
    # Persist UTC-naive consistently; authentication treats naive values as UTC.
    return expires_at.replace(tzinfo=None)


def _normalize_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        out: list[str] = []
        for item in value:
            s = str(item or "").strip()
            if s:
                out.append(s)
        return out
    s = str(value or "").strip()
    return [s] if s else []


def _normalize_allowed_ips(value: Any) -> list[str]:
    normalized: list[str] = []
    for item in _normalize_list(value):
        try:
            network = ipaddress.ip_network(item, strict=False)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid allowed IP or CIDR: {item}") from exc
        canonical = str(network)
        if canonical not in normalized:
            normalized.append(canonical)
    return normalized


@router.get("/me")
async def list_my_api_keys(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(deps.get_current_active_user),
):
    await _enforce_api_key_management_scope(request, current_user, db, "user_api_keys.view")
    stmt = (
        select(UserApiKey)
        .where(UserApiKey.user_id == current_user.id, UserApiKey.tenant_id == current_user.tenant_id)
        .order_by(UserApiKey.created_at.desc())
    )
    result = await db.execute(stmt)
    items = result.scalars().all()
    data = []
    for k in items:
        try:
            scopes = json.loads(k.scopes or "[]")
        except (TypeError, ValueError):
            scopes = []
        try:
            allowed_ips = json.loads(k.allowed_ips or "[]")
        except (TypeError, ValueError):
            allowed_ips = []
        data.append(
            {
                "id": k.id,
                "name": k.name,
                "tenant_id": k.tenant_id,
                "user_id": k.user_id,
                "key_prefix": k.key_prefix,
                "scopes": scopes if isinstance(scopes, list) else [],
                "allowed_ips": allowed_ips if isinstance(allowed_ips, list) else [],
                "expires_at": k.expires_at,
                "is_active": bool(k.is_active) and k.revoked_at is None,
                "revoked_at": k.revoked_at,
                "last_used_at": k.last_used_at,
                "created_at": k.created_at,
            }
        )
    return data


@router.post("")
@limiter.limit("10/minute")
async def create_api_key(
    payload: ApiKeyCreateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(deps.get_current_active_user),
):
    await _enforce_api_key_management_scope(request, current_user, db, "user_api_keys.create")
    name = (payload.name or "").strip()
    if not name:
        await safe_auth_audit(
            db,
            module="users",
            action="api_key_create",
            source="api_key",
            operator=current_user.username or "unknown",
            result="failed",
            tenant_id=_audit_tid(current_user),
            status_code=400,
            detail="name_required",
        )
        raise HTTPException(status_code=400, detail="name is required")
    user_id = (payload.user_id or "").strip() or current_user.id
    current_tenant_id = (current_user.tenant_id or "default").strip() or "default"
    tenant_id = (payload.tenant_id or current_tenant_id).strip() or "default"
    is_tenant_admin = (current_user.role or "").lower() in {"owner", "admin"}

    # Tenant administrators may issue keys for users inside their own tenant,
    # but cannot select another tenant. Only a superuser may cross tenant scope.
    if not current_user.is_superuser and tenant_id != current_tenant_id:
        await safe_auth_audit(
            db,
            module="users",
            action="api_key_create",
            source="api_key",
            operator=current_user.username or "unknown",
            result="failed",
            tenant_id=current_tenant_id,
            status_code=403,
            detail="tenant_scope_denied",
            extra_summary=f"subject_user_id={user_id}; requested_tenant_id={tenant_id}",
        )
        raise HTTPException(status_code=403, detail="Permission denied")

    if user_id != current_user.id and not (current_user.is_superuser or is_tenant_admin):
        await safe_auth_audit(
            db,
            module="users",
            action="api_key_create",
            source="api_key",
            operator=current_user.username or "unknown",
            result="failed",
            tenant_id=current_tenant_id,
            status_code=403,
            detail="permission_denied",
            extra_summary=f"subject_user_id={user_id}; tenant_id={tenant_id}",
        )
        raise HTTPException(status_code=403, detail="Permission denied")

    target_result = await db.execute(select(User).where(User.id == user_id))
    target_user = target_result.scalars().first()
    if target_user is None:
        raise HTTPException(status_code=404, detail="User not found")
    target_tenant_id = (target_user.tenant_id or "default").strip() or "default"
    if target_tenant_id != tenant_id:
        await safe_auth_audit(
            db,
            module="users",
            action="api_key_create",
            source="api_key",
            operator=current_user.username or "unknown",
            result="failed",
            tenant_id=current_tenant_id,
            status_code=403,
            detail="subject_tenant_mismatch",
            extra_summary=(f"subject_user_id={user_id}; subject_tenant_id={target_tenant_id}; requested_tenant_id={tenant_id}"),
        )
        raise HTTPException(status_code=403, detail="Permission denied")

    scopes = sorted({scope.lower() for scope in _normalize_list(payload.allowed_scopes)})
    await _validate_delegated_scopes(request, current_user, db, scopes)
    try:
        allowed_ips = _normalize_allowed_ips(payload.allowed_ips)
    except HTTPException:
        await safe_auth_audit(
            db,
            module="users",
            action="api_key_create",
            source="api_key",
            operator=current_user.username or "unknown",
            result="failed",
            tenant_id=current_tenant_id,
            status_code=400,
            detail="invalid_allowed_ips",
            extra_summary=f"subject_user_id={user_id}",
        )
        raise
    expires_at = payload.expires_at
    expires_dt = None
    if expires_at:
        try:
            expires_dt = _parse_api_key_expiry(expires_at)
        except ValueError as exc:
            await safe_auth_audit(
                db,
                module="users",
                action="api_key_create",
                source="api_key",
                operator=current_user.username or "unknown",
                result="failed",
                tenant_id=_audit_tid(current_user),
                status_code=400,
                detail="invalid_expires_at",
                extra_summary=f"subject_user_id={user_id}",
            )
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    full_key, prefix = generate_api_key()
    _, raw = full_key.split(".", 1)
    key_hash = hash_api_key(raw, settings.SECRET_KEY)
    record = UserApiKey(
        tenant_id=tenant_id,
        user_id=user_id,
        name=name,
        key_prefix=prefix,
        hashed_key=key_hash,
        scopes=json.dumps(scopes, ensure_ascii=False),
        allowed_ips=json.dumps(allowed_ips, ensure_ascii=False),
        expires_at=expires_dt,
        is_active=True,
    )
    db.add(record)
    await db.commit()

    await safe_auth_audit(
        db,
        module="users",
        action="api_key_create",
        source="api_key",
        operator=current_user.username or "unknown",
        result="success",
        tenant_id=_audit_tid(current_user),
        status_code=200,
        detail="ok",
        extra_summary=(f"key_id={record.id}; key_prefix={record.key_prefix}; subject_user_id={user_id}"),
    )

    return {
        "id": record.id,
        "name": record.name,
        "tenant_id": record.tenant_id,
        "user_id": record.user_id,
        "key_prefix": record.key_prefix,
        "scopes": scopes,
        "allowed_ips": allowed_ips,
        "expires_at": record.expires_at,
        "created_at": record.created_at,
        "api_key": full_key,
        "header_name": "X-API-Key",
    }


@router.post("/{key_id}/revoke")
async def revoke_api_key(
    key_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(deps.get_current_active_user),
):
    await _enforce_api_key_management_scope(request, current_user, db, "user_api_keys.revoke")
    stmt = select(UserApiKey).where(UserApiKey.id == key_id)
    result = await db.execute(stmt)
    record = result.scalars().first()
    if not record:
        await safe_auth_audit(
            db,
            module="users",
            action="api_key_revoke",
            source="api_key",
            operator=current_user.username or "unknown",
            result="failed",
            tenant_id=_audit_tid(current_user),
            status_code=404,
            detail="key_not_found",
            extra_summary=f"key_id={key_id}",
        )
        raise HTTPException(status_code=404, detail="API key not found")
    record_tenant_id = (record.tenant_id or "default").strip() or "default"
    current_tenant_id = (current_user.tenant_id or "default").strip() or "default"
    if record_tenant_id != current_tenant_id and not current_user.is_superuser:
        await safe_auth_audit(
            db,
            module="users",
            action="api_key_revoke",
            source="api_key",
            operator=current_user.username or "unknown",
            result="failed",
            tenant_id=_audit_tid(current_user),
            status_code=403,
            detail="tenant_mismatch",
            extra_summary=f"key_id={key_id}; key_tenant_id={record.tenant_id}",
        )
        raise HTTPException(status_code=403, detail="Permission denied")
    if record.user_id != current_user.id and not (current_user.is_superuser or (current_user.role or "").lower() in {"owner", "admin"}):
        await safe_auth_audit(
            db,
            module="users",
            action="api_key_revoke",
            source="api_key",
            operator=current_user.username or "unknown",
            result="failed",
            tenant_id=_audit_tid(current_user),
            status_code=403,
            detail="permission_denied",
            extra_summary=(f"key_id={key_id}; subject_user_id={record.user_id}; key_prefix={record.key_prefix}"),
        )
        raise HTTPException(status_code=403, detail="Permission denied")

    revoked = await _revoke_api_key_record(db, key_id)
    await safe_auth_audit(
        db,
        module="users",
        action="api_key_revoke",
        source="api_key",
        operator=current_user.username or "unknown",
        result="success",
        tenant_id=_audit_tid(current_user),
        status_code=200,
        detail="ok" if revoked else "already_revoked",
        extra_summary=(f"key_id={key_id}; key_prefix={record.key_prefix}; subject_user_id={record.user_id}"),
    )
    return {"ok": True, "already_revoked": not revoked}
