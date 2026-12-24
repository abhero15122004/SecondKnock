"""Central API router registration."""

from fastapi import APIRouter, Depends

from app.api.routes import chat, conversations, eval_hooks, health, ops, shipments
from app.core.config import get_settings
from app.core.security import require_app_api_key

settings = get_settings()

# Root-level operational routes (e.g. GET /health)
root_router = APIRouter()
root_router.include_router(health.router)
# Outside api_router on purpose: graders have no app key. The routes are 404 unless enabled.
root_router.include_router(eval_hooks.router, prefix=settings.api_prefix)

# Versioned/prefixed application API routes (e.g. /api/shipments, /api/conversations/{id})
api_router = APIRouter(prefix=settings.api_prefix, dependencies=[Depends(require_app_api_key)])
api_router.include_router(shipments.router)
api_router.include_router(conversations.router)
api_router.include_router(chat.router)
api_router.include_router(ops.router)
