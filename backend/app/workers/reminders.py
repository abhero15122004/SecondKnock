"""One-reminder policy for customers who do not reply."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError, PyMongoError

from app.agent.safety import IST
from app.services.opt_outs import is_customer_opted_out
from app.services.timeline import TimelineStage, record_stage
from app.workers.celery_app import celery_app, run_with_database

logger = logging.getLogger(__name__)

REMINDER_TASK = "reminders.send"
VOICE_TASK = "voice_fallback.run"
REMINDER_DELAY = timedelta(hours=4)
VOICE_DELAY = timedelta(hours=2)
CONTACT_START_HOUR, CONTACT_END_HOUR = 9, 21  # IST

REMINDER_TEXTS = {
    "en": "Reminder: we could not deliver your parcel. Please reply with a suitable date and time.",
    "hi": "याद दिला दें: आपका पार्सल डिलीवर नहीं हो पाया। कृपया सही तारीख और समय बताएं।",
    "hinglish": "Reminder: aapka parcel deliver nahi ho paya. Please sahi date aur time bata dein.",
    "ta": "நினைவூட்டல்: உங்கள் பார்சலை டெலிவரி செய்ய முடியவில்லை. வசதியான தேதி மற்றும் நேரத்தைத் தெரிவிக்கவும்.",
}

SendFn = Callable[[str, str], Awaitable[None]]  # (conversation_id, text)
EnqueueFn = Callable[[str, datetime], Awaitable[None]]  # (conversation_id, when)


# --- Shared rules ------------------------------------------------------------


def reminder_id(conversation_id: str) -> str:
    """Fixed `_id`, so a conversation can only ever have one reminder record."""
    return f"{conversation_id}:1"


def next_contact_time(when: datetime) -> datetime:
    """Move a time outside contact hours to the next 09:00 IST. Returns UTC."""
    local = when.astimezone(IST)
    if not CONTACT_START_HOUR <= local.hour < CONTACT_END_HOUR:
        if local.hour >= CONTACT_END_HOUR:
            local += timedelta(days=1)
        local = local.replace(hour=CONTACT_START_HOUR, minute=0, second=0, microsecond=0)
    return local.astimezone(timezone.utc)


def block_reason(conversation: dict[str, Any] | None) -> str | None:
    """Return why this customer must not be contacted automatically, or None."""
    if conversation is None:
        return "conversation_not_found"
    status = conversation.get("status")
    if conversation.get("opted_out") or status == "opted_out":
        return "opted_out"
    if conversation.get("human_takeover") or status == "escalated":
        return "human_takeover"
    return status if status in ("resolved", "closed") else None


async def _count_replies(database: AsyncDatabase, conversation_id: str) -> int:
    return await database["messages"].count_documents(
        {"conversation_id": conversation_id, "role": "customer"}
    )


async def contact_block_reason(
    database: AsyncDatabase, conversation_id: str, reminder: dict[str, Any]
) -> str | None:
    """Like block_reason, and also blocks if the customer replied after the reminder was scheduled.

    Replies are counted, not compared by time: two events can share a timestamp,
    most often on Windows, where the clock moves in steps of about 16 ms.
    """
    conversation = await database["conversations"].find_one({"conversation_id": conversation_id})
    if reason := block_reason(conversation):
        return reason
    if await is_customer_opted_out(database, conversation):
        return "opted_out"
    replied = await _count_replies(database, conversation_id) > reminder.get("replies_seen", 0)
    return "customer_replied" if replied else None


async def enqueue_task(name: str, conversation_id: str, when: datetime, *extra: str) -> None:
    """Publish a delayed task without blocking the event loop."""
    await asyncio.to_thread(celery_app.send_task, name, args=[conversation_id, *extra], eta=when)


async def _enqueue_reminder(conversation_id: str, when: datetime) -> None:
    # The task carries its due time, so one left over from a cancelled reminder can be told apart.
    await enqueue_task(REMINDER_TASK, conversation_id, when, when.isoformat())


async def _enqueue_voice(conversation_id: str, when: datetime) -> None:
    await enqueue_task(VOICE_TASK, conversation_id, when)


async def mock_send(conversation_id: str, text: str) -> None:
    """Placeholder until WhatsApp is connected. The reminder appears in the web chat only."""
    logger.info("MOCKED reminder for conversation %s: shown in the web chat only", conversation_id)


# --- Reminder lifecycle ------------------------------------------------------


async def schedule_reminder(
    database: AsyncDatabase,
    conversation_id: str,
    awb: str | None = None,
    *,
    delay: timedelta = REMINDER_DELAY,
    enqueue: EnqueueFn = _enqueue_reminder,
) -> bool:
    """Schedule the reminder. Returns False if blocked, already scheduled or already sent.

    A reminder cancelled before it was sent can be scheduled again, so a customer
    still gets at most one.
    """
    conversation = await database["conversations"].find_one({"conversation_id": conversation_id})
    if block_reason(conversation) or await is_customer_opted_out(database, conversation):
        return False
    now = datetime.now(timezone.utc)
    due_at = next_contact_time(now + delay)
    due_at = due_at.replace(microsecond=due_at.microsecond // 1000 * 1000)  # MongoDB keeps milliseconds
    reminders, key = database["reminders"], reminder_id(conversation_id)
    replies_seen = await _count_replies(database, conversation_id)
    try:
        await reminders.insert_one(
            {
                "_id": key,
                "conversation_id": conversation_id,
                "awb": awb or conversation.get("awb"),
                "status": "scheduled",
                "attempt_number": 1,
                "due_at": due_at,
                "replies_seen": replies_seen,
                "metadata": {},
                "created_at": now,
                "updated_at": now,
            }
        )
    except DuplicateKeyError:
        requeued = await reminders.update_one(
            {"_id": key, "status": "cancelled", "sent_at": None},  # None also matches a missing field
            {
                "$set": {
                    "status": "scheduled",
                    "due_at": due_at,
                    "replies_seen": replies_seen,  # so earlier replies do not cancel it
                    "metadata": {},
                    "updated_at": now,
                }
            },
        )
        if not requeued.matched_count:
            return False
    try:
        await enqueue(conversation_id, due_at)
    except Exception:
        # Nothing was queued, so free the slot for another try.
        await reminders.delete_one({"_id": key, "status": "scheduled", "due_at": due_at})
        raise
    return True


async def cancel_reminder(database: AsyncDatabase, conversation_id: str, reason: str) -> bool:
    """Cancel a reminder that has not started sending."""
    result = await database["reminders"].update_one(
        {"_id": reminder_id(conversation_id), "status": "scheduled"},
        {
            "$set": {
                "status": "cancelled",
                "metadata.reason": reason,
                "updated_at": datetime.now(timezone.utc),
            }
        },
    )
    return bool(result.matched_count)


async def auto_cancel_reminder(database: AsyncDatabase, conversation_id: str) -> bool:
    """Cancel after STOP, resolution or takeover. Call whenever the conversation is updated.

    send_reminder checks the same rules, so a missed call never leads to a message.
    """
    conversation = await database["conversations"].find_one({"conversation_id": conversation_id})
    reason = block_reason(conversation)
    return await cancel_reminder(database, conversation_id, reason) if reason else False


async def _show_in_chat(
    database: AsyncDatabase, conversation: dict[str, Any], text: str, language: str
) -> None:
    """Add the reminder to the chat.

    The agent's own state is left alone: it must still see its last question, for example a
    read-back that is waiting for a yes.
    """
    conversation_id, now = conversation["conversation_id"], datetime.now(timezone.utc)
    try:
        await database["messages"].insert_one(
            {
                "_id": f"{conversation_id}:reminder",  # fixed, so a chat never shows two
                "conversation_id": conversation_id,
                "awb": conversation.get("awb"),
                "role": "assistant",
                "content": text,
                "language": language,
                "channel": "web_whatsapp",
                "created_at": now,
                "updated_at": now,
            }
        )
    except DuplicateKeyError:
        pass


async def escalate_silent_customer(database: AsyncDatabase, conversation_id: str) -> bool:
    """Hand a conversation without any reply to the ops team. Returns False if it just changed.

    The agent is not paused, so a customer who writes later still gets an answer.
    """
    conversations = database["conversations"]
    conversation = await conversations.find_one({"conversation_id": conversation_id})
    if block_reason(conversation):
        return False
    # Matching what was read skips the update if the customer or an operator acted just now.
    unchanged = {
        name: conversation.get(name) for name in ("last_message_id", "status", "human_takeover", "opted_out")
    }
    now = datetime.now(timezone.utc)
    result = await conversations.update_one(
        {"conversation_id": conversation_id, **unchanged},
        {
            "$set": {
                "status": "escalated",
                "needs_human": True,
                "escalation_reason": "no_reply",
                "escalated_at": now,
                "updated_at": now,
            }
        },
    )
    if not result.matched_count:
        return False
    await database["shipments"].update_one(
        {"awb": conversation.get("awb"), "opted_out": {"$ne": True}},
        {"$set": {"status": "escalated", "updated_at": now}},
    )
    return True


async def send_reminder(
    database: AsyncDatabase,
    conversation_id: str,
    *,
    send: SendFn = mock_send,
    enqueue_voice: EnqueueFn = _enqueue_voice,
    due_at: datetime | None = None,
) -> str:
    """Send the reminder once, show it in the chat and queue the voice fallback. Returns the final status.

    With the mock sender the steps still run, but the record and timeline say `dry_run`.

    With `due_at`, only the reminder scheduled for that time is sent.
    """
    reminders, query = database["reminders"], {"_id": reminder_id(conversation_id)}
    started = datetime.now(timezone.utc)
    # Claim before checking: only one worker proceeds, and a failed send is never repeated.
    expected = {**query, "status": "scheduled"} | ({"due_at": due_at} if due_at else {})
    claimed = await reminders.update_one(
        expected, {"$set": {"status": "sending", "updated_at": started}}
    )
    if not claimed.matched_count:
        return "skipped"
    reminder = await reminders.find_one(query)

    async def finish(status: str, **fields: Any) -> str:
        changes = {"status": status, "updated_at": datetime.now(timezone.utc), **fields}
        await reminders.update_one(query, {"$set": changes})
        return status

    if reason := await contact_block_reason(database, conversation_id, reminder):
        return await finish("cancelled", **{"metadata.reason": reason})
    conversation = await database["conversations"].find_one({"conversation_id": conversation_id})
    language = conversation.get("language")
    language = language if language in REMINDER_TEXTS else "en"
    text = REMINDER_TEXTS[language]
    try:
        await send(conversation_id, text)
    except Exception as exc:
        logger.warning("reminder failed for %s: %s", conversation_id, type(exc).__name__)
        return await finish("failed", **{"metadata.reason": type(exc).__name__})

    await _show_in_chat(database, conversation, text, language)
    dry_run = send is mock_send
    delivery = "mocked" if dry_run else "live"
    status = await finish(
        "sent", sent_at=started, **{"metadata.dry_run": dry_run, "metadata.delivery": delivery}
    )
    if reminder.get("awb"):
        await record_stage(
            database,
            reminder["awb"],
            TimelineStage.CONTACTED,
            conversation_id=conversation_id,
            metadata={"channel": "reminder", "attempt_number": 1, "delivery": delivery, "dry_run": dry_run},
        )
    # Last, so that the chat and the timeline are complete even when the broker is down.
    await enqueue_voice(conversation_id, next_contact_time(datetime.now(timezone.utc) + VOICE_DELAY))
    return status


@celery_app.task(name=REMINDER_TASK, autoretry_for=(PyMongoError,), retry_backoff=True, max_retries=3)
def send_reminder_task(conversation_id: str, due_at: str | None = None) -> str:
    due = datetime.fromisoformat(due_at) if due_at else None
    return run_with_database(lambda database: send_reminder(database, conversation_id, due_at=due))
