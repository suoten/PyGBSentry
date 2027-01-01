from __future__ import annotations

import asyncio
from typing import Any

from loguru import logger

from app.services.zlm_stream_control import _get_zlm_client


async def collect_mp4_playback_inventory(
    nodes: list[Any],
    app: str,
    *,
    max_concurrency: int = 8,
) -> dict[str, Any]:
    """Query eligible storage nodes with bounded concurrency and explicit failures.

    A node is authoritative only when getMediaList returns HTTP 2xx, ZLM code 0,
    and a list payload. Any other result remains unknown.
    """
    if not nodes:
        return {
            "status": "unavailable",
            "nodes": [],
            "media": [],
            "warning": "No eligible MP4 storage nodes are configured",
        }

    semaphore = asyncio.Semaphore(max(1, int(max_concurrency)))

    async def query_node(node: Any) -> dict[str, Any]:
        async with semaphore:
            node_id = str(getattr(node, "id", "") or "")
            host = str(getattr(node, "host", "") or "")
            port = int(getattr(node, "http_port", 0) or 0)
            if not node_id or not host or port <= 0:
                return {
                    "node_id": node_id,
                    "status": "unavailable",
                    "reason": "node_connection_incomplete",
                }
            try:
                client = await _get_zlm_client()
                response = await client.post(
                    f"http://{host}:{port}/index/api/getMediaList",
                    data={"secret": str(getattr(node, "secret", "") or "")},
                    timeout=3.0,
                )
                if response.status_code >= 400:
                    return {
                        "node_id": node_id,
                        "status": "unavailable",
                        "reason": f"http_{response.status_code}",
                    }
                payload = response.json()
                if (
                    not isinstance(payload, dict)
                    or payload.get("code") not in (0, "0")
                ):
                    return {
                        "node_id": node_id,
                        "status": "unavailable",
                        "reason": "zlm_error_response",
                    }
                media_list = payload.get("data")
                if not isinstance(media_list, list):
                    return {
                        "node_id": node_id,
                        "status": "unavailable",
                        "reason": "invalid_media_list",
                    }
                media = []
                for item in media_list:
                    if (
                        not isinstance(item, dict)
                        or str(item.get("app") or "") != app
                    ):
                        continue
                    media.append(
                        {
                            "node_id": node_id,
                            "app": app,
                            "stream": str(item.get("stream") or ""),
                            "origin_url": str(item.get("originUrl") or ""),
                            "origin_type": str(item.get("originTypeStr") or ""),
                            "reader_count": item.get("readerCount"),
                        }
                    )
                return {
                    "node_id": node_id,
                    "status": "complete",
                    "media": media,
                }
            except Exception as exc:
                logger.debug(
                    "[Mp4VodReconcile] getMediaList failed for node {}: {}",
                    node_id,
                    exc,
                )
                return {
                    "node_id": node_id,
                    "status": "unavailable",
                    "reason": type(exc).__name__,
                }

    results = await asyncio.gather(
        *(query_node(node) for node in nodes),
        return_exceptions=True,
    )
    node_results: list[dict[str, Any]] = []
    media: list[dict[str, Any]] = []
    for node, result in zip(nodes, results):
        if isinstance(result, asyncio.CancelledError):
            raise result
        if isinstance(result, BaseException):
            node_results.append(
                {
                    "node_id": str(getattr(node, "id", "") or ""),
                    "status": "unavailable",
                    "reason": type(result).__name__,
                }
            )
            continue
        node_results.append(result)
        media.extend(result.get("media", []))

    healthy = sum(item["status"] == "complete" for item in node_results)
    if healthy == len(node_results):
        status = "complete"
    elif healthy:
        status = "partial"
    else:
        status = "unavailable"

    return {
        "status": status,
        "nodes": node_results,
        "media": media,
        "warning": (
            None
            if status == "complete"
            else "Playback state is incomplete; unmatched files must remain uncertain"
        ),
    }
