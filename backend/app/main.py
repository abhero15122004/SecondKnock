"""FastAPI application entry point for Dellivery NDR Rescue."""

import asyncio
from contextlib import asynccontextmanager, suppress
import logging
from typing import AsyncIterator

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.router import api_router, root_router
from app.api.routes.chat import get_tms_client
from app.core.config import get_settings
from app.core.exceptions import register_exception_handlers
from app.core.logging import configure_logging
from app.database.mongodb import mongo_manager
from app.services.chat import recover_unanswered_conversations
from app.services.resolution import reconcile_unknown_operations

logger = logging.getLogger(__name__)


async def recover_after_restart() -> None:
    """Finish what an earlier process left behind. A failure is logged and never stops the API."""
    database, tms_client = mongo_manager.database, get_tms_client()
    try:
        # First, so that recovered chats already see the confirmed operations.
        if tms_client.is_configured and tms_client.api_key:
            await reconcile_unknown_operations(database, tms_client)
        await recover_unanswered_conversations(database, tms_client)
    except Exception as exc:
        logger.error("startup recovery failed: %s", type(exc).__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Manage application startup and shutdown resources."""
    settings = get_settings()
    configure_logging(settings.log_level)
    logger.info("Starting %s (env=%s)", settings.app_name, settings.app_env)

    app.state.settings = settings
    connected = await mongo_manager.connect(settings)
    # In the background, so that the API answers at once.
    recovery = asyncio.create_task(recover_after_restart()) if connected else None
    try:
        yield
    finally:
        if recovery:
            recovery.cancel()
            with suppress(asyncio.CancelledError):
                await recovery
        await get_tms_client().close()
        await mongo_manager.disconnect()
        logger.info("Stopped %s", settings.app_name)


def create_app() -> FastAPI:
    """Create and configure the FastAPI application instance."""
    settings = get_settings()
    configure_logging(settings.log_level)

    app = FastAPI(
        title=settings.app_name,
        description=(
            "Day 1 foundation for Dellivery NDR Rescue — an AI-powered "
            "multilingual Non-Delivery Report resolution platform."
        ),
        version="0.1.0",
        debug=settings.debug,
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(root_router)
    app.include_router(api_router)
    register_exception_handlers(app)

    return app


app = create_app()
