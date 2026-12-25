"""Finds new failed deliveries in the TMS and writes to those customers first."""

import asyncio
import logging
from collections import Counter
from datetime import datetime, timezone
from typing import Any

from pymongo import ASCENDING
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import PyMongoError

from app.core.config import get_settings
from app.integrations.tms.client import TMSClient, TMSClientError
from app.services.chat import schedule_outreach_reminder, start_outreach
from app.services.operations import sync_ndr_events
from app.workers.celery_app import celery_app, run_with_database
from app.workers.reminders import next_contact_time

logger = logging.getLogger(__name__)

POLL_TASK = "ndr.poll_and_outreach"
PAGES_PER_RUN = 10  # leaves most of the TMS rate limit to live chats; the next run continues
OUTREACH_PER_RUN = 25
MAX_TMS_FAILURES = 3  # then the TMS is taken to be down, and the rest waits for the next run
_CURSOR = {"_id": "ndr_poll"}


async def _sync(database: AsyncDatabase, tms_client: TMSClient) -> dict[str, Any]:
    """Import the next pages of open NDRs and remember where to go on."""
    state = database["poll_state"]
    page = (await state.find_one(_CURSOR) or {}).get("next_page") or 1
    try:
        result = await sync_ndr_events(
            database, tms_client, scope={}, page=page, max_pages=PAGES_PER_RUN, outreach=True
        )
    except TMSClientError as exc:
        # Customers found earlier can still be contacted.
        logger.warning("NDR poll failed: %s", type(exc).__name__)
        result = {"created": 0, "next_page": page if exc.retryable else None, "error": type(exc).__name__}
    now = datetime.now(timezone.utc)
    await state.update_one(
        _CURSOR,
        {"$set": {"next_page": result["next_page"], "updated_at": now}, "$setOnInsert": {"created_at": now}},
        upsert=True,
    )
    return result


async def run_poll_and_outreach(
    database: AsyncDatabase, tms_client: TMSClient, *, now: datetime | None = None
) -> dict[str, Any]:
    """Import open NDRs and send the opening message for the ones this poller found.

    New events wait in MongoDB as `outreach_status: pending`, so none is lost in a restart, at
    night (messages go out only in contact hours) or above the limit per run. Safe to repeat:
    a chat gets one opening message at most.
    """
    synced = await _sync(database, tms_client)
    counts: Counter[str] = Counter()
    now = now or datetime.now(timezone.utc)
    if next_contact_time(now) == now:
        events = database["ndr_events"]
        waiting = events.find({"outreach_status": "pending"}).sort([("outreach_tries", ASCENDING), ("created_at", ASCENDING)])
        for event in await waiting.limit(OUTREACH_PER_RUN).to_list(length=OUTREACH_PER_RUN):
            awb = event["awb"]
            try:
                status = "sent" if await start_outreach(database, tms_client, awb) else "skipped"
            except PyMongoError:
                raise  # still pending, so the next run tries again
            except (TMSClientError, TimeoutError) as exc:
                # Without the TMS we cannot tell whether they opted out, so nothing is sent yet.
                logger.warning("outreach postponed: %s", type(exc).__name__)
                await events.update_one({"ndr_event_id": event["ndr_event_id"]}, {"$inc": {"outreach_tries": 1}})
                counts["postponed"] += 1
                if counts["postponed"] >= MAX_TMS_FAILURES:
                    break
                continue
            except Exception as exc:
                logger.error("outreach failed: %s", type(exc).__name__)
                status = "failed"
            if status == "sent":
                await schedule_outreach_reminder(database, awb)
            await events.update_one(
                {"ndr_event_id": event["ndr_event_id"]},
                {"$set": {"outreach_status": status, "updated_at": datetime.now(timezone.utc)}},
            )
            counts[status] += 1
    return {**synced, "outreach": {name: counts[name] for name in ("sent", "skipped", "failed", "postponed")}}


async def poll_forever(database: AsyncDatabase, tms_client: TMSClient, interval_seconds: float) -> None:
    """Poll in the API process, where chats and polling share one TMS rate limiter."""
    while True:
        try:
            result = await run_poll_and_outreach(database, tms_client)
            logger.info("NDR poll: %d new, %d contacted", result["created"], result["outreach"]["sent"])
        except Exception as exc:
            logger.error("NDR poll failed: %s", type(exc).__name__)
        await asyncio.sleep(interval_seconds)


@celery_app.task(name=POLL_TASK)
def poll_and_outreach_task() -> dict[str, Any]:
    """One run, for Celery Beat or by hand. Not scheduled here, since ENABLE_AUTO_POLL runs it in the API."""

    async def run(database: AsyncDatabase) -> dict[str, Any]:
        async with TMSClient.from_settings(get_settings()) as tms_client:
            return await run_poll_and_outreach(database, tms_client)

    return run_with_database(run)
