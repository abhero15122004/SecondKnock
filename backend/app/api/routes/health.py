"""Health check endpoint reporting application, MongoDB, and Redis status."""

from datetime import datetime, timezone
from typing import Any, Dict

from fastapi import APIRouter, Depends, Response, status
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import Settings, get_settings
from app.database.mongodb import mongo_manager

router = APIRouter(tags=["Health"])


async def check_redis_health(redis_url: str) -> Dict[str, Any]:
    """Check Redis connectivity without exposing connection strings or credentials."""
    if not redis_url:
        return {"configured": False, "connected": False, "status": "not_configured"}

    client: Redis | None = None
    try:
        client = Redis.from_url(
            redis_url,
            socket_connect_timeout=2.0,
            socket_timeout=2.0,
        )
        pong = await client.ping()
        return {
            "configured": True,
            "connected": bool(pong),
            "status": "ok" if pong else "unreachable",
        }
    except RedisError as exc:
        return {
            "configured": True,
            "connected": False,
            "status": "unreachable",
            "error": type(exc).__name__,
        }
    finally:
        if client is not None:
            await client.aclose()


@router.get("/health", summary="Application and dependency health check")
async def health_check(
    response: Response,
    settings: Settings = Depends(get_settings),
) -> Dict[str, Any]:
    """Report application status, MongoDB connectivity, and Redis connectivity.

    Returns HTTP 200 when MongoDB is healthy (and Redis is healthy if configured),
    or HTTP 503 when a dependency is unhealthy while still reporting
    `application.status` as `ok`.
    """
    db_status = await mongo_manager.ping()
    redis_status = await check_redis_health(settings.redis_url)

    db_connected = bool(db_status.get("connected"))
    redis_healthy = (not redis_status.get("configured")) or bool(redis_status.get("connected"))
    all_healthy = db_connected and redis_healthy
    tms_configured = bool(settings.tms_base_url and settings.tms_api_key)

    if not all_healthy:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    return {
        "status": "ok" if all_healthy else "degraded",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "application": {
            "status": "ok",
            "name": settings.app_name,
            "environment": settings.app_env,
        },
        "database": db_status,
        "redis": redis_status,
        "integrations": {
            "tms_configured": tms_configured,
            "tms_status": "configured" if tms_configured else "not_configured",
        },
    }
