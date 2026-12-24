"""Voice-call fallback and handover to a person when the single reminder gets no reply."""

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import PyMongoError

from app.services.timeline import TimelineStage, record_stage
from app.workers.celery_app import celery_app, run_with_database
from app.workers.reminders import (
    VOICE_TASK,
    contact_block_reason,
    escalate_silent_customer,
    reminder_id,
)

logger = logging.getLogger(__name__)

CallFn = Callable[[str, str | None], Awaitable[None]]  # (conversation_id, awb)


async def mock_place_call(conversation_id: str, awb: str | None) -> None:
    """Placeholder until a voice provider is connected. Calls no one."""
    logger.info("MOCKED voice call for conversation %s: no one was called", conversation_id)


async def run_voice_fallback(
    database: AsyncDatabase, conversation_id: str, *, place_call: CallFn = mock_place_call
) -> str:
    """Call at most once, only after a sent reminder with no reply. Returns the final status.

    The conversation is escalated first, so a failed call still leaves it with the ops team.
    """
    reminders, query = database["reminders"], {"_id": reminder_id(conversation_id)}
    claimed = await reminders.update_one(
        {**query, "status": "sent", "voice_status": None},  # None also matches a missing field
        {"$set": {"voice_status": "calling", "updated_at": datetime.now(timezone.utc)}},
    )
    if not claimed.matched_count:
        return "skipped"
    reminder = await reminders.find_one(query)

    async def finish(status: str, **fields: Any) -> str:
        changes = {"voice_status": status, "updated_at": datetime.now(timezone.utc), **fields}
        await reminders.update_one(query, {"$set": changes})
        return status

    if reason := await contact_block_reason(database, conversation_id, reminder):
        return await finish("cancelled", **{"metadata.voice_reason": reason})
    await escalate_silent_customer(database, conversation_id)
    awb = reminder.get("awb")
    try:
        await place_call(conversation_id, awb)
    except Exception as exc:
        logger.warning("voice call failed for %s: %s", conversation_id, type(exc).__name__)
        return await finish("failed", **{"metadata.voice_reason": type(exc).__name__})
    dry_run = place_call is mock_place_call
    delivery = "mocked" if dry_run else "live"
    status = await finish(
        "called", **{"metadata.voice_dry_run": dry_run, "metadata.voice_delivery": delivery}
    )
    if awb:
        await record_stage(
            database, awb, TimelineStage.CONTACTED,
            conversation_id=conversation_id, metadata={"channel": "voice", "delivery": delivery, "dry_run": dry_run},
        )
    return status


@celery_app.task(name=VOICE_TASK, autoretry_for=(PyMongoError,), retry_backoff=True, max_retries=3)
def voice_fallback_task(conversation_id: str) -> str:
    return run_with_database(lambda database: run_voice_fallback(database, conversation_id))
