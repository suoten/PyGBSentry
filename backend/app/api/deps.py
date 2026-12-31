import ipaddress
import json

from fastapi import Depends, HTTPException, status, Request
from fastapi.security import OAuth2PasswordBearer
from loguru import logger
from jwt import InvalidTokenError as JWTError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update
from app.db.session import get_db
from app.models.user import User
from app.models.user_api_key import UserApiKey
from app.core import security
from app.core.api_key import parse_api_key, hash_api_key, secure_compare
from app.core.config import settings
from datetime import datetime, timezone

from app.services.auth_audit import safe_auth_audit


def get_or_404(result, detail: str = "Resource not found"):
    """# ORM查询结果空值判断辅助函数"""
    obj = result.scalars().first() if hasattr(result, "scalars") else result
    if obj is None:
        raise HTTPException(status_code=404, detail=detail)
    return obj


oauth2_scheme = OAuth2PasswordBearer(tokenUrl=f"{settings.API_V1_STR}/login/access-token", auto_error=False)


async def get_current_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
    token: str | None = Depends(oauth2_scheme),
) -> User:
    """Extract and validate the JWT token from the Authorization header or cookie.

    Supports both Bearer token (header) and HttpOnly cookie fallback for
    ``<img src>`` / ``<a download>`` scenarios. Returns the authenticated
    ``User`` or raises 401.
    """
    if not token:
        # P0-6: Authorization 头缺失时回退到 HttpOnly cookie（login 已设置 access_token cookie）
        # 仅用于 <img src> / <a download> 等无法添加 Authorization 头的同源请求
        # samesite=lax 确保不会在跨站子资源请求中发送，CSRF 安全
        cookie_token = request.cookies.get("access_token")
        if cookie_token:
            token = cookie_token
    bearer_token = (token or "").strip()

    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated or session expired, please login again",  # i18n
        headers={"WWW-Authenticate": "Bearer"},
    )
    if bearer_token:
        try:
            payload = await security.verify_token_async(bearer_token)
            user_id = payload.get("sub")
            if user_id is None or str(user_id).strip() == "":
                await safe_auth_audit(
                    db,
                    module="auth",
                    action="jwt_auth",
                    source="bearer",
                    operator="unknown",
                    result="failed",
                    tenant_id="unknown",
                    status_code=401,
                    detail="missing_sub",
                )
                raise credentials_exception
            user_id = str(user_id).strip()
        except JWTError:
            await safe_auth_audit(
                db,
                module="auth",
                action="jwt_auth",
                source="bearer",
                operator="unknown",
                result="failed",
                tenant_id="unknown",
                status_code=401,
                detail="invalid_or_expired",
            )
            raise credentials_exception

        stmt = select(User).where(User.id == user_id)
        result = await db.execute(stmt)
        user = result.scalars().first()

        if user is None:
            await safe_auth_audit(
                db,
                module="auth",
                action="jwt_auth",
                source="bearer",
                operator="unknown",
                result="failed",
                tenant_id="unknown",
                status_code=401,
                detail="user_not_found",
                extra_summary=f"user_id={user_id}",
            )
            raise credentials_exception
        # Always use tenant_id and role from database, not from JWT payload.
        # This ensures that role/tenant changes take effect immediately
        # instead of being overridden by stale JWT claims.
        return user

    api_key_value = (request.headers.get("x-api-key") or request.headers.get("X-API-Key") or "").strip()
    if not api_key_value:
        raise credentials_exception

    parsed = parse_api_key(api_key_value)
    if not parsed:
        await safe_auth_audit(
            db,
            module="auth",
            action="api_key_auth",
            source="api_key",
            operator="unknown",
            result="failed",
            tenant_id="unknown",
            status_code=401,
            detail="malformed",
        )
        raise credentials_exception
    prefix, raw = parsed
    key_hash = hash_api_key(raw, settings.SECRET_KEY)

    stmt = select(UserApiKey).where(
        UserApiKey.key_prefix == prefix,
        UserApiKey.is_active,
        UserApiKey.revoked_at.is_(None),
    )
    result = await db.execute(stmt)
    candidates = result.scalars().all()
    matched: UserApiKey | None = None
    for item in candidates:
        if secure_compare(item.hashed_key, key_hash):
            matched = item
            break
    if not matched:
        await safe_auth_audit(
            db,
            module="auth",
            action="api_key_auth",
            source="api_key",
            operator="unknown",
            result="failed",
            tenant_id="unknown",
            status_code=401,
            detail="invalid_or_revoked",
            extra_summary=f"key_prefix={prefix}",
        )
        raise credentials_exception
    if matched.expires_at is not None:
        try:
            now = datetime.now(timezone.utc)
            expires_at = matched.expires_at
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            if expires_at <= now:
                await safe_auth_audit(
                    db,
                    module="auth",
                    action="api_key_auth",
                    source="api_key",
                    operator="unknown",
                    result="failed",
                    tenant_id=(matched.tenant_id or "default").strip() or "default",
                    status_code=401,
                    detail="expired",
                    extra_summary=f"key_id={matched.id}; key_prefix={matched.key_prefix}",
                )
                raise credentials_exception
        except HTTPException:
            raise
        except (ValueError, TypeError, AttributeError) as exc:
            logger.warning("API Key expiry validation failed for key {}: {}", matched.id, exc)
            await safe_auth_audit(
                db,
                module="auth",
                action="api_key_auth",
                source="api_key",
                operator="unknown",
                result="failed",
                tenant_id=(matched.tenant_id or "default").strip() or "default",
                status_code=401,
                detail="invalid_expiry",
                extra_summary=f"key_id={matched.id}; key_prefix={matched.key_prefix}",
            )
            raise credentials_exception

    user_stmt = select(User).where(User.id == matched.user_id)
    user_result = await db.execute(user_stmt)
    user = user_result.scalars().first()
    if not user or not user.is_active:
        tid = (matched.tenant_id or "default").strip() or "default"
        detail = "subject_inactive" if user and not user.is_active else "subject_missing"
        await safe_auth_audit(
            db,
            module="auth",
            action="api_key_auth",
            source="api_key",
            operator=(user.username if user else None) or "unknown",
            result="failed",
            tenant_id=tid,
            status_code=401,
            detail=detail,
            extra_summary=(f"key_id={matched.id}; key_prefix={matched.key_prefix}; subject_user_id={matched.user_id}"),
        )
        raise credentials_exception
    key_tenant_id = (matched.tenant_id or "default").strip() or "default"
    user_tenant_id = (user.tenant_id or "default").strip() or "default"
    if user_tenant_id != key_tenant_id:
        await safe_auth_audit(
            db,
            module="auth",
            action="api_key_auth",
            source="api_key",
            operator=user.username or "unknown",
            result="failed",
            tenant_id=key_tenant_id,
            status_code=401,
            detail="tenant_mismatch",
            extra_summary=f"key_id={matched.id}; key_tenant_id={key_tenant_id}; user_tenant_id={user_tenant_id}",
        )
        raise credentials_exception

    # An empty allowlist preserves compatibility with existing unrestricted keys.
    # When configured, only the direct TCP peer address is trusted; forwarded
    # headers are intentionally ignored because they are client-controlled unless
    # a separately configured trusted-proxy layer has normalized the ASGI client.
    try:
        allowed_ips = json.loads(getattr(matched, "allowed_ips", None) or "[]")
        if not isinstance(allowed_ips, list):
            raise ValueError("allowed_ips must be a JSON list")
        allowed_ips = [str(value).strip() for value in allowed_ips if str(value).strip()]
        if allowed_ips:
            client_host = request.client.host if request.client else None
            client_ip = ipaddress.ip_address(client_host) if client_host else None
            if client_ip is None:
                raise ValueError("client address unavailable")
            networks = [ipaddress.ip_network(value, strict=False) for value in allowed_ips]
            if not any(client_ip.version == network.version and client_ip in network for network in networks):
                await safe_auth_audit(
                    db,
                    module="auth",
                    action="api_key_auth",
                    source="api_key",
                    operator=user.username or "unknown",
                    result="failed",
                    tenant_id=key_tenant_id,
                    status_code=401,
                    detail="ip_not_allowed",
                    extra_summary=f"key_id={matched.id}; client_ip={client_ip}",
                )
                raise credentials_exception
    except HTTPException:
        raise
    except (ValueError, TypeError, AttributeError) as exc:
        logger.warning("API Key IP allowlist validation failed for key {}: {}", matched.id, exc)
        await safe_auth_audit(
            db,
            module="auth",
            action="api_key_auth",
            source="api_key",
            operator=user.username or "unknown",
            result="failed",
            tenant_id=key_tenant_id,
            status_code=401,
            detail="invalid_ip_allowlist",
            extra_summary=f"key_id={matched.id}",
        )
        raise credentials_exception

    try:
        scopes = json.loads(getattr(matched, "scopes", None) or "[]")
        if not isinstance(scopes, list) or any(not isinstance(scope, str) for scope in scopes):
            raise ValueError("scopes must be a JSON string list")
        scopes = sorted({scope.strip().lower() for scope in scopes if scope.strip()})
    except (ValueError, TypeError):
        await safe_auth_audit(
            db,
            module="auth",
            action="api_key_auth",
            source="api_key",
            operator=user.username or "unknown",
            result="failed",
            tenant_id=key_tenant_id,
            status_code=401,
            detail="invalid_scopes",
            extra_summary=f"key_id={matched.id}",
        )
        raise credentials_exception

    request.state.auth_method = "api_key"
    request.state.api_key_id = matched.id
    request.state.api_key_scopes = scopes

    # API keys may authenticate only their subject's own tenant. Never rewrite
    # the User ORM tenant from key metadata: doing so would turn a mismatched
    # key record into cross-tenant impersonation.
    # FIX: [2026-07-04] 使用独立 session 更新 API key last_used_at，避免 commit 失败后
    # rollback 使调用方 session 中的 user 对象过期，导致后续属性访问触发异步懒加载
    # 异常 (MissingGreenlet) → HTTP 500。 [全栈工程师]
    try:
        from app.db.session import AsyncSessionLocal as _ASL

        async with _ASL() as _key_db:
            await _key_db.execute(update(UserApiKey).where(UserApiKey.id == matched.id).values(last_used_at=datetime.now(timezone.utc)))
            await _key_db.commit()
    except Exception:
        logger.warning("Failed to update API key last_used_at", exc_info=True)

    return user


async def get_current_active_user(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> User:
    """Return the current user if their account is active, else raise 403."""
    if not current_user.is_active:
        tid = (current_user.tenant_id or "default").strip() or "default"
        await safe_auth_audit(
            db,
            module="auth",
            action="jwt_auth",
            source="bearer",
            operator=current_user.username or "unknown",
            result="failed",
            tenant_id=tid,
            status_code=400,
            detail="inactive_user",
            extra_summary=f"user_id={current_user.id}",
        )
        raise HTTPException(status_code=400, detail="Inactive user")
    return current_user


async def _enforce_api_key_scope(
    request: Request,
    current_user: User,
    db: AsyncSession,
    required_permission: str | None,
) -> None:
    """Apply API-key scope ceilings to both fine-grained and legacy guards.

    Legacy role-only and superuser-only guards do not declare a permission code.
    A restricted key cannot safely be mapped to those guards, so require an
    explicit wildcard. Empty scopes preserve the historical unrestricted mode.
    """
    if getattr(request.state, "auth_method", None) != "api_key":
        return

    scopes = getattr(request.state, "api_key_scopes", [])
    if not scopes or "*" in scopes:
        return

    allowed = required_permission is not None and required_permission in scopes
    if allowed:
        return

    tid = (current_user.tenant_id or "default").strip() or "default"
    required = required_permission or "* (legacy role/superuser guard)"
    await safe_auth_audit(
        db,
        module="auth",
        action="api_key_scope_denied",
        source="api_key",
        operator=current_user.username or "unknown",
        result="failed",
        tenant_id=tid,
        status_code=403,
        detail="scope_denied",
        extra_summary=(f"key_id={getattr(request.state, 'api_key_id', 'unknown')}; required={required}; scopes={','.join(scopes)}"),
    )
    raise HTTPException(
        status_code=403,
        detail="API key scope does not grant this permission",
    )


async def get_current_active_superuser(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> User:
    """Return the current user if they are a superuser, else raise 403."""
    await _enforce_api_key_scope(request, current_user, db, None)
    if not current_user.is_superuser:
        tid = (current_user.tenant_id or "default").strip() or "default"
        r = (current_user.role or "").strip()
        await safe_auth_audit(
            db,
            module="auth",
            action="superuser_required",
            source="rbac",
            operator=current_user.username or "unknown",
            result="failed",
            tenant_id=tid,
            status_code=400,
            detail="not_superuser",
            extra_summary=f"user_id={current_user.id}; role={r}",
        )
        raise HTTPException(status_code=400, detail="The user doesn't have enough privileges")
    return current_user


def require_roles(allowed_roles: list[str]):
    """Dependency factory: require the authenticated user to have one of the given roles."""
    normalized_allowed = [item.lower() for item in allowed_roles]

    async def _checker(
        request: Request,
        current_user: User = Depends(get_current_active_user),
        db: AsyncSession = Depends(get_db),
    ) -> User:
        """Internal helper:  checker."""
        await _enforce_api_key_scope(request, current_user, db, None)
        if current_user.is_superuser:
            return current_user
        role = (current_user.role or "").lower()
        if role not in normalized_allowed:
            logger.debug(
                "require_roles called with {} for path={}, consider migrating to require_permission for fine-grained access control",
                allowed_roles,
                request.url.path,
            )
            if settings.AUDIT_RBAC_ROLE_DENIALS:
                tid = (current_user.tenant_id or "default").strip() or "default"
                roles_csv = ",".join(sorted(set(normalized_allowed)))
                path = (request.url.path or "")[:220]
                await safe_auth_audit(
                    db,
                    module="auth",
                    action="role_required",
                    source="rbac",
                    operator=current_user.username or "unknown",
                    result="failed",
                    tenant_id=tid,
                    status_code=403,
                    detail="role_denied",
                    extra_summary=(f"user_role={role}; allowed_roles={roles_csv}; path={path}"),
                )
            raise HTTPException(status_code=403, detail="Permission denied")
        return current_user

    return _checker


# RBAC权限码检查——require_roles只检查角色名，require_permission检查具体权限码
def require_permission(permission: str):
    """Check that the current user's role has the specified permission code.

    Previously only role names were checked (e.g. "admin"), allowing all
    operators to access any operator-allowed endpoint even if their role's
    permission_codes excluded a specific action. Now the role's
    permission_codes are loaded from the DB and checked.
    """
    from app.models.role import Role
    from app.core.role_permissions import parse_permission_codes

    required = permission.strip().lower()

    async def _checker(
        request: Request,
        current_user: User = Depends(get_current_active_user),
        db: AsyncSession = Depends(get_db),
    ) -> User:
        """Internal helper:  checker."""
        await _enforce_api_key_scope(request, current_user, db, required)

        if current_user.is_superuser:
            return current_user

        role_code = (current_user.role or "").strip()
        tid = (current_user.tenant_id or "default").strip() or "default"

        stmt = select(Role).where(
            Role.code == role_code,
            Role.tenant_id == tid,
        )
        result = await db.execute(stmt)
        role_row = result.scalars().first()

        if role_row is None:
            await safe_auth_audit(
                db,
                module="auth",
                action="permission_required",
                source="rbac",
                operator=current_user.username or "unknown",
                result="failed",
                tenant_id=tid,
                status_code=403,
                detail="role_not_found",
                extra_summary=f"user_role={role_code}; required={required}; path={(request.url.path or '')[:220]}",
            )
            raise HTTPException(status_code=403, detail="Permission denied")

        codes = parse_permission_codes(role_row.permission_codes, role_code)

        if "*" in codes or required in codes:
            return current_user

        await safe_auth_audit(
            db,
            module="auth",
            action="permission_required",
            source="rbac",
            operator=current_user.username or "unknown",
            result="failed",
            tenant_id=tid,
            status_code=403,
            detail="permission_denied",
            extra_summary=f"user_role={role_code}; required={required}; granted={','.join(sorted(codes))}; path={(request.url.path or '')[:220]}",
        )
        raise HTTPException(status_code=403, detail="Permission denied")

    return _checker


async def require_server_edition() -> None:
    """Dependency: raise 403 if the running edition is not the server edition."""
    # ARCHITECTURE: 统一使用 app.core.edition 进行版本判断
    from app.core.edition import is_server_edition as _is_server_edition_fn

    if not _is_server_edition_fn():
        raise HTTPException(status_code=403, detail="This feature requires the server edition")
