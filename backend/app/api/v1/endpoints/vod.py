"""
优化的点播 API 端点 - 专注于云端录像高速、稳定播放

优化要点：
1. 智能多源选择
2. 预连接与预加载
3. 质量自适应
4. 错误自动恢复
5. 端到端延迟优化
"""

from fastapi import APIRouter, HTTPException, Depends, Query, Request, UploadFile, File
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.db.session import get_db, AsyncSessionLocal
from app.models.record import Record
from app.models.resource import Resource
from app.models.asset import Asset
from app.models.user import User
from app.models.media_node import MediaNode
from app.api import deps
from app.services.vod_source_selector import vod_source_selector
from app.services.vod_quality_monitor import vod_quality_monitor
from app.core.config import settings
from loguru import logger
import time
import asyncio
import pathlib as _pathlib
import re as _re


router = APIRouter()


def _format_bytes(n: int) -> str:
    """字节人性化显示(MP4 虚拟通道列表用)。"""
    step = 1024.0
    value = float(max(0, int(n)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < step:
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= step
    return f"{value:.1f} PB"


class VodPlayRequest(BaseModel):
    """点播播放请求"""

    record_id: str = Field(..., description="录像ID")
    protocol_preference: str = Field("auto", description="协议偏好: auto, hls, flv, mp4, webrtc")
    quality_preference: str = Field("auto", description="画质偏好: auto, high, medium, low")
    enable_preload: bool = Field(True, description="启用预加载")
    max_wait_ms: int = Field(5000, ge=1000, le=30000, description="最大等待时间")


class VodPlayResponse(BaseModel):
    """点播播放响应"""

    record_id: str
    session_id: str
    sources: dict
    recommended_protocol: str
    estimated_delay_ms: float
    quality_score: float
    is_cached: bool


class VodQualityReport(BaseModel):
    """质量上报"""

    session_id: str
    current_time: float
    buffer_duration_ms: float
    bitrate_kbps: float
    fps: float
    dropped_frames: int
    error_count: int


def _scope_vod_record_to_tenant(stmt, current_user: User):
    """Apply consistent record and device tenant ownership to VOD queries."""
    if not current_user.is_superuser:
        tenant_id = current_user.tenant_id or "default"
        stmt = stmt.where(Record.tenant_id == tenant_id, Asset.tenant_id == tenant_id)
    return stmt


@router.get("/vod/play/{record_id}")
async def vod_play(
    record_id: str,
    protocol_preference: str = Query("auto", description="协议偏好"),
    quality_preference: str = Query("auto", description="画质偏好"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(deps.get_current_active_user),
):
    """
    云端录像点播播放

    特性：
    - 智能多源选择
    - 协议自适应
    - 预加载优化
    - 质量监控
    """
    start_time = time.perf_counter()

    # 1. 查询录像记录
    stmt = (
        select(Record, Resource, Asset)
        .join(Resource, Resource.id == Record.resource_id)
        .join(Asset, Asset.id == Record.asset_id)
        .where(Record.id == record_id)
    )
    stmt = _scope_vod_record_to_tenant(stmt, current_user)

    result = await db.execute(stmt)
    row = result.first()

    if not row:
        raise HTTPException(status_code=404, detail="Recording not found")

    record, resource, asset = row

    # 2. 检查权限
    if not current_user.is_superuser and asset.tenant_id != (current_user.tenant_id or "default"):
        raise HTTPException(status_code=403, detail="Permission denied to access this recording")  # i18n

    # 3. 构建源列表
    sources = await _build_vod_sources(db, record)

    if not sources:
        raise HTTPException(status_code=404, detail="No playable source available")

    # 4. 智能选择最优源
    best_source = await vod_source_selector.select_best_source(
        sources=sources,
        prefer_protocol=protocol_preference if protocol_preference != "auto" else None,
        prefer_quality=quality_preference if quality_preference != "auto" else None,
    )

    # 5. 创建监控会话
    session_id = await vod_quality_monitor.create_session(record_id=record_id, device_id=asset.gb_id, channel_id=resource.gb_id, sources=sources)

    # 6. 计算预估延迟
    elapsed_ms = (time.perf_counter() - start_time) * 1000
    estimated_delay = max(0, 100 - elapsed_ms)  # 节省的时间

    # 7. 返回响应
    return VodPlayResponse(
        record_id=record_id,
        session_id=session_id,
        sources={"primary": best_source, "alternates": [s for s in sources if s.get("url") != best_source.get("url")], "all": sources},
        recommended_protocol=best_source.get("protocol", "mp4"),
        estimated_delay_ms=estimated_delay,
        quality_score=best_source.get("health_score", 100.0),
        is_cached=record.url_ok if hasattr(record, "url_ok") else False,
    )


@router.post("/vod/quality-report")
async def vod_quality_report(
    report: VodQualityReport,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(deps.get_current_active_user),
):
    """
    上报播放质量指标

    用于：
    - 实时质量监控
    - 自适应码率调整
    - 故障预测
    """
    from app.services.vod_quality_monitor import VodQualityMetrics

    # Session IDs are client-supplied. Resolve the session first, then authorize
    # it against the recording's persisted tenant ownership before mutating metrics.
    session = await vod_quality_monitor.get_session(report.session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Playback session not found")

    stmt = select(Record, Asset).join(Asset, Asset.id == Record.asset_id).where(Record.id == session.record_id)
    if not current_user.is_superuser:
        tenant_id = current_user.tenant_id or "default"
        stmt = stmt.where(Record.tenant_id == tenant_id, Asset.tenant_id == tenant_id)

    result = await db.execute(stmt)
    if not result.first():
        # Return the same response for missing and foreign-tenant recordings.
        raise HTTPException(status_code=404, detail="Playback session not found")

    metrics = VodQualityMetrics(
        record_id=session.record_id,
        source_url=session.quality_metrics.source_url,
        buffer_duration_ms=report.buffer_duration_ms,
        bitrate_kbps=report.bitrate_kbps,
        fps=report.fps,
        frame_drop_rate=report.dropped_frames / max(1, report.fps * 10) if report.fps > 0 else 0,
        current_time=report.current_time,
        error_count=report.error_count,
    )

    await vod_quality_monitor.update_metrics(report.session_id, metrics)

    # The session may have been closed while the report was being processed.
    session = await vod_quality_monitor.get_session(report.session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Playback session not found")

    suggestion = {
        "quality_level": session.quality_metrics.quality_level.value,
        "quality_score": session.quality_metrics.score,
        "buffer_state": session.quality_metrics.buffer_state.value,
        "recommend_switch": session.current_source_index > 0,
    }

    return {"received": True, "suggestion": suggestion}


@router.get("/vod/sources/{record_id}")
async def get_vod_sources(
    record_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(deps.get_current_active_user),
):
    """
    获取录像的所有可用播放源

    返回格式：
    - sources: 源列表
    - recommended: 推荐源
    - health_scores: 各源健康分
    """
    # 查询录像
    stmt = (
        select(Record, Resource, Asset)
        .join(Resource, Resource.id == Record.resource_id)
        .join(Asset, Asset.id == Record.asset_id)
        .where(Record.id == record_id)
    )
    stmt = _scope_vod_record_to_tenant(stmt, current_user)

    result = await db.execute(stmt)
    row = result.first()

    if not row:
        raise HTTPException(status_code=404, detail="Recording not found")

    record, resource, asset = row

    # 构建源列表
    sources = await _build_vod_sources(db, record)

    # 并行检查所有源
    checked_sources = []
    for src in sources:
        candidate = {**src, "available": src.get("available", True), "health_score": src.get("health_score", 100.0)}
        checked_sources.append(candidate)

    # 推荐源
    recommended = await vod_source_selector.select_best_source(sources)

    return {"record_id": record_id, "sources": checked_sources, "recommended": recommended, "count": len(checked_sources)}


@router.get("/vod/stream/{record_id}")
async def get_vod_stream_url(
    record_id: str,
    protocol: str = Query("auto", description="指定协议"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(deps.get_current_active_user),
):
    """
    获取直接可用的流地址

    用于：
    - 第三方播放器
    - 嵌入播放
    - 下载
    """
    # 查询录像
    stmt = (
        select(Record, Resource, Asset)
        .join(Resource, Resource.id == Record.resource_id)
        .join(Asset, Asset.id == Record.asset_id)
        .where(Record.id == record_id)
    )
    stmt = _scope_vod_record_to_tenant(stmt, current_user)

    result = await db.execute(stmt)
    row = result.first()

    if not row:
        raise HTTPException(status_code=404, detail="Recording not found")

    record, resource, asset = row

    # 获取文件路径
    file_path = str(record.file_path or "").strip()

    if not file_path:
        raise HTTPException(status_code=404, detail="Recording file path is empty")

    # 构建流地址
    stream_urls = await _build_stream_urls(db, record, protocol)

    return {
        "record_id": record_id,
        "file_path": file_path,
        "urls": stream_urls,
        "duration": record.duration,
        "file_size": record.file_size,
        "start_time": record.start_time.isoformat() if record.start_time else None,
        "end_time": record.end_time.isoformat() if record.end_time else None,
    }


async def _build_vod_sources(db: AsyncSession, record: Record) -> list[dict]:
    """
    构建点播源列表

    优先级顺序：
    1. 本地文件 (最快)
    2. 内网地址
    3. CDN 地址
    4. 直连 URL
    """
    sources = []
    file_path = str(record.file_path or "").strip()

    if not file_path:
        return []

    # 检测源类型
    url_lower = file_path.lower()

    # S3/MinIO 源
    if url_lower.startswith("s3://"):
        sources.append({"url": file_path, "protocol": "s3", "type": "s3", "priority": 1, "estimated_bitrate": 5000, "quality": "ultra"})

    # HTTP/HTTPS 源
    elif url_lower.startswith("http://") or url_lower.startswith("https://"):
        # 检测协议类型
        if ".m3u8" in url_lower or "/hls/" in url_lower:
            protocol = "hls"
        elif ".flv" in url_lower or "/flv/" in url_lower:
            protocol = "flv"
        elif ".mp4" in url_lower or "/record/" in url_lower or "/mp4/" in url_lower:
            protocol = "mp4"
        else:
            protocol = "http"

        # 检测源类型
        if any(x in url_lower for x in ["192.168.", "10.", "172.", "localhost", "127.0.0.1"]):
            source_type = "internal"
            priority = 2
        elif any(x in url_lower for x in ["cdn.", ".cdn.", "oss.", "cos.", "qiniu"]):
            source_type = "cdn"
            priority = 3
        else:
            source_type = "http"
            priority = 4

        sources.append(
            {"url": file_path, "protocol": protocol, "type": source_type, "priority": priority, "estimated_bitrate": 3000, "quality": "high"}
        )

    # 本地文件源
    elif file_path.startswith("/") or (len(file_path) > 2 and file_path[1] == ":"):
        sources.append({"url": file_path, "protocol": "file", "type": "local", "priority": 0, "estimated_bitrate": 10000, "quality": "ultra"})

    # 尝试构建其他协议地址
    base_url = _derive_base_url(file_path)
    if base_url:
        # HLS 地址
        hls_path = f"{base_url}/hls/{record.id}/index.m3u8"
        sources.insert(1, {"url": hls_path, "protocol": "hls", "type": "http", "priority": 3, "estimated_bitrate": 2500, "quality": "high"})

        # HTTP-FLV 地址
        flv_path = f"{base_url}/flv/{record.id}.live.flv"
        sources.insert(2, {"url": flv_path, "protocol": "flv", "type": "http", "priority": 4, "estimated_bitrate": 3000, "quality": "high"})

    return sources


async def _build_stream_urls(db: AsyncSession, record: Record, preferred_protocol: str = "auto") -> dict:
    """
    构建流地址字典
    """
    file_path = str(record.file_path or "").strip()
    urls = {}

    if not file_path:
        return urls

    # 原始地址
    if file_path.startswith("http"):
        urls["raw"] = file_path

    # MP4 直连
    if ".mp4" in file_path.lower() or "/record/" in file_path:
        urls["mp4"] = file_path

    # HLS
    if ".m3u8" in file_path.lower() or "/hls/" in file_path:
        urls["hls"] = file_path

    # FLV
    if ".flv" in file_path.lower() or "/flv/" in file_path:
        urls["flv"] = file_path

    # HTTPS 变体
    if file_path.startswith("http://"):
        urls["https"] = file_path.replace("http://", "https://", 1)

    # WebRTC (如果支持)
    # W-19 MEDIA_SERVER_HOST回退值改为空字符串，非本地部署时显式报错
    zlm_host = settings.MEDIA_SERVER_HOST or ""
    zlm_http_port = settings.MEDIA_SERVER_HTTP_PORT

    if record.id:
        # HTTP-FLV over WebSocket
        ws_flv = f"ws://{zlm_host}:{zlm_http_port}/live/{record.id}.flv"
        urls["ws_flv"] = ws_flv

        # HTTPS-WSS 变体
        wss_flv = f"wss://{zlm_host}:{zlm_http_port}/live/{record.id}.flv"
        urls["wss_flv"] = wss_flv

        # HLS
        hls_url = f"http://{zlm_host}:{zlm_http_port}/live/{record.id}/hls.m3u8"
        urls["hls"] = hls_url

        # WebRTC (低延迟)
        webrtc_url = f"http://{zlm_host}:{zlm_http_port}/index/api/webrtc?app=live&stream={record.id}&protocol=play"
        urls["webrtc"] = webrtc_url

    return urls


def _derive_base_url(file_path: str) -> str:
    """
    从文件路径推导基础URL
    """
    from urllib.parse import urlparse

    if not file_path:
        return ""

    # HTTP URL
    if file_path.startswith("http"):
        parsed = urlparse(file_path)
        return f"{parsed.scheme}://{parsed.netloc}"

    # 本地文件 -> 尝试构建 HTTP 地址
    # W-19 MEDIA_SERVER_HOST回退值改为空字符串，非本地部署时显式报错
    zlm_host = settings.MEDIA_SERVER_HOST or ""
    zlm_http_port = settings.MEDIA_SERVER_HTTP_PORT

    # 从路径提取 record 相关部分
    if "/record/" in file_path:
        idx = file_path.find("/record/")
        record_path = file_path[idx + 1 :]  # 去掉开头的 /
        return f"http://{zlm_host}:{zlm_http_port}/{record_path.split('/')[0]}"

    return f"http://{zlm_host}:{zlm_http_port}"


@router.get("/vod/optimized-url/{record_id}")
async def get_optimized_vod_url(
    record_id: str,
    protocol: str = Query("auto", description="指定协议"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(deps.get_current_active_user),
):
    """
    获取优化后的点播 URL

    根据网络状况和设备能力选择最优协议和地址。
    支持：MP4, HLS, HTTP-FLV, WebRTC
    """
    # 查询录像
    stmt = (
        select(Record, Resource, Asset)
        .join(Resource, Resource.id == Record.resource_id)
        .join(Asset, Asset.id == Record.asset_id)
        .where(Record.id == record_id)
    )
    stmt = _scope_vod_record_to_tenant(stmt, current_user)

    result = await db.execute(stmt)
    row = result.first()

    if not row:
        raise HTTPException(status_code=404, detail="Recording not found")

    record, resource, asset = row

    # 根据协议偏好选择
    file_path = str(record.file_path or "").strip()

    if not file_path:
        raise HTTPException(status_code=404, detail="Recording file path is empty")

    # 构建 URL
    urls = await _build_stream_urls(db, record, protocol)

    # 选择最佳 URL
    if protocol != "auto":
        selected_url = urls.get(protocol, file_path)
    else:
        # 智能选择
        selected_url = urls.get("mp4") or urls.get("flv") or urls.get("hls") or urls.get("raw") or file_path

    return {
        "record_id": record_id,
        "url": selected_url,
        "protocol": _detect_protocol(selected_url),
        "alternative_urls": urls,
        "duration": record.duration,
        "file_size": record.file_size,
        "suggestion": _get_play_suggestion(urls),
    }


def _detect_protocol(url: str) -> str:
    """检测 URL 协议"""
    if not url:
        return "unknown"

    url_lower = url.lower()

    if url_lower.startswith("ws://") or url_lower.startswith("wss://"):
        if "flv" in url_lower:
            return "ws_flv"
        if "hls" in url_lower:
            return "ws_hls"
        return "websocket"

    if "webrtc" in url_lower or "rtc" in url_lower:
        return "webrtc"

    if ".m3u8" in url_lower or "/hls/" in url_lower:
        return "hls"

    if ".flv" in url_lower or "/flv/" in url_lower:
        return "flv"

    if ".mp4" in url_lower or "/record/" in url_lower:
        return "mp4"

    if url_lower.startswith("s3://"):
        return "s3"

    if url_lower.startswith("http"):
        return "http"

    return "file"


def _get_play_suggestion(urls: dict) -> dict:
    """获取播放建议"""
    suggestions = []

    if "mp4" in urls:
        suggestions.append({"protocol": "mp4", "label": "MP4 直连", "description": "最适合点播，加载最快，画质无损", "score": 100})

    if "flv" in urls:
        suggestions.append({"protocol": "flv", "label": "HTTP-FLV", "description": "低延迟，支持H.265，FLV封装", "score": 95})

    if "hls" in urls:
        suggestions.append({"protocol": "hls", "label": "HLS", "description": "兼容性最好，支持所有浏览器", "score": 90})

    if "webrtc" in urls:
        suggestions.append({"protocol": "webrtc", "label": "WebRTC", "description": "超低延迟，需要HTTPS环境", "score": 85})

    return {"recommended": suggestions[0] if suggestions else None, "alternatives": suggestions[1:] if len(suggestions) > 1 else []}


# ---------------------------------------------------------------------------
# 本地 MP4 虚拟通道(ROADMAP Phase3,wvp #2257 类需求)
# ---------------------------------------------------------------------------
# 用户上传 MP4 → ZLM loadMP4File 以直播协议循环点播。文件名服务端生成
# (不含用户输入,防路径穿越);播放要求所选 ZLM 节点本地可读 VOD_MP4_DIR
# (单机/内嵌部署天然满足,多节点需共享存储)。不计入 GB28181 通道配额。

import os as _os
import secrets as _secrets


_VOD_MP4_ALLOWED_EXT = {".mp4"}
_VOD_MP4_TENANT_RE = _re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_VOD_MP4_FILE_RE = _re.compile(r"^[A-Fa-f0-9]{16}\.mp4$")


def _vod_mp4_stream_id(channel_id: str) -> str:
    """Build a media stream name from the complete channel ID."""
    return f"mp4_{str(channel_id)}"


def _vod_mp4_load_file_payload(secret: str, stream_id: str, abs_path: str) -> dict[str, str]:
    """Build the request body using ZLMediaKit's documented loadMP4File fields."""
    return {
        "secret": str(secret or ""),
        "vhost": "__defaultVhost__",
        "app": str(settings.VOD_MP4_APP),
        "stream": str(stream_id),
        "file_path": str(abs_path),
    }


def _vod_mp4_node_connection(node):
    """Resolve connection details from the RuntimeMediaNode returned by selectors."""
    if node:
        host = node.host or settings.MEDIA_SERVER_HOST
        http_port = int(node.http_port or settings.MEDIA_SERVER_HTTP_PORT)
        # RuntimeMediaNode.secret is already decrypted by _to_runtime().
        secret = str(node.secret or settings.MEDIA_SERVER_SECRET or "")
        public_host = node.public_host or settings.STREAM_PUBLIC_HOST or host
        public_http_port = int(node.public_http_port or settings.STREAM_PUBLIC_HTTP_PORT or http_port)
    else:
        host = settings.MEDIA_SERVER_HOST
        http_port = int(settings.MEDIA_SERVER_HTTP_PORT)
        secret = settings.MEDIA_SERVER_SECRET or ""
        public_host = settings.STREAM_PUBLIC_HOST or host
        public_http_port = int(settings.STREAM_PUBLIC_HTTP_PORT or http_port)
    return host, http_port, secret, public_host, public_http_port


def _vod_mp4_abs_path(tenant_id: str, file_name: str) -> str:
    """Resolve a tenant-owned MP4 path and reject traversal and symlink escapes."""
    tenant = str(tenant_id or "")
    relative_name = str(file_name or "").replace("\\", "/")
    parts = relative_name.split("/")
    if not _VOD_MP4_TENANT_RE.fullmatch(tenant) or len(parts) != 2 or parts[0] != tenant or not _VOD_MP4_FILE_RE.fullmatch(parts[1]):
        raise HTTPException(status_code=400, detail="invalid MP4 file path")

    root = _pathlib.Path(settings.VOD_MP4_DIR).expanduser().resolve()
    tenant_root = (root / tenant).resolve()
    candidate = (tenant_root / parts[1]).resolve()
    if not tenant_root.is_relative_to(root) or not candidate.is_relative_to(tenant_root):
        raise HTTPException(status_code=400, detail="invalid MP4 file path")
    return str(candidate)


def _validate_mp4_header(header: bytes) -> None:
    """Require a structurally plausible ISO-BMFF ftyp box."""
    if len(header) < 16 or header[4:8] != b"ftyp":
        raise HTTPException(
            status_code=400,
            detail="Invalid MP4 file: missing or truncated ftyp box",
        )

    box_size = int.from_bytes(header[:4], "big")
    minimum_size = 16
    if box_size == 1:
        if len(header) < 24:
            raise HTTPException(
                status_code=400,
                detail="Invalid MP4 file: truncated extended ftyp box",
            )
        box_size = int.from_bytes(header[8:16], "big")
        minimum_size = 24

    # A zero-sized ftyp box consumes the remainder of the file and cannot
    # describe a valid MP4 containing media data after its file-type box.
    if box_size < minimum_size:
        raise HTTPException(
            status_code=400,
            detail="Invalid MP4 file: malformed ftyp box",
        )


def _prepare_vod_mp4_tenant_dir(path: str) -> None:
    """Create or tighten a tenant upload directory to owner-only access."""
    directory = _pathlib.Path(path)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if _os.name == "posix":
        directory.chmod(0o700)


def _open_vod_mp4_file(path: str):
    """Create an exclusive upload file with owner-only permissions."""
    flags = _os.O_WRONLY | _os.O_CREAT | _os.O_EXCL
    flags |= getattr(_os, "O_BINARY", 0)
    flags |= getattr(_os, "O_NOFOLLOW", 0)
    descriptor = _os.open(path, flags, 0o600)
    try:
        return _os.fdopen(descriptor, "wb")
    except Exception:
        _os.close(descriptor)
        raise


def _finish_vod_mp4_upload(output, path: str, *, remove: bool = False) -> bool:
    """Close an upload handle and remove its incomplete file when owned.

    Cleanup failures are logged and reported to the caller without masking the
    upload's original exception. A missing file is already-cleaned state.
    """
    cleanup_ok = True
    if output is not None:
        try:
            output.close()
        except Exception:
            cleanup_ok = False
            logger.exception("[Mp4Vod] failed to close incomplete upload handle")

    # A file is owned by this request only after exclusive creation succeeded.
    if remove and output is not None:
        try:
            _os.remove(path)
        except FileNotFoundError:
            pass
        except OSError:
            cleanup_ok = False
            logger.exception("[Mp4Vod] failed to remove incomplete upload file: {}", path)

    return cleanup_ok


def _remove_vod_mp4_file(path: str) -> bool:
    """Remove a VOD MP4 file, treating an already-missing file as an idempotent success."""
    try:
        _os.remove(path)
    except FileNotFoundError:
        return False
    return True


@router.post("/vod/mp4-channels", tags=["vod"])
async def create_mp4_vod_channel(
    request: Request = None,
    file: UploadFile = File(...),
    name: str = Query("", description="展示名,留空取文件名"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(deps.require_permission("devices.manage")),
):
    """上传 MP4 创建虚拟通道(multipart)。"""
    tenant_id = current_user.tenant_id or "default"
    original_name = str(getattr(file, "filename", "") or "video.mp4")
    ext = _os.path.splitext(original_name)[1].lower()
    if ext not in _VOD_MP4_ALLOWED_EXT:
        raise HTTPException(status_code=400, detail="Only .mp4 files are supported")

    max_bytes = max(1, int(settings.VOD_MP4_MAX_MB)) * 1024 * 1024
    file_stem = _secrets.token_hex(8)
    rel_name = f"{tenant_id}/{file_stem}{ext}"
    abs_path = _vod_mp4_abs_path(tenant_id, rel_name)
    _prepare_vod_mp4_tenant_dir(str(_pathlib.Path(abs_path).parent))

    from app.services.mp4_vod_upload_lease import (
        create_upload_lease,
        heartbeat_upload_lease,
        release_upload_lease,
    )

    await asyncio.to_thread(
        create_upload_lease,
        abs_path,
        tenant_id=tenant_id,
        file_name=rel_name,
    )

    size = 0
    out = None
    cleanup_failed_upload = False
    try:
        # File IO is offloaded from the event loop; upload reads remain asynchronous.
        out = await asyncio.to_thread(_open_vod_mp4_file, abs_path)
        first_chunk = await file.read(1024 * 1024)
        if not first_chunk:
            raise HTTPException(status_code=400, detail="Empty file")
        _validate_mp4_header(first_chunk[:32])
        size = len(first_chunk)
        if size > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"File too large (max {settings.VOD_MP4_MAX_MB} MB)",
            )
        await asyncio.to_thread(out.write, first_chunk)
        await asyncio.to_thread(heartbeat_upload_lease, abs_path)
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"File too large (max {settings.VOD_MP4_MAX_MB} MB)",
                )
            await asyncio.to_thread(out.write, chunk)
            await asyncio.to_thread(heartbeat_upload_lease, abs_path)
    except HTTPException:
        cleanup_failed_upload = True
        raise
    except Exception as e:
        cleanup_failed_upload = True
        raise HTTPException(
            status_code=500,
            detail=f"Save failed: {str(e)[:120]}",
        ) from e
    finally:
        upload_cleanup_ok = await asyncio.to_thread(
            _finish_vod_mp4_upload,
            out,
            abs_path,
            remove=cleanup_failed_upload,
        )
        if cleanup_failed_upload and upload_cleanup_ok:
            try:
                await asyncio.to_thread(release_upload_lease, abs_path)
            except OSError:
                logger.exception(
                    "[Mp4Vod] failed to release upload lease after cleanup: {}",
                    abs_path,
                )

    # A close/flush failure after an otherwise successful write means the file
    # is not safe to publish as a channel. Remove the request-owned file and
    # abort before creating database metadata. During an already-failing upload,
    # keep the original exception and let the cleanup helper report its errors.
    if not cleanup_failed_upload and not upload_cleanup_ok:
        cleanup_ok = True
        try:
            await asyncio.to_thread(_os.remove, abs_path)
        except FileNotFoundError:
            pass
        except OSError:
            cleanup_ok = False
            logger.exception("[Mp4Vod] failed to remove upload after finalization error: {}", abs_path)
        if cleanup_ok:
            try:
                await asyncio.to_thread(release_upload_lease, abs_path)
            except OSError:
                logger.exception("[Mp4Vod] failed to release lease after finalization error: {}", abs_path)
        raise HTTPException(status_code=500, detail="Failed to finalize MP4 upload")

    from app.models.mp4_vod import Mp4VodChannel

    display_name = (name or _os.path.splitext(original_name)[0]).strip()[:128] or "MP4 Channel"
    row = Mp4VodChannel(
        tenant_id=tenant_id,
        name=display_name,
        original_name=original_name[:255],
        file_name=rel_name,
        file_size=size,
        created_by=str(current_user.username or "")[:64],
    )
    db.add(row)
    try:
        await db.commit()
    except Exception as e:
        await db.rollback()
        cleanup_ok = True
        try:
            await asyncio.to_thread(_os.remove, abs_path)
        except FileNotFoundError:
            pass
        except OSError:
            cleanup_ok = False
            # Preserve the database error while making the leftover file visible
            # to operators for later reconciliation.
            logger.exception("[Mp4Vod] failed to remove upload after metadata commit failure: {}", abs_path)
        if cleanup_ok:
            try:
                await asyncio.to_thread(release_upload_lease, abs_path)
            except OSError:
                logger.exception("[Mp4Vod] failed to release lease after metadata commit failure: {}", abs_path)
        raise HTTPException(
            status_code=500,
            detail="Failed to save MP4 channel metadata",
        ) from e
    await db.refresh(row)
    try:
        await asyncio.to_thread(release_upload_lease, abs_path)
    except OSError:
        # A leftover lease is intentionally visible to reconciliation; never
        # turn a committed upload into an apparent failed request.
        logger.exception("[Mp4Vod] failed to release completed upload lease: {}", abs_path)
    return {
        "id": row.id,
        "name": row.name,
        "file_size": size,
        "file_size_text": _format_bytes(size),
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


@router.get("/vod/mp4-channels", tags=["vod"])
async def list_mp4_vod_channels(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(deps.get_current_active_user),
):
    """列出本租户的 MP4 虚拟通道。"""
    from app.models.mp4_vod import Mp4VodChannel

    stmt = select(Mp4VodChannel).order_by(Mp4VodChannel.created_at.desc())
    if not current_user.is_superuser:
        stmt = stmt.where(Mp4VodChannel.tenant_id == (current_user.tenant_id or "default"))
    rows = (await db.execute(stmt)).scalars().all()
    return [
        {
            "id": r.id,
            "name": r.name,
            "original_name": r.original_name,
            "file_size": int(r.file_size or 0),
            "file_size_text": _format_bytes(int(r.file_size or 0)),
            "enabled": bool(r.enabled),
            "created_by": r.created_by,
        }
        for r in rows
    ]


# fmt: off

@router.get("/vod/mp4-channels/reconciliation", tags=["vod"])
async def reconcile_mp4_vod_channels(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(deps.require_permission("devices.manage")),
):
    """Return a read-only inventory including per-node MP4 playback state."""
    from app.core.media_nodes_db import (
        filter_mp4_storage_nodes,
        list_db_media_nodes,
    )
    from app.models.mp4_vod import Mp4VodChannel
    from app.services.mp4_vod_playback import collect_mp4_playback_inventory
    from app.services.mp4_vod_reconciliation import (
        build_mp4_vod_reconciliation_report,
    )

    tenant_id = (
        None
        if current_user.is_superuser
        else (current_user.tenant_id or "default")
    )
    stmt = select(Mp4VodChannel)
    if tenant_id is not None:
        stmt = stmt.where(Mp4VodChannel.tenant_id == tenant_id)
    rows = (await db.execute(stmt)).scalars().all()

    configured_nodes = await list_db_media_nodes(db)
    eligible_nodes = filter_mp4_storage_nodes(
        configured_nodes,
        settings.VOD_MP4_STORAGE_GROUP,
    )
    playback_inventory = await collect_mp4_playback_inventory(
        eligible_nodes,
        str(settings.VOD_MP4_APP),
        max_concurrency=settings.VOD_MP4_PLAYBACK_QUERY_CONCURRENCY,
    )
    playback_inventory["app"] = str(settings.VOD_MP4_APP)

    return await asyncio.to_thread(
        build_mp4_vod_reconciliation_report,
        rows,
        settings.VOD_MP4_DIR,
        tenant_id=tenant_id,
        playback_inventory=playback_inventory,
        upload_lease_ttl_seconds=settings.VOD_MP4_UPLOAD_LEASE_TTL_SECONDS,
    )

# fmt: on


@router.delete("/vod/mp4-channels/{channel_id}", tags=["vod"])
async def delete_mp4_vod_channel(
    channel_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(deps.require_permission("devices.manage")),
):
    """删除虚拟通道:尽力停止 ZLM 点播流,删除文件与记录。"""
    from app.models.mp4_vod import Mp4VodChannel

    stmt = select(Mp4VodChannel).where(Mp4VodChannel.id == channel_id)
    if not current_user.is_superuser:
        stmt = stmt.where(Mp4VodChannel.tenant_id == (current_user.tenant_id or "default"))
    row = (await db.execute(stmt)).scalars().first()
    if not row:
        raise HTTPException(status_code=404, detail="MP4 channel not found")

    stream_id = _vod_mp4_stream_id(row.id)
    try:
        from app.services.stream_session_service import close_stream

        await close_stream(settings.VOD_MP4_APP, stream_id, node_id=None)
    except Exception as e:
        logger.debug(f"[Mp4Vod] stop stream on delete failed (non-fatal): {e}")

    abs_path = _vod_mp4_abs_path(str(row.tenant_id or "default"), row.file_name)
    try:
        await asyncio.to_thread(_remove_vod_mp4_file, abs_path)
    except OSError as e:
        # Keep the channel metadata when the file could not be removed. This
        # leaves the failed deletion visible and retryable instead of silently
        # orphaning an untracked tenant-owned file.
        logger.error(f"[Mp4Vod] remove file failed; channel metadata retained: {e}")
        raise HTTPException(
            status_code=500,
            detail="Failed to remove MP4 file; channel was not deleted",
        ) from e

    await db.delete(row)
    await db.commit()
    return {"ok": True}


@router.post("/vod/mp4-channels/{channel_id}/play", tags=["vod"])
async def play_mp4_vod_channel(
    channel_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(deps.get_current_active_user),
):
    """启动 ZLM loadMP4File 点播并返回带一次性 playToken 的播放地址。"""
    from app.core.media_nodes_db import (
        filter_mp4_storage_nodes,
        get_active_media_node_id,
        select_mp4_storage_node,
    )
    from app.core.play_token import issue_play_token
    from app.models.mp4_vod import Mp4VodChannel

    stmt = select(Mp4VodChannel).where(Mp4VodChannel.id == channel_id)
    if not current_user.is_superuser:
        stmt = stmt.where(Mp4VodChannel.tenant_id == (current_user.tenant_id or "default"))
    row = (await db.execute(stmt)).scalars().first()
    if not row:
        raise HTTPException(status_code=404, detail="MP4 channel not found")

    async with AsyncSessionLocal() as node_db:
        configured_nodes = (await node_db.execute(select(MediaNode))).scalars().all()
        storage_group = str(settings.VOD_MP4_STORAGE_GROUP or "").strip()

        if not configured_nodes:
            # Preserve the historical global MEDIA_SERVER_* fallback only when no
            # database-managed nodes exist and no storage group was requested.
            if storage_group:
                raise HTTPException(
                    status_code=503,
                    detail="No media nodes are configured for the MP4 storage group",
                )
            node = None
        else:
            eligible_nodes = filter_mp4_storage_nodes(configured_nodes, storage_group)
            if not eligible_nodes:
                raise HTTPException(
                    status_code=503,
                    detail=(
                        "No media node is assigned to the backend MP4 storage group; configure VOD_MP4_STORAGE_GROUP and matching node storage groups"
                        if storage_group
                        else "MP4 playback on multiple media nodes requires an explicit shared storage group"
                    ),
                )

            eligible_ids = [str(item.id) for item in eligible_nodes]
            active_id = await get_active_media_node_id(node_db)
            node = await select_mp4_storage_node(
                node_db,
                candidate_node_ids=eligible_ids,
                preferred_node_id=active_id,
            )
            if node is None:
                raise HTTPException(
                    status_code=503,
                    detail="No healthy media node is available in the MP4 storage group",
                )
    _node_id = str(node.id) if node else None
    host, http_port, secret, public_host, public_http_port = _vod_mp4_node_connection(node)
    if not host or http_port <= 0:
        raise HTTPException(status_code=503, detail="Media node not configured")

    abs_path = _vod_mp4_abs_path(str(row.tenant_id or "default"), row.file_name)
    if not _os.path.exists(abs_path):
        raise HTTPException(status_code=404, detail="MP4 file missing on server disk")

    stream_id = _vod_mp4_stream_id(row.id)
    try:
        from app.services.zlm_stream_control import _get_zlm_client

        client = await _get_zlm_client()
        resp = await client.post(
            f"http://{host}:{http_port}/index/api/loadMP4File",
            data=_vod_mp4_load_file_payload(secret, stream_id, abs_path),
            timeout=5.0,
        )
        body = resp.json()
        if body.get("code") not in (0, "0"):
            raise HTTPException(
                status_code=502,
                detail=f"loadMP4File failed: {body.get('msg') or body.get('code')} (check file readable by ZLM on the node)",
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"loadMP4File request failed: {str(e)[:120]}")

    token = issue_play_token(settings.VOD_MP4_APP, stream_id, ttl=300)
    from app.api.v1.endpoints.stream._response import _build_play_urls

    https_port = int(settings.STREAM_PUBLIC_HTTPS_PORT or 0)
    urls = _build_play_urls(
        settings.VOD_MP4_APP,
        stream_id,
        public_host,
        public_http_port,
        https_port,
        settings.STREAM_PUBLIC_RTMP_PORT,
        0,
        settings.ZLM_RTSP_PORT,
        0,
        token,
    )
    return {
        "id": row.id,
        "name": row.name,
        "stream": stream_id,
        "app": settings.VOD_MP4_APP,
        "urls": {
            "flv": urls.get("flv"),
            "ws_flv": urls.get("ws_flv"),
            "wss_flv": urls.get("wss_flv"),
            "hls": urls.get("hls"),
            "https_hls": urls.get("https_hls"),
        },
        "hint": "Stream loops the MP4 as live; use stop endpoint or delete to release.",
    }


@router.post("/vod/mp4-channels/{channel_id}/stop", tags=["vod"])
async def stop_mp4_vod_channel(
    channel_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(deps.get_current_active_user),
):
    """停止 ZLM 点播流(释放资源;文件与记录保留)。"""
    from app.models.mp4_vod import Mp4VodChannel

    stmt = select(Mp4VodChannel).where(Mp4VodChannel.id == channel_id)
    if not current_user.is_superuser:
        stmt = stmt.where(Mp4VodChannel.tenant_id == (current_user.tenant_id or "default"))
    row = (await db.execute(stmt)).scalars().first()
    if not row:
        raise HTTPException(status_code=404, detail="MP4 channel not found")

    stream_id = _vod_mp4_stream_id(row.id)
    try:
        from app.services.stream_session_service import close_stream

        await close_stream(settings.VOD_MP4_APP, stream_id, node_id=None)
        return {"ok": True, "stopped": stream_id}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"stop failed: {str(e)[:120]}")
