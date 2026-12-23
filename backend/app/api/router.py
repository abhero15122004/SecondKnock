"""Central API router registration."""

from fastapi import APIRouter, Depends

from app.api.routes import chat, conversations, health, ops, shipments
from app.core.config import get_settings
from app.core.security import require_app_api_key

settings = get_settings()

# Root-level operational routes (e.g. GET /health)
root_router = APIRouter()
root_router.include_router(health.router)

# Versioned/prefixed application API routes (e.g. /api/shipments, /api/conversations/{id})
api_router = APIRouter(prefix=settings.api_prefix, dependencies=[Depends(require_app_api_key)])
api_router.include_router(shipments.router)
api_router.include_router(conversations.router)
api_router.include_router(chat.router)
api_router.include_router(ops.router)
