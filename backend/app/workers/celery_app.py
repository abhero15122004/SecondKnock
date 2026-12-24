"""Celery application. On Windows run: celery -A app.workers.celery_app worker --pool=solo"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

from celery import Celery
from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import get_settings

T = TypeVar("T")

settings = get_settings()

celery_app = Celery(
    "ndr_rescue",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
    include=["app.workers.reminders", "app.workers.voice_fallback", "app.workers.poller"],
)
celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="Asia/Kolkata",
    enable_utc=True,
    broker_connection_retry_on_startup=True,
    # Redis redelivers a delayed task that waits longer than this (default 1 hour).
    broker_transport_options={"visibility_timeout": 48 * 3600},
)


def run_with_database(operation: Callable[[AsyncDatabase], Awaitable[T]]) -> T:
    """Run an async operation from a sync task, with a Mongo client for its own event loop."""

    async def run() -> T:
        async with AsyncMongoClient(
            settings.mongodb_uri, serverSelectionTimeoutMS=settings.mongodb_server_selection_timeout_ms
        ) as client:
            return await operation(client[settings.mongodb_database])

    return asyncio.run(run())
