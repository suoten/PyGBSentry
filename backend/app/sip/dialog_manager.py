import asyncio
import hashlib
import json
import math
import secrets
import time
from loguru import logger
from enum import Enum
from dataclasses import dataclass, field

# P1-fix [2026-07-17]: Session Timer 后台任务必须使用项目统一的 fire_and_forget
# （带异常回调和任务名），禁止裸 asyncio.create_task
from app.core.async_utils import fire_and_forget


class DialogState(str, Enum):
    EARLY = "early"
    CONFIRMED = "confirmed"
    TERMINATED = "terminated"


@dataclass
class Dialog:
    call_id: str
    from_tag: str
    to_tag: str = ""
    cseq: int = 1
    state: DialogState = DialogState.EARLY
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    local_seq: int = 1
    remote_seq: int = 0
    remote_target: str = ""
    route_set: list[str] = field(default_factory=list)
    secure: bool = False
    session_data: dict = field(default_factory=dict)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    # Serialize outbound in-dialog transactions (e.g. Session refresh vs BYE)
    # independently from the short-lived state mutation lock above.
    _request_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    def is_confirmed(self) -> bool:
        """Check whether confirmed."""
        return self.state == DialogState.CONFIRMED

    def is_terminated(self) -> bool:
        """Check whether terminated."""
        return self.state == DialogState.TERMINATED


class _DialogRequestLock:
    """Per-dialog local lock plus an optional Redis lease for multi-worker safety."""

    def __init__(self, local_lock: asyncio.Lock, manager, dialog: Dialog, redis_key: str | None):
        self._local_lock = local_lock
        self._manager = manager
        self._dialog = dialog
        self._redis_key = redis_key
        self._token = secrets.token_urlsafe(24) if redis_key else None
        self._lease_acquired = False
        self._renew_task: asyncio.Task | None = None
        self._owner_task: asyncio.Task | None = None

    def locked(self) -> bool:
        return self._local_lock.locked()

    async def __aenter__(self):
        await self._local_lock.acquire()
        try:
            if self._redis_key:
                await self._acquire_redis_lease()
                await self._manager._refresh_terminated_dialog_state(self._dialog)
                self._owner_task = asyncio.current_task()
                self._renew_task = asyncio.create_task(
                    self._renew_redis_lease(),
                    name=f"sip_dialog_lock_renew:{self._redis_key[-12:]}",
                )
            return self
        except BaseException:
            if self._lease_acquired:
                await self._release_redis_lease()
            self._local_lock.release()
            raise

    async def _acquire_redis_lease(self) -> None:
        redis = self._manager._get_redis()
        if redis is None:
            raise RuntimeError("Redis is unavailable for SIP dialog request serialization")
        deadline = time.monotonic() + self._manager._request_lock_wait_seconds
        while True:
            try:
                acquired = await redis.set(
                    self._redis_key,
                    self._token,
                    nx=True,
                    ex=self._manager._request_lock_lease_seconds,
                )
            except Exception as exc:
                raise RuntimeError("Redis SIP dialog request lock acquisition failed") from exc
            if acquired:
                self._lease_acquired = True
                return
            if time.monotonic() >= deadline:
                raise TimeoutError("Timed out waiting for SIP dialog request lock")
            await asyncio.sleep(self._manager._request_lock_poll_seconds)

    async def _renew_redis_lease(self) -> None:
        redis = self._manager._get_redis()
        if redis is None:
            if self._owner_task and not self._owner_task.done():
                self._owner_task.cancel()
            return
        while True:
            await asyncio.sleep(self._manager._request_lock_renew_seconds)
            try:
                renewed = await redis.eval(
                    "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('EXPIRE', KEYS[1], ARGV[2]) else return 0 end",
                    1,
                    self._redis_key,
                    self._token,
                    self._manager._request_lock_lease_seconds,
                )
            except Exception:
                renewed = 0
            if int(renewed or 0) != 1:
                logger.error("Lost Redis SIP dialog request lock lease; cancelling in-flight request")
                if self._owner_task and not self._owner_task.done():
                    self._owner_task.cancel()
                return

    async def _verify_redis_lease(self) -> None:
        """Fail the protected operation if its Redis lease is no longer owned."""
        if not self._redis_key or not self._lease_acquired:
            return
        redis = self._manager._get_redis()
        if redis is None:
            raise RuntimeError("Redis is unavailable while verifying SIP dialog request lock")
        try:
            owner = await redis.get(self._redis_key)
        except Exception as exc:
            raise RuntimeError("Redis SIP dialog request lock verification failed") from exc
        if owner != self._token:
            self._lease_acquired = False
            raise RuntimeError("SIP dialog request lock lease was lost")

    async def _release_redis_lease(self) -> None:
        if not self._redis_key or not self._lease_acquired:
            return
        redis = self._manager._get_redis()
        if redis is None:
            logger.error("Redis unavailable while releasing SIP dialog request lock")
            return
        try:
            await redis.eval(
                "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) else return 0 end",
                1,
                self._redis_key,
                self._token,
            )
        except Exception as release_error:
            logger.error(f"Failed to release Redis SIP dialog request lock: {release_error}")
        finally:
            self._lease_acquired = False

    async def __aexit__(self, exc_type, exc, traceback):
        lease_error = None
        try:
            if self._renew_task is not None:
                self._renew_task.cancel()
                await asyncio.gather(self._renew_task, return_exceptions=True)
            if exc_type is None:
                try:
                    await self._verify_redis_lease()
                except Exception as verify_error:
                    lease_error = verify_error
            await self._release_redis_lease()
        finally:
            self._local_lock.release()
        if lease_error is not None:
            raise lease_error
        return False


class DialogManager:
    def __init__(self, max_dialogs: int | None = None, ttl_seconds: int | None = None):
        """Internal helper:   init  ."""
        # P2-6: 硬编码上限配置化 — 通过 settings 覆盖默认值
        try:
            from app.core.config import settings

            if max_dialogs is None:
                max_dialogs = settings.SIP_DIALOG_MAX_COUNT
            if ttl_seconds is None:
                ttl_seconds = settings.SIP_DIALOG_TTL_SECONDS
        except Exception:
            if max_dialogs is None:
                max_dialogs = 50000
            if ttl_seconds is None:
                ttl_seconds = 86400

        self._dialogs: dict[str, Dialog] = {}
        self._max_dialogs = max_dialogs
        self._ttl_seconds = ttl_seconds
        self._global_lock = asyncio.Lock()
        self._cleanup_interval = 300
        self._request_lock_lease_seconds = 120
        self._request_lock_renew_seconds = 30
        self._request_lock_wait_seconds = 15
        self._request_lock_poll_seconds = 0.1
        self._redis_persist: bool = False
        try:
            from app.core.config import settings

            self._redis_persist = (settings.SIP_STATE_BACKEND or "local").strip().lower() == "redis"
        except Exception:
            self._redis_persist = False
        # FIX R24-SEVERE: fire-and-forget persist task tracking to prevent GC
        self._pending_persist_tasks: set[asyncio.Task] = set()
        # Monotonic per-dialog generations prevent out-of-order async Redis
        # writes from replacing newer state (especially termination tombstones).
        self._persist_revisions: dict[str, int] = {}
        # SIP Session Timer (RFC 4028) 回调 — 由 main.py 启动时注册
        # _on_session_refresh: async (call_id, from_tag, dialog) -> bool
        # _on_session_timeout: async (call_id, from_tag, dialog) -> None
        self._on_session_refresh = None
        self._on_session_timeout = None

    def _key(self, call_id: str, from_tag: str, to_tag: str = "") -> str:
        """Return an early-dialog or uniquely identified confirmed-dialog key."""
        base = f"{call_id}|{from_tag}"
        return f"{base}|{to_tag}" if to_tag else base

    def _get_redis(self):
        """Internal helper:  get redis."""
        try:
            from app.core.redis import redis_client

            if redis_client:
                return redis_client
        except Exception as _redis_err:
            # FIX [2026-07-17 P3-9]: 描述性日志替代 "silently_swallowed_exception"
            logger.warning(f"dialog_manager: failed to import redis_client: {_redis_err}")
        return None

    def _snapshot_dialog(self, dialog: Dialog) -> dict | None:
        """R24-02: 在锁内捕获 dialog 快照（无 I/O，安全在锁内调用）。

        返回可直接序列化的 dict，若 redis 持久化未启用则返回 None。
        """
        if not self._redis_persist:
            return None
        redis_key = self._key(dialog.call_id, dialog.from_tag, dialog.to_tag)
        revision = self._persist_revisions.get(redis_key, 0) + 1
        self._persist_revisions[redis_key] = revision
        return {
            "persist_revision": revision,
            "call_id": dialog.call_id,
            "from_tag": dialog.from_tag,
            "to_tag": dialog.to_tag,
            "state": dialog.state.value,
            "cseq": dialog.cseq,
            "created_at": dialog.created_at,
            "updated_at": dialog.updated_at,
            "route_set": list(dialog.route_set or []),
            "session_data": dict(dialog.session_data or {}),
            "remote_target": dialog.remote_target or "",
            "local_seq": dialog.local_seq,
            "remote_seq": dialog.remote_seq,
            "secure": dialog.secure,
        }

    async def _persist_snapshot(self, snapshot: dict, *, raise_on_error: bool = False) -> None:
        """Persist a dialog snapshot, optionally failing closed for CSeq allocation."""
        if not snapshot:
            return
        r = self._get_redis()
        if r is None:
            if raise_on_error:
                raise RuntimeError("Redis is unavailable while persisting SIP dialog state")
            return
        try:
            redis_key = f"gb:sip:dialog:{snapshot['call_id']}|{snapshot['from_tag']}" + (f"|{snapshot['to_tag']}" if snapshot.get("to_tag") else "")
            payload = json.dumps(snapshot, ensure_ascii=False)
            revision = int(snapshot.get("persist_revision", 0) or 0)
            result = await r.eval(
                """
                local current = redis.call('GET', KEYS[1])
                if current then
                    local ok, decoded = pcall(cjson.decode, current)
                    if not ok or type(decoded) ~= 'table' then
                        return -1
                    end
                    local current_revision = tonumber(decoded.persist_revision or 0)
                    if not current_revision then
                        return -1
                    end
                    local incoming_ok, incoming = pcall(cjson.decode, ARGV[2])
                    if not incoming_ok or type(incoming) ~= 'table' then
                        return -1
                    end
                    -- A termination tombstone fences every non-terminated
                    -- snapshot, even when another worker generated the same
                    -- local revision number.
                    if decoded.state == 'terminated' and incoming.state ~= 'terminated' then
                        return 0
                    end
                    if incoming.state ~= 'terminated' and current_revision >= tonumber(ARGV[3]) then
                        return 0
                    end
                end
                local incoming_ok, incoming = pcall(cjson.decode, ARGV[2])
                if not incoming_ok or type(incoming) ~= 'table' then
                    return -1
                end
                local ttl = tonumber(ARGV[1])
                if incoming.state == 'terminated' then
                    ttl = math.max(ttl, 86400)
                end
                redis.call('SETEX', KEYS[1], ttl, ARGV[2])
                return 1
                """,
                1,
                redis_key,
                self._ttl_seconds,
                payload,
                revision,
            )
        except Exception as e:
            logger.warning(f"Redis persist dialog failed: {e}")
            if raise_on_error:
                raise RuntimeError("Redis SIP dialog state persistence failed") from e
            return
        if int(result or 0) != 1:
            reason = "Persisted SIP dialog snapshot is malformed" if int(result or 0) < 0 else "SIP dialog snapshot revision was not persisted"
            if raise_on_error:
                raise RuntimeError(reason)
            logger.warning(reason)

    def _schedule_persist(self, snapshot: dict | None) -> None:
        """R24-02: 调度 fire-and-forget persist task（在锁内调用安全，不阻塞）。

        snapshot 为 None 时静默跳过（redis 持久化未启用）。
        """
        if not snapshot:
            return
        try:
            # P0-16 [2026-07-17]: 带异常回调和任务名的安全任务创建，
            # 避免异常静默吞没；任务存入 _pending_persist_tasks 防止 GC 回收
            task = asyncio.create_task(
                self._persist_snapshot(snapshot),
                name=f"dialog_persist:{snapshot.get('call_id', '?')}",
            )
            self._pending_persist_tasks.add(task)

            def _on_persist_done(t: asyncio.Task) -> None:
                self._pending_persist_tasks.discard(t)
                if t.cancelled():
                    return
                exc = t.exception()
                if exc is not None:
                    logger.error(
                        f"dialog persist task raised: {exc!r}",
                        exc_info=exc,
                    )

            task.add_done_callback(_on_persist_done)
        except RuntimeError:
            # No running event loop (e.g., during sync init), fall back to sync ignore
            pass

    async def _delete_persisted_dialog(self, call_id: str, from_tag: str) -> None:
        """Internal helper:  delete persisted dialog."""
        if not self._redis_persist:
            return
        r = self._get_redis()
        if r is None:
            return
        try:
            redis_key = f"gb:sip:dialog:{call_id}|{from_tag}"
            await r.delete(redis_key)
        except Exception as e:
            logger.warning(f"Redis delete persisted dialog failed: {e}")

    async def restore_from_redis(self) -> None:
        """Restore from redis."""
        if not self._redis_persist:
            return
        r = self._get_redis()
        if r is None:
            return
        try:
            cursor = 0
            restored = 0
            staged_dialogs: dict[str, Dialog] = {}
            staged_revisions: dict[str, int] = {}
            terminated_fork_groups: set[str] = set()
            while True:
                cursor, keys = await r.scan(cursor, match="gb:sip:dialog:*", count=200)
                for key in keys:
                    if isinstance(key, bytes):
                        key = key.decode("utf-8")
                    raw = await r.get(key)
                    if not raw:
                        continue
                    try:
                        data = json.loads(raw if isinstance(raw, str) else raw.decode("utf-8"))
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    if not isinstance(data, dict):
                        logger.warning("Skipping non-object persisted SIP dialog snapshot")
                        continue
                    call_id = str(data.get("call_id") or "")
                    from_tag = str(data.get("from_tag") or "")
                    to_tag = str(data.get("to_tag") or "")
                    if not call_id or not from_tag:
                        continue
                    expected_key = f"gb:sip:dialog:{call_id}|{from_tag}" + (f"|{to_tag}" if to_tag else "")
                    if key != expected_key:
                        logger.error("Skipping SIP dialog snapshot whose Redis key does not match its identity")
                        continue
                    state_str = data.get("state")
                    try:
                        state = DialogState(state_str)
                    except (TypeError, ValueError):
                        logger.error("Skipping SIP dialog snapshot with an invalid state")
                        continue
                    revision = data.get("persist_revision", 0)
                    counters = (
                        data.get("cseq", 1),
                        data.get("local_seq", 1),
                        data.get("remote_seq", 0),
                        revision,
                    )
                    if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in counters):
                        logger.error("Skipping SIP dialog snapshot with invalid sequence or revision fields")
                        continue
                    timestamps = (
                        data.get("created_at", time.time()),
                        data.get("updated_at", time.time()),
                    )
                    if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) for value in timestamps):
                        logger.error("Skipping SIP dialog snapshot with invalid timestamps")
                        continue
                    if (
                        not isinstance(data.get("route_set", []), list)
                        or not isinstance(data.get("session_data", {}), dict)
                        or not isinstance(data.get("remote_target", ""), str)
                        or not isinstance(data.get("secure", False), bool)
                    ):
                        logger.error("Skipping SIP dialog snapshot with invalid structured fields")
                        continue
                    # Skip terminated dialogs during restore, but remember
                    # terminated fork groups so stale early snapshots cannot revive them.
                    if state == DialogState.TERMINATED:
                        # Keep the versioned tombstone until TTL expiry. Deleting
                        # it here would let a delayed older SET resurrect the dialog.
                        if data.get("to_tag"):
                            terminated_fork_groups.add(self._key(call_id, from_tag))
                        revision_key = self._key(call_id, from_tag, data.get("to_tag", ""))
                        staged_revisions[revision_key] = max(
                            staged_revisions.get(revision_key, 0),
                            revision,
                        )
                        continue
                    dialog_key = self._key(call_id, from_tag, data.get("to_tag", ""))
                    if dialog_key in staged_dialogs:
                        continue
                    revision_key = self._key(call_id, from_tag, data.get("to_tag", ""))
                    staged_revisions[revision_key] = max(
                        staged_revisions.get(revision_key, 0),
                        int(data.get("persist_revision", 0) or 0),
                    )
                    dialog = Dialog(
                        call_id=call_id,
                        from_tag=from_tag,
                        to_tag=data.get("to_tag", ""),
                        cseq=data.get("cseq", 1),
                        state=state,
                        created_at=data.get("created_at", time.time()),
                        updated_at=data.get("updated_at", time.time()),
                    )
                    dialog.route_set = data.get("route_set", [])
                    dialog.session_data = data.get("session_data", {})
                    dialog.remote_target = data.get("remote_target", "")
                    dialog.local_seq = data.get("local_seq", 1)
                    dialog.remote_seq = data.get("remote_seq", 0)
                    dialog.secure = data.get("secure", False)
                    staged_dialogs[dialog_key] = dialog
                    restored += 1
                if cursor == 0:
                    break

            # Redis may contain the original early-dialog key as well as one
            # full key per confirmed fork. Reuse the first confirmed object as
            # the early-key anchor so enumeration/capacity accounting does not
            # mistake that persisted alias for an additional dialog.
            forks_by_early_key: dict[str, list[Dialog]] = {}
            for dialog in staged_dialogs.values():
                if dialog.to_tag:
                    early_key = self._key(dialog.call_id, dialog.from_tag)
                    forks_by_early_key.setdefault(early_key, []).append(dialog)
            all_fork_groups = set(forks_by_early_key) | terminated_fork_groups
            for early_key in all_fork_groups:
                forks = forks_by_early_key.get(early_key, [])
                active_forks = [dialog for dialog in forks if dialog.is_confirmed() and not dialog.is_terminated()]
                if active_forks:
                    staged_dialogs[early_key] = active_forks[0]
                elif early_key in terminated_fork_groups:
                    # A stale pre-confirmation snapshot must not resurrect a
                    # call after every persisted fork has been terminated.
                    staged_dialogs.pop(early_key, None)

            # Publish only after the complete Redis scan succeeds. A failed
            # scan must not leave a partially restored in-memory dialog table.
            async with self._global_lock:
                for revision_key, revision in staged_revisions.items():
                    self._persist_revisions[revision_key] = max(
                        self._persist_revisions.get(revision_key, 0),
                        revision,
                    )
                for dialog_key, dialog in staged_dialogs.items():
                    self._dialogs.setdefault(dialog_key, dialog)
            if restored > 0:
                logger.info(f"Restored {restored} dialog(s) from Redis")
        except Exception as e:
            logger.warning(f"Restore dialogs from Redis failed: {e}")

    async def create_dialog(
        self,
        call_id: str,
        from_tag: str,
        *,
        cseq: int = 1,
        remote_target: str = "",
        session_data: dict | None = None,
    ) -> Dialog:
        """Create dialog."""
        key = self._key(call_id, from_tag)
        async with self._global_lock:
            if key in self._dialogs:
                existing = self._dialogs[key]
                if existing.is_terminated():
                    del self._dialogs[key]
                else:
                    return existing
            dialog = Dialog(
                call_id=call_id,
                from_tag=from_tag,
                cseq=cseq,
                remote_target=remote_target,
                session_data=session_data or {},
            )
            self._dialogs[key] = dialog
            if len({id(item) for item in self._dialogs.values()}) > self._max_dialogs:
                await self._evict_oldest()
            # FIX R24-SEVERE: 锁内捕获快照，锁外 fire-and-forget 持久化（避免 Redis I/O 阻塞 _global_lock）
            self._schedule_persist(self._snapshot_dialog(dialog))
            return dialog

    async def confirm_dialog(
        self,
        call_id: str,
        from_tag: str,
        to_tag: str,
        *,
        cseq: int | None = None,
        remote_target: str = "",
        route_set: list[str] | None = None,
    ) -> Dialog | None:
        """Confirm a dialog, optionally populating route_set from Record-Route headers.

        Args:
            call_id: SIP Call-ID header value.
            from_tag: From tag value.
            to_tag: To tag value from the confirming response.
            cseq: Optional CSeq number.
            remote_target: Optional Contact URI from the remote party.
            route_set: Optional list of Route header values (from Record-Route of the response).
        """
        early_key = self._key(call_id, from_tag)
        confirmed_key = self._key(call_id, from_tag, to_tag)
        async with self._global_lock:
            dialog = self._dialogs.get(confirmed_key) or self._dialogs.get(early_key)
            if dialog is None or dialog.is_terminated():
                return None
            # Forked INVITEs may receive multiple 2xx responses with distinct To-tags.
            if dialog.to_tag and dialog.to_tag != to_tag:
                existing_fork = self._dialogs.get(confirmed_key)
                if existing_fork is not None:
                    dialog = existing_fork
                else:
                    dialog = Dialog(
                        call_id=dialog.call_id,
                        from_tag=dialog.from_tag,
                        to_tag=to_tag,
                        cseq=dialog.cseq,
                        state=DialogState.CONFIRMED,
                        created_at=dialog.created_at,
                        updated_at=time.time(),
                        local_seq=dialog.local_seq,
                        remote_seq=dialog.remote_seq,
                        remote_target=dialog.remote_target,
                        route_set=list(dialog.route_set),
                        secure=dialog.secure,
                        session_data={k: v for k, v in dialog.session_data.items() if k != "_session_timer_task"},
                    )
                    self._dialogs[confirmed_key] = dialog
            # Keep the early key as the fork anchor, while also indexing
            # the first confirmed dialog by its complete SIP dialog ID.
            # Later 2xx responses can then create independent To-tag branches.
            self._dialogs[confirmed_key] = dialog
            async with dialog._lock:
                if dialog.is_terminated():
                    return None
                dialog.to_tag = to_tag
                dialog.state = DialogState.CONFIRMED
                dialog.updated_at = time.time()
                if cseq is not None:
                    dialog.cseq = cseq
                    dialog.local_seq = max(int(dialog.local_seq or 0), int(cseq))
                if remote_target:
                    dialog.remote_target = remote_target
                if route_set is not None:
                    dialog.route_set = route_set
                self._schedule_persist(self._snapshot_dialog(dialog))
                return dialog

    async def get_dialog(self, call_id: str, from_tag: str, to_tag: str = "") -> Dialog | None:
        """Return dialog."""
        # P2 竞态条件 — 读取方法添加锁保护
        key = self._key(call_id, from_tag, to_tag)
        async with self._global_lock:
            return self._dialogs.get(key) or (self._dialogs.get(self._key(call_id, from_tag)) if not to_tag else None)

    async def find_by_call_id(self, call_id: str) -> list[Dialog]:
        """Find by call id."""
        # P2 竞态条件 — 读取方法添加锁保护
        async with self._global_lock:
            unique: dict[int, Dialog] = {}
            for dialog in self._dialogs.values():
                if dialog.call_id == call_id and not dialog.is_terminated():
                    unique[id(dialog)] = dialog
            return list(unique.values())

    async def terminate_dialog(self, call_id: str, from_tag: str, to_tag: str = "") -> Dialog | None:
        """Terminate a dialog after any in-flight outbound request has completed."""
        key = self._key(call_id, from_tag, to_tag)
        async with self._global_lock:
            dialog = self._dialogs.get(key)
            if dialog is None and not to_tag:
                dialog = self._dialogs.get(self._key(call_id, from_tag))
            if dialog is None:
                return None

        # Do not hold _global_lock while waiting for local or distributed locks.
        request_lock = await self.acquire_dialog_request_lock(call_id, from_tag, to_tag)
        if request_lock is None:
            return dialog
        snapshot = None
        previous_state = None
        previous_updated_at = None
        async with request_lock:
            async with self._global_lock:
                current = self._dialogs.get(key)
                if current is None and not to_tag:
                    current = self._dialogs.get(self._key(call_id, from_tag))
                if current is not dialog:
                    return current
                async with dialog._lock:
                    if dialog.is_terminated():
                        return dialog
                    previous_state = dialog.state
                    previous_updated_at = dialog.updated_at
                    dialog.state = DialogState.TERMINATED
                    dialog.updated_at = time.time()
                    snapshot = self._snapshot_dialog(dialog)
            # Publish the tombstone before releasing the distributed request lock.
            if snapshot:
                try:
                    await self._persist_snapshot(snapshot, raise_on_error=self._redis_persist)
                except Exception:
                    # Do not leave a local-only tombstone when Redis rejected it:
                    # another worker would still observe the old confirmed state.
                    async with self._global_lock:
                        async with dialog._lock:
                            if dialog.state == DialogState.TERMINATED:
                                dialog.state = previous_state
                                dialog.updated_at = previous_updated_at
                    raise
            async with self._global_lock:
                async with dialog._lock:
                    timer_task = dialog.session_data.pop("_session_timer_task", None)
                    if timer_task is not None and not timer_task.done():
                        timer_task.cancel()
        return dialog

    # W-05 acquire_dialog_lock添加全局锁保护，与其它方法一致
    async def acquire_dialog_lock(self, call_id: str, from_tag: str, to_tag: str = "") -> asyncio.Lock | None:
        """Acquire the lock for a dialog.

        WARNING: There is an inherent race window between acquiring this lock
        and using the dialog. Callers MUST re-check dialog existence after
        acquiring the lock, e.g.:

            lock = await dialog_manager.acquire_dialog_lock(call_id, from_tag)
            if lock is None:
                return
            async with lock:
                dialog = await dialog_manager.get_dialog(call_id, from_tag)
                if dialog is None or dialog.state == DialogState.TERMINATED:
                    return
                # ... proceed with operation
        """
        key = self._key(call_id, from_tag, to_tag)
        async with self._global_lock:
            dialog = self._dialogs.get(key) or (self._dialogs.get(self._key(call_id, from_tag)) if not to_tag else None)
            if not dialog:
                return None
            return dialog._lock

    async def _refresh_terminated_dialog_state(self, dialog: Dialog) -> None:
        """Observe a remote worker's persisted tombstone while holding its Redis lease."""
        if not self._redis_persist:
            return
        redis = self._get_redis()
        if redis is None:
            raise RuntimeError("Redis is unavailable while refreshing SIP dialog state")
        redis_key = f"gb:sip:dialog:{dialog.call_id}|{dialog.from_tag}" + (f"|{dialog.to_tag}" if dialog.to_tag else "")
        try:
            payload = await redis.get(redis_key)
        except Exception as exc:
            raise RuntimeError("Redis SIP dialog state refresh failed") from exc
        if not payload:
            return
        try:
            snapshot = json.loads(payload)
            if not isinstance(snapshot, dict):
                raise ValueError("snapshot must be a JSON object")
        except (TypeError, ValueError) as exc:
            logger.error("Refusing SIP dialog operation with malformed persisted snapshot")
            raise RuntimeError("Persisted SIP dialog snapshot is invalid") from exc
        expected_identity = (dialog.call_id, dialog.from_tag, dialog.to_tag)
        snapshot_identity = (
            str(snapshot.get("call_id") or ""),
            str(snapshot.get("from_tag") or ""),
            str(snapshot.get("to_tag") or ""),
        )
        if snapshot_identity != expected_identity:
            logger.error("Refusing SIP dialog snapshot with mismatched identity")
            raise RuntimeError("Persisted SIP dialog snapshot identity mismatch")
        if not isinstance(snapshot.get("route_set", []), list):
            raise RuntimeError("Persisted SIP dialog route set is invalid")
        if not isinstance(snapshot.get("session_data", {}), dict):
            raise RuntimeError("Persisted SIP dialog session data is invalid")
        try:
            remote_revision = int(snapshot.get("persist_revision", 0) or 0)
            remote_local_seq = int(snapshot.get("local_seq", 0) or 0)
            remote_remote_seq = int(snapshot.get("remote_seq", 0) or 0)
            remote_cseq = int(snapshot.get("cseq", 0) or 0)
            remote_updated_at = float(snapshot.get("updated_at", 0) or 0)
        except (TypeError, ValueError, OverflowError) as exc:
            raise RuntimeError("Persisted SIP dialog counters are invalid") from exc
        if min(remote_revision, remote_local_seq, remote_remote_seq, remote_cseq) < 0:
            raise RuntimeError("Persisted SIP dialog counters are invalid")
        async with self._global_lock:
            if not any(item is dialog for item in self._dialogs.values()):
                return
            async with dialog._lock:
                revision_key = self._key(dialog.call_id, dialog.from_tag, dialog.to_tag)
                local_revision = self._persist_revisions.get(revision_key, 0)
                self._persist_revisions[revision_key] = max(local_revision, remote_revision)
                dialog.local_seq = max(dialog.local_seq, remote_local_seq)
                dialog.remote_seq = max(dialog.remote_seq, remote_remote_seq)
                dialog.cseq = max(dialog.cseq, remote_cseq)
                if remote_revision > local_revision:
                    # The Redis lease serializes dialog writers. A newer snapshot
                    # is therefore authoritative for negotiated routing/session
                    # state, not just for the terminal flag and sequence counters.
                    if "remote_target" in snapshot:
                        dialog.remote_target = str(snapshot.get("remote_target") or "")
                    if "route_set" in snapshot:
                        dialog.route_set = list(snapshot.get("route_set") or [])
                    if "session_data" in snapshot:
                        dialog.session_data = dict(snapshot.get("session_data") or {})
                    if snapshot.get("state") == DialogState.TERMINATED.value:
                        dialog.state = DialogState.TERMINATED
                    elif snapshot.get("state") == DialogState.CONFIRMED.value:
                        dialog.state = DialogState.CONFIRMED
                    dialog.updated_at = max(
                        dialog.updated_at,
                        remote_updated_at,
                    )

    async def acquire_dialog_request_lock(self, call_id: str, from_tag: str, to_tag: str = "") -> _DialogRequestLock | None:
        """Return a local lock augmented with a Redis lease in multi-worker mode."""
        key = self._key(call_id, from_tag, to_tag)
        async with self._global_lock:
            dialog = self._dialogs.get(key) or (self._dialogs.get(self._key(call_id, from_tag)) if not to_tag else None)
            if dialog is None or dialog.is_terminated():
                return None
            redis_key = None
            if self._redis_persist:
                digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
                redis_key = f"gb:sip:dialog_request_lock:{digest}"
            return _DialogRequestLock(dialog._request_lock, self, dialog, redis_key)

    async def next_cseq(self, call_id: str, from_tag: str, to_tag: str = "", minimum: int = 0) -> int | None:
        """Allocate and persist the next local CSeq before an outbound request is sent."""
        key = self._key(call_id, from_tag, to_tag)
        snapshot = None
        async with self._global_lock:
            dialog = self._dialogs.get(key) or (self._dialogs.get(self._key(call_id, from_tag)) if not to_tag else None)
            if not dialog:
                return None
            async with dialog._lock:
                if dialog.is_terminated():
                    return None
                dialog.cseq = max(int(dialog.cseq or 0), int(minimum or 0)) + 1
                dialog.local_seq = max(int(dialog.local_seq or 0), dialog.cseq)
                dialog.updated_at = time.time()
                cseq = dialog.cseq
                snapshot = self._snapshot_dialog(dialog)
        # The caller holds the per-dialog request lease. Persisting before return
        # prevents another worker from allocating the same CSeq after lease handoff.
        if snapshot:
            await self._persist_snapshot(snapshot, raise_on_error=self._redis_persist)
        return cseq

    async def update_remote_target(
        self,
        call_id: str,
        from_tag: str,
        remote_target: str,
        to_tag: str = "",
        *,
        persist_immediately: bool = False,
    ) -> bool:
        """Update a dialog target, optionally waiting for its Redis snapshot."""
        target = str(remote_target or "").strip()
        if not target:
            return False
        key = self._key(call_id, from_tag, to_tag)
        snapshot = None
        async with self._global_lock:
            dialog = self._dialogs.get(key)
            if dialog is None or dialog.is_terminated():
                return False
            async with dialog._lock:
                dialog.remote_target = target
                dialog.updated_at = time.time()
                snapshot = self._snapshot_dialog(dialog)
                if not persist_immediately:
                    self._schedule_persist(snapshot)
        if persist_immediately and snapshot:
            await self._persist_snapshot(snapshot, raise_on_error=self._redis_persist)
        return True

    async def update_remote_seq(self, call_id: str, from_tag: str, remote_cseq: int, to_tag: str = "") -> bool:
        """Validate and persist monotonically increasing remote CSeq across workers."""
        if remote_cseq < 0:
            return False
        key = self._key(call_id, from_tag, to_tag)
        if self._redis_persist:
            dialog = await self.get_dialog(call_id, from_tag, to_tag)
            if dialog is None:
                redis = self._get_redis()
                if redis is None:
                    raise RuntimeError("Redis is unavailable while validating remote SIP CSeq")
                redis_key = f"gb:sip:dialog:{call_id}|{from_tag}" + (f"|{to_tag}" if to_tag else "")
                try:
                    payload = await redis.get(redis_key)
                except Exception as exc:
                    raise RuntimeError("Redis SIP dialog lookup failed during CSeq validation") from exc
                if payload:
                    try:
                        snapshot = json.loads(payload)
                        restored = Dialog(
                            call_id=str(snapshot["call_id"]),
                            from_tag=str(snapshot["from_tag"]),
                            to_tag=str(snapshot.get("to_tag") or ""),
                            cseq=int(snapshot.get("cseq", 1) or 1),
                            state=DialogState(snapshot.get("state", DialogState.EARLY.value)),
                            created_at=float(snapshot.get("created_at", time.time()) or time.time()),
                            updated_at=float(snapshot.get("updated_at", time.time()) or time.time()),
                            local_seq=int(snapshot.get("local_seq", 1) or 1),
                            remote_seq=int(snapshot.get("remote_seq", 0) or 0),
                            remote_target=str(snapshot.get("remote_target") or ""),
                            route_set=list(snapshot.get("route_set") or []),
                            secure=bool(snapshot.get("secure", False)),
                            session_data=dict(snapshot.get("session_data") or {}),
                        )
                    except (KeyError, TypeError, ValueError) as exc:
                        raise RuntimeError("Persisted SIP dialog snapshot is invalid during CSeq validation") from exc
                    async with self._global_lock:
                        existing = self._dialogs.get(key)
                        if existing is None:
                            self._dialogs[key] = restored
                            self._persist_revisions[key] = max(
                                self._persist_revisions.get(key, 0),
                                int(snapshot.get("persist_revision", 0) or 0),
                            )
                            dialog = restored
                        else:
                            dialog = existing
                else:
                    return True
            request_lock = await self.acquire_dialog_request_lock(call_id, from_tag, to_tag)
            if request_lock is None:
                return False
            async with request_lock:
                snapshot = None
                async with self._global_lock:
                    current = self._dialogs.get(key)
                    if current is None or current.is_terminated():
                        return False
                    async with current._lock:
                        if current.remote_seq > 0 and remote_cseq <= current.remote_seq:
                            logger.warning(
                                f"dialog CSeq monotonic violation: call_id={call_id} remote_seq={current.remote_seq} received={remote_cseq}"
                            )
                            return False
                        current.remote_seq = remote_cseq
                        current.updated_at = time.time()
                        snapshot = self._snapshot_dialog(current)
                if snapshot:
                    await self._persist_snapshot(snapshot, raise_on_error=True)
                return True

        async with self._global_lock:
            dialog = self._dialogs.get(key)
            if not dialog:
                return True
            async with dialog._lock:
                if dialog.remote_seq > 0 and remote_cseq <= dialog.remote_seq:
                    logger.warning(f"dialog CSeq monotonic violation: call_id={call_id} remote_seq={dialog.remote_seq} received={remote_cseq}")
                    return False
                if remote_cseq > dialog.remote_seq:
                    dialog.remote_seq = remote_cseq
                    dialog.updated_at = time.time()
                    self._schedule_persist(self._snapshot_dialog(dialog))
                return True

    async def update_session_data(
        self,
        call_id: str,
        from_tag: str,
        data: dict,
        to_tag: str = "",
        *,
        persist_immediately: bool = False,
    ) -> None:
        """Update session data, optionally waiting for its Redis snapshot."""
        key = self._key(call_id, from_tag, to_tag)
        snapshot = None
        async with self._global_lock:
            dialog = self._dialogs.get(key) or (self._dialogs.get(self._key(call_id, from_tag)) if not to_tag else None)
            if not dialog:
                return
            async with dialog._lock:
                dialog.session_data.update(data)
                dialog.updated_at = time.time()
                snapshot = self._snapshot_dialog(dialog)
                if not persist_immediately:
                    self._schedule_persist(snapshot)
        if persist_immediately and snapshot:
            await self._persist_snapshot(snapshot, raise_on_error=self._redis_persist)

    # ------------------------------------------------------------------
    # SIP Session Timer (RFC 4028)
    # ------------------------------------------------------------------
    # PyGBSentry 同时可作为 UAC（点播设备）和 UAS（级联被点播）。Session Timer
    # 状态全部存入 dialog.session_data，便于 Redis 持久化与回放：
    #   - "session_expires":   int   — 协商后的过期秒数（0 表示无 Session Timer）
    #   - "session_refresher": str   — "uac" / "uas" / ""
    #   - "local_role":        str   — "uac" / "uas"（PyGBSentry 在该对话中的角色）
    #   - "last_refresh_at":   float — monotonic 时钟时间戳，避免壁钟漂移
    #   - "_session_timer_task": asyncio.Task — 进程内任务引用（不持久化）
    #
    # refresher 判定：当 session_refresher == local_role 时，本端为刷新方，
    # 在 expires/2 时发送会话内 re-INVITE 保活；否则为看门狗，在 expires 超时
    # 未收到刷新时主动发送 BYE 释放会话并联动释放 SSRC/RTP 端口。

    def set_session_timer_callbacks(self, on_refresh, on_timeout) -> None:
        """注册 Session Timer 刷新/超时回调。

        Args:
            on_refresh: ``async (call_id, from_tag, dialog) -> bool``
                refresher 方在 expires/2 时调用，返回 True 表示 re-INVITE 成功
                并更新 last_refresh_at；False 表示刷新失败，触发超时回调。
            on_timeout: ``async (call_id, from_tag, dialog) -> None``
                非刷新方超时或刷新失败时调用，应发送 BYE 并联动释放 SSRC/RTP 端口。
        """
        self._on_session_refresh = on_refresh
        self._on_session_timeout = on_timeout

    async def set_session_timer(
        self,
        call_id: str,
        from_tag: str,
        expires: int,
        refresher: str,
        local_role: str = "uac",
        to_tag: str = "",
    ) -> bool:
        """为已存在的 dialog 设置 Session Timer 参数。

        Args:
            call_id: SIP Call-ID。
            from_tag: 本端 From tag。
            expires: 协商后的 Session-Expires 秒数。``0`` 表示无 Session Timer
                （GB28181 设备不支持时降级），仍会记录 ``session_expires=0`` 状态
                以便上层区分"已协商但禁用"与"未协商"，但返回 False 不启动定时器。
            refresher: ``"uac"`` / ``"uas"`` / ``""``。
            local_role: PyGBSentry 在该对话中的角色，``"uac"`` 或 ``"uas"``。
                默认 ``"uac"``（点播设备的常见场景）。

        Returns:
            True — 已写入状态且 expires>0（应启动定时器）；
            False — dialog 不存在或 expires<=0（不启动定时器，GB28181 降级）。
        """
        key = self._key(call_id, from_tag, to_tag)
        async with self._global_lock:
            dialog = self._dialogs.get(key)
            if not dialog:
                return False
            async with dialog._lock:
                # 即使 expires=0 也写入状态，以便上层识别"已协商但禁用"
                dialog.session_data["session_expires"] = int(expires)
                dialog.session_data["session_refresher"] = str(refresher or "").lower()
                dialog.session_data["local_role"] = str(local_role or "uac").lower()
                # FIX [memory-lesson]: TTL 判断必须使用 monotonic 时钟，
                # 避免壁钟与进程秒数混用导致刷新判断失效
                dialog.session_data["last_refresh_at"] = time.monotonic()
                dialog.updated_at = time.time()
                self._schedule_persist(self._snapshot_dialog(dialog))
                return expires > 0

    async def update_session_refresh(self, call_id: str, from_tag: str, to_tag: str = "") -> None:
        """更新 last_refresh_at 时间戳（收到对端 re-INVITE/UPDATE 或本端刷新成功时调用）。"""
        key = self._key(call_id, from_tag, to_tag)
        async with self._global_lock:
            dialog = self._dialogs.get(key)
            if not dialog:
                return
            async with dialog._lock:
                dialog.session_data["last_refresh_at"] = time.monotonic()
                dialog.updated_at = time.time()
                self._schedule_persist(self._snapshot_dialog(dialog))

    def start_session_timer(self, call_id: str, from_tag: str, to_tag: str = "") -> None:
        """为 dialog 启动 Session Timer 后台任务（refresher 刷新或 watchdog 超时）。

        必须先调用 :meth:`set_session_timer` 写入参数。任务通过项目统一的
        :func:`app.core.async_utils.fire_and_forget` 调度（带异常回调和任务名），
        引用存入 ``session_data["_session_timer_task"]`` 以便 :meth:`terminate_dialog`
        取消。expires<=0 时为 no-op（GB28181 降级路径）。
        """
        key = self._key(call_id, from_tag, to_tag)
        # 同步读取 session_expires 与角色（不持锁，仅判断是否需要启动）
        dialog = self._dialogs.get(key)
        if not dialog:
            return
        expires = int(dialog.session_data.get("session_expires", 0) or 0)
        if expires <= 0:
            return
        # 取消已存在的旧任务
        old_task = dialog.session_data.get("_session_timer_task")
        if old_task is not None and not old_task.done():
            try:
                old_task.cancel()
            except Exception as _cancel_old_err:
                # FIX [2026-07-17 P3-9]: 描述性日志替代 "silently_swallowed_exception"
                logger.warning(f"start_session_timer: failed to cancel old task for {call_id}: {_cancel_old_err}")
        # 通过 fire_and_forget 调度（带异常回调和任务名）
        task = fire_and_forget(
            self._session_timer_task_loop(call_id, from_tag, to_tag),
            name=f"session_timer:{call_id}",
        )
        if task is not None:
            dialog.session_data["_session_timer_task"] = task

    async def _session_timer_task_loop(self, call_id: str, from_tag: str, to_tag: str = "") -> None:
        """Session Timer 单 dialog 守护协程。

        - refresher 方：在 expires/2 时调用 ``on_refresh`` 发送会话内 re-INVITE，
          成功后更新 last_refresh_at 并循环；失败则调用 ``on_timeout`` 终止。
        - 非刷新方（watchdog）：在 expires 超时后检查 last_refresh_at 是否更新，
          未更新则调用 ``on_timeout`` 发送 BYE 释放会话。
        """
        key = self._key(call_id, from_tag, to_tag)
        # 读取参数（一次性快照；若对端 re-INVITE 协商新值会通过 set_session_timer 重置任务）
        dialog = self._dialogs.get(key)
        if not dialog:
            return
        expires = int(dialog.session_data.get("session_expires", 0) or 0)
        refresher = str(dialog.session_data.get("session_refresher", "") or "").lower()
        local_role = str(dialog.session_data.get("local_role", "uac") or "uac").lower()
        if expires <= 0:
            return
        local_is_refresher = (refresher == local_role) and refresher in ("uac", "uas")
        # 未指定 refresher 时按 RFC 4028 默认 UAC 刷新
        if not refresher:
            local_is_refresher = local_role == "uac"

        try:
            if local_is_refresher:
                await self._refresher_loop(call_id, from_tag, expires, to_tag)
            else:
                await self._watchdog_loop(call_id, from_tag, expires, to_tag)
        except asyncio.CancelledError:
            logger.debug(f"session_timer cancelled for call_id={call_id}")
            raise
        except Exception as e:
            # fire_and_forget 已有 done_callback 兜底记录 ERROR，此处仅 debug
            logger.warning(f"session_timer loop error for call_id={call_id}: {e}")

    async def _refresher_loop(self, call_id: str, from_tag: str, expires: int, to_tag: str = "") -> None:
        """刷新方循环：expires/2 间隔发送 re-INVITE 保活。"""
        # 防御性上限：单 dialog 最多刷新 100000 次（约 1800s/2 * 100000 ≈ 5 年）
        max_iterations = 100000
        for _ in range(max_iterations):
            # Read the latest negotiated interval before each refresh. A
            # successful in-dialog re-INVITE may renegotiate Session-Expires.
            dialog = await self.get_dialog(call_id, from_tag, to_tag)
            if dialog is None or dialog.is_terminated():
                return
            current_expires = int(dialog.session_data.get("session_expires", expires) or expires)
            if current_expires <= 0:
                return
            # expires/2 触发刷新（RFC 4028 §7）
            await asyncio.sleep(max(float(current_expires) / 2.0, 1.0))
            # 重新读取最新状态（dialog 可能已被 terminate）
            dialog = await self.get_dialog(call_id, from_tag, to_tag)
            if dialog is None or dialog.is_terminated():
                return
            # 调用刷新回调（发送会话内 re-INVITE）
            if self._on_session_refresh is None:
                logger.debug(f"session_timer: no refresh callback registered for {call_id}")
                return
            try:
                ok = await self._on_session_refresh(call_id, from_tag, dialog)
            except Exception as refresh_err:
                logger.warning(f"session_timer refresh callback error for {call_id}: {refresh_err}")
                ok = False
            if ok:
                await self.update_session_refresh(call_id, from_tag, to_tag)
                logger.debug(f"session_timer refresh ok for {call_id}")
            else:
                # 刷新失败 → 触发超时（发 BYE）
                logger.warning(f"session_timer refresh failed for {call_id}, triggering timeout BYE")
                if self._on_session_timeout is not None:
                    try:
                        await self._on_session_timeout(call_id, from_tag, dialog)
                    except Exception as timeout_err:
                        logger.warning(f"session_timer timeout callback error after refresh-fail for {call_id}: {timeout_err}")
                await self.terminate_dialog(call_id, from_tag, to_tag)
                return
        logger.warning(f"session_timer refresher_loop hit max_iterations for {call_id}")

    async def _watchdog_loop(self, call_id: str, from_tag: str, expires: int, to_tag: str = "") -> None:
        """看门狗循环：expires 超时未收到刷新则发 BYE。"""
        # 最多 100000 次超时检查（实际 1 次超时即终止）
        for _ in range(100000):
            await asyncio.sleep(max(float(expires), 1.0))
            dialog = await self.get_dialog(call_id, from_tag, to_tag)
            if dialog is None or dialog.is_terminated():
                return
            last_refresh = float(dialog.session_data.get("last_refresh_at", 0.0) or 0.0)
            now = time.monotonic()
            # 若距离上次刷新已超过 expires → 视为对端静默掉线
            if (now - last_refresh) >= float(expires):
                logger.warning(
                    f"session_timer watchdog timeout for call_id={call_id} "
                    f"(no refresh for {now - last_refresh:.0f}s, expires={expires}s), sending BYE"
                )
                if self._on_session_timeout is not None:
                    try:
                        await self._on_session_timeout(call_id, from_tag, dialog)
                    except Exception as timeout_err:
                        logger.warning(f"session_timer timeout callback error for {call_id}: {timeout_err}")
                await self.terminate_dialog(call_id, from_tag, to_tag)
                return

    async def terminate_dialogs_by_device(self, gb_id: str) -> list[Dialog]:
        """Terminate all dialogs for a device after their outbound requests finish."""
        async with self._global_lock:
            candidates = list(
                {
                    id(dialog): dialog
                    for dialog in self._dialogs.values()
                    if not dialog.is_terminated()
                    and ((dialog.session_data or {}).get("device_id") == gb_id or (dialog.session_data or {}).get("gb_id") == gb_id)
                }.values()
            )

        terminated: list[Dialog] = []
        for dialog in candidates:
            request_lock = await self.acquire_dialog_request_lock(dialog.call_id, dialog.from_tag, dialog.to_tag)
            if request_lock is None:
                continue
            snapshot = None
            async with request_lock:
                async with self._global_lock:
                    if not any(item is dialog for item in self._dialogs.values()):
                        continue
                    if dialog.is_terminated():
                        continue
                    async with dialog._lock:
                        if dialog.is_terminated():
                            continue
                        dialog.state = DialogState.TERMINATED
                        dialog.updated_at = time.time()
                        snapshot = self._snapshot_dialog(dialog)
                if snapshot:
                    await self._persist_snapshot(snapshot)
                terminated.append(dialog)

        if terminated:
            logger.info(f"Terminated {len(terminated)} dialog(s) for device {gb_id}")
        return terminated

    async def _evict_oldest(self) -> None:
        """Evict unique dialog objects without leaving stale alias keys."""
        now = time.time()
        unique = {id(dialog): dialog for dialog in self._dialogs.values()}

        def remove_dialog(target: Dialog) -> None:
            # Persist a newer tombstone before dropping the in-memory object.
            # This fences any older fire-and-forget snapshot still in flight.
            target.state = DialogState.TERMINATED
            target.updated_at = now
            self._schedule_persist(self._snapshot_dialog(target))
            for key, dialog in list(self._dialogs.items()):
                if dialog is target:
                    self._dialogs.pop(key, None)

        expired = [dialog for dialog in unique.values() if dialog.is_terminated() or (now - dialog.updated_at) > self._ttl_seconds]
        for dialog in expired:
            remove_dialog(dialog)

        unique = {id(dialog): dialog for dialog in self._dialogs.values()}
        if len(unique) > self._max_dialogs:
            # Prefer evicting EARLY dialogs; keep confirmed active calls whenever possible.
            over = len(unique) - self._max_dialogs + 100
            non_confirmed = sorted(
                (dialog for dialog in unique.values() if not dialog.is_confirmed()),
                key=lambda dialog: dialog.updated_at,
            )
            evicted = 0
            for dialog in non_confirmed:
                if evicted >= over:
                    break
                remove_dialog(dialog)
                evicted += 1

            if evicted < over:
                confirmed = sorted(
                    (dialog for dialog in {id(item): item for item in self._dialogs.values()}.values() if dialog.is_confirmed()),
                    key=lambda dialog: dialog.updated_at,
                )
                for dialog in confirmed[: over - evicted]:
                    logger.warning(
                        f"S-05: Forced eviction of CONFIRMED dialog {self._key(dialog.call_id, dialog.from_tag, dialog.to_tag)} "
                        f"(capacity limit {self._max_dialogs})"
                    )
                    remove_dialog(dialog)

    async def cleanup_loop(self) -> None:
        """Cleanup loop."""
        while True:
            try:
                await asyncio.sleep(self._cleanup_interval)
                await self._evict_oldest()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(f"DialogManager cleanup error: {e}")

    def stats(self) -> dict:
        """Stats."""
        states = {}
        for d in self._dialogs.values():
            s = d.state.value
            states[s] = states.get(s, 0) + 1
        return {
            "total": len(self._dialogs),
            "by_state": states,
        }


dialog_manager = DialogManager()
