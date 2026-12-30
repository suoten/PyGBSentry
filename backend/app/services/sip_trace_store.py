import asyncio
import json
import random
from datetime import datetime, timezone

from sqlalchemy import select  # TECH_DEBT: 直接依赖具体实现，未来改为Protocol接口注入

from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.models.sip_trace_event import SipTraceEvent
from app.models.platform import ParentPlatform
from app.models.asset import Asset


def _should_store() -> bool:
    if not settings.SIP_TRACE_STORE_ENABLED:
        return False
    try:
        rate = settings.SIP_TRACE_STORE_SAMPLE_RATE
    except Exception:
        rate = 1.0
    rate = max(0.0, min(1.0, rate))
    if rate >= 1.0:
        return True
    if rate <= 0.0:
        return False
    return random.random() < rate


async def _resolve_tenant_id(fields: dict) -> str | None:
    """Resolve trace ownership and reject contradictory or unknown entity context."""
    tenant_hint = str(fields.get("tenant_id") or "").strip() or None
    platform_id = str(fields.get("platform_id") or "").strip() or None
    device_id = str(fields.get("device_id") or "").strip() or None

    if not platform_id and not device_id:
        return tenant_hint or "default"

    resolved_tenants: set[str] = set()
    try:
        async with AsyncSessionLocal() as session:
            if platform_id:
                platform = (
                    await session.execute(
                        select(ParentPlatform).where(ParentPlatform.id == platform_id)
                    )
                ).scalars().first()
                if not platform:
                    return None
                resolved_tenants.add(str(platform.tenant_id or "default"))

            if device_id:
                asset = (
                    await session.execute(select(Asset).where(Asset.gb_id == device_id))
                ).scalars().first()
                if not asset:
                    return None
                resolved_tenants.add(str(asset.tenant_id or "default"))
    except Exception:
        return None

    if len(resolved_tenants) != 1:
        return None

    authoritative_tenant = resolved_tenants.pop()
    if tenant_hint and tenant_hint != authoritative_tenant:
        return None
    return authoritative_tenant


async def store_sip_trace_event(payload: dict) -> None:
    if not payload:
        return
    if not _should_store():
        return
    event = str(payload.get("event") or "").strip()
    if not event:
        return
    trace_id = (
        str(
            payload.get("trace_id")
            or payload.get("call_id")
            or payload.get("X-Trace-ID")
            or ""
        ).strip()
        or None
    )
    platform_id = payload.get("platform_id")
    device_id = payload.get("device_id")
    channel_id = payload.get("channel_id")

    tenant_id = await _resolve_tenant_id(payload)
    if tenant_id is None:
        return
    max_len = settings.SIP_TRACE_STORE_MAX_PAYLOAD_LEN
    try:
        payload_str = json.dumps(payload, ensure_ascii=False)
    except Exception:
        payload_str = str(payload)
    payload_str = payload_str[: max(0, max_len)]

    row = SipTraceEvent(
        tenant_id=tenant_id,
        trace_id=trace_id,
        event=event,
        platform_id=(str(platform_id) if platform_id else None),
        device_id=(str(device_id) if device_id else None),
        channel_id=(str(channel_id) if channel_id else None),
        payload=payload_str,
        created_at=datetime.now(timezone.utc),
    )
    async with AsyncSessionLocal() as session:
        session.add(row)
        try:
            await session.commit()
        except Exception:
            await session.rollback()


def schedule_store_sip_trace(payload: dict) -> None:
    if not payload:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    # P0-fix [2026-07-17]: 改用 fire_and_forget，提供 task name + done_callback + GC 保护
    # 原 loop.create_task(store_sip_trace_event(payload)) 无引用无异常回调，
    # 高频 SIP 信令跟踪写入异常会静默丢失，且 task 可能被 GC 中途取消
    from app.core.async_utils import fire_and_forget

    fire_and_forget(
        store_sip_trace_event(payload),
        name=f"sip_trace_store:{payload.get('event', 'unknown')}",
    )
