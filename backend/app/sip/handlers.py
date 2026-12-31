# -------------------------------------------------------------------------
# 🚀 Project: PyGBSentry
# ✍️ Author: suoten
# 📧 Email: suoten@163.com
# 📄 License: MIT
# -------------------------------------------------------------------------

import uuid
from collections import deque
from xml.sax.saxutils import escape as _xml_escape

from app.sip.message import SipMessage
from app.sip.auth import DigestAuth
from app.sip.send import send_sip_bytes, send_sip_message
from app.core.config import settings, sip_host_for_contact, sip_via_host
from app.sip.state_backend import get_sip_state_backend
from app.db.session import AsyncSessionLocal
from app.models.asset import Asset
from app.models.platform import ParentPlatform
from app.models.resource import Resource
from app.models.alarm import Alarm
from app.models.alarm_escalation import AlarmEscalation
from app.models.alarm_link_rule import AlarmLinkRule
import app.sip.commander as sip_commander_module
from app.sip.commander import (
    _make_branch as _sip_make_branch,
    _make_call_id as _sip_make_call_id,
)  # P1-fix [2026-07-17]: 复用 commander 的 64 位随机生成器
from app.sip.catalog import handle_catalog_response
from app.sip.response_handler import handle_invite_response
from app.sip.record_handler import handle_record_info_response
from app.api.v1.endpoints.alarms import alarm_manager
from app.services.notification_service import notification_service
from app.core.plugin_manager import (
    plugin_manager,
    HOOK_ON_DEVICE_REGISTER,
    HOOK_ON_ALARM,
    HOOK_ON_DEVICE_ALARM,
    HOOK_ON_SIP_RECEIVE,
    HOOK_ON_SIP_SEND,
    HOOK_ALARM_RECORD_LINK,
    HOOK_ON_MOBILE_POSITION,
)
from app.models.stream_session import StreamSession
from app.models.device_position import DevicePosition
from app.services.commercial_guard import check_device_quota
from app.core.xml_utils import parse_xml, get_xml_text, local_name
from app.sip.catalog_runtime import patch_device_catalog_runtime, utc_now_iso
from app.models.platform_catalog_resource import PlatformCatalogResource
from app.models.platform_runtime import PlatformRuntime
from app.sip.trace_events import should_warn_unknown_event_once
from app.services.sip_trace_store import schedule_store_sip_trace
from sqlalchemy import select, update, func
from sqlalchemy.exc import IntegrityError as _SqlaIntegrityError
from loguru import logger  # 统一使用 loguru 替代 logging
import datetime
import asyncio
import json
from email.utils import format_datetime
import re
import hashlib
import hmac
import time
import secrets

# P4 魔法数字→命名常量
_SIP_DEFAULT_PORT = 5060
_SIP_DEFAULT_EXPIRES = 3600
_SIP_MAX_FORWARDS_DEFAULT = 70
_SIP_REGISTER_GRACE_FACTOR = 1.2
_SIP_MAX_GRACE_SECONDS = 300
_SIP_T1_SECONDS = 1.0
_SIP_SUBSCRIBE_DEFAULT_EXPIRES = 3600
_SIP_CATALOG_SN_MAX = 9999

_DIGEST_NONCE_TTL_SECONDS = settings.SIP_DIGEST_NONCE_TTL_SECONDS

_background_tasks: set[asyncio.Task] = set()

# FIX: [2026-07-16] 未知平台 INVITE 日志限速 — SIP 端口暴露公网时，
# 互联网扫描流量会产生大量 "INVITE from unknown platform" 警告（每秒数条），
# 刷屏并掩盖真实问题。60 秒内仅输出一次汇总日志。
_UNKNOWN_INVITE_LOG_COOLDOWN_SECONDS = 60.0
_unknown_invite_log_last_ts: float = 0.0
_unknown_invite_log_count: int = 0

# FIX [2026-07-17 P1-B1]: 跟踪入站 Keepalive 的 SN（每设备），
# 用于检测 SN 回退（重放攻击/设备重启/SN 回绕），仅告警不拒绝以保持兼容性。
# P0-fix [2026-07-17]: 添加上限和清理机制，防止大规模设备接入时内存无限增长
_keepalive_last_sn: dict[str, int] = {}
_KEEPALIVE_LAST_SN_MAX = settings.SIP_KEEPALIVE_SN_CACHE_MAX

# FIX [2026-07-22 P2]: 每设备最近 SN 滑动窗口，用于区分"真重放"（精确重复 SN）与
# "厂商 SN 怪癖"（部分平台如 EasyGBS 多线程各自维护 SN 计数，同一设备的心跳 SN
# 来自多条交织序列，导致 last-SN 单调性检查每几分钟误报一次 WARNING）。
# 仅精确重复才判重放（WARNING），SN 回退降级为 INFO 保留诊断价值。
_keepalive_recent_sn: dict[str, deque] = {}
_KEEPALIVE_RECENT_SN_WINDOW = 32

# FIX [2026-07-22 P0]: 设备最后已知传输地址缓存（从 Keepalive 源地址获取）。
# 用于同步通道 API 的最终兜底：当 Asset.ip_addr 和 ParentPlatform.server_ip 都为空时，
# 从 Keepalive 的源地址获取设备地址。
# 注意：Keepalive 源地址是 UDP 数据包的源 IP:port，经过 NAT 后是设备的公网地址。
_device_last_seen_addr: dict[str, tuple[str, int, str]] = {}
_DEVICE_LAST_SEEN_ADDR_MAX = 10000


def _record_keepalive_sn(gb_id: str, sn: int) -> None:
    """记录设备 keepalive SN（最大值 + 最近 SN 滑动窗口），超限时按 FIFO 清理最旧条目。"""
    if not gb_id:
        return
    _keepalive_last_sn[gb_id] = sn
    _recent = _keepalive_recent_sn.get(gb_id)
    if _recent is None:
        _recent = deque(maxlen=_KEEPALIVE_RECENT_SN_WINDOW)
        _keepalive_recent_sn[gb_id] = _recent
    _recent.append(sn)
    if len(_keepalive_last_sn) > _KEEPALIVE_LAST_SN_MAX:
        # 清理最旧的一半（dict 按插入顺序，Python 3.7+ 保证）
        _keys_to_drop = list(_keepalive_last_sn.keys())[: len(_keepalive_last_sn) // 4]
        for _k in _keys_to_drop:
            _keepalive_last_sn.pop(_k, None)
            _keepalive_recent_sn.pop(_k, None)
        logger.info(f"[keepalive_sn] pruned {len(_keys_to_drop)} stale entries, size={len(_keepalive_last_sn)}")


def get_device_last_seen_addr(gb_id: str) -> tuple[str, int, str] | None:
    """获取设备最后已知的传输地址（从 Keepalive 源地址缓存）。

    用于同步通道 API 的最终兜底：当 Asset.ip_addr 和 ParentPlatform.server_ip
    都为空时，从 Keepalive 的源地址获取设备地址。

    Returns:
        (ip, port, proto) 或 None
    """
    return _device_last_seen_addr.get(gb_id)


# 信令路由循环防护 — 重复请求检测缓存
# FIX-LEAK: 添加 asyncio.Lock 保护并发读写，防止数据竞争
# FIX-LEAK: TTL/MAX_SIZE 通过 settings 可配置，定期清理防止内存泄漏
_SEEN_REQUESTS: dict[str, float] = {}  # key: "Call-ID~CSeq" -> timestamp
_SEEN_REQUESTS_MAX = settings.SIP_SEEN_REQUESTS_MAX_SIZE
_SEEN_REQUESTS_TTL = settings.SIP_SEEN_REQUESTS_TTL_SECONDS
_seen_requests_lock = asyncio.Lock()


async def check_and_record_seen_request(dedup_key: str, method: str) -> bool:
    """检查请求是否重复，非重复则记录并返回 False，重复返回 True。

    INVITE 和 REGISTER 请求不参与去重（RFC 3261 §17.2.1/§17.2.2 要求事务层处理重传）。
    所有字典操作在 _seen_requests_lock 保护下完成，消除竞态条件。
    """
    if not dedup_key or method in ("INVITE", "REGISTER"):
        # INVITE and REGISTER retransmissions must reach the SIP transaction
        # layer. Do not retain keys that are deliberately exempt from dedupe:
        # changing CSeq values would otherwise grow this cache without benefit.
        return False
    now = time.time()
    async with _seen_requests_lock:
        if dedup_key in _SEEN_REQUESTS:
            seen_time = _SEEN_REQUESTS[dedup_key]
            if now - seen_time < _SEEN_REQUESTS_TTL:
                return True
        _SEEN_REQUESTS[dedup_key] = now
        # 尺寸触发清理
        if len(_SEEN_REQUESTS) > _SEEN_REQUESTS_MAX:
            expired_keys = [k for k, v in _SEEN_REQUESTS.items() if now - v > _SEEN_REQUESTS_TTL]
            for k in expired_keys:
                _SEEN_REQUESTS.pop(k, None)
    return False


async def cleanup_seen_requests() -> int:
    """定期清理过期的请求去重条目，返回清理数量。

    在 server._prune_loop() 中周期性调用，防止字典无限增长。
    """
    now = time.time()
    async with _seen_requests_lock:
        expired_keys = [k for k, v in _SEEN_REQUESTS.items() if now - v > _SEEN_REQUESTS_TTL]
        for k in expired_keys:
            _SEEN_REQUESTS.pop(k, None)
    return len(expired_keys)


# S-04: per-gb_id 清理锁 — 防止 device_watchdog 和 server._check_device_offline
# 并发调用 _cleanup_device_resources 导致 double-free 和竞态
# FIX-LEAK: 添加锁回收机制，设备清理完成后释放锁，防止字典无限增长
_cleanup_locks: dict[str, asyncio.Lock] = {}
_cleanup_locks_guard = asyncio.Lock()


async def _get_cleanup_lock(gb_id: str) -> asyncio.Lock:
    async with _cleanup_locks_guard:
        lock = _cleanup_locks.get(gb_id)
        if lock is None:
            lock = asyncio.Lock()
            _cleanup_locks[gb_id] = lock
        return lock


async def _release_cleanup_lock(gb_id: str, lock: asyncio.Lock) -> None:
    """设备清理完成后释放锁，防止 _cleanup_locks 字典无限增长。

    仅当当前锁未被持有时才移除（lock.locked() == False），
    避免移除正在被其他协程等待的锁。
    """
    async with _cleanup_locks_guard:
        existing = _cleanup_locks.get(gb_id)
        # 仅移除同一个锁对象且未被持有的锁
        if existing is lock and not lock.locked():
            _cleanup_locks.pop(gb_id, None)


async def cleanup_stale_cleanup_locks() -> int:
    """定期回收未被持有的清理锁，防止 _cleanup_locks 内存泄漏。

    在 server._prune_loop() 中周期性调用。
    """
    async with _cleanup_locks_guard:
        stale = [gb_id for gb_id, lock in _cleanup_locks.items() if not lock.locked()]
        for gb_id in stale:
            _cleanup_locks.pop(gb_id, None)
    return len(stale)


def _bg_create_task(coro, *, name: str | None = None):
    # P1-fix [2026-07-17]: 支持 name 参数，便于 asyncio 调试和日志追踪
    if name:
        task = asyncio.create_task(coro, name=name)
    else:
        task = asyncio.create_task(coro)
    _background_tasks.add(task)

    def _on_done(t: asyncio.Task) -> None:
        _background_tasks.discard(t)
        if t.cancelled():
            return
        exc = t.exception()
        if exc:
            logger.error(f"background task raised exception: {exc!r}", exc_info=exc)

    task.add_done_callback(_on_done)
    return task


async def _cleanup_device_resources(gb_id: str) -> None:
    # S-04: per-gb_id 锁防止并发清理竞态（device_watchdog + server._check_device_offline 可能同时触发）
    _cleanup_lock = await _get_cleanup_lock(gb_id)
    try:
        async with _cleanup_lock:
            await _cleanup_device_resources_inner(gb_id)
    finally:
        # FIX-LEAK: 清理完成后释放锁，防止 _cleanup_locks 字典无限增长。
        # 仅当锁未被持有（无等待者）时才移除，避免移除正在排队的锁导致竞争。
        await _release_cleanup_lock(gb_id, _cleanup_lock)


async def _cleanup_device_resources_inner(gb_id: str) -> None:
    # REGISTER expires=0 should clean up subscriptions, stream sessions, and SSRC
    try:
        from app.sip.subscribe_manager import subscribe_manager

        await subscribe_manager.remove_all_for_device(gb_id)
    except Exception as e:
        logger.warning(f"Failed to remove subscriptions for deregistered device {gb_id}: {e}")
    # S-09 防止double-free — release_stream_session已删除DB记录，
    # 第二段只处理release_stream_session未能成功清理的会话
    _released_session_ids: set = set()
    try:
        async with AsyncSessionLocal() as session:
            from app.models.stream_session import StreamSession
            from app.models.asset import Asset
            from app.services.stream_session_service import release_stream_session

            # S-01 每个session使用独立DB会话，避免commit后ORM对象detached导致后续会话跳过清理
            result = await session.execute(select(StreamSession).join(Asset, StreamSession.asset_id == Asset.id).where(Asset.gb_id == gb_id))
            sessions = result.scalars().all()
            session_ids = [str(ss.id) for ss in sessions]
        for sid in session_ids:
            try:
                async with AsyncSessionLocal() as inner_session:
                    ss_result = await inner_session.execute(select(StreamSession).where(StreamSession.id == sid))
                    ss = ss_result.scalars().first()
                    if ss:
                        await release_stream_session(inner_session, ss, wait_bye_response=False, reason="device_deregistered")
                        await inner_session.commit()
                        _released_session_ids.add(sid)
            except Exception as e:
                logger.warning(f"Failed to release stream session {sid} for deregistered device {gb_id}: {e}")
    except Exception as e:
        logger.warning(f"Failed to cleanup stream sessions for deregistered device {gb_id}: {e}")
    # GB28181协议 — 设备离线后清理活跃StreamSession
    # S-09 只删除release_stream_session未能成功清理的会话，避免double-free
    # W-05 使用同一个session上下文避免两段清理间竞态窗口
    try:
        async with AsyncSessionLocal() as session:
            from app.models.stream_session import StreamSession
            from app.models.asset import Asset

            asset_result = await session.execute(select(Asset).where(Asset.gb_id == gb_id))
            asset = asset_result.scalars().first()
            if asset:
                sessions_result = await session.execute(select(StreamSession).where(StreamSession.asset_id == asset.id))
                for ss in sessions_result.scalars().all():
                    if str(ss.id) not in _released_session_ids:
                        await session.delete(ss)
                await session.commit()
    except Exception as e:
        logger.warning(f"Failed to cleanup StreamSession for offline device {gb_id}: {e}")
    # W-04 设备注销时清理DialogManager中关联的Dialog条目
    try:
        from app.sip.dialog_manager import dialog_manager

        await dialog_manager.terminate_dialogs_by_device(gb_id)
    except Exception as e:
        logger.warning(f"Failed to cleanup dialogs for device {gb_id}: {e}")


def _issue_digest_nonce() -> str:
    return DigestAuth.generate_nonce()


async def _validate_digest_replay(auth_params: dict, fallback_user: str) -> tuple[bool, str]:
    """
    Validate SIP Digest nonce and replay protection.

    SIP_AUTH_RELAXED relaxes only the nonce-count replay decision. Nonce
    structure, timestamp bounds, HMAC signature, nc syntax and backend errors
    remain fail-closed. SIP_AUTH_ALLOW_STALE_NONCE is a separate high-risk
    compatibility switch and is disabled by default.
    """
    relaxed_nc = bool(getattr(settings, "SIP_AUTH_RELAXED", False))
    allow_stale_nonce = bool(getattr(settings, "SIP_AUTH_ALLOW_STALE_NONCE", False))
    nonce = str(auth_params.get("nonce") or "")
    nc = str(auth_params.get("nc") or "00000001")
    user = str(auth_params.get("username") or fallback_user or "")

    # 1. Strict nonce structure: timestamp:16-hex-random:64-hex-HMAC.
    parts = nonce.split(":")
    if len(parts) != 3:
        return False, "invalid nonce format"
    ts_str, rnd, sig = parts
    if not ts_str or any(ch not in "0123456789" for ch in ts_str) or len(rnd) != 16 or any(ch not in "0123456789abcdefABCDEF" for ch in rnd):
        return False, "invalid nonce format"
    if len(sig) != 64 or any(ch not in "0123456789abcdefABCDEF" for ch in sig):
        return False, "invalid nonce signature format"
    try:
        ts = int(ts_str)
    except ValueError:
        return False, "invalid nonce timestamp"
    if ts <= 0:
        return False, "invalid nonce timestamp"

    # 2. Timestamp bounds are always checked; stale nonce relaxation is separate.
    current_ts = int(time.time())
    if ts > current_ts + 30:
        return False, "nonce timestamp is in the future"
    nonce_age = current_ts - ts
    if nonce_age > _DIGEST_NONCE_TTL_SECONDS:
        if not allow_stale_nonce:
            return False, "stale nonce"
        logger.error(
            "[DigestAuth] HIGH RISK: stale nonce accepted because SIP_AUTH_ALLOW_STALE_NONCE=true (age={}s)",
            nonce_age,
        )

    # 3. HMAC signature is mandatory in every mode.
    secret = str(getattr(settings, "SIP_NONCE_SECRET", "") or "").encode("utf-8", errors="ignore")
    if not secret:
        secret = str(getattr(settings, "SECRET_KEY", "") or "").encode("utf-8", errors="ignore")
    if not secret:
        logger.error("[DigestAuth] no secret configured for nonce HMAC verification")
        return False, "nonce signature secret is not configured"
    msg = f"{ts}:{rnd}".encode("utf-8")
    expected_sig = hmac.new(secret, msg, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig.lower(), expected_sig):
        logger.warning("[DigestAuth] nonce HMAC mismatch (possible replay attack)")
        return False, "nonce signature mismatch"

    # 4. nc syntax is always strict; only a confirmed replay may be relaxed.
    if len(nc) != 8 or any(ch not in "0123456789abcdefABCDEF" for ch in nc):
        return False, "invalid nc format"
    nc_val = int(nc, 16)
    try:
        backend = get_sip_state_backend()
        nc_valid = await backend.check_nonce_nc(user, nonce, nc_val)
        if not nc_valid:
            if relaxed_nc:
                logger.warning("[DigestAuth] nc replay accepted because SIP_AUTH_RELAXED=true: {}", nc_val)
                return True, ""
            return False, "replay_detected"
    except Exception as exc:
        logger.error("[DigestAuth] replay check backend failure (fail-closed): {}", exc)
        return False, "replay_check_backend_unavailable"

    return True, ""


async def send_response(transport, proto: str, addr: tuple, response: SipMessage) -> bool:
    if transport is None or getattr(transport, "is_closing", lambda: False)():
        return False
    _bg_create_task(plugin_manager.emit(HOOK_ON_SIP_SEND, response, addr, proto))
    try:
        from app.sip.server import sip_server
        from app.sip.transactions import tx_key_from_response, server_tx_manager

        await sip_server.cache_response(response)
        key = tx_key_from_response(response)
        await server_tx_manager.update_state(key, response)
    except Exception as e:
        logger.warning(f"Failed to cache SIP response or update transaction state: {e}")
    data = response.to_bytes()
    # for critical 2xx responses over TCP, use await_drain to ensure delivery
    _is_critical = bool(response.status_code and 200 <= response.status_code < 300)
    if proto == "UDP":
        dest_addr = addr
        via = response.get_header("Via")
        if via:
            via_parts = via.split(";")
            has_rport = False
            rport_val = None
            for p in via_parts:
                p = p.strip().lower()
                if p.startswith("rport="):
                    has_rport = True
                    rport_val = p.split("=")[1]

            if has_rport and rport_val:
                try:
                    dest_addr = (addr[0], int(rport_val))
                except ValueError:
                    logger.warning("ValueError occurred")
            elif not has_rport:
                # No rport, RFC 3261 Section 18.2.2: send to Via sent-by port
                sent_by = via_parts[0].split()[1] if len(via_parts[0].split()) > 1 else ""
                if ":" in sent_by:
                    try:
                        dest_port = int(sent_by.split(":")[1])
                        dest_addr = (addr[0], dest_port)
                    except ValueError:
                        logger.warning("ValueError occurred")
                else:
                    dest_addr = (addr[0], 5060)
        await send_sip_bytes(proto, transport, dest_addr, data)
    elif proto == "TCP":
        await send_sip_bytes(proto, transport, addr, data, await_drain=_is_critical)
    else:
        return False
    return True


async def _schedule_device_catalog_retry(device_id: str, transport_info: tuple) -> None:
    commander = getattr(sip_commander_module, "sip_commander", None)
    if not commander:
        logger.warning(f"[CATALOG_SYNC] commander not available, aborting for device {device_id}")
        return
    # FIX [2026-07-22 P0]: 按 GB28181 通道同步排查清单要求，应用层重试 3 次。
    # FIX [2026-07-29 P0]: 优化重试间隔为 [2, 3, 5] = 10 秒（共 4 次查询机会），
    # 适应后端可能因外部进程管理器重启导致的短生命周期场景。
    # UDP 传输易丢 Catalog Query/Response 包，递增间隔可在丢包后快速重发。
    retry_delays = [2, 3, 5]

    # FIX [2026-08-11 P1]: 每次重试前从 _device_last_seen_addr 获取设备最新地址，
    # 解决 NAT 环境下设备 IP:Port 变更后 catalog query 发送到旧地址的问题。
    # Keepalive 的源地址是 NAT 映射后的公网地址，比 REGISTER 时的地址更可靠。
    def _get_latest_transport_info(original: tuple) -> tuple:
        _latest = _device_last_seen_addr.get(device_id)
        if _latest and len(_latest) >= 3:
            return ((_latest[0], _latest[1]), _latest[2], original[2])
        return original

    # FIX [2026-07-22 P0]: 添加无条件 INFO 日志（不依赖 SIP_DEBUG_TRACE_ENABLED）
    _addr_info = transport_info[0] if transport_info else ("?", "?")
    logger.info(f"[CATALOG_SYNC] Starting catalog sync for device {device_id} addr={_addr_info}")
    await patch_device_catalog_runtime(
        device_id,
        {
            "catalog.last_query_at": utc_now_iso(),
            "catalog.retry_attempts": 1,
            "catalog.retry_plan_seconds": ",".join(str(x) for x in retry_delays),
            "catalog.last_error": "",
            "catalog.sync_state": "query_sent",
            "catalog.progress": 10,
        },
    )
    _sip_debug_log("device_catalog_retry_initial", None, {"device_id": device_id, "attempt": 1, "delay_seconds": 0})
    try:
        await commander.send_catalog_query(device_id, _get_latest_transport_info(transport_info))
    except Exception as e:
        # FIX: [2026-07-10] 生产环境必须有 ERROR 日志（_sip_debug_log 被门控默认不输出） [全栈工程师]
        logger.error(
            f"[CATALOG_SYNC] Catalog query failed for device {device_id} (attempt 1): {e}",
            exc_info=True,
        )
        await patch_device_catalog_runtime(
            device_id,
            {"catalog.last_error": f"initial_query_failed: {e}", "catalog.sync_state": "query_failed"},
        )
        _sip_debug_log("device_catalog_retry_failed", None, {"device_id": device_id, "attempt": 1, "error": str(e)})
        return

    for idx, delay in enumerate(retry_delays, start=2):
        await asyncio.sleep(delay)
        runtime = await patch_device_catalog_runtime(device_id, {"catalog.retry_last_check_at": utc_now_iso()})
        # 已收到目录响应则终止重试
        if runtime.get("catalog.last_response_at"):
            await patch_device_catalog_runtime(device_id, {"catalog.sync_state": "synced"})
            logger.info(f"[CATALOG_SYNC] Catalog response received for device {device_id} at attempt {idx}, stopping retry")
            _sip_debug_log("device_catalog_retry_stopped", None, {"device_id": device_id, "attempt": idx, "reason": "response_received"})
            return
        progress = 20 + idx * 15  # idx=2..4 => 50/80/110 -> will clamp in UI
        progress = max(0, min(90, int(progress)))
        await patch_device_catalog_runtime(
            device_id,
            {
                "catalog.retry_attempts": idx,
                "catalog.last_query_at": utc_now_iso(),
                "catalog.progress": progress,
            },
        )
        _sip_debug_log("device_catalog_retry_attempt", None, {"device_id": device_id, "attempt": idx, "delay_seconds": delay})
        try:
            await commander.send_catalog_query(device_id, _get_latest_transport_info(transport_info))
        except Exception as e:
            # FIX: [2026-07-10] 重试失败也必须有 ERROR 日志 [全栈工程师]
            logger.error(
                f"[CATALOG_SYNC] Catalog retry failed for device {device_id} (attempt {idx}): {e}",
                exc_info=True,
            )
            await patch_device_catalog_runtime(
                device_id,
                {
                    "catalog.last_error": f"retry_{idx}_failed: {e}",
                    "catalog.sync_state": "query_failed",
                    "catalog.progress": 100,
                },
            )
            _sip_debug_log("device_catalog_retry_failed", None, {"device_id": device_id, "attempt": idx, "error": str(e)})
            return

    runtime = await patch_device_catalog_runtime(device_id, {"catalog.retry_finished_at": utc_now_iso()})
    if runtime.get("catalog.last_response_at"):
        await patch_device_catalog_runtime(device_id, {"catalog.sync_state": "synced"})
        logger.info(f"[CATALOG_SYNC] Catalog sync completed for device {device_id} (attempts={runtime.get('catalog.retry_attempts', 0)})")
        _sip_debug_log("device_catalog_retry_success", None, {"device_id": device_id, "attempts": runtime.get("catalog.retry_attempts", 0)})
    else:
        # FIX: [2026-07-10] 最终超时需 WARNING（所有重试后仍无响应） [全栈工程师]
        logger.warning(f"[CATALOG_SYNC] Catalog response timeout for device {device_id} after {runtime.get('catalog.retry_attempts', 0)} attempts")
        await patch_device_catalog_runtime(
            device_id,
            {"catalog.last_error": "catalog_response_timeout", "catalog.sync_state": "query_timeout", "catalog.progress": 100},
        )
        _sip_debug_log("device_catalog_retry_timeout", None, {"device_id": device_id, "attempts": runtime.get("catalog.retry_attempts", 0)})


def create_response(request: SipMessage, status_code: int, reason: str = None, received_addr: tuple = None) -> SipMessage:
    resp = SipMessage()
    resp.version = "SIP/2.0"
    resp.status_code = status_code

    if reason:
        resp.reason_phrase = reason
    else:
        reasons = {200: "OK", 401: "Unauthorized", 400: "Bad Request"}
        resp.reason_phrase = reasons.get(status_code, "Unknown")

    via_list = request.get_headers("Via")
    for i, via_val in enumerate(via_list):
        if i == 0 and received_addr:
            via_parts = via_val.split(";")
            new_via = []
            rport_added = False
            for part in via_parts:
                p_strip = part.strip().lower()
                if p_strip == "rport" or p_strip.startswith("rport="):
                    new_via.append(f"rport={received_addr[1]}")
                    rport_added = True
                elif p_strip.startswith("received="):
                    pass
                else:
                    new_via.append(part)
            new_via.append(f"received={received_addr[0]}")
            if not rport_added and "rport" in via_val.lower():
                new_via.append(f"rport={received_addr[1]}")
            resp.headers.add("Via", ";".join(new_via))
        else:
            resp.headers.add("Via", via_val)
    if not via_list:
        val = request.get_header("Via")
        if val:
            resp.headers["Via"] = val

    for h in ["From", "To", "Call-ID", "CSeq"]:
        val = request.get_header(h)
        if val:
            resp.headers[h] = val

    to_val = resp.headers.get("To") or resp.headers.get("t")
    if to_val and not re.search(r";\s*tag=", to_val, re.IGNORECASE):
        # FIX [2026-07-19 P1-A5]: RFC 3261 §19.3 要求 To tag 必须随机生成（不可预测），
        # §13.3.1 要求 UAS 对重传请求重发相同的 2xx 响应（含相同 To tag）。
        # 这两个要求看似矛盾，实则可通过 HMAC-SHA256 解决：
        #   tag = HMAC(SECRET_KEY, Call-ID | From-tag | CSeq)[:16]
        # - 同一请求重传 → 相同输入 → 相同 tag（满足 §13.3.1 重传稳定性）
        # - 不同请求 → 不同 Call-ID/From-tag → 不同 tag（满足 §19.3 全局唯一性）
        # - 攻击者不知道 SECRET_KEY → 无法预测 tag（满足 §19.3 不可预测性）
        # - HMAC-SHA256 截断到 64 位（16 hex chars）→ 与 From tag 强度一致
        call_id = request.get_header("Call-ID") or ""
        from_val = request.get_header("From") or ""
        from_tag = ""
        _ftag_match = re.search(r";\s*tag=([^;]+)", from_val, re.IGNORECASE)
        if _ftag_match:
            from_tag = _ftag_match.group(1)
        cseq_val = request.get_header("CSeq") or ""
        method = (cseq_val.split()[-1] if cseq_val else "").strip()
        _tag_input = f"{call_id}|{from_tag}|{cseq_val}|{method}".encode("utf-8")
        _secret = (settings.SECRET_KEY or "default-sip-tag-secret").encode("utf-8")
        tag = hmac.new(_secret, _tag_input, hashlib.sha256).hexdigest()[:16]
        resp.headers["To"] = f"{to_val};tag={tag}"

    resp.headers["User-Agent"] = settings.PROJECT_NAME
    resp.headers["Server"] = settings.PROJECT_NAME
    resp.headers["Date"] = format_datetime(datetime.datetime.now(datetime.timezone.utc), usegmt=True)
    _attach_trace_header(resp, request.get_header("Call-ID") or "")
    return resp


def _rewrite_register_contact(contact_value: str, received_addr: tuple, fallback_user: str, expires: int | None = None) -> str:
    if not received_addr:
        return contact_value
    raw = (contact_value or "").strip()
    if not raw:
        user = (fallback_user or "").strip() or "unknown"
        base = f"<sip:{user}@{received_addr[0]}:{received_addr[1]}>"
        # W-13 RFC 3261 §10.2.8 REGISTER 200 OK的Contact头应包含expires参数
        if expires is not None:
            base = base.rstrip(">") + f";expires={expires}>"
        return base

    # 兼容下级平台Contact头不带尖括号的情况
    if raw.startswith("sip:"):
        raw = f"<{raw}>"
    m = re.search(r"(<\s*sip:[^@>]+@)([^:;>\s]+)(?::(\d+))?", raw, re.IGNORECASE)
    if not m:
        return raw
    prefix = m.group(1) or ""
    suffix_start = m.end(0)
    suffix = raw[suffix_start:]
    result = f"{prefix}{received_addr[0]}:{received_addr[1]}{suffix}"
    # W-13 RFC 3261 §10.2.8 REGISTER 200 OK的Contact头应包含expires参数
    if expires is not None and ";expires=" not in result.lower():
        result = result.rstrip(">") + f";expires={expires}>"
    return result


def _sip_date_gmt(dt: datetime.datetime | None = None) -> str:
    now = dt or datetime.datetime.now(datetime.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)
    else:
        now = now.astimezone(datetime.timezone.utc)
    return format_datetime(now, usegmt=True)


def _sip_debug_enabled() -> bool:
    return settings.SIP_DEBUG_TRACE_ENABLED


from app.sip.sip_trace import sip_trace_should_log as _sip_trace_should_log


# ---------------------------------------------------------------------------
# 设备认证失败锁定机制（对齐 hard constraint：锁定期满自动解锁就地清零失败计数，
# 禁止"下次失败即重锁"缺陷）
# ---------------------------------------------------------------------------
async def _record_known_device_auth_failure(gb_id: str, known_identity: bool) -> None:
    """Count rejected Digest attempts only for identities backed by the database."""
    if known_identity:
        await _record_auth_failure(gb_id)


async def _record_auth_failure(gb_id: str) -> None:
    """Record a known device digest failure in the configured shared SIP state backend."""
    if not gb_id:
        return
    try:
        await get_sip_state_backend().record_device_auth_failure(gb_id)
    except Exception as e:
        logger.warning(f"Failed to record device auth failure for {gb_id}: {e}")


async def _record_register_ip_auth_failure(real_ip: str, session, message) -> None:
    """Apply the shared REGISTER source-IP failure counter and blacklist policy."""
    try:
        backend = get_sip_state_backend()
        fail_count = await backend.record_auth_failure(real_ip)
    except Exception as auth_err:
        # Fail safe: a broken counter backend must not silently bypass IP protection.
        logger.warning(f"Auth failure count backend error for IP {real_ip}, assuming high count for safety: {auth_err}")
        fail_count = 999

    if fail_count >= 5:
        _log_with_trace("warning", f"IP {real_ip} auth failed {fail_count} times in 5 minutes, auto-blacklisting.", message)
        from app.models.ip_blacklist import IpBlacklist

        exist_bl = await session.scalar(select(IpBlacklist).where(IpBlacklist.ip == real_ip))
        if not exist_bl:
            session.add(IpBlacklist(ip=real_ip, reason="Auto-blocked: 5+ auth failures within 5 minutes"))
            await session.commit()
            from app.sip.server import sip_server

            if hasattr(sip_server, "reload_ip_blacklist"):
                _bg_create_task(sip_server.reload_ip_blacklist())
        try:
            await get_sip_state_backend().clear_auth_failure(real_ip)
        except Exception as e:
            logger.warning(f"Failed to clear auth failure count: {e}")


async def _check_device_auth_locked(gb_id: str) -> bool:
    """Check the configured state backend for an active device digest lock."""
    if not gb_id:
        return False
    try:
        return await get_sip_state_backend().is_device_auth_locked(gb_id)
    except Exception as e:
        logger.error(f"Device auth lock check failed closed for {gb_id}: {e}")
        return True


async def _clear_auth_failures(gb_id: str) -> None:
    """Clear a device's digest failure window after successful authentication."""
    if not gb_id:
        return
    try:
        await get_sip_state_backend().clear_device_auth_failures(gb_id)
    except Exception as e:
        logger.warning(f"Failed to clear device auth failures for {gb_id}: {e}")


def _mask_sensitive_value(value: str) -> str:
    if not value:
        return value
    if len(value) <= 6:
        return "*" * len(value)
    return f"{value[:3]}***{value[-3:]}"


def _sanitize_sip_header_value(name: str, value: str) -> str:
    key = (name or "").lower()
    if key in {"authorization", "www-authenticate"}:
        masked = value
        # Mask common digest sensitive fields.
        for field in ["nonce", "response", "cnonce", "opaque"]:
            masked = re.sub(
                rf'({field}=")([^"]*)(")',
                lambda m: f"{m.group(1)}{_mask_sensitive_value(m.group(2))}{m.group(3)}",
                masked,
                flags=re.IGNORECASE,
            )
        return masked
    return value


def _sanitize_preview_text(text: str) -> str:
    preview = (text or "")[:200].replace("\r", " ").replace("\n", " ")
    # Best-effort mask for password-like XML fields in body preview.
    preview = re.sub(
        r"(<Password>)(.*?)(</Password>)",
        lambda m: f"{m.group(1)}{_mask_sensitive_value(m.group(2))}{m.group(3)}",
        preview,
        flags=re.IGNORECASE,
    )
    return preview


def _sanitize_trace_id(value: str) -> str:
    """Keep untrusted SIP identifiers safe and bounded for log output."""
    return re.sub(r"[\x00-\x1f\x7f]+", "_", value or "").strip()[:128]


def _format_auth_failure_diag(
    auth_params: dict,
    *,
    sip_domain: str,
    sip_realm: str,
    sip_id: str,
    auth_relaxed: object,
    default_password: str,
    challenge_realm: str,
    algorithm: str,
    entity_body_len: int,
    expected_match: bool,
    expected_match_server_realm: bool,
) -> str:
    """Format useful REGISTER failure diagnostics without logging credentials or digests."""

    def safe(value: object) -> str:
        if value is None:
            return ""
        return re.sub(r"[\x00-\x1f\x7f]+", "_", str(value))[:128]

    return (
        f"auth.username={safe(auth_params.get('username'))!r}, "
        f"auth.realm={safe(auth_params.get('realm'))!r}, "
        f"auth.uri={safe(auth_params.get('uri'))!r}, "
        f"auth.algorithm={safe(auth_params.get('algorithm'))!r}, "
        f"auth.qop={safe(auth_params.get('qop'))!r}, "
        f"auth.nc={safe(auth_params.get('nc'))!r}, "
        f"auth.cnonce_present={bool(auth_params.get('cnonce'))!r}, "
        f"auth.nonce_present={bool(auth_params.get('nonce'))!r}, "
        f"auth.response_present={bool(auth_params.get('response'))!r}, "
        f"server.SIP_DOMAIN={safe(sip_domain)!r}, "
        f"server.SIP_REALM={safe(sip_realm)!r}, "
        f"server.SIP_ID={safe(sip_id)!r}, "
        f"server.SIP_AUTH_RELAXED={safe(auth_relaxed)!r}, "
        f"server.SIP_DEFAULT_PASSWORD_configured={bool(default_password)!r}, "
        f"server.SIP_DEFAULT_PASSWORD_len={len(default_password or '')}, "
        f"server.realm_used_in_challenge={safe(challenge_realm)!r}, "
        f"server.algorithm_selected={safe(algorithm)!r}, "
        f"server.entity_body_len={max(0, int(entity_body_len))}, "
        f"server.expected_resp_match_default_pwd={bool(expected_match)!r}, "
        f"server.expected_resp_match_default_pwd_using_server_realm={bool(expected_match_server_realm)!r}"
    )


def _sip_trace_id(message: SipMessage | None) -> str:
    if message is None:
        return ""
    call_id = (message.get_header("Call-ID") or "").strip()
    if call_id:
        return _sanitize_trace_id(call_id)
    cseq = (message.get_header("CSeq") or "").strip()
    frm = (message.get_header("From") or "").strip()
    method = (message.method or "").strip()
    return _sanitize_trace_id(f"{method}|{cseq}|{frm}")


def _log_with_trace(level: str, msg: str, message: SipMessage | None = None) -> None:
    trace_id = _sip_trace_id(message)
    final = f"[trace_id={trace_id}] {msg}" if trace_id else msg
    if level == "warning":
        logger.warning(final)
    elif level == "error":
        logger.error(final)
    else:
        logger.info(final)


def _attach_trace_header(message: SipMessage, trace_id: str | None) -> str:
    """返回 trace_id 用于日志关联。

    FIX: [2026-07-21 P0] 不再向 SIP 消息添加 X-Trace-ID 头域。
    实测发现 EasyGBS 等非标准 SIP 客户端对非标准头域（X- 开头）敏感，会返回 400 Bad Request。
    """
    return (trace_id or "").strip()


async def _patch_platform_runtime(platform: ParentPlatform, patch: dict) -> None:
    if not platform or not patch:
        return
    tenant_id = platform.tenant_id or "default"
    async with AsyncSessionLocal() as session:
        stmt = select(PlatformRuntime).where(
            PlatformRuntime.platform_id == platform.id,
            PlatformRuntime.tenant_id == tenant_id,
        )
        runtime = (await session.execute(stmt)).scalars().first()
        data: dict = {}
        if runtime and runtime.data:
            try:
                loaded = json.loads(runtime.data)
                if isinstance(loaded, dict):
                    data = loaded
            except Exception as _json_err:
                logger.warning(f"Failed to parse catalog runtime JSON: {_json_err}")  # W-10 吞异常改为日志
                data = {}
        for k, v in patch.items():
            key = str(k or "").strip()
            if key:
                data[key] = v
        if runtime:
            runtime.data = json.dumps(data, ensure_ascii=False)
        else:
            session.add(
                PlatformRuntime(
                    tenant_id=tenant_id,
                    platform_id=platform.id,
                    data=json.dumps(data, ensure_ascii=False),
                )
            )
        try:
            await session.commit()
        except Exception as _commit_err:
            logger.warning(f"Failed to commit catalog runtime: {_commit_err}")  # W-10 吞异常改为日志
            await session.rollback()


def _sip_debug_log(event: str, message: SipMessage | None = None, extra: dict | None = None) -> None:
    if not _sip_trace_should_log():
        return
    if should_warn_unknown_event_once(event):
        logger.warning(f"SIP_TRACE event not registered in trace_events.py: {event}")
    payload: dict = {"event": event, "trace_id": _sip_trace_id(message)}
    if message is not None:
        auth = _sanitize_sip_header_value("Authorization", message.get_header("Authorization") or "")
        www_auth = _sanitize_sip_header_value("WWW-Authenticate", message.get_header("WWW-Authenticate") or "")
        payload.update(
            {
                "method": message.method or "",
                "status_code": message.status_code or 0,
                "call_id": message.get_header("Call-ID") or "",
                "cseq": message.get_header("CSeq") or "",
                "from": message.get_header("From") or "",
                "to": message.get_header("To") or "",
                "via": message.get_header("Via") or "",
                "content_type": message.get_header("Content-Type") or "",
                "authorization": auth,
                "www_authenticate": www_auth,
                "body_preview": _sanitize_preview_text(message.body or ""),
            }
        )
    if extra:
        payload.update(extra)
    logger.info(f"SIP_TRACE {payload}")
    schedule_store_sip_trace(payload)


async def _send_register_401(message: SipMessage, transport, proto: str, addr: tuple, stale: bool = False):
    resp = create_response(message, 401, received_addr=addr)
    nonce = _issue_digest_nonce()
    stale_str = "true" if stale else "false"
    # GB12 SIP认证SHA-256支持 — RFC 8760 同时提供SHA-256和MD5算法
    # P1-fix [2026-07-17]: realm 解析必须与 DigestAuth.build_challenge 保持一致，
    # 否则客户端按 challenge 中的 realm 计算 Digest，但服务器内部若使用不同 realm
    # 验证（如级联客户端调用 build_challenge 时），将导致永远认证失败。
    # 解析顺序：SIP_REALM > SIP_DOMAIN > PROJECT_NAME > "PyGBSentry"
    realm = settings.SIP_REALM or settings.SIP_DOMAIN or settings.PROJECT_NAME or "PyGBSentry"
    # FIX: [2026-07-16 P0] 通告 qop="auth,auth-int" 以启用完整性保护（GB/T 28181-2022 §9）。
    # 原仅通告 qop="auth"，设备无法选择 auth-int，REGISTER 请求体可被中间人篡改（如修改 Expires）。
    # 验证侧（DigestAuth.verify）已支持 auth-int 的 HA2 计算，此处仅需在 challenge 中通告。
    auth_header_sha256 = f'Digest realm="{realm}", nonce="{nonce}", algorithm=SHA-256, qop="auth,auth-int", stale={stale_str}'
    auth_header_md5 = f'Digest realm="{realm}", nonce="{nonce}", algorithm=MD5, qop="auth,auth-int", stale={stale_str}'
    # S-04 RFC 8760要求多个认证方案使用同名WWW-Authenticate头，非标准WWW-Authenticate-2
    resp.headers["WWW-Authenticate"] = auth_header_sha256
    resp.headers.add("WWW-Authenticate", auth_header_md5)
    resp.headers["Date"] = _sip_date_gmt()
    resp.headers["Server"] = settings.PROJECT_NAME
    _sip_debug_log("register_401_challenge", message, {"proto": proto, "addr": str(addr), "stale": stale})
    await send_response(transport, proto, addr, resp)


async def _push_catalog_to_platform(
    *,
    platform_id: str,
    client_gb_id: str,
    server_gb_id: str,
    server_ip: str,
    server_port: int,
    proto: str,
    transport,
    addr: tuple,
    catalog_batch_size: int = 0,
    sn_override: int | None = None,
    response_device_id: str | None = None,
    tenant_id: str = "default",
) -> None:
    """
    向“注册到我这里”的级联系统发送 Catalog 响应（包含分组/设备树）。
    支持虚拟目录与 ID 重映射。
    """
    async with AsyncSessionLocal() as session:
        scope_stmt = select(PlatformCatalogResource).where(PlatformCatalogResource.platform_id == platform_id)
        scope_result = await session.execute(scope_stmt)
        scope_mappings = {m.resource_id: m for m in scope_result.scalars().all()}

        scope_ids = list(scope_mappings.keys())

        stmt = select(Resource).where(Resource.tenant_id == (tenant_id or "default"))
        if scope_ids:
            stmt = stmt.where(Resource.id.in_(scope_ids))

        result = await session.execute(stmt)
        resources = result.scalars().all()

    if not resources:
        return
    logger.info(f"Platform REGISTER matched, pushing Catalog to platform_id={platform_id}, resources={len(resources)}, proto={proto}")
    _sip_debug_log(
        "catalog_push_start",
        None,
        {
            "platform_id": platform_id,
            "tenant_id": tenant_id,
            "resources": len(resources),
            "proto": proto,
            "addr": str(addr),
        },
    )

    batch_size = catalog_batch_size or 0
    if batch_size <= 0:
        # 级联目录推送默认分批（100条/批），避免大目录产生巨型XML报文
        batch_size = min(len(resources), 100)
    batches = [resources[i : i + batch_size] for i in range(0, len(resources), batch_size)]

    # 注册方的 REGISTER 协议栈（TCP/UDP）由外层 handle_register 决定
    via_transport = "TCP" if proto == "TCP" else "UDP"

    for batch_idx, batch in enumerate(batches):
        sn = sn_override if sn_override is not None else (int(datetime.datetime.now(datetime.timezone.utc).timestamp()) + batch_idx) % 100000
        items_xml = ""
        for res in batch:
            mapping = scope_mappings.get(res.id)

            # 应用虚拟目录重映射规则
            output_gb_id = res.gb_id
            output_name = res.name or res.gb_id
            output_parent_id = res.parent_gb_id or client_gb_id

            if mapping:
                if mapping.virtual_gb_id:
                    output_gb_id = mapping.virtual_gb_id
                if mapping.virtual_name:
                    output_name = mapping.virtual_name
                if mapping.virtual_parent_id:
                    output_parent_id = mapping.virtual_parent_id

            civil = (res.civil_code or "340200")[:6]
            is_dir = getattr(res, "node_type", "channel") == "directory"
            parental = "1" if is_dir else "0"
            # FIX [2026-11-20 P1] (wvp #1782 同款):目录 Item 携带经纬度与真实地址
            try:
                from app.services.platform_service import _resource_geo_xml as _geo_of

                _geo_xml = _geo_of(res)
            except Exception:
                _geo_xml = ""
            _addr_value = str(getattr(res, "address", "") or "").strip()
            items_xml += f"""<Item>
<DeviceID>{_xml_escape(output_gb_id)}</DeviceID>
<Name>{_xml_escape(output_name)}</Name>
<Manufacturer>PyGBSentry</Manufacturer>
<Model>AI-Sentry</Model>
<Owner>Owner</Owner>
<CivilCode>{_xml_escape(civil)}</CivilCode>
<Address>{_xml_escape(_addr_value)}</Address>
{_geo_xml}<Parental>{parental}</Parental>
<ParentID>{_xml_escape(output_parent_id)}</ParentID>
<SafetyWay>0</SafetyWay>
<RegisterWay>1</RegisterWay>
<Secrecy>0</Secrecy>
<Status>{"ON" if res.status else "OFF"}</Status>
</Item>
"""

        xml_body = f"""<?xml version="1.0" encoding="GB2312"?>
<Notify>
<CmdType>Catalog</CmdType>
<SN>{sn}</SN>
<DeviceID>{_xml_escape(response_device_id or client_gb_id)}</DeviceID>
<SumNum>{len(resources)}</SumNum>
<DeviceList Num="{len(batch)}">
{items_xml}
</DeviceList>
</Notify>
"""

        req = SipMessage()
        # FIXED-P0: Catalog Query 响应使用 MESSAGE 方法（GB28181 标准），而非 NOTIFY
        # NOTIFY 仅用于已建立的 SUBSCRIBE 对话内（RFC 3265），此处无订阅对话，使用 NOTIFY 违反协议
        req.method = "MESSAGE"
        req.uri = f"sip:{server_gb_id}@{addr[0]}:{addr[1]}"
        req.headers["Content-Type"] = "Application/MANSCDP+xml"
        # P1-fix [2026-07-17]: Via branch 与 From tag 必须使用 64 位密码学随机性
        # 原代码 token_hex(4)=32 位，违反项目硬约束；同一上级平台多次推送 Catalog 时
        # Call-ID 完全相同（仅含 server_gb_id + batch_idx），导致重推被对端去重丢弃。
        req.headers["Via"] = f"SIP/2.0/{via_transport} {sip_via_host()}:{settings.SIP_PORT};rport;branch={_sip_make_branch()}"
        req.headers["From"] = f"<sip:{client_gb_id}@{settings.SIP_DOMAIN}>;tag={secrets.token_hex(8)}"
        req.headers["To"] = f"<sip:{server_gb_id}@{settings.SIP_DOMAIN}>"
        req.headers["Call-ID"] = _sip_make_call_id(f"cat{batch_idx}")
        req.headers["CSeq"] = f"{sn} MESSAGE"
        req.headers["Max-Forwards"] = str(_SIP_MAX_FORWARDS_DEFAULT)
        req.headers["User-Agent"] = settings.PROJECT_NAME
        req.headers["Date"] = _sip_date_gmt()
        _attach_trace_header(req, req.headers.get("Call-ID") or "")
        req.body = xml_body

        # 使用 REGISTER 的来源地址/连接通道来下发（TCP 走现有连接，UDP 走 sendto 到来源地址）
        _sip_debug_log(
            "catalog_push_message",
            req,
            {"platform_id": platform_id, "batch_idx": batch_idx, "batch_size": len(batch)},
        )
        try:
            await send_sip_message(proto, transport, addr, req)
        except Exception as send_err:
            # FIX [2026-11-20 P1] (wvp #1725 同源修复):单批发送异常原先直接抛出并终止
            # 剩余批次,上级只能整目录重新查询。改为记录后继续推送后续批次,
            # 尽量完成目录下发;全部失败时由上级重新查询兜底。
            logger.warning(f"Catalog batch {batch_idx + 1}/{len(batches)} send failed to {server_gb_id}: {send_err}")

        if len(batches) > 1:
            await asyncio.sleep(0.2)


async def handle_alarm_notify(xml_body: str, device_id: str):
    """
    Parse Alarm XML and broadcast
    """
    try:
        root = parse_xml(xml_body)
        if root is None:
            return

        cmd_type = get_xml_text(root, "CmdType")
        if cmd_type != "Alarm":
            return

        alarm_priority = get_xml_text(root, "AlarmPriority", "4")
        alarm_method = get_xml_text(root, "AlarmMethod", "0")
        alarm_time_str = get_xml_text(root, "AlarmTime")
        alarm_desc = get_xml_text(root, "AlarmDescription")
        # FIX: [2026-07-04] 原代码未解析 Longitude/Latitude/AlarmType，移动设备报警经纬度和报警类型码全部丢失 [全栈工程师]
        alarm_type_code = get_xml_text(root, "AlarmType", "")
        longitude_str = get_xml_text(root, "Longitude", "")
        latitude_str = get_xml_text(root, "Latitude", "")
        # 通道ID：优先从 XML 中获取 ChannelID，若无则使用 device_id
        alarm_channel_id = get_xml_text(root, "ChannelID", "") or device_id
        # FIX: [2026-07-04] AlarmTime 解析不支持带时区偏移的时间戳（如 +08:00），改用 fromisoformat [全栈工程师]
        try:
            alarm_time = datetime.datetime.fromisoformat(alarm_time_str) if alarm_time_str else datetime.datetime.now(datetime.timezone.utc)
        except Exception:
            try:
                alarm_time = datetime.datetime.strptime(alarm_time_str, "%Y-%m-%dT%H:%M:%S")
            except Exception:
                try:
                    alarm_time = datetime.datetime.strptime(alarm_time_str, "%Y-%m-%d %H:%M:%S")
                except Exception as _alarm_time_err:
                    logger.warning(f"Failed to parse alarm time '{alarm_time_str}': {_alarm_time_err}")
                    alarm_time = datetime.datetime.now(datetime.timezone.utc)
        # FIX: [2026-07-04] 解析经纬度，解析失败时为 None [全栈工程师]
        _alarm_longitude = None
        _alarm_latitude = None
        if longitude_str:
            try:
                _alarm_longitude = float(longitude_str)
            except (ValueError, TypeError) as e:
                logger.debug(f"handlers: invalid longitude '{longitude_str}': {e}")
        if latitude_str:
            try:
                _alarm_latitude = float(latitude_str)
            except (ValueError, TypeError) as e:
                logger.debug(f"handlers: invalid latitude '{latitude_str}': {e}")
    except Exception as e:
        # FIX: [2026-07-04] 原 try 覆盖 XML 解析+DB 持久化+广播+联动，except 统一记录为
        # "Error parsing Alarm XML"，DB 错误被误标为 XML 解析错误，无法定位真实故障。
        # 现按职责拆分为 XML 解析与 DB/广播/联动两个独立 try/except，确保错误日志准确。 [全栈工程师]
        logger.error(f"Error parsing Alarm XML from device {device_id}: {e}", exc_info=True)
        return

    # FIX: [2026-07-04] 告警时间未统一为 UTC，设备上报本地时间（naive）直接入库，
    # 而 API 查询用 datetime.now(timezone.utc)，时区差 8 小时导致最近告警被错误排除。
    # 根因：存储本地时间 + 查询 UTC 时间 = 时区不一致。修复：naive 视为应用时区，统一转 UTC 入库。 [全栈工程师]
    if alarm_time.tzinfo is None:
        from app.core.timezone import get_app_timezone

        alarm_time = alarm_time.replace(tzinfo=get_app_timezone())
    alarm_time = alarm_time.astimezone(datetime.timezone.utc)

    try:
        async with AsyncSessionLocal() as session:
            _alarm_tenant_id = "default"
            try:
                _asset_stmt = select(Asset.tenant_id).where(Asset.gb_id == device_id).limit(1)
                _asset_row = (await session.execute(_asset_stmt)).first()
                if _asset_row and _asset_row[0]:
                    _alarm_tenant_id = _asset_row[0]
            except Exception as _tid_err:
                logger.warning(f"Failed to lookup tenant_id for alarm device {device_id}: {_tid_err}")
            alarm = Alarm(
                tenant_id=_alarm_tenant_id,
                device_id=device_id,
                channel_id=alarm_channel_id,
                priority=alarm_priority,
                method=alarm_method,
                time=alarm_time,
                description=alarm_desc,
                alarm_type=alarm_type_code or "Alarm",
                # FIX: [2026-07-04] 存储经纬度，移动设备报警定位可落库 [全栈工程师]
                longitude=_alarm_longitude,
                latitude=_alarm_latitude,
                status=0,
            )
            session.add(alarm)
            await session.flush()
            escalation = AlarmEscalation(alarm_id=alarm.id, state="open", escalation_level=0, escalation_count=0)
            session.add(escalation)
            await session.commit()

            alarm_data = {
                "id": alarm.id,
                "device_id": alarm.device_id,
                "channel_id": alarm_channel_id,
                "time": alarm_time.isoformat(),
                "description": alarm_desc,
                "priority": alarm_priority,
                "alarm_type": alarm_type_code or "Alarm",
                "longitude": _alarm_longitude,
                "latitude": _alarm_latitude,
                "escalation_level": 0,
                "escalation_state": "open",
            }
            # FIX: [2026-07-03] broadcast_alarm 缺少 tenant_id 参数导致 TypeError [全栈工程师]
            _bg_create_task(alarm_manager.broadcast_alarm(alarm_data, _alarm_tenant_id))
            _bg_create_task(plugin_manager.emit(HOOK_ON_ALARM, alarm))
            # FIX: [2026-07-04] 发射 HOOK_ON_DEVICE_ALARM 事件，触发 Webhook 推送链路（原仅注册了 hook 但从未 emit） [全栈工程师]
            _bg_create_task(plugin_manager.emit(HOOK_ON_DEVICE_ALARM, alarm_data))
            # 统一通知服务：按告警联动规则中 link_notify == True 的配置决定是否发送第三方通知
            _bg_create_task(notification_service.notify_alarm(alarm.id))

            # 轨迹闭环：若该通道在 Resource 中有经纬度，写入一条 DevicePosition，供可视化指挥 GET /map/trajectory 展示
            try:
                ch_id = alarm.channel_id or device_id
                res_stmt = (
                    select(Resource)
                    .join(Asset, Resource.asset_id == Asset.id)
                    .where(
                        Asset.gb_id == device_id,
                        Resource.gb_id.in_([ch_id, device_id]),
                        Resource.longitude.isnot(None),
                        Resource.latitude.isnot(None),
                    )
                    .limit(1)
                )
                res_row = (await session.execute(res_stmt)).scalars().first()
                if res_row and res_row.longitude is not None and res_row.latitude is not None:
                    pos = DevicePosition(
                        device_id=device_id,
                        channel_id=ch_id,
                        latitude=float(res_row.latitude),
                        longitude=float(res_row.longitude),
                        time=alarm_time,
                    )
                    session.add(pos)
                    await session.commit()
            except Exception as e:
                logger.warning(f"Failed to store mobile position: {e}")

            # 报警录像联动：根据全局开关 + 联动规则决定是否触发 HOOK_ALARM_RECORD_LINK
            try:
                from app.core.settings_cache import get_system_setting

                # 全局开关
                val = await get_system_setting(session, "alarm_record_link_enabled")
                global_enabled = bool(val and val.strip().lower() in ("1", "true", "yes"))

                if global_enabled:
                    # 解析优先级
                    try:
                        p = int(alarm.priority or "4")
                    except Exception as _prio_err:
                        logger.warning(f"Failed to parse alarm priority: {_prio_err}")  # W-10 吞异常改为日志
                        p = 4

                    # 拉取当前租户的启用规则
                    tenant_id = alarm.tenant_id or "default"
                    rule_stmt = select(AlarmLinkRule).where(
                        AlarmLinkRule.tenant_id == tenant_id,
                        AlarmLinkRule.enabled.is_(True),
                    )
                    rule_result = await session.execute(rule_stmt)
                    rules = rule_result.scalars().all()

                    def _match(rule: AlarmLinkRule) -> bool:
                        if rule.min_priority is not None and p < rule.min_priority:
                            return False
                        if rule.max_priority is not None and p > rule.max_priority:
                            return False
                        # 星期匹配
                        if rule.days:
                            try:
                                day = alarm_time.weekday()  # 0=周一
                                allowed_days = {int(x) for x in str(rule.days).split(",") if x.strip()}
                                if allowed_days and day not in allowed_days:
                                    return False
                            except Exception as e:
                                logger.warning(f"Failed to parse alarm rule days: {e}")
                        try:
                            if rule.start_time and rule.end_time:
                                t_str = alarm_time.strftime("%H:%M")
                                if not (rule.start_time <= t_str <= rule.end_time):
                                    return False
                        except Exception as e:
                            logger.warning(f"Failed to parse alarm rule time: {e}")
                        return True

                    any_record = False
                    for r_rule in rules:
                        if not r_rule.link_record:
                            continue
                        if _match(r_rule):
                            any_record = True
                            break

                    if any_record:
                        channel_id = alarm.channel_id or device_id
                        _bg_create_task(plugin_manager.emit(HOOK_ALARM_RECORD_LINK, device_id, channel_id))
            except Exception as e:
                logger.warning(f"Failed to process alarm record link: {e}")
            logger.warning(f"Received Alarm from {device_id}: {alarm_desc}")

    except Exception as e:
        # FIX: [2026-07-04] 原 except 消息为 "Error parsing Alarm XML"，但此 try 仅覆盖
        # DB 持久化/广播/联动，XML 解析已在前一 try 完成。改为准确描述并附带栈回溯。 [全栈工程师]
        logger.error(f"Failed to process alarm (DB/broadcast/linkage) for device {device_id}: {e}", exc_info=True)


async def handle_register(message: SipMessage, addr: tuple, proto: str, transport):
    # Emit SIP Receive Hook
    _bg_create_task(plugin_manager.emit(HOOK_ON_SIP_RECEIVE, message, addr, proto))
    _sip_debug_log("register_received", message, {"proto": proto, "addr": str(addr)})

    # FIX [2026-07-22 P0]: REGISTER 入口无条件 INFO 日志
    # SIP_DEBUG_TRACE_ENABLED 默认关闭，导致 _sip_debug_log 不输出。
    # 此日志用于确认 EasyGBS/设备是否真的向 PyGBSentry 发送了 REGISTER 请求。
    _reg_auth = message.get_header("Authorization") or ""
    _reg_from = message.from_header or ""
    _reg_contact = (message.get_header("Contact") or message.get_header("m") or "").strip()
    logger.info(
        f"[REGISTER_RECV] from={addr[0]}:{addr[1]} proto={proto} from_header={_reg_from[:80]} has_auth={bool(_reg_auth)} contact={_reg_contact[:80]}"
    )

    # P2-fix [2026-07-17]: 解析 GB28181 扩展头域 X-GB-Ver（协议版本协商）
    # GB/T 28181-2022 定义 X-GB-Ver 头用于版本协商，格式如 "X-GB-Ver: 2.0"
    _x_gb_ver = (message.get_header("X-GB-Ver") or "").strip()
    if _x_gb_ver:
        _sip_debug_log("register_gb_version", message, {"x_gb_ver": _x_gb_ver, "addr": str(addr)})
        logger.debug(f"[REGISTER] Device from {addr[0]} advertised X-GB-Ver: {_x_gb_ver}")

    auth_header = message.get_header("Authorization")
    from_uri = message.from_header
    gb_id_from_from = ""
    if from_uri and "sip:" in from_uri:
        gb_id_from_from = from_uri.split("sip:")[1].split("@")[0]

    contact_in = (message.get_header("Contact") or message.get_header("m") or "").strip()
    real_ip = addr[0]
    real_port = addr[1]
    if contact_in:
        # 兼容不带尖括号的 contact
        search_target = contact_in
        if search_target.startswith("sip:"):
            search_target = f"<{search_target}>"
        m_contact = re.search(r"sip:[^@>]+@([^:;>\s]+)(?::(\d+))?", search_target, re.IGNORECASE)
        if m_contact:
            contact_ip = m_contact.group(1)
            contact_port = int(m_contact.group(2)) if m_contact.group(2) else 5060

            # FIX: [2026-07-16] 仅当 Contact IP 与源 IP 一致（非 NAT 场景）时才信任 Contact 端口。
            # 原问题：无条件用 Contact 端口覆盖 NAT 源端口，导致 NAT 后的设备后续 INVITE/MESSAGE
            # 发往 NAT_IP:内网端口（如 5060），而 NAT 映射是 NAT_IP:随机端口 → 内网:5060，
            # 数据包无法到达设备。设备表现为"注册成功但收不到任何指令"。
            # 对于级联平台（Contact IP 通常是内网 IP），保留原逻辑：仅当 Contact IP 与源 IP 一致时才信任。
            if contact_port > 0 and contact_ip == real_ip:
                real_port = contact_port

            # IP 保持来源 IP 不变，因为通常 Contact 里的 IP 是个内网 IP
            # 但如果它配置了公网 IP 并且和来源 IP 相同，那更没问题

    async with AsyncSessionLocal() as session:
        # 解析 Authorization 后，优先用 Digest username 作为鉴权标识：
        # 不同级联系统 REGISTER 的 From/username 可能不一致（username 通常是“平台国标ID”）。
        auth_params = DigestAuth.parse_auth_header(auth_header or "")
        username = (auth_params.get("username") or "").strip()
        gb_id = username or gb_id_from_from

        if not gb_id:
            # 没有 From/username 就无法定位凭据
            resp = create_response(message, 400, "Bad Request", received_addr=addr)
            await send_response(transport, proto, addr, resp)
            return

        # 优先查找 client_gb_id（下级平台注册时使用的ID）
        # 再查找 server_gb_id（作为上级时配置的ID）
        platform_stmt = select(ParentPlatform).where(ParentPlatform.client_gb_id == gb_id)
        platform_result = await session.execute(platform_stmt)
        platform = platform_result.scalars().first()
        if not platform:
            platform_stmt = select(ParentPlatform).where(ParentPlatform.server_gb_id == gb_id)
            platform_result = await session.execute(platform_stmt)
            platform = platform_result.scalars().first()
        if not platform:
            # 尝试用 From header 中的完整 URI 来匹配
            from_header = message.get_header("From") or ""
            if from_header:
                uri_gb_match = re.search(r":([0-9]{20})@", from_header)
                if uri_gb_match:
                    uri_gb_id = uri_gb_match.group(1)
                    if uri_gb_id != gb_id:
                        platform_stmt = select(ParentPlatform).where(ParentPlatform.client_gb_id == uri_gb_id)
                        platform_result = await session.execute(platform_stmt)
                        platform = platform_result.scalars().first()
                        if not platform:
                            platform_stmt = select(ParentPlatform).where(ParentPlatform.server_gb_id == uri_gb_id)
                            platform_result = await session.execute(platform_stmt)
                            platform = platform_result.scalars().first()

        # 先准备候选密码，然后用 Digest response 去“验证匹配”，避免字段语义(client/server)不一致导致失败。
        # FIX: [2026-07-16 v2] 禁用平台的 REGISTER 在认证之前直接拒绝，避免触发认证失败计数和自动拉黑。
        # 之前 enable 检查在认证之后（line 1533），禁用平台仍会走完认证流程，失败 5 次后被误拉黑。
        if platform and not platform.enable:
            resp = create_response(message, 403, "Forbidden - Platform Disabled", received_addr=addr)
            await send_response(transport, proto, addr, resp)
            _log_with_trace("info", f"Register rejected for {gb_id}: platform disabled (pre-auth)", message)
            return

        sip_default_password = settings.SIP_DEFAULT_PASSWORD or ""
        skip_auth = False
        if not sip_default_password:
            _app_env = (settings.APP_ENV or "dev").lower()
            if _app_env in {"prod", "production"}:
                _log_with_trace("error", f"SIP register rejected for {gb_id}: SIP_DEFAULT_PASSWORD is empty in production", message)
                await _send_register_401(message, transport, proto, addr)
                return
            else:
                # dev environment skipping SIP auth entirely - now only allow loopback
                # 增加醒目启动告警，防止开发环境误暴露到公网
                src_ip = addr[0] if addr else ""
                if src_ip in ("127.0.0.1", "::1", "localhost"):
                    logger.warning(
                        "SECURITY WARNING: SIP_DEFAULT_PASSWORD is empty, auth SKIPPED for loopback device %s. "
                        "NEVER expose this to public networks! Set SIP_DEFAULT_PASSWORD in .env.",
                        gb_id,
                    )
                    sip_default_password = None
                    skip_auth = True
                else:
                    _log_with_trace(
                        "error", f"SIP register rejected for {gb_id}: SIP_DEFAULT_PASSWORD is empty and source is not loopback ({src_ip})", message
                    )
                    await _send_register_401(message, transport, proto, addr)
                    return
        candidate_passwords: list[str] = []
        # FIX: [2026-07-14] 认证诊断上下文，用于失败时输出详细根因（无敏感信息）
        _auth_diag = {
            "pf_client_match": False,  # ParentPlatform.client_gb_id 命中
            "pf_client_decrypt_ok": False,  # 该记录密码解密成功
            "pf_server_match": False,  # ParentPlatform.server_gb_id 命中
            "pf_server_decrypt_ok": False,
            "asset_match": False,  # Asset.gb_id 命中
            "asset_decrypt_ok": False,
        }

        # 1) parent_platforms：client_gb_id（本平台作为下级时，本平台在上级处的国标ID）
        pf_stmt = select(ParentPlatform).where(ParentPlatform.client_gb_id == gb_id)
        pf_result = await session.execute(pf_stmt)
        pf = pf_result.scalars().first()
        if pf and pf.password:
            _auth_diag["pf_client_match"] = True
            _pf_pw = getattr(pf, "decrypted_password", None)
            if _pf_pw is None:
                from app.core.field_crypto import decrypt_field

                _pf_pw = decrypt_field(pf.password, purpose="sip_password")
            # FIX: [2026-07-14] 解密失败时不回退到密文（密文永远无法匹配 Digest Response），
            # 与 Asset 逻辑保持一致。原代码 `append(_pf_pw or pf.password)` 在解密失败时
            # 会将加密密文当作候选密码，导致无意义的 Digest 比对并掩盖真正的故障（密钥变更）。
            if _pf_pw:
                _auth_diag["pf_client_decrypt_ok"] = True
                candidate_passwords.append(_pf_pw)
            else:
                logger.warning(f"ParentPlatform(client_gb_id={gb_id}) password decryption failed, skipping as candidate. Check FIELD_ENCRYPTION_KEY.")

        # 2) parent_platforms：server_gb_id（兼容字段语义反置：上级平台国标ID匹配）
        if not candidate_passwords:
            pf_stmt2 = select(ParentPlatform).where(ParentPlatform.server_gb_id == gb_id)
            pf_result2 = await session.execute(pf_stmt2)
            pf2 = pf_result2.scalars().first()
            if pf2 and pf2.password:
                _auth_diag["pf_server_match"] = True
                _pf2_pw = getattr(pf2, "decrypted_password", None)
                if _pf2_pw is None:
                    from app.core.field_crypto import decrypt_field

                    _pf2_pw = decrypt_field(pf2.password, purpose="sip_password")
                # FIX: [2026-07-14] 同上，解密失败时不回退到密文
                if _pf2_pw:
                    _auth_diag["pf_server_decrypt_ok"] = True
                    candidate_passwords.append(_pf2_pw)
                else:
                    logger.warning(
                        f"ParentPlatform(server_gb_id={gb_id}) password decryption failed, skipping as candidate. Check FIELD_ENCRYPTION_KEY."
                    )

        # 3) assets：设备密码（兜底候选之一）
        asset = None
        stmt = select(Asset).where(Asset.gb_id == gb_id)
        result = await session.execute(stmt)
        asset = result.scalars().first()
        # Apply device-level lockout only to known database identities. Unknown
        # usernames remain protected by the source-IP failure counter without
        # allowing arbitrary REGISTER usernames to allocate device lock state.
        if asset or platform:
            if await _check_device_auth_locked(gb_id):
                _log_with_trace("warning", f"REGISTER rejected for {gb_id}: device digest auth is temporarily locked.", message)
                resp = create_response(message, 403, "Forbidden - Device Auth Locked", received_addr=addr)
                await send_response(transport, proto, addr, resp)
                return
        if asset and asset.password:
            _auth_diag["asset_match"] = True
            _asset_pw = asset.decrypted_password
            # FIX R23-SEVERE: 解密失败时不追加空字符串作为候选密码
            # 原问题：解密失败时 _asset_pw 为 None，追加空字符串，若设备恰好以空密码计算 Digest 会通过鉴权
            # 修复：只在解密成功时追加候选密码，解密失败跳过（设备鉴权失败比绕过鉴权更安全）
            if _asset_pw:
                _auth_diag["asset_decrypt_ok"] = True
                candidate_passwords.append(_asset_pw)
            else:
                logger.warning(f"Asset {gb_id} password decryption failed, skipping as candidate")

        # 未知设备发现逻辑：如果设备不在 Asset 且不在 Platform 中，将其记录到自动发现列表
        # （可选，这里我们可以先允许它使用默认密码注册，注册成功后自动创建 Asset，
        # 原代码已经在后面 `if not asset:` 逻辑中实现了自动创建，这其实就是一种“自动接管”。
        # 我们只需记录一下日志并给它打个“auto_discovered”标签。）

        # P0-fix [2026-07-17]: 认证绕过修复 — 仅当 DB 中无任何匹配记录（自动发现场景）
        # 才追加默认密码。原代码无条件追加 sip_default_password，导致已知设备可被
        # 默认密码冒充（攻击者只需知道 gb_id 和默认密码即可通过 Digest 认证）。
        # 已知设备必须使用其配置密码认证；解密失败不回退默认密码（fail-close）。
        _has_db_record = bool(_auth_diag.get("pf_client_match") or _auth_diag.get("pf_server_match") or _auth_diag.get("asset_match"))
        if not _has_db_record:
            candidate_passwords.append(sip_default_password)
        else:
            _log_with_trace(
                "debug",
                f"Known device {gb_id} has DB record, default password NOT added to candidates (fail-close).",
                message,
            )

        candidate_passwords = [pw for pw in candidate_passwords if pw is not None]
        candidate_passwords = list(dict.fromkeys(candidate_passwords))

        if not auth_header:
            # 无认证头时，要求必须有认证才能注册（安全策略）
            await _send_register_401(message, transport, proto, addr)
            return

        # Digest Auth Validation：找到一个密码能匹配 response 即通过
        valid_replay, replay_reason = await _validate_digest_replay(auth_params, gb_id)
        if not valid_replay:
            # Invalid/stale/replayed Digest proofs count against both known-device
            # lockout and source-IP protection; neither layer may be bypassed.
            await _record_known_device_auth_failure(gb_id, bool(asset or platform))
            await _record_register_ip_auth_failure(real_ip, session, message)
            _log_with_trace("warning", f"Auth rejected for {gb_id}: {replay_reason}", message)
            await _send_register_401(message, transport, proto, addr, stale=(replay_reason == "stale nonce"))
            return

        # SECURITY: 限制密码尝试次数，防止暴力遍历候选密码
        # 候选密码已按优先级排序（设备密码 > 平台密码 > 默认密码），仅尝试前 MAX_PASSWORD_ATTEMPTS 个
        MAX_PASSWORD_ATTEMPTS = 5
        password_used: str | None = None
        auth_response = auth_params.get("response")
        auth_algorithm = DigestAuth.select_preferred_algorithm(auth_params)
        _attempt_count = 0

        # FIX: [2026-07-21 P0] 兼容非标准 SIP 客户端（如 EasyGBS 级联）的 realm 不合规行为。
        # RFC 2617 §3.2.1 规定：客户端计算 Response 时必须使用服务器在 401 挑战的
        # WWW-Authenticate 头中通告的 realm。但部分非标准 SIP 客户端（如 EasyGBS）
        # 在 Authorization 头中回送空 realm（auth.realm=''），却用服务器通告的 realm
        # 计算 Response。这导致服务器用 auth_params.get("realm")（空字符串）计算的
        # expected_response 永远不等于设备实际 response，造成永久性认证失败 + IP 黑名单。
        #
        # 修复策略：当 auth_params.realm 为空时，同时尝试用 [client_realm, server_realm]
        # 计算 expected_response。任一匹配即视为认证成功，并记录 INFO 日志说明该设备
        # 使用了非标准 realm 行为（便于运维识别非合规客户端）。
        _server_realm = settings.SIP_REALM or settings.SIP_DOMAIN or settings.PROJECT_NAME or "PyGBSentry"
        _client_realm = auth_params.get("realm") or ""
        if _client_realm and _client_realm != _server_realm:
            # 标准 RFC 2617 客户端：回送的 realm 与服务器通告的一致或非空，按标准路径验证
            _realms_to_try = [_client_realm]
        elif not _client_realm:
            # 非标准客户端：Authorization 头中 realm 为空，同时尝试空字符串和服务器通告的 realm
            _realms_to_try = ["", _server_realm]
        else:
            _realms_to_try = [_client_realm]

        _fallback_realm_used = False  # 标记是否通过 fallback realm 匹配（用于诊断日志）
        for pw in candidate_passwords[:MAX_PASSWORD_ATTEMPTS]:
            _attempt_count += 1
            for _try_realm in _realms_to_try:
                expected_resp = DigestAuth.calculate_response(
                    username=auth_params.get("username"),
                    password=pw,
                    realm=_try_realm,
                    method="REGISTER",
                    uri=auth_params.get("uri"),
                    nonce=auth_params.get("nonce"),
                    nc=auth_params.get("nc"),
                    cnonce=auth_params.get("cnonce"),
                    qop=auth_params.get("qop"),
                    algorithm=auth_algorithm,
                    # P2-fix [2026-07-17]: 通告 auth-int 但未传 entity_body，
                    # 导致 qop=auth-int 且请求带 body 时 response 永不匹配（RFC 2617 §3.2.2.3）
                    entity_body=message.body or "",
                )
                if auth_response and hmac.compare_digest(str(auth_response), str(expected_resp)):
                    password_used = pw
                    _fallback_realm_used = _try_realm != _client_realm
                    if _fallback_realm_used:
                        _log_with_trace(
                            "info",
                            f"Auth match for {gb_id} using FALLBACK realm: "
                            f"client sent realm={_client_realm!r} (empty), "
                            f"server challenge realm={_server_realm!r} used for Response verification. "
                            f"This indicates a non-RFC-compliant SIP client (common with EasyGBS / "
                            f"similar cascade platforms) that omits realm in Authorization header "
                            f"but uses server-advertised realm for Response computation (RFC 2617 §3.2.1).",
                            message,
                        )
                    # SECURITY: 记录异常密码匹配 — 设备使用默认密码注册属于异常情况
                    # （设备应使用自身配置密码，而非全局默认密码，可能意味着设备未正确配置或被冒用）
                    if sip_default_password and pw == sip_default_password:
                        _log_with_trace(
                            "warning",
                            f"Abnormal auth match for {gb_id}: device authenticated with DEFAULT password "
                            f"(attempt {_attempt_count}/{MAX_PASSWORD_ATTEMPTS}). "
                            f"Verify device password configuration.",
                            message,
                        )
                    else:
                        _log_with_trace(
                            "info",
                            f"Auth success for {gb_id} using configured password (attempt {_attempt_count}/{MAX_PASSWORD_ATTEMPTS}).",
                            message,
                        )
                    break
            if password_used:
                break

        # SECURITY: 候选密码超过尝试上限且未命中时记录警告
        if not password_used and len(candidate_passwords) > MAX_PASSWORD_ATTEMPTS:
            _log_with_trace(
                "warning",
                f"Auth exhausted {MAX_PASSWORD_ATTEMPTS} password attempts for {gb_id} "
                f"({len(candidate_passwords)} candidates total, truncated to prevent brute force).",
                message,
            )

        if not password_used:
            if skip_auth:
                logger.warning(f"DEV MODE: Skipping auth for {gb_id}")
                password_used = "dev_skip"
            else:
                # FIX: [2026-07-14] 输出详细诊断信息，帮助定位认证失败根因
                # diag 含义：
                #   pf_client_match=False 且 pf_server_match=False 且 asset_match=False
                #     → 设备/平台在 DB 中无记录，仅靠默认密码认证失败 = 设备本地密码与默认密码不符
                #   *_match=True 但 *_decrypt_ok=False
                #     → FIELD_ENCRYPTION_KEY 已变更，需恢复原密钥或重新加密密码字段
                #   *_match=True 且 *_decrypt_ok=True 但仍 Response mismatch
                #     → DB 中存储的明文密码与设备本地配置的密码不一致
                # FIX: [2026-07-21 P0] 在 auth 失败日志中直接输出实际 auth 参数，
                # 不再依赖 SIP_TRACE 采样率（默认 10% 会漏掉关键诊断信息）。
                # 这些参数用于定位 Response mismatch 的精确根因：
                #   - username/realm 不一致 → 设备与服务器配置不匹配
                #   - algorithm 不一致 → MD5 vs SHA-256 协商失败
                #   - uri 不一致 → NAT/反向代理导致 URI 改写
                # FIX: [2026-07-21 P0+] 增强 [AUTH_DEBUG] — 用 SIP_DEFAULT_PASSWORD +
                # 实际 auth 参数计算 expected_response，与设备实际 response 对比，
                # 立即定位是 password 不对还是某个参数不一致：
                #   - expected_response == auth.response → 设备密码就是 SIP_DEFAULT_PASSWORD，
                #     但 candidate_passwords 中没有 SIP_DEFAULT_PASSWORD（DB 记录已知但密码不一致）
                #   - expected_response != auth.response → 设备密码或 auth 参数与服务器预期不一致
                #     结合 algorithm/qop/realm/uri 字段可定位精确根因
                _expected_resp_with_default = ""
                _expected_match = False
                _expected_resp_with_default_server_realm = ""
                _expected_match_server_realm = False
                try:
                    _expected_resp_with_default = DigestAuth.calculate_response(
                        username=auth_params.get("username"),
                        password=sip_default_password,
                        realm=auth_params.get("realm"),
                        method="REGISTER",
                        uri=auth_params.get("uri"),
                        nonce=auth_params.get("nonce"),
                        nc=auth_params.get("nc"),
                        cnonce=auth_params.get("cnonce"),
                        qop=auth_params.get("qop"),
                        algorithm=auth_algorithm,
                        entity_body=message.body or "",
                    )
                    _expected_match = bool(auth_response and hmac.compare_digest(str(auth_response), str(_expected_resp_with_default)))
                    # FIX: [2026-07-21 P0+] 同时用 server_realm 计算 expected_response
                    # 用于诊断非标准 SIP 客户端（如 EasyGBS）— 它们在 Authorization 头中
                    # 回送空 realm，但用 server challenge 通告的 realm 计算 Response
                    if _client_realm != _server_realm:
                        _expected_resp_with_default_server_realm = DigestAuth.calculate_response(
                            username=auth_params.get("username"),
                            password=sip_default_password,
                            realm=_server_realm,
                            method="REGISTER",
                            uri=auth_params.get("uri"),
                            nonce=auth_params.get("nonce"),
                            nc=auth_params.get("nc"),
                            cnonce=auth_params.get("cnonce"),
                            qop=auth_params.get("qop"),
                            algorithm=auth_algorithm,
                            entity_body=message.body or "",
                        )
                        _expected_match_server_realm = bool(
                            auth_response and hmac.compare_digest(str(auth_response), str(_expected_resp_with_default_server_realm))
                        )
                except Exception as _calc_err:
                    _expected_resp_with_default = f"<calc_error: {_calc_err}>"
                _auth_params_diag = _format_auth_failure_diag(
                    auth_params,
                    sip_domain=settings.SIP_DOMAIN,
                    sip_realm=settings.SIP_REALM,
                    sip_id=settings.SIP_ID,
                    auth_relaxed=getattr(settings, "SIP_AUTH_RELAXED", "N/A"),
                    default_password=settings.SIP_DEFAULT_PASSWORD,
                    challenge_realm=_server_realm,
                    algorithm=auth_algorithm,
                    entity_body_len=len(message.body or ""),
                    expected_match=_expected_match,
                    expected_match_server_realm=_expected_match_server_realm,
                )
                _log_with_trace(
                    "warning",
                    f"Auth failed for {gb_id}: Response mismatch. "
                    f"diag={_auth_diag}, candidates={len(candidate_passwords)}, "
                    f"attempts={_attempt_count}/{MAX_PASSWORD_ATTEMPTS}, src={real_ip}. "
                    f"Possible causes: (1) FIELD_ENCRYPTION_KEY changed -> re-encrypt passwords; "
                    f"(2) device/platform not configured in DB (all *_match=False); "
                    f"(3) device local password mismatch with DB record. "
                    f"[AUTH_DEBUG] {_auth_params_diag}",
                    message,
                )
                resp = create_response(message, 403, "Forbidden - Auth Failed", received_addr=addr)
                _sip_debug_log(
                    "register_auth_failed",
                    message,
                    {
                        "gb_id": gb_id,
                        "auth.username": str(auth_params.get("username") or ""),
                        "auth.realm": str(auth_params.get("realm") or ""),
                        "auth.qop": str(auth_params.get("qop") or ""),
                        "auth.nc": str(auth_params.get("nc") or ""),
                        "auth.cnonce": _mask_sensitive_value(str(auth_params.get("cnonce") or "")),  # cnonce脱敏
                        "auth.uri": str(auth_params.get("uri") or ""),
                    },
                )
                await send_response(transport, proto, addr, resp)

                # FIX: [2026-07-14] 当认证失败是因为 FIELD_ENCRYPTION_KEY 不匹配导致密码解密失败时，
                # 不应该拉黑 IP — 这是服务器端配置问题，不是设备/平台的错。
                # 否则形成恶性循环：解密失败 → 认证失败 ×5 → 自动拉黑 → 删黑名单后又拉黑。
                # diag 中 *_match=True 但 *_decrypt_ok=False 即为解密失败。
                _is_decrypt_failure = (
                    (_auth_diag.get("pf_client_match") and not _auth_diag.get("pf_client_decrypt_ok"))
                    or (_auth_diag.get("pf_server_match") and not _auth_diag.get("pf_server_decrypt_ok"))
                    or (_auth_diag.get("asset_match") and not _auth_diag.get("asset_decrypt_ok"))
                )
                if _is_decrypt_failure:
                    logger.error(
                        f"Auth failure for {gb_id} from IP {real_ip} is due to password decryption failure "
                        f"(FIELD_ENCRYPTION_KEY mismatch), NOT counting towards blacklist. "
                        f"Fix FIELD_ENCRYPTION_KEY to resolve. diag={_auth_diag}"
                    )
                    return

                if asset or platform:
                    await _record_auth_failure(gb_id)

                await _record_register_ip_auth_failure(real_ip, session, message)

                return

        if asset or platform:
            # Recheck immediately before accepting REGISTER. A concurrent failure
            # may have locked this device after the initial pre-Digest check.
            if await _check_device_auth_locked(gb_id):
                _log_with_trace("warning", f"REGISTER rejected for {gb_id}: device digest auth became locked during authentication.", message)
                resp = create_response(message, 403, "Forbidden - Device Auth Locked", received_addr=addr)
                await send_response(transport, proto, addr, resp)
                return
            await _clear_auth_failures(gb_id)

        now = datetime.datetime.now(datetime.timezone.utc)
        expires = message.get_header("Expires")
        contact_expires = None
        if contact_in:
            m_exp = re.search(r"expires=(\d+)", contact_in, re.IGNORECASE)
            if m_exp:
                try:
                    contact_expires = int(m_exp.group(1))
                except ValueError as _ce_err:
                    # FIX [2026-07-17 P2-5]: 描述性日志替代 "ValueError: {e}"
                    logger.warning(f"REGISTER: invalid Contact expires '{m_exp.group(1)}' for gb_id={gb_id}: {_ce_err}")
        try:
            expires_int = contact_expires if contact_expires is not None else (int(expires) if expires else 3600)
        except (ValueError, TypeError) as _expires_err:
            # FIX [2026-07-17 P2-5]: 描述性日志替代 "ValueError: {e}"，记录设备 ID 和原始值
            logger.warning(f"REGISTER: invalid Expires value '{expires}' for gb_id={gb_id}: {_expires_err}")
            expires_int = 3600

        register_call_id = (message.get_header("Call-ID") or "").strip()
        if expires_int == 0:
            # A deregistration ends the current renewal identity. Without this,
            # a quick re-REGISTER reusing the UA's Call-ID can be misclassified
            # as a renewal and skip the full registration path.
            try:
                backend = get_sip_state_backend()
                if not hasattr(backend, "clear_register_call_id"):
                    raise RuntimeError("SIP state backend does not support REGISTER identity cleanup")
                await backend.clear_register_call_id(gb_id)
            except Exception as clear_err:
                logger.error(f"Cannot safely complete REGISTER deregistration for gb_id={gb_id}: {clear_err}")
                unavailable = create_response(message, 503, received_addr=addr)
                unavailable.headers["Retry-After"] = "5"
                await send_response(transport, proto, addr, unavailable)
                return

        if register_call_id and expires_int > 0:
            try:
                is_renewal = False
                backend = get_sip_state_backend()
                if hasattr(backend, "refresh_register_call_id"):
                    # Compare the Call-ID and extend its TTL atomically. A
                    # concurrent deregistration must not be undone by a stale
                    # renewal request that passed a separate GET/check earlier.
                    is_renewal = await backend.refresh_register_call_id(gb_id, register_call_id, ttl=expires_int + 60)
                elif hasattr(backend, "check_register_renewal"):
                    # Compatibility path for third-party state backends.
                    is_renewal = await backend.check_register_renewal(gb_id, register_call_id)
                    if is_renewal and hasattr(backend, "record_register_call_id"):
                        await backend.record_register_call_id(gb_id, register_call_id, ttl=expires_int + 60)
                if is_renewal:
                    if platform and platform.enable:
                        try:
                            async with AsyncSessionLocal() as renew_session:
                                pf = (await renew_session.execute(select(ParentPlatform).where(ParentPlatform.id == platform.id))).scalars().first()
                                if pf and expires_int > 0:
                                    pf.last_keepalive = now
                                    await renew_session.commit()
                        except Exception as renew_err:
                            logger.warning(f"Renewal expires update failed: {renew_err}")  # 续注册时keepalive/IP更新失败仅debug日志，提升为warning
                        resp = create_response(message, 200, received_addr=addr)
                        resp.headers["Date"] = _sip_date_gmt(now)
                        resp.headers["Expires"] = str(expires_int)
                        contact_in = (message.get_header("Contact") or message.get_header("m") or "").strip()
                        resp.headers["Contact"] = _rewrite_register_contact(contact_in, (real_ip, real_port), gb_id, expires_int)
                        resp.headers["Server"] = settings.PROJECT_NAME
                        await send_response(transport, proto, addr, resp)
                        _sip_debug_log("register_renewal_platform", message, {"gb_id": gb_id, "call_id": register_call_id})
                        return
                    if asset:
                        from app.sip.storm_handler import enqueue_keepalive_update

                        enqueue_keepalive_update(gb_id, real_ip, real_port, proto)
                        if expires_int > 0:
                            try:
                                async with AsyncSessionLocal() as renew_session:
                                    a = (await renew_session.execute(select(Asset).where(Asset.gb_id == gb_id))).scalars().first()
                                    if a:
                                        a.last_keepalive = now
                                        a.expires = expires_int
                                        # registration renewal should update IP/port for NAT traversal
                                        if real_ip and a.ip_addr != real_ip:
                                            a.ip_addr = real_ip
                                        if real_port and a.port != real_port:
                                            a.port = real_port
                                        await renew_session.commit()
                            except Exception as renew_err:
                                logger.warning(
                                    f"Device renewal expires update failed: {renew_err}"
                                )  # 续注册时keepalive/IP更新失败仅debug日志，提升为warning
                        resp = create_response(message, 200, received_addr=addr)
                        resp.headers["Date"] = _sip_date_gmt(now)
                        resp.headers["Expires"] = str(expires_int)
                        contact_in = (message.get_header("Contact") or message.get_header("m") or "").strip()
                        resp.headers["Contact"] = _rewrite_register_contact(contact_in, (real_ip, real_port), gb_id, expires_int)
                        resp.headers["Server"] = settings.PROJECT_NAME
                        await send_response(transport, proto, addr, resp)
                        _sip_debug_log("register_renewal_device", message, {"gb_id": gb_id, "call_id": register_call_id})
                        return
            except Exception as e:
                logger.warning(f"Register renewal check failed (non-critical): {e}")

        # FIX: [2026-07-16 v2] 禁用平台的 enable 检查已前置到认证之前（line 1219），
        # 这里移除原来的重复检查。如果代码执行到这里，platform 必然是 enable=True 或无 platform。
        if platform and platform.enable:
            resp = create_response(message, 200, received_addr=addr)
            resp.headers["Date"] = _sip_date_gmt(now)
            resp.headers["Expires"] = str(expires_int)
            contact_in = (message.get_header("Contact") or message.get_header("m") or "").strip()
            contact_out = _rewrite_register_contact(
                contact_in, (real_ip, real_port), gb_id, expires_int
            )  # R-04 平台首次注册Contact头需包含expires参数
            resp.headers["Contact"] = contact_out
            resp.headers["Server"] = settings.PROJECT_NAME
            _sip_debug_log("register_ok_platform", message, {"gb_id": gb_id, "platform_id": platform.id, "expires": expires_int})
            await send_response(transport, proto, addr, resp)
            if register_call_id and expires_int > 0:
                try:
                    backend = get_sip_state_backend()
                    if hasattr(backend, "record_register_call_id"):
                        await backend.record_register_call_id(gb_id, register_call_id, ttl=expires_int + 60)
                except Exception as cache_err:
                    logger.warning(f"Failed to cache successful platform REGISTER identity: {cache_err}")
            platform_id = platform.id

            async def _after_register_digest() -> None:
                try:
                    async with AsyncSessionLocal() as session2:
                        p = (await session2.execute(select(ParentPlatform).where(ParentPlatform.id == platform_id))).scalars().first()
                        if not p:
                            return
                        if expires_int == 0:
                            p.is_online = False
                            await session2.commit()
                            _log_with_trace("info", f"Platform unregister: gb_id={gb_id}, platform_id={p.id}", message)
                            # 平台注销时清理出站订阅，防止续期任务空转
                            try:
                                from app.sip.subscribe_manager import subscribe_manager

                                await subscribe_manager.remove_all_for_device(gb_id)
                            except Exception as _sub_err:
                                logger.warning(f"Failed to cleanup subscriptions for unregistered platform {gb_id}: {_sub_err}")
                            await _patch_platform_runtime(
                                p,
                                {
                                    "inbound.register.last_unreg_at": now.isoformat(),
                                    "inbound.register.last_expires": expires_int,
                                    "inbound.register.last_gb_id": gb_id,
                                    "inbound.register.last_addr": str(addr),
                                    "inbound.register.last_transport": str(proto or ""),
                                    "inbound.register.auth": "digest",
                                },
                            )
                            import app.services.platform_service as platform_service_mod

                            svc = getattr(platform_service_mod, "platform_service", None)
                            if svc and getattr(svc, "running", False):
                                _bg_create_task(svc.handle_platform_offline(p.id, reason="unregister"))
                            return
                        p.is_online = True
                        p.last_keepalive = now
                        p.server_ip = real_ip
                        p.server_port = real_port
                        await session2.commit()
                        _log_with_trace("info", f"Platform register: gb_id={gb_id}, platform_id={p.id}", message)
                        _sip_debug_log(
                            "register_platform_online",
                            message,
                            {
                                "gb_id": gb_id,
                                "platform_id": p.id,
                                "transport": proto,
                                "addr": str(addr),
                                "expires": expires_int,
                                "auth": "digest",
                            },
                        )
                        await _patch_platform_runtime(
                            p,
                            {
                                "inbound.register.last_ok_at": now.isoformat(),
                                "inbound.register.last_expires": expires_int,
                                "inbound.register.last_gb_id": gb_id,
                                "inbound.register.last_addr": str(addr),
                                "inbound.register.last_transport": str(proto or ""),
                                "inbound.register.auth": "digest",
                                "inbound.register.last_contact": contact_in,
                                "inbound.register.last_resp_contact": contact_out,
                            },
                        )
                        if getattr(sip_commander_module, "sip_commander", None):
                            target_platform_gb_id = gb_id or p.server_gb_id or p.client_gb_id
                            await _patch_platform_runtime(
                                p,
                                {
                                    "inbound.catalog.query_sent_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                                    "inbound.catalog.query_target_gb_id": target_platform_gb_id,
                                },
                            )
                            _bg_create_task(
                                sip_commander_module.sip_commander.send_platform_catalog_query(
                                    target_platform_gb_id,
                                    ((real_ip, real_port), proto, transport),
                                )
                            )
                except Exception as e:
                    _log_with_trace("warning", f"Platform register(digest) post-process failed: {e}", message)

            _bg_create_task(_after_register_digest())
            return

        if expires_int == 0:
            _log_with_trace("info", f"Device {gb_id} unregistering", message)
            if asset:
                from app.sip.storm_handler import enqueue_register_update

                enqueue_register_update(gb_id, real_ip, real_port, proto, 0)

                # R24-04: ha_cluster Redis I/O 改为后台任务，避免在 DB session 内阻塞
                async def _ha_cluster_offline_task() -> None:
                    try:
                        from app.core.redis import ha_cluster

                        await ha_cluster.unregister_device_owner(gb_id)
                        await ha_cluster.broadcast_device_change(gb_id, "status_changed", {"status": "offline"})
                    except Exception as e:
                        logger.warning(f"HA cluster unregister_device_owner failed for {gb_id}: {e}")

                _bg_create_task(_ha_cluster_offline_task())
                _bg_create_task(_cleanup_device_resources(gb_id))
        else:
            _log_with_trace("info", f"Device {gb_id} registered successfully", message)

            is_new_asset = False
            if not asset:
                allowed, limit, current = await check_device_quota(session, "default")
                if not allowed:
                    _log_with_trace(
                        "warning",
                        f"Device quota exceeded for tenant=default: current={current}, limit={limit}",
                        message,
                    )
                    resp = create_response(message, 403, "Forbidden - Device Quota Exceeded", received_addr=addr)
                    await send_response(transport, proto, addr, resp)
                    return

                # --- IP Spam Check & Auto Discovery ---
                real_ip = addr[0]
                # Check Auto Discovery setting
                if not settings.ENABLE_AUTO_DISCOVERY:
                    _log_with_trace("warning", f"Auto-discovery disabled, rejecting unknown device: {gb_id}", message)
                    resp = create_response(message, 403, "Forbidden - Auto Discovery Disabled", received_addr=addr)
                    await send_response(transport, proto, addr, resp)
                    return

                one_hour_ago = now - datetime.timedelta(hours=1)
                recent_devices_count = await session.scalar(
                    select(func.count(Asset.id)).where(Asset.ip_addr == real_ip, Asset.created_at >= one_hour_ago)
                )
                # 先阻断再创建：>= 10 时直接拒绝，不创建任何资产
                if recent_devices_count >= 10:
                    _log_with_trace(
                        "warning",
                        f"IP {real_ip} registered {recent_devices_count} devices in past hour, blocking new registration of {gb_id}.",
                        message,
                    )

                    from app.models.ip_blacklist import IpBlacklist

                    exist_bl = await session.scalar(select(IpBlacklist).where(IpBlacklist.ip == real_ip))
                    if not exist_bl:
                        session.add(IpBlacklist(ip=real_ip, reason="Auto-blocked: 10+ device registrations from same IP within 1 hour"))  # 国际化
                        await session.commit()

                        from app.sip.server import sip_server

                        if hasattr(sip_server, "reload_ip_blacklist"):
                            _bg_create_task(sip_server.reload_ip_blacklist())

                    resp = create_response(message, 403, "Forbidden - Too Many Devices From This IP", received_addr=addr)
                    await send_response(transport, proto, addr, resp)
                    return
                # --- End IP Spam Check ---

                # 未知设备接管：自动创建设备
                _log_with_trace("info", f"Auto-discovered and taking over unknown device: {gb_id}", message)
                asset = Asset(
                    gb_id=gb_id, name=f"Auto_Discovered_{gb_id}", decrypted_password=settings.SIP_DEFAULT_PASSWORD or "", tenant_id="default"
                )  # GB28181协议 — 自动发现设备使用SIP默认密码
                session.add(asset)
                is_new_asset = True

            if is_new_asset:
                asset.status = 1
                # 兼容下级平台指定的非标端口（如15063）或NAT穿透的真实地址
                asset.ip_addr = real_ip
                asset.port = real_port
                asset.transport = proto
                asset.register_time = now
                asset.last_keepalive = now
                asset.expires = expires_int

                # S-04: 修复自动发现设备竞态条件 — 两个并发 REGISTER 可能同时创建相同 gb_id 的 Asset
                # 捕获 IntegrityError 后回滚并重新查询已存在的 Asset，作为已知设备更新
                try:
                    await session.commit()
                except _SqlaIntegrityError:
                    await session.rollback()
                    _existing = (await session.execute(select(Asset).where(Asset.gb_id == gb_id))).scalars().first()
                    if _existing:
                        logger.info(f"S-04: Auto-discovery race resolved for {gb_id}, using existing Asset")
                        asset = _existing
                        asset.status = 1
                        asset.ip_addr = real_ip
                        asset.port = real_port
                        asset.transport = proto
                        asset.register_time = now
                        asset.last_keepalive = now
                        asset.expires = expires_int
                        await session.commit()
                    else:
                        raise
            else:
                from app.sip.storm_handler import enqueue_register_update

                enqueue_register_update(gb_id, real_ip, real_port, proto, expires_int)

            if getattr(sip_commander_module, "sip_commander", None):
                _bg_create_task(_schedule_device_catalog_retry(gb_id, ((real_ip, real_port), proto, transport)))
                _bg_create_task(sip_commander_module.sip_commander.send_mobile_position_subscribe(gb_id, ((real_ip, real_port), proto, transport)))
                _bg_create_task(sip_commander_module.sip_commander.send_time_sync(gb_id, ((real_ip, real_port), proto, transport)))

                # R24-04: 报警订阅改为后台任务，避免在 DB session 内 await SIP 发送（2-5s 阻塞）
                async def _alarm_subscribe_task() -> None:
                    try:
                        await sip_commander_module.sip_commander.send_alarm_subscribe(
                            device_id=gb_id,
                            gb_domain=settings.SIP_DOMAIN,
                            sip_id=settings.SIP_ID,
                            sip_domain=settings.SIP_DOMAIN,
                            device_host=real_ip,
                            device_port=real_port,
                            expires=3600,
                            transport=proto,
                        )
                        logger.info(f"Auto-subscribed alarm events for device {gb_id}")
                    except Exception as e:
                        logger.warning(f"Failed to auto-subscribe alarm for {gb_id}: {e}")

                _bg_create_task(_alarm_subscribe_task())

            _bg_create_task(plugin_manager.emit(HOOK_ON_DEVICE_REGISTER, gb_id))

            # R24-04: ha_cluster Redis I/O 改为后台任务，避免在 DB session 内阻塞
            async def _ha_cluster_online_task() -> None:
                try:
                    from app.core.redis import ha_cluster

                    await ha_cluster.register_device_owner(gb_id)
                    await ha_cluster.broadcast_device_change(gb_id, "status_changed", {"status": "online"})
                except Exception as e:
                    logger.warning(f"HA cluster register_device_owner failed for {gb_id}: {e}")

            _bg_create_task(_ha_cluster_online_task())

        resp = create_response(message, 200, received_addr=addr)
        resp.headers["Date"] = _sip_date_gmt(now)
        resp.headers["Expires"] = str(expires_int)
        contact_in = (message.get_header("Contact") or message.get_header("m") or "").strip()
        resp.headers["Contact"] = _rewrite_register_contact(contact_in, (real_ip, real_port), gb_id, expires_int)
        resp.headers["Server"] = settings.PROJECT_NAME
        _sip_debug_log("register_ok_device", message, {"gb_id": gb_id, "expires": expires_int})
        await send_response(transport, proto, addr, resp)
        if register_call_id and expires_int > 0:
            try:
                backend = get_sip_state_backend()
                if hasattr(backend, "record_register_call_id"):
                    await backend.record_register_call_id(gb_id, register_call_id, ttl=expires_int + 60)
            except Exception as cache_err:
                logger.warning(f"Failed to cache successful device REGISTER identity: {cache_err}")


async def handle_message_request(message: SipMessage, addr: tuple, proto: str, transport):
    # Emit SIP Receive Hook
    _bg_create_task(plugin_manager.emit(HOOK_ON_SIP_RECEIVE, message, addr, proto))
    _sip_debug_log("message_received", message, {"proto": proto, "addr": str(addr)})

    content_type = message.get_header("Content-Type")
    from_uri = message.from_header
    gb_id = ""
    if "sip:" in from_uri:
        gb_id = from_uri.split("sip:")[1].split("@")[0]

    body = message.body
    looks_like_xml = bool(
        body
        and body.strip()
        and (  # C-30 增加body.strip()检查，防止空字符串误判为XML
            (content_type and "xml" in str(content_type).lower()) or "<?xml" in body or "<Notify" in body or "<Query" in body or "<Response" in body
        )
    )
    root = parse_xml(body) if looks_like_xml else None
    cmd_type = get_xml_text(root, "CmdType") if root is not None else ""
    root_name = local_name(root.tag).lower() if root is not None else ""

    # FIX [2026-07-22 P0]: 在 MESSAGE 入口添加 INFO 级别诊断日志
    # SIP_DEBUG_TRACE_ENABLED 默认关闭，导致 _sip_debug_log 不输出。
    # 这里用无条件 logger.info 确保每条收到的 MESSAGE 都有日志记录，
    # 便于诊断"通道未注册/同步超时"等问题（如 EasyGBS 是否返回了 Catalog Response）。
    logger.info(
        f"[MESSAGE_RECV] from={addr[0]}:{addr[1]} proto={proto} gb_id={gb_id} "
        f"cmd_type={cmd_type or '(non-xml)'} root={root_name or '(none)'} "
        f"content_type={content_type or '(none)'} body_len={len(body or '')}"
    )

    # 优先按 XML 结构识别，避免部分平台 Content-Type 不规范导致漏处理
    if root is not None:
        if cmd_type == "Keepalive":
            keepalive_gb_id = get_xml_text(root, "DeviceID") or gb_id

            # FIX [2026-07-22 P0]: 缓存设备最后已知传输地址（源 IP:port + 协议）。
            # 用于同步通道 API 的最终兜底：当 Asset.ip_addr 和 ParentPlatform.server_ip
            # 都为空时，从 Keepalive 的源地址获取设备地址。
            if keepalive_gb_id and addr and len(addr) >= 2:
                if len(_device_last_seen_addr) >= _DEVICE_LAST_SEEN_ADDR_MAX:
                    _device_last_seen_addr.pop(next(iter(_device_last_seen_addr)), None)
                _device_last_seen_addr[keepalive_gb_id] = (addr[0], addr[1], proto)

            # FIX [2026-07-17 P1-B1]: 校验 Keepalive SN 单调性（GB28181 §A.1），
            # 检测重放攻击/设备重启/SN 回绕。仅告警不拒绝，保持与重启设备的兼容性。
            # FIX [2026-07-22 P2]: 部分平台（如 EasyGBS 多线程各持 SN 计数）同一设备的
            # 心跳 SN 来自多条交织序列，last-SN 单调性检查会持续误报 WARNING。
            # 改为：仅"精确重复 SN"（滑动窗口内命中）判定疑似重放并 WARNING；
            # 单纯 SN 回退降级为 INFO（设备重启/回绕/厂商怪癖），保留诊断价值。
            _ka_sn_text = get_xml_text(root, "SN") or ""
            try:
                _ka_sn = int(_ka_sn_text) if _ka_sn_text else 0
            except (ValueError, TypeError):
                _ka_sn = 0
            if _ka_sn > 0:
                _recent_sns = _keepalive_recent_sn.get(keepalive_gb_id)
                _last_sn = _keepalive_last_sn.get(keepalive_gb_id, 0)
                if _recent_sns is not None and _ka_sn in _recent_sns:
                    logger.warning(
                        f"[Keepalive] Duplicate SN for {keepalive_gb_id}: SN={_ka_sn} "
                        f"seen within last {_KEEPALIVE_RECENT_SN_WINDOW} keepalives (possible replay attack)"
                    )
                elif _last_sn > 0 and _ka_sn < _last_sn:
                    logger.info(
                        f"[Keepalive] SN rollback for {keepalive_gb_id}: "
                        f"received SN={_ka_sn} < last SN={_last_sn} "
                        f"(device reboot / SN wraparound / vendor multi-sequence SN)"
                    )
                _record_keepalive_sn(keepalive_gb_id, _ka_sn)

            from app.sip.storm_handler import should_skip_keepalive_db_update, enqueue_keepalive_update

            # P1-fix [2026-07-17]: 立即返回 200 OK，DB 操作改为 fire-and-forget
            # 原实现中 200 OK 在 DB 操作之后发送，高并发心跳场景下 DB 阻塞会导致响应延迟，
            # 设备可能因超时重传，加剧风暴。GB28181 要求 keepalive 响应立即返回。
            resp = create_response(message, 200, received_addr=addr)
            await send_response(transport, proto, addr, resp)

            # Smooth out keepalive storms
            skip_db = await should_skip_keepalive_db_update(keepalive_gb_id, addr[0], addr[1])

            if not skip_db:
                # Instead of hitting DB directly, enqueue it
                enqueue_keepalive_update(keepalive_gb_id, addr[0], addr[1], proto)

                # 异步更新平台运行时缓存（不阻塞响应）
                async def _update_platform_keepalive_runtime():
                    try:
                        async with AsyncSessionLocal() as session:
                            matched_platforms = (
                                (
                                    await session.execute(
                                        select(ParentPlatform).where(
                                            (ParentPlatform.server_gb_id == keepalive_gb_id) | (ParentPlatform.client_gb_id == keepalive_gb_id)
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            for p in matched_platforms:
                                await _patch_platform_runtime(
                                    p,
                                    {
                                        "inbound.keepalive.last_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                                        "inbound.keepalive.last_gb_id": keepalive_gb_id,
                                        "inbound.keepalive.last_addr": str(addr),
                                        "inbound.keepalive.last_transport": str(proto or ""),
                                    },
                                )
                    except Exception as _ka_err:
                        logger.warning(f"Async platform keepalive runtime update failed for {keepalive_gb_id}: {_ka_err}")

                _bg_create_task(_update_platform_keepalive_runtime(), name=f"ka_platform_update:{keepalive_gb_id}")
            return

        elif cmd_type == "Catalog":
            # GB28181：Catalog 同时可能是 Query（需要回复 Catalog Response）或 Response（需要解析更新本地资源）
            is_query = root_name == "query"
            if is_query:
                resp = create_response(message, 200)
                await send_response(transport, proto, addr, resp)
                _sip_debug_log(
                    "message_catalog_query_ack",
                    message,
                    {
                        "gb_id": gb_id,
                        "sn": get_xml_text(root, "SN"),
                        "query_device_id": get_xml_text(root, "DeviceID"),
                    },
                )

                sn_text = get_xml_text(root, "SN") if root is not None else ""
                device_id_query = get_xml_text(root, "DeviceID") if root is not None else ""
                sn_override: int | None = None
                try:
                    sn_override = int(sn_text) if sn_text else None
                except Exception as _sn_err:
                    logger.warning(f"Failed to parse SN value: {_sn_err}")  # W-10 吞异常改为日志
                    sn_override = None

                async with AsyncSessionLocal() as session:
                    platform_stmt = select(ParentPlatform).where(ParentPlatform.server_gb_id == gb_id)
                    platform_result = await session.execute(platform_stmt)
                    platform = platform_result.scalars().first()
                    if not platform:
                        platform_stmt = select(ParentPlatform).where(ParentPlatform.client_gb_id == gb_id)
                        platform_result = await session.execute(platform_stmt)
                        platform = platform_result.scalars().first()

                    if platform and platform.enable:
                        await _patch_platform_runtime(
                            platform,
                            {
                                "inbound.catalog.query_received_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                                "inbound.catalog.query_sn": str(sn_text or ""),
                                "inbound.catalog.query_device_id": str(device_id_query or ""),
                                "inbound.catalog.query_from_gb_id": gb_id,
                            },
                        )
                        _sip_debug_log("message_catalog_query_push", message, {"gb_id": gb_id, "platform_id": platform.id})
                        _bg_create_task(
                            _push_catalog_to_platform(
                                platform_id=platform.id,
                                client_gb_id=platform.client_gb_id,
                                server_gb_id=platform.server_gb_id,
                                server_ip=platform.server_ip,
                                server_port=platform.server_port,
                                proto=proto,
                                transport=transport,
                                addr=addr,
                                sn_override=sn_override,
                                response_device_id=device_id_query or None,
                                tenant_id=platform.tenant_id or "default",
                            )
                        )
                return

            # 否则按 Catalog Response 解析
            resp = create_response(message, 200)
            await send_response(transport, proto, addr, resp)
            response_device_id = (get_xml_text(root, "DeviceID") or "").strip() or gb_id
            _sum_num = get_xml_text(root, "SumNum") or ""
            # FIX [2026-07-22 P0]: Catalog Response 关键诊断日志（无条件输出）
            logger.info(
                f"[CATALOG_RESPONSE] from={addr[0]}:{addr[1]} gb_id={gb_id} "
                f"response_device_id={response_device_id} sn={get_xml_text(root, 'SN')} "
                f"sum_num={_sum_num} body_len={len(body or '')}"
            )
            _sip_debug_log(
                "message_catalog_response",
                message,
                {
                    "gb_id": gb_id,
                    "response_device_id": response_device_id,
                    "sn": get_xml_text(root, "SN"),
                    "sum_num": _sum_num,
                },
            )
            async with AsyncSessionLocal() as session:
                platform = (
                    (
                        await session.execute(
                            select(ParentPlatform).where((ParentPlatform.server_gb_id == gb_id) | (ParentPlatform.client_gb_id == gb_id))
                        )
                    )
                    .scalars()
                    .first()
                )
            if platform:
                await _patch_platform_runtime(
                    platform,
                    {
                        "inbound.catalog.response_received_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        "inbound.catalog.response_sn": str(get_xml_text(root, "SN") or ""),
                        "inbound.catalog.response_sum_num": str(get_xml_text(root, "SumNum") or ""),
                        "inbound.catalog.response_from_gb_id": gb_id,
                    },
                )
            await patch_device_catalog_runtime(
                response_device_id,
                {
                    "catalog.last_response_at": utc_now_iso(),
                    "catalog.sync_state": "response_received",
                    "catalog.last_error": "",
                },
            )

            # FIX [2026-08-11 P1]: 包装 handle_catalog_response 添加异常处理，
            # 原实现通过 _bg_create_task 调用，异常时 catalog.sync_state 永久停留在
            # "response_received"，前端显示"同步中"永不完成，运维人员无法感知失败。
            async def _safe_handle_catalog_response(_body: str, _device_id: str):
                try:
                    await handle_catalog_response(_body, _device_id)
                except Exception as _catalog_err:
                    logger.opt(exception=True).error(f"[CATALOG_HANDLE_ERROR] device={_device_id} error={_catalog_err}")
                    try:
                        await patch_device_catalog_runtime(
                            _device_id,
                            {
                                "catalog.sync_state": "error",
                                "catalog.last_error": f"handle_failed: {_catalog_err}",
                                "catalog.progress": 100,
                            },
                        )
                    except Exception as _patch_err:
                        logger.error(f"[CATALOG_HANDLE_ERROR] Failed to patch runtime for {_device_id}: {_patch_err}")

            _bg_create_task(_safe_handle_catalog_response(body, response_device_id))
            return

        elif cmd_type == "RecordInfo":
            resp = create_response(message, 200)
            await send_response(transport, proto, addr, resp)
            _sip_debug_log("message_record_info", message, {"gb_id": gb_id})

            if root_name == "query":
                is_cascade = False
                try:
                    async with AsyncSessionLocal() as session:
                        platform = (await session.execute(select(ParentPlatform).where(ParentPlatform.server_gb_id == gb_id))).scalars().first()
                        if platform:
                            is_cascade = True
                except Exception as e:
                    # 级联目录查询异常不再静默吞没，记录warning日志
                    logger.warning(f"Cascade record query check failed for {gb_id}: {e}")
                if is_cascade:
                    channel_id = get_xml_text(root, "DeviceID") or gb_id
                    start_time = get_xml_text(root, "StartTime") or ""
                    end_time = get_xml_text(root, "EndTime") or ""
                    query_type = get_xml_text(root, "Type") or "all"
                    sn = get_xml_text(root, "SN") or "0"
                    import app.services.platform_service as _ps_mod

                    svc = getattr(_ps_mod, "platform_service", None)
                    if svc:
                        ok = await svc.forward_cascade_record_query(platform, channel_id, start_time, end_time, query_type, sn)
                        if ok:
                            logger.info(f"[MESSAGE] Forwarded cascade RecordInfo query from {gb_id} for channel {channel_id}")
                        else:
                            logger.warning(f"[MESSAGE] Failed to forward cascade RecordInfo query from {gb_id} for channel {channel_id}")
                    else:
                        logger.warning("[MESSAGE] PlatformService not available for cascade RecordInfo forwarding")
                else:
                    _bg_create_task(handle_record_info_response(body, gb_id))
            else:
                _bg_create_task(handle_record_info_response(body, gb_id))
            return

        elif cmd_type == "DirectoryInfo":
            # GB28181-2022 文件目录检索响应
            resp = create_response(message, 200)
            await send_response(transport, proto, addr, resp)
            _sip_debug_log("message_directory_info", message, {"gb_id": gb_id})
            try:
                # FIX: [2026-08-22 PN] catalog_data_manager 定义在 app.sip.catalog_data_manager，
                # app.sip.catalog 从未导出该符号 → ImportError 被吞，响应永远不进 data_manager
                from app.sip.catalog_data_manager import catalog_data_manager

                await catalog_data_manager.put(gb_id, cmd_type, body)
            except Exception as e:
                logger.warning(f"Failed to route DirectoryInfo response to catalog_data_manager: {e}")
            return

        elif cmd_type == "AlarmCodeResponse":
            # GB28181-2022 布防报警分类响应
            resp = create_response(message, 200)
            await send_response(transport, proto, addr, resp)
            _sip_debug_log("message_alarm_code_response", message, {"gb_id": gb_id})
            try:
                # FIX: [2026-08-22 PN] catalog_data_manager 定义在 app.sip.catalog_data_manager，
                # app.sip.catalog 从未导出该符号 → ImportError 被吞，响应永远不进 data_manager
                from app.sip.catalog_data_manager import catalog_data_manager

                await catalog_data_manager.put(gb_id, cmd_type, body)
            except Exception as e:
                logger.warning(f"Failed to route AlarmCodeResponse response to catalog_data_manager: {e}")
            return

        elif cmd_type == "Alarm":
            resp = create_response(message, 200)
            await send_response(transport, proto, addr, resp)
            _sip_debug_log("message_alarm", message, {"gb_id": gb_id})
            _bg_create_task(handle_alarm_notify(body, gb_id))
            return

        elif cmd_type == "MobilePosition":
            resp = create_response(message, 200)
            await send_response(transport, proto, addr, resp)
            _sip_debug_log("message_mobile_position", message, {"gb_id": gb_id})
            _bg_create_task(handle_mobile_position_notify(body, gb_id))
            return

        elif cmd_type == "MediaStatus":
            resp = create_response(message, 200)
            await send_response(transport, proto, addr, resp)
            _sip_debug_log("message_media_status", message, {"gb_id": gb_id})
            _bg_create_task(handle_media_status_notify(body, gb_id))
            return

        elif cmd_type == "DeviceControl":
            device_id_xml = get_xml_text(root, "DeviceID") or gb_id
            sn = get_xml_text(root, "SN") or "0"
            ptz_cmd_elem = None
            for tag_name in ("PTZCmd", "TeleBoot", "RecordCmd", "GuardCmd", "AlarmCmd", "DragZoomIn", "DragZoomOut", "HomePosition"):
                child = root.find(f".//{tag_name}")
                if child is not None and (child.text or "").strip():
                    ptz_cmd_elem = child
                    break
            if ptz_cmd_elem is not None:
                tag = local_name(ptz_cmd_elem.tag)
                inner_xml = f"<{tag}>{ptz_cmd_elem.text.strip()}</{tag}>"
                is_cascade = False
                try:
                    async with AsyncSessionLocal() as session:
                        platform = (await session.execute(select(ParentPlatform).where(ParentPlatform.server_gb_id == gb_id))).scalars().first()
                        if platform:
                            is_cascade = True
                except Exception as e:
                    # 级联设备控制查询异常不再静默吞没，记录warning日志
                    logger.warning(f"Cascade device control check failed for {gb_id}: {e}")
                if is_cascade:
                    import app.services.platform_service as _ps_mod

                    svc = getattr(_ps_mod, "platform_service", None)
                    if svc:
                        ok = await svc.forward_cascade_device_control(device_id_xml, inner_xml, sn)
                        if ok:
                            logger.info(f"[MESSAGE] Forwarded cascade DeviceControl from {gb_id} for channel {device_id_xml}")
                        else:
                            logger.warning(f"[MESSAGE] Failed to forward cascade DeviceControl from {gb_id} for channel {device_id_xml}")
                    else:
                        logger.warning("[MESSAGE] PlatformService not available for cascade DeviceControl forwarding")
                else:
                    try:
                        # FIX: [2026-08-22 PN] catalog_data_manager 定义在 app.sip.catalog_data_manager，
                        # app.sip.catalog 从未导出该符号 → ImportError 被吞，响应永远不进 data_manager
                        from app.sip.catalog_data_manager import catalog_data_manager

                        await catalog_data_manager.put(device_id_xml, "DeviceControl", body)
                    except Exception as e:
                        logger.warning(f"Failed to route DeviceControl to catalog_data_manager: {e}")
            resp = create_response(message, 200)
            await send_response(transport, proto, addr, resp)
            _sip_debug_log("message_device_control", message, {"gb_id": gb_id, "channel": device_id_xml})
            return

        elif cmd_type in ("DeviceInfo", "DeviceStatus", "ConfigDownload", "PresetQuery", "DragZoomIn", "DragZoomOut", "HomePosition"):
            resp = create_response(message, 200)
            await send_response(transport, proto, addr, resp)
            _sip_debug_log(f"message_{cmd_type.lower()}", message, {"gb_id": gb_id, "cmd_type": cmd_type})
            # 处理 ConfigDownload 响应，记录配置内容
            if cmd_type == "ConfigDownload":
                inner_xml = body[:200] if body else ""
                logger.info(f"ConfigDownload response from {gb_id}: {inner_xml}")
            # Check if this is a cascade query from upstream platform
            is_cascade_query = False
            try:
                async with AsyncSessionLocal() as session:
                    platform = (await session.execute(select(ParentPlatform).where(ParentPlatform.server_gb_id == gb_id))).scalars().first()
                    if platform:
                        is_cascade_query = True
            except Exception as e:
                logger.warning(f"Cascade query check failed for {gb_id}: {e}")
            if is_cascade_query and cmd_type == "ConfigDownload":
                device_id_xml = get_xml_text(root, "DeviceID") or gb_id
                config_type = get_xml_text(root, "ConfigType") or "BasicParam"
                sn = get_xml_text(root, "SN") or "0"
                import app.services.platform_service as _ps_mod

                svc = getattr(_ps_mod, "platform_service", None)
                if svc:
                    ok = await svc.forward_cascade_config_download(device_id_xml, config_type, sn)
                    if ok:
                        logger.info(f"[MESSAGE] Forwarded cascade ConfigDownload from {gb_id} for channel {device_id_xml}")
                    else:
                        logger.warning(f"[MESSAGE] Failed to forward cascade ConfigDownload from {gb_id} for channel {device_id_xml}")
            # FIX [2026-11-20 P1] (wvp #1549 同款修复):上级的预置位查询(PresetQuery/HomePosition,
            # <Query> 根)原先只回 200 存库不转发,上级查不到下级通道预置位。转发给真实设备,
            # 设备响应由 forward_cascade_preset_response 按 SN 映射回传上级。
            elif is_cascade_query and cmd_type in ("PresetQuery", "HomePosition") and root_name == "query":
                preset_device_id = get_xml_text(root, "DeviceID") or gb_id
                preset_sn = get_xml_text(root, "SN") or "0"
                import app.services.platform_service as _ps_mod

                svc = getattr(_ps_mod, "platform_service", None)
                # is_cascade_query=True 蕴含上方 try 内 platform 已成功绑定
                if svc and is_cascade_query and platform is not None:
                    ok = await svc.forward_cascade_preset_query(platform, preset_device_id, cmd_type, preset_sn)
                    if ok:
                        logger.info(f"[MESSAGE] Forwarded cascade {cmd_type} from {gb_id} for channel {preset_device_id}")
                    else:
                        logger.warning(f"[MESSAGE] Failed to forward cascade {cmd_type} from {gb_id} for channel {preset_device_id}")
            elif root_name == "response" and cmd_type in ("PresetQuery", "HomePosition"):
                # 设备侧预置位查询响应:存在待回传映射时按 SN 中继给上级(无映射则静默跳过,
                # 本平台自身的查询响应仍走下方 catalog_data_manager)
                import app.services.platform_service as _ps_mod

                svc = getattr(_ps_mod, "platform_service", None)
                if svc:
                    try:
                        preset_local_sn = int(get_xml_text(root, "SN") or 0)
                    except (TypeError, ValueError):
                        preset_local_sn = 0
                    if preset_local_sn:
                        await svc.forward_cascade_preset_response(preset_local_sn, body)
            try:
                # FIX: [2026-08-22 PN] catalog_data_manager 定义在 app.sip.catalog_data_manager，
                # app.sip.catalog 从未导出该符号 → ImportError 被吞，响应永远不进 data_manager
                from app.sip.catalog_data_manager import catalog_data_manager

                await catalog_data_manager.put(gb_id, cmd_type, body)
            except Exception as e:
                logger.warning(f"Failed to route {cmd_type} response to catalog_data_manager: {e}")
            return

        elif cmd_type == "ConfigSet":
            # 处理 ConfigSet 响应
            resp = create_response(message, 200)
            await send_response(transport, proto, addr, resp)
            result = get_xml_text(root, "Result")
            logger.info(f"ConfigSet response from {gb_id}: Result={result}")
            _sip_debug_log("message_configset", message, {"gb_id": gb_id, "result": result})
            try:
                # FIX: [2026-08-22 PN] catalog_data_manager 定义在 app.sip.catalog_data_manager，
                # app.sip.catalog 从未导出该符号 → ImportError 被吞，响应永远不进 data_manager
                from app.sip.catalog_data_manager import catalog_data_manager

                await catalog_data_manager.put(gb_id, cmd_type, body)
            except Exception as e:
                logger.warning(f"Failed to route ConfigSet response to catalog_data_manager: {e}")
            return

        elif cmd_type == "TimeSync":
            # GB28181协议 — 处理时间同步响应
            resp = create_response(message, 200)
            await send_response(transport, proto, addr, resp)
            inner_xml = body[:200] if body else ""
            logger.info(f"TimeSync response from {gb_id}: {inner_xml}")
            _sip_debug_log("message_timesync", message, {"gb_id": gb_id, "cmd_type": cmd_type})
            return

        elif cmd_type == "ConfigUpload":
            # 实现ConfigUpload设备配置设置/下发
            resp = create_response(message, 200)
            await send_response(transport, proto, addr, resp)
            result = get_xml_text(root, "Result")
            logger.info(f"ConfigUpload response from {gb_id}: Result={result}")
            _sip_debug_log("message_configupload", message, {"gb_id": gb_id, "result": result})
            try:
                # FIX: [2026-08-22 PN] catalog_data_manager 定义在 app.sip.catalog_data_manager，
                # app.sip.catalog 从未导出该符号 → ImportError 被吞，响应永远不进 data_manager
                from app.sip.catalog_data_manager import catalog_data_manager

                await catalog_data_manager.put(gb_id, cmd_type, body)
            except Exception as e:
                logger.warning(f"Failed to route ConfigUpload response to catalog_data_manager: {e}")
            return

        elif cmd_type == "Broadcast":
            # FIX [2026-07-17 P1]: 补齐 Broadcast CmdType 处理（GB28181-2016 §A.2.2 语音广播）
            # 上级平台向下级发送 Broadcast MESSAGE 后，下级应答 200 OK；
            # 当本平台作为下级平台收到上级 Broadcast 请求时，需转发给目标设备。
            resp = create_response(message, 200)
            await send_response(transport, proto, addr, resp)
            _sip_debug_log("message_broadcast", message, {"gb_id": gb_id})
            broadcast_device_id = get_xml_text(root, "DeviceID") or gb_id
            broadcast_source_id = get_xml_text(root, "SourceID") or ""
            broadcast_target_id = get_xml_text(root, "TargetID") or broadcast_device_id
            sn_val = get_xml_text(root, "SN") or "0"
            # 检查是否来自上级平台（级联场景），若是则转发给目标设备
            is_cascade_broadcast = False
            try:
                async with AsyncSessionLocal() as session:
                    platform = (await session.execute(select(ParentPlatform).where(ParentPlatform.server_gb_id == gb_id))).scalars().first()
                    if platform:
                        is_cascade_broadcast = True
            except Exception as e:
                logger.warning(f"Cascade broadcast check failed for {gb_id}: {e}")
            if is_cascade_broadcast:
                import app.services.platform_service as _ps_mod

                svc = getattr(_ps_mod, "platform_service", None)
                if svc:
                    ok = await svc.forward_cascade_broadcast(gb_id, broadcast_target_id, broadcast_source_id, sn_val, body)
                    if ok:
                        logger.info(f"[MESSAGE] Forwarded cascade Broadcast from {gb_id} for device {broadcast_target_id}")
                    else:
                        logger.warning(f"[MESSAGE] Failed to forward cascade Broadcast from {gb_id} for device {broadcast_target_id}")
                else:
                    logger.warning("[MESSAGE] PlatformService not available for cascade Broadcast forwarding")
            else:
                # 非级联场景：将 Broadcast 请求路由到 catalog_data_manager 供上层处理
                try:
                    # FIX: [2026-08-22 PN] catalog_data_manager 定义在 app.sip.catalog_data_manager，
                    # app.sip.catalog 从未导出该符号 → ImportError 被吞，响应永远不进 data_manager
                    from app.sip.catalog_data_manager import catalog_data_manager

                    await catalog_data_manager.put(broadcast_device_id, "Broadcast", body)
                except Exception as e:
                    logger.warning(f"Failed to route Broadcast to catalog_data_manager: {e}")
            return

    # FIX [2026-07-17 P1]: 非法 XML 必须返回 400 而非 200（RFC 3261 §8.2.6.2 + GB28181 §A.2）
    # - body 看起来像 XML 但 parse_xml 返回 None（格式错误）→ 400 Bad Request
    # - body 是 XML 且有 CmdType 但未被处理 → 200 OK（兼容设备自定义扩展）
    # - body 非 XML → 200 OK（兼容纯文本心跳/保活）
    if body and looks_like_xml and root is None:
        # FIX [2026-07-22 P0]: 记录原始 XML 内容（截断到 2000 字符）便于排查
        _orig_xml_snippet = ""
        try:
            _orig_xml_snippet = str(body)[:2000]
        except Exception:
            _orig_xml_snippet = "(failed to extract body)"
        logger.warning(f"[MESSAGE] Malformed XML body from {gb_id}, replying 400 Bad Request | original_xml_snippet=[{_orig_xml_snippet}]")
        _sip_debug_log("message_malformed_xml_400", message, {"gb_id": gb_id, "cmd_type": cmd_type or "", "body_snippet": _orig_xml_snippet[:500]})
        resp = create_response(message, 400, received_addr=addr)
        await send_response(transport, proto, addr, resp)
        return

    resp = create_response(message, 200, received_addr=addr)
    if cmd_type:
        logger.warning(f"[MESSAGE] Unhandled CmdType={cmd_type} from {gb_id}, replying 200 OK")
    elif body and looks_like_xml:
        logger.warning(f"[MESSAGE] Unrecognized XML MESSAGE from {gb_id} (no CmdType), replying 200 OK")
    else:
        logger.warning(f"[MESSAGE] Unrecognized MESSAGE from {gb_id}, replying 200 OK")
    _sip_debug_log("message_fallback_200", message, {"gb_id": gb_id, "cmd_type": cmd_type or ""})
    await send_response(transport, proto, addr, resp)


async def handle_mobile_position_notify(xml_body: str, device_id: str):
    """
    Parse MobilePosition NOTIFY and update coordinates
    """
    root = parse_xml(xml_body)
    if root is None:
        return

    longitude = get_xml_text(root, "Longitude")
    latitude = get_xml_text(root, "Latitude")
    time_str = get_xml_text(root, "Time")
    speed = get_xml_text(root, "Speed")
    direction = get_xml_text(root, "Direction")
    altitude = get_xml_text(root, "Altitude")

    if longitude and latitude:
        try:
            # Parse time
            # FIX [2026-11-20 P1] (wvp #1940 同源补强):设备时间格式五花八门
            # (T/空格分隔、毫秒、时区偏移、Z 后缀),原先只支持一种严格格式,
            # 其余全部静默丢弃真实时间换成当前时间。改为逐级容错解析。
            pos_time = None
            if time_str:
                _t = time_str.strip()
                try:
                    pos_time = datetime.datetime.fromisoformat(_t.replace("Z", "+00:00"))
                except Exception:
                    for _fmt in (
                        "%Y-%m-%dT%H:%M:%S",
                        "%Y-%m-%dT%H:%M:%S.%f",
                        "%Y-%m-%d %H:%M:%S",
                        "%Y-%m-%d %H:%M:%S.%f",
                        "%Y-%m-%d",
                    ):
                        try:
                            pos_time = datetime.datetime.strptime(_t, _fmt)
                            break
                        except Exception:
                            continue
                if pos_time is not None and pos_time.tzinfo is not None:
                    # 统一转 naive UTC,与库存储语义一致
                    pos_time = pos_time.astimezone(datetime.timezone.utc).replace(tzinfo=None)
            if pos_time is None:
                pos_time = datetime.datetime.now(datetime.timezone.utc)

            async with AsyncSessionLocal() as session:
                # 1. Update Resource (latest position)
                stmt = (
                    update(Resource)
                    .where(Resource.asset_id == (select(Asset.id).where(Asset.gb_id == device_id).scalar_subquery()))
                    .values(longitude=float(longitude), latitude=float(latitude))
                )
                await session.execute(stmt)

                # 2. Insert History Record
                pos = DevicePosition(
                    device_id=device_id,
                    latitude=float(latitude),
                    longitude=float(longitude),
                    speed=float(speed) if speed else None,
                    direction=float(direction) if direction else None,
                    altitude=float(altitude) if altitude else None,
                    time=pos_time,
                )
                session.add(pos)

                await session.commit()
                logger.info(f"Updated position and saved trajectory for {device_id}: {longitude}, {latitude}")
                _bg_create_task(
                    plugin_manager.emit(HOOK_ON_MOBILE_POSITION, device_id, float(longitude), float(latitude), speed, direction, altitude, pos_time)
                )
        except Exception as e:
            logger.error(f"Error parsing MobilePosition XML: {e}")


async def handle_media_status_notify(xml_body: str, device_id: str):
    """
    Parse MediaStatus NOTIFY and handle playback end/error
    """
    from app.core.xml_utils import parse_xml, get_xml_text
    from app.services.stream_session_service import finalize_stream_session
    from app.models.stream_session import StreamSession

    root = parse_xml(xml_body)
    if root is None:
        return

    channel_id = get_xml_text(root, "DeviceID") or device_id
    notify_type = get_xml_text(root, "NotifyType")

    if notify_type in ["121", "122"]:
        logger.info(f"Received MediaStatus {notify_type} from {device_id}/{channel_id}, stopping playback.")
        try:
            async with AsyncSessionLocal() as session:
                get_xml_text(root, "SN") or ""
                stmt = (
                    select(StreamSession)
                    .where((StreamSession.app == "playback") | (StreamSession.app == "download"))
                    .join(Resource, StreamSession.resource_id == Resource.id)
                    .where(Resource.gb_id == channel_id)
                    .order_by(StreamSession.start_time.desc())
                    .limit(1)
                )
                result = await session.execute(stmt)
                stream_session = result.scalars().first()

                if stream_session:
                    ss_id = stream_session.id
                    _bg_create_task(
                        plugin_manager.emit(
                            "ON_MEDIA_STATUS",
                            {
                                "device_id": device_id,
                                "channel_id": channel_id,
                                "notify_type": notify_type,
                                "stream": str(getattr(stream_session, "stream", "") or ""),
                                "app": str(getattr(stream_session, "app", "") or ""),
                            },
                        )
                    )

                    async def _finalize_in_own_session():
                        try:
                            async with AsyncSessionLocal() as own_db:
                                ss = (await own_db.execute(select(StreamSession).where(StreamSession.id == ss_id))).scalars().first()
                                if ss:
                                    await finalize_stream_session(own_db, ss, reason=f"media_status_{notify_type}")
                        except Exception as e:
                            logger.error(f"Failed to finalize playback session {ss_id}: {e}")

                    _bg_create_task(_finalize_in_own_session())

                await session.commit()
        except Exception as e:
            logger.error(f"Error handling MediaStatus {notify_type}: {e}")


async def handle_invite_request(message: SipMessage, addr: tuple, proto: str, transport):
    """
    处理上级平台下发的 INVITE 请求（级联视频点播）。
    1. 解析请求的资源 ID (虚拟或真实)。
    2. 判断本地是否有该设备的流，若无则触发拉流。
    3. 调用 ZLM startSendRtp 向请求方推流。
    4. 回复 200 OK。
    """
    from app.core.media_nodes_db import select_best_db_node
    from app.sip.invite import sip_invite
    from app.sip.server import sip_server
    from app.services.zlm_stream_control import _get_zlm_client

    _sip_debug_log("invite_request_received", message, {"addr": str(addr)})

    # 解析来源和目标
    from_uri = message.from_header
    to_uri = message.to_header
    call_id = message.call_id
    from app.sip.invite_server_state import invite_server_state

    invite_state_key = invite_server_state.key_for_message(message)
    put_result = await invite_server_state.put(call_id, message, addr, proto, transport)
    if put_result is not None:
        return
    trying = create_response(message, 100, "Trying", received_addr=addr)
    await send_response(transport, proto, addr, trying)

    # P1-fix [2026-07-17]: SIP Session Timer (RFC 4028) — UAS 校验 Session-Expires
    # 若 Session-Expires 小于 Min-SE，响应 422 Session Interval Too Small
    try:
        from app.sip.invite_server_state import validate_session_expires_for_uas, build_422_response
        from app.core.config import settings as _settings

        _se_ok, _se_expires, _se_refresher = validate_session_expires_for_uas(message, _settings.SIP_SESSION_MIN_SE_SECONDS)
        if not _se_ok:
            _resp_422 = build_422_response(message, _settings.SIP_SESSION_MIN_SE_SECONDS)
            # 补充 Via/Contact 等传输层头域
            _resp_422.headers["Via"] = message.get_header("Via") or ""
            await send_response(transport, proto, addr, _resp_422)
            await invite_server_state.pop(invite_state_key)
            logger.info(
                f"[INVITE] Rejected with 422 (Session-Expires {_se_expires} < Min-SE {_settings.SIP_SESSION_MIN_SE_SECONDS}) call_id={call_id}"
            )
            return
    except Exception as _se_validate_err:
        # FIX [2026-07-17 P3-9]: 描述性日志替代 "silently_swallowed_exception"
        logger.warning(f"[INVITE] Session-Expires validation error call_id={call_id}: {_se_validate_err}")

    requester_id = from_uri.split("sip:")[1].split("@")[0] if "sip:" in from_uri else ""
    target_id = to_uri.split("sip:")[1].split("@")[0] if "sip:" in to_uri else ""

    upstream_from_tag = ""
    from_hdr = message.get_header("From") or ""
    m_ftag = re.search(r";\s*tag=([^;>\s]+)", from_hdr, re.IGNORECASE)
    if m_ftag:
        upstream_from_tag = m_ftag.group(1).strip()

    # P1-fix [2026-07-17]: SIP Session Timer (RFC 4028) — 检测 re-INVITE（同 Call-ID 的已存在 dialog）
    # 若为 re-INVITE，更新 session refresh 时间戳，避免 watchdog 超时误判
    if upstream_from_tag:
        try:
            from app.sip.dialog_manager import dialog_manager as _dm_reinvite

            _existing_dialogs = await _dm_reinvite.find_by_call_id(call_id)
            if _existing_dialogs:
                _bg_create_task(_dm_reinvite.update_session_refresh(call_id, upstream_from_tag), name=f"session_refresh_reinvite:{call_id}")
                logger.debug(f"[INVITE] re-INVITE detected, session refresh updated for call_id={call_id}")
        except Exception as _reinvite_err:
            # FIX [2026-07-17 P3-9]: 描述性日志替代 "silently_swallowed_exception"
            logger.warning(f"[INVITE] Failed to update session refresh for re-INVITE call_id={call_id}: {_reinvite_err}")

    sdp_body = message.body
    if not sdp_body:
        resp = create_response(message, 488, "Not Acceptable Here - Missing SDP")
        await send_response(transport, proto, addr, resp)
        await invite_server_state.pop(invite_state_key)
        return

    from app.sip.sdp import parse_sdp, pick_media, is_tcp_profile, opposite_setup, build_sdp

    parsed = parse_sdp(sdp_body, fallback_ip=addr[0])
    media = pick_media(parsed, "video") or pick_media(parsed, "audio")
    recv_ip = str((media or {}).get("connection_ip") or parsed.get("connection_ip") or "").strip()
    # FIXED-P2: SDP port 转换添加异常保护，畸形 SDP 中 port 为非数字时不崩溃
    try:
        recv_port = int((media or {}).get("port") or 0)
    except (ValueError, TypeError):
        recv_port = 0
    recv_proto = str((media or {}).get("proto") or "")
    recv_setup = (media or {}).get("setup")
    recv_ssrc = str(parsed.get("ssrc") or "").strip()
    is_tcp = is_tcp_profile(recv_proto)
    session_name = str(parsed.get("session_name") or "Play").strip()

    if not recv_ip or recv_port <= 0:
        resp = create_response(message, 400)
        await send_response(transport, proto, addr, resp)
        await invite_server_state.pop(invite_state_key)
        return
    if await invite_server_state.is_cancelled(invite_state_key):
        resp = create_response(message, 487, "Request Terminated", received_addr=addr)
        await send_response(transport, proto, addr, resp)
        await invite_server_state.pop(invite_state_key)
        return

    async with AsyncSessionLocal() as session:
        # 验证来源平台
        platform = (await session.execute(select(ParentPlatform).where(ParentPlatform.server_gb_id == requester_id))).scalars().first()
        if not platform:
            # Fallback to check if it's matching client_gb_id
            platform = (await session.execute(select(ParentPlatform).where(ParentPlatform.client_gb_id == requester_id))).scalars().first()

        # 如果设置了允许自动通过级联点播 (类似 auto-register) 或者是已知平台，放行
        if not platform and not settings.ALLOW_UNKNOWN_CASCADE_INVITE:
            # FIX: [2026-07-16] 日志限速 — 互联网扫描流量每秒产生数条未知平台 INVITE，
            # 60 秒内仅输出一次汇总，避免刷屏并掩盖真实问题。
            global _unknown_invite_log_last_ts, _unknown_invite_log_count
            _unknown_invite_log_count += 1
            _now_ts = time.time()
            if _now_ts - _unknown_invite_log_last_ts >= _UNKNOWN_INVITE_LOG_COOLDOWN_SECONDS:
                # FIX [2026-07-22 P2]: 扫描器常发送含非 ASCII/不可打印字节的伪造 From，
                # 原样写入日志会出现乱码（如 £`£`、$┐$┐），过滤为可打印字符便于阅读。
                _safe_requester = "".join(ch if 32 <= ord(ch) < 127 else "?" for ch in str(requester_id))[:64]
                logger.warning(
                    f"INVITE from unknown platform rejected (last: {_safe_requester}, "
                    f"total {_unknown_invite_log_count} in last {_UNKNOWN_INVITE_LOG_COOLDOWN_SECONDS:.0f}s). "
                    f"If your SIP port is public, consider firewalling {settings.SIP_PORT} to known device IPs only."
                )
                _unknown_invite_log_last_ts = _now_ts
                _unknown_invite_log_count = 0
            resp = create_response(message, 403)
            await send_response(transport, proto, addr, resp)
            await invite_server_state.pop(invite_state_key)
            return

        # 查找目标通道 (先按 virtual_gb_id 找，找不到再按真实 gb_id)
        # 注意: 理论上应该通过映射反查真实 resource，这里简化处理
        real_gb_id = target_id
        resource_id = None
        if platform:
            mapping = (
                (
                    await session.execute(
                        select(PlatformCatalogResource).where(
                            PlatformCatalogResource.platform_id == platform.id, PlatformCatalogResource.virtual_gb_id == target_id
                        )
                    )
                )
                .scalars()
                .first()
            )

            if mapping:
                mapped_resource = (await session.execute(select(Resource).where(Resource.id == mapping.resource_id))).scalars().first()
                if not mapped_resource:
                    resp = create_response(message, 404, "Resource Not Found", received_addr=addr)
                    await send_response(transport, proto, addr, resp)
                    await invite_server_state.pop(invite_state_key)
                    return
                real_gb_id = mapped_resource.gb_id
                resource_id = mapping.resource_id

        if not resource_id:
            res = (await session.execute(select(Resource).where(Resource.gb_id == target_id))).scalars().first()
            if res:
                resource_id = res.id

        if not resource_id:
            logger.warning(f"INVITE target not found: {target_id}")
            resp = create_response(message, 404)
            await send_response(transport, proto, addr, resp)
            await invite_server_state.pop(invite_state_key)
            return

        # 级联防雪崩与路由环路检测 (Cascade Loop Detection & Anti-Avalanche)
        # Check if the target is actually another cascade platform pushing to us (loop)
        # Or if the target is our own SIP_ID
        if target_id == settings.SIP_ID:
            logger.error(f"[Anti-Avalanche] Loop detected: Cascade INVITE target is our own SIP ID {settings.SIP_ID}")
            resp = create_response(message, 482, "Loop Detected")
            await send_response(transport, proto, addr, resp)
            await invite_server_state.pop(invite_state_key)
            return

        # Check if the target resource belongs to another platform (meaning we learned it via cascade)
        # If the requester is also a platform, this is a platform-to-platform relay which is prone to loops.
        # We should only allow it if explicitly enabled.
        if resource_id:
            res_obj = (await session.execute(select(Resource).where(Resource.id == resource_id))).scalars().first()
            if res_obj and getattr(res_obj, "asset_id", None):
                asset = (await session.execute(select(Asset).where(Asset.id == res_obj.asset_id))).scalars().first()
                # If asset is a platform (has cascade info)
                if asset and str(getattr(asset, "manufacturer", "")).startswith("Cascade_"):
                    if not settings.ALLOW_CASCADE_RELAY:
                        logger.error(f"[Anti-Avalanche] Cascade relay blocked: {requester_id} -> {target_id} (learned from another cascade)")
                        resp = create_response(message, 403, "Cascade Relay Forbidden")
                        await send_response(transport, proto, addr, resp)
                        await invite_server_state.pop(invite_state_key)
                        return

        if not await invite_server_state.is_cancelled(invite_state_key):
            ringing = create_response(message, 180, "Ringing", received_addr=addr)
            await send_response(transport, proto, addr, ringing)

        res_obj = (await session.execute(select(Resource).where(Resource.id == resource_id))).scalars().first()
        asset = None
        if res_obj and getattr(res_obj, "asset_id", None):
            asset = (await session.execute(select(Asset).where(Asset.id == res_obj.asset_id))).scalars().first()

        stream_to_send = real_gb_id
        local_stream = None
        if not asset:
            from app.models.push_channel import PushChannel
            from app.models.access_source import AccessSource

            pc = (
                (
                    await session.execute(
                        select(PushChannel).where(
                            PushChannel.gb_resource_id == resource_id,
                            PushChannel.gb_enabled,
                        )
                    )
                )
                .scalars()
                .first()
            )
            if not pc:
                resp = create_response(message, 404)
                await send_response(transport, proto, addr, resp)
                await invite_server_state.pop(invite_state_key)
                return
            src = (await session.execute(select(AccessSource).where(AccessSource.gb_resource_id == pc.gb_resource_id))).scalars().first()
            if not src or src.protocol != "RTMP":
                resp = create_response(message, 404)
                await send_response(transport, proto, addr, resp)
                await invite_server_state.pop(invite_state_key)
                return
            stream_to_send = str(getattr(pc, "stream_name", None) or "") or str(src.stream_name or src.name or src.id)
            extra = src.extra if isinstance(getattr(src, "extra", None), dict) else {}
            running_val = extra.get("runtime.rtmp.is_running")
            is_running = bool(running_val) if isinstance(running_val, bool) else str(running_val or "").lower() == "true"
            if not is_running:
                resp = create_response(message, 480)
                await send_response(transport, proto, addr, resp)
                await invite_server_state.pop(invite_state_key)
                return
        else:
            stmt_session = select(StreamSession).where(StreamSession.resource_id == resource_id)
            local_stream = (await session.execute(stmt_session)).scalars().first()

            # SDP Passthrough (RTP Media Bypass)
            if settings.CASCADE_RTP_MEDIA_BYPASS:
                logger.info(f"[Cascade] Applying RTP Media Bypass for {real_gb_id}, sending INVITE directly to device with upstream SDP.")
                transport_info = ((asset.ip_addr, asset.port), asset.transport, sip_server.get_transport(asset.ip_addr, asset.port, asset.transport))
                try:
                    from app.sip.invite import sip_invite

                    bypass_res = await sip_invite.send_cascade_invite(asset, res_obj, transport_info, sdp_body, session_name=session_name)

                    device_sdp = bypass_res.get("sdp_response", "")
                    if device_sdp:
                        resp = create_response(message, 200)
                        resp.headers["Content-Type"] = "application/sdp"
                        resp.headers["Contact"] = f"<sip:{settings.SIP_ID}@{sip_host_for_contact()}:{settings.SIP_PORT}>"
                        resp.body = device_sdp

                        to_hdr = resp.get_header("To") or ""
                        to_tag = ""
                        m = re.search(r";\s*tag=([^;>\s]+)", to_hdr, re.IGNORECASE)
                        if m:
                            to_tag = (m.group(1) or "").strip()
                        if not to_tag:
                            to_tag = secrets.token_hex(8)
                            resp.headers["To"] = f"{to_hdr};tag={to_tag}"

                        cascade_from_tag = str(bypass_res.get("from_tag") or "")
                        cascade_to_tag = str(bypass_res.get("to_tag") or to_tag)
                        cascade_call_id = str(bypass_res.get("call_id") or "")
                        cascade_ssrc = str(bypass_res.get("ssrc") or "0100000001")

                        cascade_session = StreamSession(
                            app="cascade_bypass",
                            stream=f"{real_gb_id}_bypass",
                            resource_id=resource_id,
                            asset_id=asset.id,
                            cascade_platform_id=platform.id if platform else None,
                            call_id=call_id,
                            from_tag=upstream_from_tag or "",
                            to_tag=to_tag,
                            cseq=1,
                            ssrc=cascade_ssrc,
                            protocol="UDP",
                            media_server_id="",
                            media_ip="",
                            media_port=0,
                            cascade_call_id=cascade_call_id,
                            cascade_from_tag=cascade_from_tag,
                            cascade_to_tag=cascade_to_tag,
                        )
                        session.add(cascade_session)
                        await session.commit()

                        if not await invite_server_state.claim_final_response(invite_state_key, resp):
                            if await invite_server_state.is_cancelled(invite_state_key):
                                cancelled_resp = create_response(message, 487, "Request Terminated", received_addr=addr)
                                if await invite_server_state.claim_final_response(invite_state_key, cancelled_resp):
                                    sent = await send_response(transport, proto, addr, cancelled_resp)
                                    if sent:
                                        await invite_server_state.start_2xx_retransmit(invite_state_key, cancelled_resp)
                                    else:
                                        await invite_server_state.pop(invite_state_key)
                            return
                        sent = await send_response(transport, proto, addr, resp)
                        if sent:
                            await invite_server_state.start_2xx_retransmit(invite_state_key, resp)
                        else:
                            await invite_server_state.pop(invite_state_key)
                        return

                except Exception as e:
                    logger.error(f"[Cascade] RTP Media Bypass failed: {e}, falling back to local ZLM pull.")
                    # check invite_ok before using sdp_response - if bypass failed, reply error to upstream
                    bypass_ok = bypass_res.get("invite_ok") if isinstance(bypass_res, dict) else False
                    if not bypass_ok:
                        logger.warning("[Cascade] Bypass invite_ok=False, replying 503 to upstream instead of fallback")
                        resp = create_response(message, 503)
                        await send_response(transport, proto, addr, resp)
                        await invite_server_state.pop(invite_state_key)
                        return

            if not local_stream:
                logger.info(f"Stream for {real_gb_id} not found locally, pulling from device...")
                transport_info = ((asset.ip_addr, asset.port), asset.transport, sip_server.get_transport(asset.ip_addr, asset.port, asset.transport))
                try:
                    cascade_timeout = settings.CASCADE_INVITE_TIMEOUT_SECONDS
                    invite_result = await asyncio.wait_for(
                        sip_invite.send_invite(asset, res_obj, transport_info),
                        timeout=cascade_timeout,
                    )
                    if invite_result and invite_result.get("invite_ok"):
                        stream_to_send = invite_result.get("stream", stream_to_send)
                except asyncio.TimeoutError:
                    logger.error(f"Cascade INVITE to device timed out after {cascade_timeout}s for {real_gb_id}")
                    resp = create_response(message, 504, "Gateway Timeout")
                    await send_response(transport, proto, addr, resp)
                    await invite_server_state.pop(invite_state_key)
                    return
                except Exception as e:
                    logger.error(f"Failed to pull stream from device: {e}")
                    resp = create_response(message, 500)
                    await send_response(transport, proto, addr, resp)
                    await invite_server_state.pop(invite_state_key)
                    return

        node = await select_best_db_node(session)
        if not node:
            resp = create_response(message, 500)
            await send_response(transport, proto, addr, resp)
            await invite_server_state.pop(invite_state_key)
            return
        _cascade_app = getattr(local_stream, "app", "live") if local_stream else "live"
        if await invite_server_state.is_cancelled(invite_state_key):
            resp = create_response(message, 487, "Request Terminated", received_addr=addr)
            await send_response(transport, proto, addr, resp)
            if not local_stream and asset:
                try:
                    ss = (
                        (
                            await session.execute(
                                select(StreamSession).where(
                                    StreamSession.resource_id == resource_id,
                                    StreamSession.asset_id == asset.id,
                                )
                            )
                        )
                        .scalars()
                        .first()
                    )
                    if ss:
                        from app.services.stream_session_service import finalize_stream_session

                        await finalize_stream_session(session, ss, reason="invite_cancelled_before_sendRtp")
                except Exception as cleanup_err:
                    logger.warning(f"Failed to cleanup after CANCEL (pre-startSendRtp): {cleanup_err}")
            await invite_server_state.pop(invite_state_key)
            return
        if not local_stream and asset:
            stream_ready = False
            for _ in range(30):
                try:
                    check_url = f"http://{node.host}:{node.http_port}/index/api/getMediaList"
                    check_params = {"secret": node.secret, "vhost": "__defaultVhost__", "app": _cascade_app, "stream": stream_to_send}
                    client = await _get_zlm_client()
                    # P-SEC: secret 通过 POST body 传递，避免出现在 URL/代理日志中
                    check_resp = await client.post(check_url, data=check_params, timeout=2.0)
                    check_data = check_resp.json()
                    if check_data.get("code") == 0 and check_data.get("data"):
                        stream_ready = True
                        break
                except Exception as e:
                    logger.warning(f"[Cascade] Stream readiness check failed: {e}")
                await asyncio.sleep(0.2)
            if not stream_ready:
                logger.warning(f"[Cascade] Stream {stream_to_send} not ready after 6s, proceeding anyway")

        requester_setup = str(recv_setup or "").strip().lower()
        if is_tcp and not requester_setup:
            requester_setup = "active"
        tcp_active = bool(is_tcp and requester_setup == "active")
        api_url = f"http://{node.host}:{node.http_port}/index/api/{'startSendRtpPassive' if tcp_active else 'startSendRtp'}"
        params = {
            "secret": node.secret,
            "vhost": "__defaultVhost__",
            "app": _cascade_app,
            "stream": stream_to_send,
            "ssrc": recv_ssrc or "0100000001",
            "pt": 96,
            "use_ps": "1",
            "only_audio": "0",
        }
        if not tcp_active:
            params.update(
                {
                    "dst_url": recv_ip,
                    "dst_port": recv_port,
                    "is_udp": 0 if is_tcp else 1,
                }
            )

        zlm_ret = None
        try:
            client = await _get_zlm_client()
            res = await client.post(api_url, data=params, timeout=5.0)
            zlm_ret = res.json()
            if zlm_ret.get("code") != 0:
                if tcp_active:
                    api_url2 = f"http://{node.host}:{node.http_port}/index/api/startSendRtp"
                    params2 = dict(params)
                    params2.update(
                        {
                            "dst_url": recv_ip,
                            "dst_port": recv_port,
                            "is_udp": 0,
                        }
                    )
                    res2 = await client.post(api_url2, data=params2, timeout=5.0)
                    zlm_ret2 = res2.json()
                    if zlm_ret2.get("code") == 0:
                        zlm_ret = zlm_ret2
                    else:
                        logger.warning(f"ZLM startSendRtp failed: {zlm_ret}; passive fallback failed: {zlm_ret2}")
                else:
                    logger.warning(f"ZLM startSendRtp failed: {zlm_ret}")
        except Exception as e:
            logger.error(f"Call ZLM API failed: {e}")
        if not zlm_ret or zlm_ret.get("code") != 0:
            resp = create_response(message, 500)
            await send_response(transport, proto, addr, resp)
            if not local_stream and asset:
                try:
                    ss = (
                        (
                            await session.execute(
                                select(StreamSession).where(
                                    StreamSession.resource_id == resource_id,
                                    StreamSession.asset_id == asset.id,
                                )
                            )
                        )
                        .scalars()
                        .first()
                    )
                    if ss:
                        from app.services.stream_session_service import finalize_stream_session

                        await finalize_stream_session(session, ss, reason="cascade_startSendRtp_failed")
                except Exception as cleanup_err:
                    logger.warning(f"Failed to cleanup device stream after startSendRtp failure: {cleanup_err}")
            await invite_server_state.pop(invite_state_key)
            return
        if await invite_server_state.is_cancelled(invite_state_key):
            resp = create_response(message, 487, "Request Terminated", received_addr=addr)
            await send_response(transport, proto, addr, resp)
            try:
                from app.services.zlm_stream_control import stop_rtp_pusher
                from app.core.media_nodes_db import get_db_node_by_id

                async with AsyncSessionLocal() as cancel_session:
                    db_node = await get_db_node_by_id(cancel_session, str(node.id if node else ""))
                    if db_node:
                        await stop_rtp_pusher(
                            db_node.ip, db_node.http_port, db_node.decrypted_secret, _cascade_app, stream_to_send
                        )  # P0-02: ORM 对象，decrypted_secret 解密
            except Exception as stop_err:
                logger.warning(f"Failed to stop RTP pusher after CANCEL (post-startSendRtp): {stop_err}")
            await invite_server_state.pop(invite_state_key)
            return

        # 组装响应 200 OK
        resp = create_response(message, 200)
        local_ip = sip_host_for_contact()
        local_port = (
            zlm_ret.get("local_port", recv_port) if zlm_ret and zlm_ret.get("code") == 0 else recv_port
        )  # S-03 ZLM失败时回退到recv_port而非硬编码10000

        resp_profile = "TCP/RTP/AVP" if is_tcp else "RTP/AVP"
        resp_setup = opposite_setup(str(recv_setup or "")) if is_tcp else None
        resp_sdp = build_sdp(
            origin_id=str(settings.SIP_ID),
            session_name="Play",
            connection_ip=str(local_ip),
            media_type="video",
            media_port=int(local_port),
            media_profile=resp_profile,
            direction="sendonly",
            ssrc=(recv_ssrc or "0100000001"),
            setup=resp_setup,
            extended_rtpmap=False,
        )
        resp.headers["Content-Type"] = "application/sdp"
        resp.headers["Contact"] = f"<sip:{settings.SIP_ID}@{local_ip}:{settings.SIP_PORT}>"
        resp.body = resp_sdp
        # P1-fix [2026-07-17]: SIP Session Timer (RFC 4028) — UAS 在 200 OK 中回带 Session-Expires
        # GB28181-2016 兼容：仅在 INVITE 携带 Session-Expires 时回带（无头域时降级）
        try:
            from app.sip.invite_server_state import validate_session_expires_for_uas, apply_session_expires_to_response
            from app.core.config import settings as _settings_se

            _ok_se, _expires_se, _refresher_se = validate_session_expires_for_uas(message, _settings_se.SIP_SESSION_MIN_SE_SECONDS)
            if _ok_se and _expires_se > 0:
                # UAS 回带 Session-Expires；refresher 默认为 uac（RFC 4028 §5）
                _resp_refresher = _refresher_se or "uac"
                apply_session_expires_to_response(resp, _expires_se, _resp_refresher)
        except Exception as _se_resp_err:
            # FIX [2026-07-17 P3-9]: 描述性日志替代 "silently_swallowed_exception"
            logger.warning(f"[INVITE] Failed to apply Session-Expires to 200 OK call_id={call_id}: {_se_resp_err}")

        to_hdr = resp.get_header("To") or ""
        to_tag = ""
        m = re.search(r";\s*tag=([^;>\s]+)", to_hdr, re.IGNORECASE)
        if m:
            to_tag = (m.group(1) or "").strip()

        session_protocol = "UDP"
        if is_tcp:
            session_protocol = "TCP-PASSIVE" if str(recv_setup or "").strip().lower() == "active" else "TCP-ACTIVE"

        old_cascade_sessions = (
            (
                await session.execute(
                    select(StreamSession).where(
                        StreamSession.resource_id == resource_id,
                        StreamSession.cascade_platform_id.isnot(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        for old_ss in old_cascade_sessions:
            try:
                from app.services.stream_session_service import finalize_stream_session

                await finalize_stream_session(session, old_ss, reason="cascade_replaced_by_new_invite")
            except Exception as old_cleanup_err:
                logger.warning(f"Failed to cleanup old cascade session: {old_cleanup_err}")

        cascade_session = StreamSession(
            app="live",
            stream=stream_to_send,
            resource_id=resource_id,
            asset_id=(asset.id if asset else None),
            cascade_platform_id=(platform.id if platform else None),
            call_id=call_id,
            from_tag=upstream_from_tag or uuid.uuid4().hex[:8],
            to_tag=to_tag,
            cseq=1,
            ssrc=recv_ssrc or "0100000001",
            media_server_id=node.id,
            media_ip=str(getattr(node, "host", "") or ""),
            media_port=int(local_port or 0),
            protocol=session_protocol,
        )
        session.add(cascade_session)
        await session.commit()

        # Atomically choose 200 or 487 against a concurrent CANCEL. The winning
        # final response is reserved in the context before it is put on the wire.
        claimed = await invite_server_state.claim_final_response(invite_state_key, resp)
        if not claimed and int(getattr(resp, "status_code", 0) or 0) == 200:
            if await invite_server_state.is_cancelled(invite_state_key):
                resp = create_response(message, 487, "Request Terminated", received_addr=addr)
                claimed = await invite_server_state.claim_final_response(invite_state_key, resp)
        if not claimed:
            logger.debug(f"INVITE final response already claimed or context gone: {call_id}")
            return

        sent = await send_response(transport, proto, addr, resp)
        if not sent:
            await invite_server_state.pop(invite_state_key)
            return
        if int(getattr(resp, "status_code", 0) or 0) in (200, 487):
            await invite_server_state.start_2xx_retransmit(invite_state_key, resp)
        else:
            await invite_server_state.pop(invite_state_key)


async def handle_response(message: SipMessage, addr: tuple, proto: str, transport):
    _bg_create_task(plugin_manager.emit(HOOK_ON_SIP_RECEIVE, message, addr, proto))

    cseq = message.get_header("CSeq")
    _cseq_parts = (cseq or "").split(" ", 1)
    method = _cseq_parts[1].strip() if len(_cseq_parts) > 1 else ""
    if method == "INVITE":
        await handle_invite_response(message, addr, proto, transport)


async def handle_options(message: SipMessage, addr: tuple, proto: str, transport):
    """Handle SIP OPTIONS request for reachability detection (RFC 3261 Section 11)"""
    # GB1 SIP OPTIONS handler — RFC 3261 Section 11 可达性检测
    _bg_create_task(plugin_manager.emit(HOOK_ON_SIP_RECEIVE, message, addr, proto))
    resp = create_response(message, 200, received_addr=addr)
    resp.headers["Allow"] = "INVITE, ACK, CANCEL, BYE, OPTIONS, INFO, SUBSCRIBE, NOTIFY, MESSAGE, UPDATE"
    resp.headers["Accept"] = "application/sdp, Application/MANSCDP+xml"
    await send_response(transport, proto, addr, resp)


async def handle_update(message: SipMessage, addr: tuple, proto: str, transport):
    """Handle SIP UPDATE request for session parameter modification (RFC 3311)"""
    # GB1 SIP UPDATE handler — RFC 3311 会话参数更新
    call_id = message.call_id
    if not call_id:
        resp = create_response(message, 481, "Call/Transaction Does Not Exist", received_addr=addr)
        await send_response(transport, proto, addr, resp)
        return
    # P1-fix [2026-07-17]: SIP Session Timer (RFC 4028) — 收到 UPDATE 视为对端刷新会话
    # 更新 dialog 的 last_refresh_at，避免 watchdog 超时误判
    try:
        from app.sip.dialog_manager import dialog_manager as _dm

        from_hdr = message.get_header("From") or ""
        m_ftag = re.search(r";\s*tag=([^;>\s]+)", from_hdr, re.IGNORECASE)
        if m_ftag:
            _from_tag = m_ftag.group(1).strip()
            if _from_tag:
                _bg_create_task(_dm.update_session_refresh(call_id, _from_tag), name=f"session_refresh_update:{call_id}")
                logger.debug(f"[UPDATE] Session timer refresh updated for call_id={call_id}")
    except Exception as _refresh_err:
        # FIX [2026-07-17 P3-9]: 描述性日志替代 "silently_swallowed_exception"
        logger.warning(f"[UPDATE] Failed to update session refresh for call_id={call_id}: {_refresh_err}")
    # For now, return 200 OK. Full UPDATE with SDP re-negotiation can be added later.
    resp = create_response(message, 200, received_addr=addr)
    await send_response(transport, proto, addr, resp)


async def handle_subscribe(message: SipMessage, addr: tuple, proto: str, transport):
    _bg_create_task(plugin_manager.emit(HOOK_ON_SIP_RECEIVE, message, addr, proto))
    expires = (message.get_header("Expires") or "").strip()
    from_uri = message.from_header or message.get_header("From") or ""
    subscribe_gb_id = ""
    if "sip:" in from_uri:
        subscribe_gb_id = from_uri.split("sip:")[1].split("@")[0].split(">")[0].split(";")[0]
    try:
        expires_int = int(expires) if expires else 0
    except Exception as _sub_exp_err:
        logger.warning(f"Invalid subscribe expires value: {_sub_exp_err}")  # W-10 吞异常改为日志
        expires_int = 0

    min_expires = settings.SIP_SUBSCRIBE_MIN_EXPIRES
    if 0 < expires_int < min_expires:
        resp = create_response(message, 423, "Interval Too Brief", received_addr=addr)
        resp.headers["Min-Expires"] = str(min_expires)
        await send_response(transport, proto, addr, resp)
        return

    # FIXED-P2: 身份验证移到发送 200 OK 之前，避免同一 SUBSCRIBE 收到 200 OK + 403 两个最终响应
    _subscriber_known = True
    _sub_gb_id = ""
    _sub_event = ""
    try:
        _sub_event = (message.get_header("Event") or "").strip().split(";", 1)[0].strip()
        _sub_from_uri = message.from_header or ""
        if "sip:" in _sub_from_uri:
            _sub_gb_id = _sub_from_uri.split("sip:")[1].split("@")[0]
        if _sub_gb_id and _sub_event:
            _subscriber_known = False
            try:
                async with AsyncSessionLocal() as _sub_id_session:
                    _plat = (
                        (
                            await _sub_id_session.execute(
                                select(ParentPlatform).where(
                                    (ParentPlatform.server_gb_id == _sub_gb_id) | (ParentPlatform.client_gb_id == _sub_gb_id)
                                )
                            )
                        )
                        .scalars()
                        .first()
                    )
                    if _plat:
                        _subscriber_known = True
                    else:
                        _dev = (await _sub_id_session.execute(select(Asset).where(Asset.gb_id == _sub_gb_id))).scalars().first()
                        if _dev:
                            _subscriber_known = True
            except Exception as _sub_id_err:
                logger.warning(f"[SUBSCRIBE] Identity lookup failed for {_sub_gb_id}: {_sub_id_err}")
            if not _subscriber_known:
                logger.warning(f"[SUBSCRIBE] Rejected: unknown subscriber gb_id={_sub_gb_id} from {addr}")
                _forbid_resp = create_response(message, 403, "Forbidden", received_addr=addr)
                await send_response(transport, proto, addr, _forbid_resp)
                return
    except Exception as _sub_precheck_err:
        logger.warning(f"[SUBSCRIBE] Pre-check error: {_sub_precheck_err}")

    resp = create_response(message, 200, received_addr=addr)
    expires = (message.get_header("Expires") or "").strip()
    if expires:
        resp.headers["Expires"] = expires
    resp.headers["Contact"] = f"<sip:{settings.SIP_ID}@{sip_host_for_contact()}:{settings.SIP_PORT}>"
    try:
        ev0 = ((message.get_header("Event") or "").strip()).split(";", 1)[0].strip()
        # GB5 SUBSCRIBE Event头验证 — 仅允许GB28181支持的事件类型
        _GB28181_ALLOWED_EVENTS = {"Catalog", "Alarm", "MobilePosition", "Presence"}
        if ev0 and ev0 not in _GB28181_ALLOWED_EVENTS:
            logger.warning(f"SUBSCRIBE rejected: unsupported Event type '{ev0}' from {addr}")
            resp = create_response(message, 489, "Bad Event", received_addr=addr)
            await send_response(transport, proto, addr, resp)
            return
        call_id0 = str(message.call_id or "")
        if ev0 and call_id0:
            tag_src = f"{call_id0}|{ev0}|{settings.SIP_ID}"
            local_tag = hashlib.sha256(tag_src.encode("utf-8", errors="ignore")).hexdigest()[:10]
            to_val = resp.headers.get("To") or ""
            to_val = re.sub(r";\s*tag=[^;>]+", "", to_val, flags=re.IGNORECASE).strip()
            if to_val:
                resp.headers["To"] = f"{to_val};tag={local_tag}"
    except Exception as e:
        logger.warning(f"Failed to set subscribe To tag: {e}")

    try:
        ev_lower = ((message.get_header("Event") or "").strip()).split(";", 1)[0].strip().lower()
        expires_int = int(expires) if expires and expires.isdigit() else _SIP_SUBSCRIBE_DEFAULT_EXPIRES
        if ev_lower == "catalog" and expires_int > 0:
            resp.headers["Content-Type"] = "Application/MANSCDP+xml"
            from_xml = _xml_escape(subscribe_gb_id or "")
            sn_val = secrets.randbelow(900000) + 100000
            resp.body = f'<?xml version="1.0" encoding="GB2312"?>\n<Response>\n<CmdType>Catalog</CmdType>\n<SN>{sn_val}</SN>\n<DeviceID>{from_xml}</DeviceID>\n<Result>OK</Result>\n</Response>'
        # handle_subscribe 支持 Alarm 事件
        elif ev_lower == "alarm" and expires_int > 0:
            resp.headers["Content-Type"] = "Application/MANSCDP+xml"
            from_xml = _xml_escape(subscribe_gb_id or "")
            sn_val = secrets.randbelow(900000) + 100000
            resp.body = (
                '<?xml version="1.0" encoding="GB2312"?>\n'
                "<Response>\n"
                "<CmdType>Alarm</CmdType>\n"
                f"<SN>{sn_val}</SN>\n"
                f"<DeviceID>{from_xml}</DeviceID>\n"
                "<Result>OK</Result>\n"
                "</Response>"
            )
    except Exception as e:
        logger.warning(f"Exception: {e}")

    await send_response(transport, proto, addr, resp)

    # FIXED-P2: 身份验证已在发送 200 OK 之前完成，_after_subscribe 不再重复验证
    async def _after_subscribe() -> None:
        try:
            event = (message.get_header("Event") or "").strip()
            from_uri = message.from_header or ""
            gb_id = ""
            if "sip:" in from_uri:
                gb_id = from_uri.split("sip:")[1].split("@")[0]
            if not gb_id:
                return
            try:
                expires_int = int(expires) if expires else 0
            except Exception as _plat_exp_err:
                logger.warning(f"Invalid platform subscribe expires value: {_plat_exp_err}")  # W-10 吞异常改为日志
                expires_int = 0

            async with AsyncSessionLocal() as session:
                platform = (await session.execute(select(ParentPlatform).where(ParentPlatform.server_gb_id == gb_id))).scalars().first()
                if not platform:
                    platform = (await session.execute(select(ParentPlatform).where(ParentPlatform.client_gb_id == gb_id))).scalars().first()
            if not platform:
                return

            from app.services.platform_subscription_service import platform_subscription_service

            from_hdr = message.get_header("From") or ""
            m = re.search(r";\s*tag=([^;>\s]+)", from_hdr, re.IGNORECASE)
            remote_from_tag = m.group(1) if m else ""
            to_hdr = resp.headers.get("To") or ""
            m2 = re.search(r";\s*tag=([^;>\s]+)", to_hdr, re.IGNORECASE)
            local_to_tag = m2.group(1) if m2 else ""
            remote_contact = (message.get_header("Contact") or "").strip()
            record_route = ", ".join([h.strip() for h in message.get_headers("Record-Route") if (h or "").strip()])
            await platform_subscription_service.upsert_subscription(
                tenant_id=platform.tenant_id or "default",
                platform_id=platform.id,
                event=event,
                expires_seconds=expires_int,
                addr=f"{addr[0]}:{addr[1]}",
                transport=str(proto or ""),
                call_id=str(message.call_id or ""),
                remote_from_tag=remote_from_tag,
                local_to_tag=local_to_tag,
                remote_contact=remote_contact,
                record_route=record_route,
            )

            if ev0.lower() == "catalog" and expires_int > 0:
                import app.services.platform_service as platform_service_mod

                svc = getattr(platform_service_mod, "platform_service", None)
                if svc and getattr(svc, "running", False):
                    _bg_create_task(svc.trigger_push_catalog(platform.id))

            if expires_int == 0:
                try:
                    cseq_hdr = message.get_header("CSeq") or "1 SUBSCRIBE"
                    try:
                        notify_cseq = int(cseq_hdr.split()[0]) + 1
                    except (ValueError, IndexError):
                        notify_cseq = 2
                    from app.sip.send import send_sip_bytes
                    from app.sip.message import SipMessage

                    # FIX: [2026-08-22 PN] sip_host_for_contact 位于 app.core.config（app/sip/utils.py 不存在），
                    # 原 ImportError 被吞 → SUBSCRIBE 注销的 terminated NOTIFY 永远不发送
                    from app.core.config import sip_host_for_contact

                    notify_req = SipMessage()
                    notify_req.method = "NOTIFY"
                    notify_req.uri = message.get_header("Contact") or f"sip:{gb_id}@{addr[0]}:{addr[1]}"
                    notify_req.version = "SIP/2.0"
                    branch = f"z9hG4bK{secrets.token_hex(8)}"  # FIX [2026-07-17 P1]: 64位随机性
                    notify_req.headers["Via"] = f"SIP/2.0/{proto} {sip_via_host()}:{settings.SIP_PORT};rport;branch={branch}"
                    notify_req.headers["From"] = resp.headers.get("To", "")
                    notify_req.headers["To"] = message.get_header("From")
                    notify_req.headers["Call-ID"] = str(message.call_id or "")
                    notify_req.headers["CSeq"] = f"{notify_cseq} NOTIFY"
                    notify_req.headers["Contact"] = f"<sip:{settings.SIP_ID}@{sip_host_for_contact()}:{settings.SIP_PORT}>"
                    notify_req.headers["Event"] = event
                    notify_req.headers["Subscription-State"] = "terminated"
                    notify_req.headers["Max-Forwards"] = str(_SIP_MAX_FORWARDS_DEFAULT)
                    notify_req.headers["User-Agent"] = settings.PROJECT_NAME
                    await send_sip_bytes(proto, transport, addr, notify_req.to_bytes())
                    logger.info(f"[SUBSCRIBE] Sent terminated NOTIFY for {gb_id} event={event}")
                except Exception as notify_err:
                    logger.warning(f"[SUBSCRIBE] Failed to send terminated NOTIFY: {notify_err}")
        except Exception as e:
            logger.error(f"[SUBSCRIBE] _after_subscribe error: {e}", exc_info=True)

    _bg_create_task(_after_subscribe())
    # FIXED-P2: 身份验证已移到发送 200 OK 之前，此处仅保留订阅管理逻辑
    try:
        event = (message.get_header("Event") or "").strip().split(";", 1)[0].strip()
        from_uri = message.from_header or ""
        gb_id = ""
        if "sip:" in from_uri:
            gb_id = from_uri.split("sip:")[1].split("@")[0]
        if gb_id and event:
            try:
                expires_int = int(expires) if expires else 0
            except Exception as _notify_exp_err:
                logger.warning(f"Invalid NOTIFY subscribe expires value: {_notify_exp_err}")
                expires_int = 0
            from app.sip.subscribe_manager import subscribe_manager, SubscribeInfo

            from_hdr = message.get_header("From") or ""
            m = re.search(r";\s*tag=([^;>\s]+)", from_hdr, re.IGNORECASE)
            remote_from_tag = m.group(1) if m else ""
            to_hdr = resp.headers.get("To") or ""
            m2 = re.search(r";\s*tag=([^;>\s]+)", to_hdr, re.IGNORECASE)
            local_to_tag = m2.group(1) if m2 else ""
            cseq_val = message.get_header("CSeq") or "1 SUBSCRIBE"
            try:
                cseq_num = int(cseq_val.split()[0])
            except (ValueError, IndexError):
                cseq_num = 1
            sub_info = SubscribeInfo(
                device_id=gb_id,
                event=event,
                call_id=str(message.call_id or ""),
                from_tag=remote_from_tag,
                to_tag=local_to_tag,
                cseq=cseq_num,
                expires=expires_int,
                sn=cseq_num,
                remote_addr=addr,
                remote_proto=proto,
            )
            await subscribe_manager.put_inbound(sub_info)
    except Exception as e:
        logger.error(f"[SUBSCRIBE] _after_subscribe error: {e}", exc_info=True)


async def handle_notify(message: SipMessage, addr: tuple, proto: str, transport):
    _bg_create_task(plugin_manager.emit(HOOK_ON_SIP_RECEIVE, message, addr, proto))
    event_hdr = (message.get_header("Event") or "").strip()
    call_id_hdr = (message.get_header("Call-ID") or "").strip()
    from_hdr = message.get_header("From") or ""
    to_hdr = message.get_header("To") or ""
    notify_from_tag = ""
    notify_to_tag = ""
    m_from = re.search(r";\s*tag=([^;>\s]+)", from_hdr, re.IGNORECASE)
    m_to = re.search(r";\s*tag=([^;>\s]+)", to_hdr, re.IGNORECASE)
    if m_from:
        notify_from_tag = m_from.group(1).strip()
    if m_to:
        notify_to_tag = m_to.group(1).strip()
    subscription_found = False
    if event_hdr and call_id_hdr:
        try:
            from app.services.platform_subscription_service import platform_subscription_service

            subs = await platform_subscription_service.list_active_subscriptions(tenant_id="default", event=event_hdr)
            for sub in subs:
                if getattr(sub, "call_id", None) == call_id_hdr:
                    sub_from_tag = str(getattr(sub, "from_tag", "") or "").strip()
                    sub_to_tag = str(getattr(sub, "to_tag", "") or "").strip()
                    if sub_from_tag and sub_to_tag:
                        if notify_from_tag == sub_from_tag and notify_to_tag == sub_to_tag:
                            subscription_found = True
                            break
                    else:
                        subscription_found = True
                        break
        except Exception as _sub_find_err:
            logger.warning(f"Failed to check subscription existence: {_sub_find_err}")  # W-10 吞异常改为日志
            subscription_found = False
    else:
        subscription_found = False
    if not subscription_found:
        logger.warning(f"[NOTIFY] No matching subscription for event={event_hdr} call_id={call_id_hdr}, replying 481")
        resp = create_response(message, 481, "Call/Transaction Does Not Exist", received_addr=addr)
        await send_response(transport, proto, addr, resp)
        return
    resp = create_response(message, 200, received_addr=addr)
    await send_response(transport, proto, addr, resp)

    async def _after_notify() -> None:
        try:
            event = (message.get_header("Event") or "").strip()
            from_uri = message.from_header or ""
            gb_id = ""
            if "sip:" in from_uri:
                gb_id = from_uri.split("sip:")[1].split("@")[0]
            if not gb_id:
                return
            async with AsyncSessionLocal() as session:
                platform = (await session.execute(select(ParentPlatform).where(ParentPlatform.server_gb_id == gb_id))).scalars().first()
                if not platform:
                    platform = (await session.execute(select(ParentPlatform).where(ParentPlatform.client_gb_id == gb_id))).scalars().first()
            if not platform:
                return
            from app.services.platform_subscription_service import platform_subscription_service

            await platform_subscription_service.mark_notify(
                tenant_id=platform.tenant_id or "default",
                platform_id=platform.id,
                event=event,
            )

            sub_state = (message.get_header("Subscription-State") or "").strip()
            if sub_state.lower().startswith("terminated"):
                logger.info(f"[NOTIFY] Subscription terminated for {gb_id} event={event}")
                try:
                    from app.sip.subscribe_manager import subscribe_manager

                    await subscribe_manager.remove_inbound(gb_id, event)
                except Exception as e:
                    logger.warning(f"[NOTIFY] Failed to remove inbound subscription: {e}")

            body = getattr(message, "body", "") or ""
            if body and event.lower() == "catalog":
                try:
                    from app.core.xml_utils import parse_xml

                    root = parse_xml(body)
                    sn_el = root.findtext("SN", "")
                    root.findtext("DeviceID", "")
                    root.findtext("CmdType", "")
                    item_list = root.findall(".//Item")
                    if item_list:
                        # R24-05: 修复错误的导入（catalog_runtime 模块无 catalog_runtime 名称）
                        from app.sip.catalog_runtime import handle_catalog_notify_items

                        await handle_catalog_notify_items(gb_id, item_list)
                        logger.info(f"[NOTIFY] Parsed catalog notify from {gb_id}: {len(item_list)} items, SN={sn_el}")
                except Exception as catalog_err:
                    logger.warning(f"[NOTIFY] Failed to parse catalog notify body: {catalog_err}")
            # MobilePosition NOTIFY处理 — 解析设备上报的移动位置通知并更新数据库
            elif body and event.lower() == "mobileposition":
                try:
                    _bg_create_task(handle_mobile_position_notify(body, gb_id))
                    # Also dispatch to subscribe_manager callbacks
                    from app.sip.subscribe_manager import subscribe_manager
                    from app.core.xml_utils import parse_xml as _parse_xml, get_xml_text as _get_xml_text

                    pos_root = _parse_xml(body)
                    if pos_root is not None:
                        position = {
                            "longitude": _get_xml_text(pos_root, "Longitude"),
                            "latitude": _get_xml_text(pos_root, "Latitude"),
                            "time": _get_xml_text(pos_root, "Time"),
                            "speed": _get_xml_text(pos_root, "Speed"),
                            "direction": _get_xml_text(pos_root, "Direction"),
                            "altitude": _get_xml_text(pos_root, "Altitude"),
                        }
                        await subscribe_manager.notify_mobile_position(gb_id, position)
                    logger.info(f"[NOTIFY] Parsed MobilePosition notify from {gb_id}")
                except Exception as mp_err:
                    logger.warning(f"[NOTIFY] Failed to process MobilePosition notify: {mp_err}")
        except Exception as e:
            logger.error(f"[NOTIFY] _after_notify error: {e}", exc_info=True)
            return

    _bg_create_task(_after_notify())


async def handle_cancel(message: SipMessage, addr: tuple, proto: str, transport):
    _bg_create_task(plugin_manager.emit(HOOK_ON_SIP_RECEIVE, message, addr, proto))
    call_id = message.call_id
    if not call_id:
        resp = create_response(message, 481, "Call/Transaction Does Not Exist", received_addr=addr)
        await send_response(transport, proto, addr, resp)
        return

    from app.sip.invite_server_state import invite_server_state
    from app.sip.transactions import cancel_matches_invite

    state_key, ctx = await invite_server_state.find_context(call_id, lambda candidate: cancel_matches_invite(message, candidate.message))
    if ctx is None or state_key is None:
        resp = create_response(message, 481, "Call/Transaction Does Not Exist", received_addr=addr)
        await send_response(transport, proto, addr, resp)
        return

    stats = await invite_server_state.get_stats(state_key)
    if stats and (stats.get("acked") or stats.get("final_response_sent")):
        resp = create_response(message, 200, received_addr=addr)
        await send_response(transport, proto, addr, resp)
        if stats.get("final_response_sent"):
            logger.info(f"CANCEL received after final response for {call_id}, caller should send BYE")
        return

    resp = create_response(message, 200, received_addr=addr)
    await send_response(transport, proto, addr, resp)
    ctx = await invite_server_state.mark_cancelled(state_key)
    if ctx:
        try:
            resp2 = create_response(ctx.message, 487, "Request Terminated", received_addr=ctx.addr)
            # The INVITE handler may also observe the cancellation and try to
            # produce 487. Reserve the final response here before sending so
            # exactly one path can put it on the wire.
            if not await invite_server_state.claim_final_response(state_key, resp2):
                return
            sent = await send_response(ctx.transport, ctx.proto, ctx.addr, resp2)
            if sent:
                await invite_server_state.start_2xx_retransmit(state_key, resp2)
            else:
                await invite_server_state.pop(state_key)
        except Exception as e:
            logger.warning(f"Failed to send 487 response: {e}")
            await invite_server_state.pop(state_key)


async def handle_ack(message: SipMessage, addr: tuple, proto: str, transport):
    _bg_create_task(plugin_manager.emit(HOOK_ON_SIP_RECEIVE, message, addr, proto))
    call_id = message.call_id
    if not call_id:
        return

    from app.sip.invite_server_state import invite_server_state
    from app.sip.transactions import ack_matches_invite, server_tx_manager

    state_key, ctx = await invite_server_state.find_context(
        call_id,
        lambda candidate: candidate.final_response is not None and ack_matches_invite(message, candidate.message, candidate.final_response),
    )
    if ctx is None or state_key is None:
        logger.debug(f"Ignoring ACK without a unique matching INVITE context: call_id={call_id}")
        return

    tx_key = invite_server_state.key_for_message(ctx.message)
    transaction = await server_tx_manager.get_transaction(tx_key)
    if transaction is None or transaction.last_response is None:
        return

    # Revalidate against the transaction manager's authoritative final response.
    if not ack_matches_invite(message, ctx.message, transaction.last_response):
        return

    ok = await invite_server_state.mark_acked(state_key)
    if not ok:
        return

    stats = await invite_server_state.get_stats(state_key)
    if stats:
        _sip_debug_log("invite_ack_received", message, stats)

    final_status = int(getattr(transaction.last_response, "status_code", 0) or 0)
    # A 2xx ACK is handled by the dialog layer and must not move the INVITE
    # server transaction to Confirmed/Timer I. Non-2xx ACK confirms the
    # INVITE server transaction (Completed -> Confirmed, Timer I).
    if 300 <= final_status <= 699:
        try:
            await server_tx_manager.confirm_transaction(tx_key)
        except Exception as tx_err:
            logger.warning(f"confirm_transaction failed in handle_ack (call_id={call_id}): {tx_err}")

    await invite_server_state.pop(state_key)


async def handle_info(message: SipMessage, addr: tuple, proto: str, transport):
    _bg_create_task(plugin_manager.emit(HOOK_ON_SIP_RECEIVE, message, addr, proto))
    # 解析 MANSRTSP 内容，提取 NPT 播放进度
    body = message.body or ""
    if body and "MANSRTSP" in body:
        npt_match = re.search(r"Range:\s*npt=([\d.]+)-([\d.]*)", body)
        if npt_match:
            npt_start = float(npt_match.group(1))
            npt_end = float(npt_match.group(2)) if npt_match.group(2) else None
            logger.debug(f"GET_PARAMETER NPT response: start={npt_start}, end={npt_end}")
            # 存储到 playback_control 的 NPT 结果字典
            call_id = message.call_id or ""
            if call_id:
                from app.sip.playback_control import _npt_results_put  # W-30 使用带大小限制的写入方法

                _npt_results_put(call_id, {"npt_start": npt_start, "npt_end": npt_end})
    resp = create_response(message, 200, received_addr=addr)
    await send_response(transport, proto, addr, resp)


async def handle_bye(message: SipMessage, addr: tuple, proto: str, transport):
    """
    Handle BYE request (stop stream)

    安全加固（P0）：
    - 必须验证 Call-ID + From tag + To tag 三元组，防止攻击者仅凭 Call-ID 伪造 BYE
    - 若 session 存在但三元组不匹配，返回 481 Call/Transaction Does Not Exist
    - 若 session 不存在，直接返回 200 OK（防探测）
    - IP 来自非预期地址时记录告警

    R24-04: 重构为 Phase1/Phase2/Phase3 模式，避免在 DB session 内执行
            ZLM HTTP / SIP send / Redis I/O 等慢 I/O 操作。
    """
    call_id = message.call_id or ""
    from_tag = message.get_header("From") or ""
    to_tag = message.get_header("To") or ""
    client_ip = addr[0] if addr else ""
    logger.info(f"Received BYE for Call-ID: {call_id}, from {client_ip}")

    # Phase1: 短 session 查询 StreamSession + Asset（IP 校验用），立即归还连接
    stream_session = None
    _asset_for_ip_check = None
    try:
        async with AsyncSessionLocal() as session:
            stmt = select(StreamSession).where(StreamSession.call_id == call_id)
            result = await session.execute(stmt)
            stream_session = result.scalars().first()

            if not stream_session:
                stmt2 = select(StreamSession).where(StreamSession.cascade_call_id == call_id)
                result2 = await session.execute(stmt2)
                stream_session = result2.scalars().first()

            # 预加载 IP 校验所需的 Asset（expire_on_commit=False 保证关闭后仍可访问）
            if stream_session and stream_session.asset_id:
                _asset_for_ip_check = (await session.execute(select(Asset).where(Asset.id == stream_session.asset_id))).scalars().first()
    except Exception as _phase1_err:
        logger.warning(f"[handle_bye] Phase1 query failed: {_phase1_err}")

    if stream_session:
        # Phase2: 三元组校验（无 DB session）
        # StreamSession 存储的是 INVITE 响应中的本地 to_tag（下级设备的 from_tag）
        # 和本端发出的 from_tag。BYE 请求中的 From/To header 方向与 INVITE 相反。
        ss_from_tag: str = stream_session.from_tag or ""
        ss_to_tag: str = stream_session.to_tag or ""

        # GB28181 中 BYE 的 From/To 标签与 INVITE 相反：
        # INVITE:   本端 From-tag=X  →  下级 To-tag=Y
        # BYE:     下级 From-tag=Y  →  本端 To-tag=X
        # 因此 BYE 请求的 from_tag 应匹配 ss_to_tag，to_tag 应匹配 ss_from_tag
        # 精确匹配：从 header 中提取 tag 值，避免 endswith 误判
        def _extract_tag_from_header(header_val: str) -> str:
            if not header_val:
                return ""
            m = re.search(r";\s*tag=([^;>\s]+)", header_val, re.IGNORECASE)
            return m.group(1).strip() if m else ""

        bye_from_tag = _extract_tag_from_header(from_tag)
        bye_to_tag = _extract_tag_from_header(to_tag)

        # P1-fix [2026-07-17]: RFC 3261 §12.2.2 — 校验 in-dialog 请求 CSeq 单调递增
        # 对话存在时验证 BYE 的 CSeq > remote_seq，防止乱序/重放
        # P2-fix [2026-07-17]: 修复循环短路缺陷 — update_remote_seq 在对话不存在时返回 True，
        # 原 `break` 会在 to_tag 不匹配时直接跳过 from_tag 校验，深度防御层被穿透。
        # 现在记录是否找到对话，仅在找到时短路；未找到时继续尝试下一个 tag。
        try:
            _cseq_hdr = message.get_header("CSeq") or "1 BYE"
            _cseq_num = int(_cseq_hdr.split()[0]) if _cseq_hdr.split() else 1
            from app.sip.dialog_manager import dialog_manager as _dm

            _validated = False
            if ss_from_tag and ss_to_tag:
                # StreamSession stores the original INVITE dialog orientation:
                # From-tag is local and To-tag identifies this remote fork.
                _ok = await _dm.update_remote_seq(
                    call_id, ss_from_tag, _cseq_num, to_tag=ss_to_tag
                )
                _dlg = await _dm.get_dialog(call_id, ss_from_tag, ss_to_tag)
                if _dlg is not None:
                    if _ok is False:
                        logger.error(f"BYE CSeq monotonic violation: call_id={call_id} cseq={_cseq_num}")
                        resp = create_response(message, 500, "CSeq Out of Order", received_addr=addr)
                        await send_response(transport, proto, addr, resp)
                        return
                    _validated = True
            else:
                # Legacy sessions without both tags retain the guarded fallback.
                for _tag in (bye_to_tag, bye_from_tag):
                    if _tag:
                        _ok = await _dm.update_remote_seq(call_id, _tag, _cseq_num)
                        if _ok is False:
                            logger.error(f"BYE CSeq monotonic violation: call_id={call_id} cseq={_cseq_num}")
                            resp = create_response(message, 500, "CSeq Out of Order", received_addr=addr)
                            await send_response(transport, proto, addr, resp)
                            return
                        _dlg = await _dm.get_dialog(call_id, _tag)
                        if _dlg is not None:
                            _validated = True
                            break
        except Exception as _cseq_err:
            logger.debug(f"BYE CSeq validation skipped: {_cseq_err}")

        # RFC 3261 §15.1.2: BYE 的 From/To tag 必须与 INVITE 对话一致。
        # GB28181 场景下有两种方向：
        #   方向A（设备挂断）: BYE From-tag=设备tag(Y), To-tag=本端tag(X)
        #     → bye_from==ss_to_tag, bye_to==ss_from_tag
        #   方向B（本端挂断）: BYE From-tag=本端tag(X), To-tag=设备tag(Y)
        #     → bye_from==ss_from_tag, bye_to==ss_to_tag
        # 两种方向都是合法的，但必须严格匹配，不允许交叉匹配。
        tag_matched = (ss_to_tag and bye_from_tag == ss_to_tag and ss_from_tag and bye_to_tag == ss_from_tag) or (
            ss_from_tag and bye_from_tag == ss_from_tag and ss_to_tag and bye_to_tag == ss_to_tag
        )

        # S-06 BYE tag为空时降级为Call-ID-only匹配存在伪造风险，增加源IP+端口校验
        if not tag_matched and (not ss_from_tag or not ss_to_tag):
            # 生产环境可禁用降级匹配（SIP_STRICT_BYE_TAG_MATCH=True）
            if settings.SIP_STRICT_BYE_TAG_MATCH:
                logger.error("BYE rejected: strict tag matching enabled, tag fallback disabled for %s", call_id)
                resp = create_response(message, 481, "Call/Transaction Does Not Exist", received_addr=addr)
                await send_response(transport, proto, addr, resp)
                return
            # R24-04: 使用 Phase1 预加载的 _asset_for_ip_check（无 DB session 持有）
            _registered_ip = ""
            _registered_port = 0
            try:
                if _asset_for_ip_check and _asset_for_ip_check.ip_addr:
                    _addr_str = str(_asset_for_ip_check.ip_addr).strip()
                    if ":" in _addr_str:
                        _registered_ip = _addr_str.rsplit(":", 1)[0]
                        try:
                            _registered_port = int(_addr_str.rsplit(":", 1)[1])
                        except (ValueError, IndexError) as _port_parse_err:
                            # FIX [2026-07-17 P2-8]: 描述性日志替代 "swallowed_exception"
                            logger.warning(f"BYE: failed to parse port from ip_addr '{_addr_str}': {_port_parse_err}")
                    else:
                        _registered_ip = _addr_str
            except Exception:
                logger.debug("BYE handler: failed to read registered IP, skipping IP validation")
            if _registered_ip and client_ip != _registered_ip:
                logger.warning(
                    "BYE rejected: Call-ID-only match with IP mismatch for %s (registered=%s, bye_from=%s)", call_id, _registered_ip, client_ip
                )
                resp = create_response(message, 481, "Call/Transaction Does Not Exist", received_addr=addr)
                await send_response(transport, proto, addr, resp)
                return
            # S-06 增加源端口校验 — 同NAT下不同设备端口不同
            if _registered_port and len(addr) >= 2:
                bye_src_port = addr[1]
                if isinstance(bye_src_port, int) and bye_src_port != _registered_port:
                    logger.warning(
                        "BYE rejected: Call-ID-only match with port mismatch for %s (registered_port=%s, bye_port=%s)",
                        call_id,
                        _registered_port,
                        bye_src_port,
                    )
                    resp = create_response(message, 481, "Call/Transaction Does Not Exist", received_addr=addr)
                    await send_response(transport, proto, addr, resp)
                    return
            tag_matched = True
            logger.warning(
                "BYE tag fallback to Call-ID+IP+port match for %s (ss_from=%s, ss_to=%s, bye_ip=%s) - legacy device compatibility",
                call_id,
                ss_from_tag,
                ss_to_tag,
                client_ip,
            )

        # 额外安全：如果 session 有 cascade_call_id 且 BYE 的 Call-ID 匹配 cascade_call_id，
        # 则标签校验需要匹配 cascade_from_tag / cascade_to_tag
        if not tag_matched and stream_session.cascade_call_id and call_id == stream_session.cascade_call_id:
            cascade_from = str(getattr(stream_session, "cascade_from_tag", "") or "")
            cascade_to = str(getattr(stream_session, "cascade_to_tag", "") or "")
            if cascade_from and cascade_to:
                tag_matched = (bye_from_tag == cascade_to and bye_to_tag == cascade_from) or (
                    bye_from_tag == cascade_from and bye_to_tag == cascade_to
                )

        if not tag_matched:
            logger.warning(
                f"BYE auth failed for {call_id}: tag mismatch "
                f"(ss_from={ss_from_tag}, ss_to={ss_to_tag}, "
                f"bye_from={bye_from_tag}, bye_to={bye_to_tag}). "
                f"Possible forged BYE from {client_ip}"
            )
            # 返回 481 不暴露 session 存在性
            resp = create_response(message, 481, "Call/Transaction Does Not Exist", received_addr=addr)
            await send_response(transport, proto, addr, resp)
            return

        # 三元组校验通过，先回复 200 OK 再关闭会话，避免 DB 异常导致设备重发 BYE
        resp = create_response(message, 200, received_addr=addr)
        await send_response(transport, proto, addr, resp)

        # Phase3: 清理流会话资源（不持有 DB session 跨慢 I/O）
        # R24-04: 使用 _no_db 变体，所有 DB 操作在独立短 session 中完成
        from app.services.stream_session_service import (
            _finalize_stream_session_no_db,
            _release_stream_session_no_db,
        )

        # W-06 handle_bye与release_stream_session并发时session可能已被删除，加try保护
        try:
            cascade_call_id_val = str(getattr(stream_session, "cascade_call_id", "") or "")
            if cascade_call_id_val:
                # R24-04: stop_rtp_pusher 使用短 session 查询 db_node（ZLM HTTP 不持有 DB session）
                from app.services.zlm_stream_control import stop_rtp_pusher
                from app.core.media_nodes_db import get_db_node_by_id

                try:
                    _ms_id = str(getattr(stream_session, "media_server_id", "") or "")
                    _db_node = None
                    if _ms_id:
                        async with AsyncSessionLocal() as _node_session:
                            _db_node = await get_db_node_by_id(_node_session, _ms_id)
                    if _db_node:
                        await stop_rtp_pusher(
                            _db_node.ip,
                            _db_node.http_port,
                            _db_node.decrypted_secret,  # P0-02: ORM 对象，decrypted_secret 解密
                            str(getattr(stream_session, "app", "") or ""),
                            str(getattr(stream_session, "stream", "") or ""),
                        )
                    else:
                        logger.warning(f"[BYE] media_server_id={getattr(stream_session, 'media_server_id', '')} not found in DB, call_id={call_id}")
                except Exception as stop_err:
                    logger.warning(f"Failed to stop ZLM RTP pusher for cascade BYE {call_id}: {stop_err}")

            # R24-04: inner_ss 查询使用短 session，释放调用 _release_stream_session_no_db
            inner_call_id = str(getattr(stream_session, "call_id", "") or "")
            inner_asset_id = str(getattr(stream_session, "asset_id", "") or "")
            inner_resource_id = str(getattr(stream_session, "resource_id", "") or "")
            if inner_asset_id and inner_resource_id:
                try:
                    inner_ss = None
                    async with AsyncSessionLocal() as _inner_session:
                        inner_stmt = select(StreamSession).where(
                            StreamSession.asset_id == inner_asset_id,
                            StreamSession.resource_id == inner_resource_id,
                            StreamSession.call_id != inner_call_id,
                        )
                        inner_ss = (await _inner_session.execute(inner_stmt)).scalars().first()
                    if inner_ss:
                        inner_ci = str(getattr(inner_ss, "call_id", "") or "")
                        logger.info(f"[BYE] Propagating cascade BYE to inner device session: {inner_ci}")
                        try:
                            await _release_stream_session_no_db(inner_ss, reason="cascade_bye_propagated")
                        except Exception as inner_rel_err:
                            logger.warning(f"[BYE] Failed to release inner device session {inner_ci}: {inner_rel_err}")
                except Exception as inner_lookup_err:
                    logger.warning(f"[BYE] Inner device session lookup failed: {inner_lookup_err}")

            # R24-04: 使用 _finalize_stream_session_no_db（独立 session 管理 DB 写操作）
            # 预加载 asset + resource（短 session），传给 _no_db 变体以发送 SIP BYE
            _fin_asset = _asset_for_ip_check
            _fin_resource = None
            _res_id = getattr(stream_session, "resource_id", None)
            if _res_id:
                try:
                    async with AsyncSessionLocal() as _res_session:
                        _fin_resource = (await _res_session.execute(select(Resource).where(Resource.id == _res_id))).scalars().first()
                except Exception as _res_err:
                    logger.warning(f"[BYE] Failed to pre-load resource for finalize: {_res_err}")

            await _finalize_stream_session_no_db(
                stream_session,
                reason="sip_bye",
                asset=_fin_asset,
                resource=_fin_resource,
            )
            logger.info(f"Stream session {call_id} closed via authenticated BYE")
            # S-04 移除重复SSRC释放，finalize_stream_session内部已释放
            try:
                ft = str(getattr(stream_session, "from_tag", "") or "")
                tt = str(getattr(stream_session, "to_tag", "") or "")
                if ft:
                    from app.sip.dialog_manager import dialog_manager

                    await dialog_manager.terminate_dialog(call_id, ft, tt)
            except Exception as dlg_err:
                logger.warning(f"Dialog terminate on BYE failed: {dlg_err}")
        except Exception as e:
            logger.error(f"Failed to finalize stream session for BYE {call_id}: {e}")

        from app.sip.invite_server_state import invite_server_state

        await invite_server_state.pop_by_call_id(call_id)
        cascade_call_id_val2 = str(getattr(stream_session, "cascade_call_id", "") or "")
        if cascade_call_id_val2 and cascade_call_id_val2 != call_id:
            await invite_server_state.pop_by_call_id(cascade_call_id_val2)
        # BYE处理后取消流切换看门狗，防止超时后对已终止会话发送Re-INVITE
        try:
            from app.sip.watchdog import cancel_stream_switch_watchdog

            cancel_stream_switch_watchdog(call_id)
        except Exception as _wd_err:
            logger.warning(f"Failed to cancel stream switch watchdog on BYE: {_wd_err}")
        # GB28181协议 — BYE处理后清理流切换全局字典
        try:
            from app.sip.invite import invite_state

            async with invite_state.stream_switch_lock:
                invite_state.stream_switch_pending.pop(call_id, None)
                invite_state.stream_switch_pending_timestamps.pop(call_id, None)
                invite_state.stream_switch_rollback_depth.pop(call_id, None)
                invite_state.stream_switch_rollback_depth_timestamps.pop(call_id, None)
        except Exception as _switch_err:
            logger.warning(f"Failed to cleanup stream switch state: {_switch_err}")  # W-10 吞异常改为日志
        # R4-01 BYE处理清理playback状态，防止内存泄漏
        try:
            from app.sip.playback_control import playback_control as _pb_ctrl

            if _pb_ctrl:
                _pb_ctrl._playback_states.pop(call_id, None)
        except Exception as _pb_cleanup_err:
            # FIX [2026-07-17 P2-8]: 描述性日志替代 "silently_swallowed_exception"
            logger.warning(f"BYE: failed to cleanup playback state for call_id={call_id}: {_pb_cleanup_err}")
        return
    # else: session 不存在时直接返回 200 OK，防探测

    # Respond 200 OK (Phase2: 无 DB session)
    resp = create_response(message, 200, received_addr=addr)
    await send_response(transport, proto, addr, resp)


def init_handlers():
    from app.sip.server import sip_server
    from app.sip.invite_server_state import invite_server_state
    from app.sip.storm_handler import start_storm_handler
    from loguru import logger

    start_storm_handler()
    invite_server_state.start()

    async def _send_invite_server_message(transport, proto, addr, message):
        # INVITE final-response retransmissions must retain the response path
        # (Via routing and transaction-state handling); BYE is a new request
        # and must be sent to its resolved dialog next hop without Via rewriting.
        if message.status_code is not None:
            return await send_response(transport, proto, addr, message)
        return await send_sip_bytes(proto, transport, addr, message.to_bytes(), parsed_msg=message)

    invite_server_state.set_sender(_send_invite_server_message)
    # 启动时从DB恢复活跃SSRC，防止进程重启后SSRC冲突
    from app.sip.ssrc_manager import ssrc_manager

    _bg_create_task(ssrc_manager.restore_from_db())
    try:
        from app.sip.subscribe_manager import subscribe_manager

        _bg_create_task(subscribe_manager.start())
    except Exception as e:
        logger.warning(f"Failed to start subscribe_manager: {e}")
    sip_server.register_handler("REGISTER", handle_register)
    sip_server.register_handler("MESSAGE", handle_message_request)
    sip_server.register_handler("BYE", handle_bye)
    sip_server.register_handler("INVITE", handle_invite_request)
    sip_server.register_handler("OPTIONS", handle_options)
    sip_server.register_handler("SUBSCRIBE", handle_subscribe)
    sip_server.register_handler("NOTIFY", handle_notify)
    sip_server.register_handler("CANCEL", handle_cancel)
    sip_server.register_handler("ACK", handle_ack)
    sip_server.register_handler("INFO", handle_info)
    sip_server.register_handler("UPDATE", handle_update)  # GB1 SIP UPDATE handler注册
    sip_server.register_response_handler(handle_response)
