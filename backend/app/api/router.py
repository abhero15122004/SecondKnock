"""Central API router registration."""

from fastapi import APIRouter

from app.api.routes import conversations, health, shipments
from app.core.config import get_settings

settings = get_settings()

# Root-level operational routes (e.g. GET /health)
root_router = APIRouter()
root_router.include_router(health.router)

# Versioned/prefixed application API routes (e.g. /api/shipments, /api/conversations/{id})
api_router = APIRouter(prefix=settings.api_prefix)
api_router.include_router(shipments.router)
api_router.include_router(conversations.router)
