"""Customer chat: stores messages, runs agent turns and sends operator replies.

Run the API with a single worker (`uvicorn ... --workers 1`). Turns of one conversation
are serialised by an in-process lock, so a second worker process could run two turns of
the same conversation at once and overwrite its state.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from weakref import WeakValueDictionary

from bson import ObjectId
from pydantic import ValidationError
from pymongo import ASCENDING, DESCENDING
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError, PyMongoError

from app.agent.graph import compile_agent_graph
from app.agent.nodes import ExecuteFn, LLMCallable, openai_llm
from app.agent.prompts import build_handled_message, build_opening_message
from app.agent.safety import IST, detect_stop_intent
from app.agent.schemas import ActionType, BrandConfig, Language, ProposedAction
from app.agent.state import AgentMessage, AgentState
from app.core.exceptions import AppError, ResourceNotFoundError
from app.integrations.tms.client import TMSClient, TMSClientError, TMSNotFoundError
from app.services.agent_runner import make_execute, make_load, make_save
from app.services.operations import read_tms_fields
from app.services.opt_outs import is_customer_opted_out, opt_out_key
from app.services.resolution import ResolutionResult
from app.services.timeline import COLLECTION as TIMELINE
from app.services.timeline import TimelineStage, record_stage
from app.workers.reminders import EnqueueFn, block_reason, cancel_reminder, schedule_reminder

logger = logging.getLogger(__name__)

TMS_LOOKUP_TIMEOUT_SECONDS = 15
STALE_TURN = timedelta(minutes=10)  # a turn this old died with its process
HISTORY_LIMIT = 1000
RECOVERY_MAX_AGE = timedelta(hours=24)  # older "tomorrow" messages would book the wrong day
RECOVERY_LIMIT = 50
PUBLIC_ROLES = {"customer": "customer", "assistant": "agent", "operator": "human_operator"}

DEFAULT_BRAND = BrandConfig(
    brand_id="default",
    name="Dellivery",
    tone="polite and helpful",
    allowed_actions=list(ActionType),
    languages=list(Language),
)

_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def _lock_for(conversation_id: str) -> asyncio.Lock:
    return _locks.setdefault(conversation_id, asyncio.Lock())


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _record(
    database: AsyncDatabase, conversation: dict[str, Any], stage: TimelineStage, **metadata: Any
) -> None:
    """Add a timeline entry. A failure here must not change the result of an action."""
    try:
        await record_stage(
            database,
            conversation["awb"],
            stage,
            conversation_id=conversation["conversation_id"],
            metadata=metadata,
        )
    except PyMongoError as exc:
        logger.warning("timeline %s not recorded: %s", stage.value, type(exc).__name__)


# --- Shipments, brands and conversations -------------------------------------


async def get_conversation(database: AsyncDatabase, awb: str) -> dict[str, Any] | None:
    """Return the latest conversation for a shipment."""
    return await database["conversations"].find_one({"awb": awb}, sort=[("created_at", DESCENDING)])


async def ensure_conversation(
    database: AsyncDatabase, awb: str, conversation_id: str | None = None, *, isolated: bool = False
) -> dict[str, Any]:
    """Return the shipment's latest conversation, or the given one. Creates it if missing.

    An `isolated` conversation neither obeys nor sets customer-wide opt-outs. It is meant for
    grading, where many test shipments can share one phone number.
    """
    if not conversation_id and (conversation := await get_conversation(database, awb)):
        return conversation
    now = _now()
    conversation_id = conversation_id or f"conv-{awb}"  # fixed, so two first messages share one
    try:
        await database["conversations"].insert_one(
            {
                "conversation_id": conversation_id,
                "awb": awb,
                "status": "open",
                "turn_status": "idle",
                "human_takeover": False,
                "opted_out": False,
                "isolated": isolated,
                "created_at": now,
                "updated_at": now,
            }
        )
        await _drop_old_state(database, conversation_id)
    except DuplicateKeyError:
        pass
    return await database["conversations"].find_one({"conversation_id": conversation_id})


async def _drop_old_state(database: AsyncDatabase, conversation_id: str) -> None:
    """Forget what the agent saved for a chat that was cleared, so the new one starts fresh. A STOP stays."""
    old = await database["agent_states"].find_one({"_id": conversation_id})
    if not old:
        return
    if (old.get("state_snapshot") or {}).get("opted_out"):
        stopped = {"opted_out": True, "status": "opted_out"}
        await database["conversations"].update_one({"conversation_id": conversation_id}, {"$set": stopped})
    else:
        await database["agent_states"].update_one({"_id": conversation_id}, {"$set": {"state_snapshot": {}}})


async def _lookup_shipment(tms_client: TMSClient, awb: str, api_key: str | None) -> dict[str, Any]:
    """Return known fields from the TMS, or {} when it is unconfigured, slow or has no such AWB."""
    try:
        body = await asyncio.wait_for(
            tms_client.get_shipment(awb, api_key=api_key), TMS_LOOKUP_TIMEOUT_SECONDS
        )
    except (TMSClientError, TimeoutError) as exc:
        logger.info("no TMS details for a new shipment: %s", type(exc).__name__)
        return {}
    # Only these fields are copied, so the customer's name, phone and street address are not.
    nested = body.get("shipment") or body.get("data")
    source = nested if isinstance(nested, dict) else body
    fields = {**read_tms_fields(source), "status": source.get("status")}
    if str(fields["status"]).upper() == "NDR":
        fields["status"] = "pending"
    if not fields.get("reason_code"):  # the shipment does not say why the delivery failed, its NDR does
        event = await _lookup_ndr(tms_client, awb, api_key)
        fields = {**fields, **read_tms_fields(event)}
        if str(event.get("status")).casefold() == "closed":
            fields["status"] = "resolved"
    wanted = (
        "brand_id", "brand_name", "status", "payment_mode", "city", "pincode", "preferred_language", "reason_code",
        "customer_key",
    )
    details: dict[str, Any] = {
        name: str(fields[name]) for name in wanted if isinstance(fields.get(name), (str, int))
    }
    if isinstance(fields.get("cod_amount"), (int, float)):
        details["cod_amount"] = fields["cod_amount"]
    return details


async def _lookup_ndr(tms_client: TMSClient, awb: str, api_key: str | None) -> dict[str, Any]:
    """Return the shipment's open NDR, else its last one, or {} when there is none to read."""
    try:
        body = await asyncio.wait_for(
            tms_client.fetch_ndr_events(awb=awb, api_key=api_key), TMS_LOOKUP_TIMEOUT_SECONDS
        )
        events = [event for event in TMSClient.read_page(body)[0] if isinstance(event, dict)]
    except (TMSClientError, TimeoutError) as exc:
        logger.info("no NDR details for a new shipment: %s", type(exc).__name__)
        return {}
    still_open = [event for event in events if str(event.get("status")).casefold() == "open"]
    return (still_open or events or [{}])[-1]


async def _tms_shipment(
    tms_client: TMSClient, awb: str, api_key: str | None, *, required: bool
) -> dict[str, Any]:
    """Return the shipment as the TMS has it, or {} when it is unknown there.

    When the TMS does not answer, the error is raised if `required`, else {} is returned.
    """
    try:
        body = await asyncio.wait_for(tms_client.get_shipment(awb, api_key=api_key), TMS_LOOKUP_TIMEOUT_SECONDS)
    except TMSNotFoundError:
        return {}
    except (TMSClientError, TimeoutError):
        if required:
            raise
        return {}
    if not isinstance(body, dict):
        return {}
    nested = body.get("shipment") or body.get("data")
    return nested if isinstance(nested, dict) else body


def _booked_slot(shipment: dict[str, Any]) -> dict[str, str]:
    """Return {"day", "slot"} of a coming re-attempt of a TMS shipment, or {}."""
    booked = shipment.get("next_attempt")
    if not isinstance(booked, dict) or str(booked.get("date")) < datetime.now(IST).date().isoformat():
        return {}
    return {"day": str(booked.get("date")), "slot": str(booked.get("slot"))}


def _handled_in_tms(shipment: dict[str, Any]) -> bool:
    """Return True when the TMS shows a coming re-attempt, a return or a delivery."""
    status = str(shipment.get("status") or "").upper()
    return status.startswith(("RTO", "DELIVERED")) or status == "REATTEMPT_SCHEDULED" and bool(_booked_slot(shipment))


async def ensure_shipment(
    database: AsyncDatabase, tms_client: TMSClient, awb: str, api_key: str | None = None
) -> tuple[dict[str, Any], bool]:
    """Return (shipment, created). An AWB we have never seen gets a provisional record."""
    shipments = database["shipments"]
    if shipment := await shipments.find_one({"awb": awb}):
        return shipment, False
    details = await _lookup_shipment(tms_client, awb, api_key)
    now = _now()
    metadata = {"provisional": True, "found_in_tms": bool(details)}
    if reason := details.pop("reason_code", None):
        metadata["reason_code"] = reason
    try:
        await shipments.insert_one(
            {
                "awb": awb,
                "status": "pending",
                "opted_out": False,
                **details,
                "metadata": metadata,
                "created_at": now,
                "updated_at": now,
            }
        )
    except DuplicateKeyError:
        return await shipments.find_one({"awb": awb}), False
    return await shipments.find_one({"awb": awb}), True


async def load_brand_config(database: AsyncDatabase, brand_id: str | None) -> BrandConfig:
    """Return the brand's settings, using defaults for anything it does not define."""
    brand = await database["brands"].find_one({"brand_id": brand_id}) if brand_id else None
    if not brand:
        return DEFAULT_BRAND
    fields = ("name", "tone", "allowed_actions", "languages")
    custom = {field: brand[field] for field in fields if brand.get(field) is not None}
    base = {**DEFAULT_BRAND.model_dump(), "brand_id": brand_id}
    try:
        return BrandConfig(**{**base, **custom})
    except ValidationError:
        # Unreadable limits must not turn into "everything is allowed".
        logger.warning("brand %s has invalid agent settings; TMS actions are off", brand_id)
        return BrandConfig(**{**base, "allowed_actions": []})


# --- Turn status -------------------------------------------------------------


def turn_status(conversation: dict[str, Any] | None) -> str:
    """Return processing, idle, human_takeover or opted_out."""
    if not conversation:
        return "idle"
    for flag in ("opted_out", "human_takeover"):
        if conversation.get(flag):
            return flag
    started = conversation.get("turn_started_at")
    if conversation.get("turn_status") != "processing" or not started:
        return "idle"
    if started.tzinfo is None:  # MongoDB returns naive UTC
        started = started.replace(tzinfo=timezone.utc)
    return "processing" if _now() - started < STALE_TURN else "idle"


async def _finish_turn(database: AsyncDatabase, conversation_id: str, error: str | None = None) -> None:
    """Mark the conversation idle unless a newer message is still waiting for its turn."""
    conversations = database["conversations"]
    conversation = await conversations.find_one({"conversation_id": conversation_id})
    waiting = await database["messages"].find_one(
        {"conversation_id": conversation_id, "role": "customer", "processed": False}
    )
    if waiting and not error:
        return
    # Matching last_message_id skips the update if another message arrived just now.
    await conversations.update_one(
        {"conversation_id": conversation_id, "last_message_id": conversation.get("last_message_id")},
        {"$set": {"turn_status": "idle", "turn_error": error}},
    )


# --- Customer messages -------------------------------------------------------


async def accept_customer_message(
    database: AsyncDatabase,
    awb: str,
    content: str,
    *,
    language: Language | None = None,
    timestamp: datetime | None = None,
    conversation_id: str | None = None,
) -> tuple[str, str]:
    """Store a message and cancel the reminder. Returns (message_id, turn status).

    Call `run_agent_turn` afterwards, also during takeover: it stays silent but honours STOP.
    """
    conversation = await ensure_conversation(database, awb, conversation_id)
    conversation_id, now = conversation["conversation_id"], _now()
    message_id = str(ObjectId())  # increases within a process, which settles equal timestamps
    await database["messages"].insert_one(
        {
            "_id": message_id,
            "conversation_id": conversation_id,
            "awb": awb,
            "role": "customer",
            "content": content,
            "language": language.value if language else None,
            "channel": "web_whatsapp",
            # The client's clock is used only to resolve words such as "tomorrow".
            "sent_at": timestamp.isoformat() if timestamp else now.isoformat(),
            "processed": False,
            "created_at": now,
            "updated_at": now,
        }
    )
    await cancel_reminder(database, conversation_id, "customer_replied")
    blocked = conversation.get("opted_out") or conversation.get("human_takeover")
    changes = {"last_message_id": message_id, "turn_error": None, "updated_at": now}
    if conversation.get("needs_human") and not blocked and not conversation.get("contact_change"):
        changes["needs_human"] = False  # no longer silent, so the agent goes on
    if not blocked:
        changes |= {"turn_status": "processing", "turn_started_at": now}
    await database["conversations"].update_one({"conversation_id": conversation_id}, {"$set": changes})
    return message_id, turn_status({**conversation, **changes})


async def _pending_messages(database: AsyncDatabase, conversation_id: str) -> list[dict[str, Any]]:
    cursor = (
        database["messages"]
        .find({"conversation_id": conversation_id, "role": "customer", "processed": False})
        .sort([("created_at", ASCENDING), ("_id", ASCENDING)])
    )
    return await cursor.to_list(length=HISTORY_LIMIT)


async def _mark_processed(
    database: AsyncDatabase, messages: list[dict[str, Any]], language: Language | None
) -> None:
    for message in messages:
        await database["messages"].update_one(
            {"_id": message["_id"]},
            {
                "$set": {
                    "processed": True,
                    "language": message.get("language") or (language.value if language else None),
                }
            },
        )


def _tracked_execute(
    database: AsyncDatabase, conversation: dict[str, Any], execute: ExecuteFn, tracked: list[ActionType]
) -> ExecuteFn:
    """Add timeline entries for each TMS action and note it in `tracked`."""

    async def run(awb: str, conversation_id: str, proposed: ProposedAction) -> ResolutionResult:
        action = proposed.action.value
        result = await execute(awb, conversation_id, proposed)
        if not result.cached:  # a cached result was recorded when it first ran
            tracked.append(proposed.action)
            await _record(
                database, conversation, TimelineStage.EXTRACTED, intent=proposed.reason or action
            )
            await _record(
                database, conversation, TimelineStage.OP_ATTEMPTED,
                action=action, status=result.status, error=result.error,
            )
            if result.confirmed:
                await _record(database, conversation, TimelineStage.VERIFIED, action=action)
        return result

    return run


async def _run_locked(
    database: AsyncDatabase,
    tms_client: TMSClient,
    conversation: dict[str, Any],
    llm: LLMCallable,
    api_key: str | None,
    tenant_id: str | None,
) -> AgentState | None:
    awb, conversation_id = conversation["awb"], conversation["conversation_id"]
    pending = await _pending_messages(database, conversation_id)
    # A crash after saving the state can leave messages that were in fact handled.
    saved = await database["agent_states"].find_one({"_id": conversation_id})
    handled = {m.get("id") for m in saved["state_snapshot"].get("messages", [])} if saved else set()
    await _mark_processed(database, [m for m in pending if m["_id"] in handled], None)
    pending = [m for m in pending if m["_id"] not in handled]
    if not pending:
        return None

    shipment, created = await ensure_shipment(database, tms_client, awb, api_key)
    if created:
        await _record(database, conversation, TimelineStage.NDR_RECEIVED, source="chat")
    if not await database[TIMELINE].find_one({"awb": awb, "stage": TimelineStage.CONTACTED.value}):
        await _record(database, conversation, TimelineStage.CONTACTED, channel="chat")

    messages: list[AgentMessage] = []
    for m in pending:
        message: AgentMessage = {
            "id": m["_id"], "role": "customer", "content": m["content"], "timestamp": m["sent_at"]
        }
        if m.get("language"):  # chosen by the customer, so the agent must not override it
            message["language"] = Language(m["language"])
        messages.append(message)
    state: AgentState = {
        "conversation_id": conversation_id,
        "awb": awb,
        "brand_config": await load_brand_config(database, shipment.get("brand_id")),
        "messages": messages,
        "known_city": shipment.get("city"),
        "known_pincode": str(shipment["pincode"]) if shipment.get("pincode") else None,
        # An opt-out covers every conversation and every shipment of the customer.
        # A graded chat has only its own, so that one run cannot silence the next.
        "opted_out": bool(shipment.get("opted_out") and not conversation.get("isolated"))
        or await is_customer_opted_out(database, conversation),
    }

    tracked: list[ActionType] = []
    execute = _tracked_execute(
        database,
        conversation,
        make_execute(
            database, tms_client, api_key=api_key, tenant_id=tenant_id, ndr_event_id=conversation.get("ndr_event_id")
        ),
        tracked,
    )
    save = make_save(database, await opt_out_key(database, conversation))
    graph = compile_agent_graph(llm, make_load(database), save, execute)
    result: AgentState = await graph.ainvoke(state)

    await _mark_processed(database, pending, result.get("language"))
    # Copied to the shipment so the operations list can filter on them.
    progress: dict[str, Any] = {"updated_at": _now()}
    if result["opted_out"] and conversation.get("isolated"):
        pass
    elif result["opted_out"]:
        progress |= {"opted_out": True, "status": "opted_out"}
    elif result["status"] in ("resolved", "escalated"):
        progress["status"] = result["status"]
    elif not result["human_takeover"]:
        progress["status"] = "in_progress"
    if result.get("language"):
        progress["preferred_language"] = result["language"].value
    await database["shipments"].update_one({"awb": awb}, {"$set": progress})
    replied = result["messages"][-1]["role"] == "assistant"
    if replied and result.get("intent") and not tracked and not result.get("last_error"):
        await _record(database, conversation, TimelineStage.EXTRACTED, intent=result["intent"])
    if result["status"] in ("resolved", "opted_out") and conversation.get("status") != result["status"]:
        await _record(database, conversation, TimelineStage.CLOSED, status=result["status"])
    return result


def _expects_answer(state: AgentState) -> bool:
    return (
        state["messages"][-1]["role"] == "assistant"
        and state["status"] in ("pending", "in_progress")
        and not state["opted_out"]
        and not state["human_takeover"]
    )


async def _schedule_reminder(
    database: AsyncDatabase, conversation: dict[str, Any], enqueue: EnqueueFn | None
) -> None:
    """Schedule the reminder. The chat must keep working when Redis is down."""
    conversation_id = conversation["conversation_id"]
    before = await database["conversations"].find_one({"conversation_id": conversation_id})
    try:
        options = {"enqueue": enqueue} if enqueue else {}
        if not await schedule_reminder(database, conversation_id, conversation["awb"], **options):
            return
    except Exception as exc:
        logger.warning("reminder not scheduled: %s", type(exc).__name__)
        return
    # The customer may have written while the reminder was being queued.
    after = await database["conversations"].find_one({"conversation_id": conversation_id})
    if after.get("last_message_id") != before.get("last_message_id"):
        await cancel_reminder(database, conversation_id, "customer_replied")


async def run_agent_turn(
    database: AsyncDatabase,
    tms_client: TMSClient,
    awb: str,
    *,
    llm: LLMCallable = openai_llm,
    api_key: str | None = None,
    enqueue_reminder: EnqueueFn | None = None,
    conversation_id: str | None = None,
    tenant_id: str | None = None,
    remind: bool = True,
) -> AgentState | None:
    """Answer every stored message that has no turn yet, as one turn.

    Returns None when an earlier turn already covered them. After an error the messages
    stay unprocessed and are included in the next turn.
    """
    conversation_id = (await ensure_conversation(database, awb, conversation_id))["conversation_id"]
    async with _lock_for(conversation_id):
        # Read again: the previous turn may have changed it while this one waited.
        conversation = await database["conversations"].find_one({"conversation_id": conversation_id})
        try:
            result = await _run_locked(database, tms_client, conversation, llm, api_key, tenant_id)
        except Exception as exc:
            await _finish_turn(database, conversation_id, error=type(exc).__name__)
            raise
        await _finish_turn(database, conversation_id)
    # Outside the lock, because an unreachable broker can take a while to fail.
    if remind and result and _expects_answer(result):
        await _schedule_reminder(database, conversation, enqueue_reminder)
    return result


async def run_agent_turn_in_background(
    database: AsyncDatabase, tms_client: TMSClient, awb: str, conversation_id: str | None = None
) -> None:
    """Run a turn and log only the error type, since messages in a traceback are private."""
    try:
        await run_agent_turn(database, tms_client, awb, conversation_id=conversation_id)
    except Exception as exc:
        logger.error("agent turn failed: %s", type(exc).__name__)


async def _needs_recovery(database: AsyncDatabase, conversation: dict[str, Any] | None) -> bool:
    if not conversation or conversation.get("opted_out"):
        return False
    if conversation.get("isolated"):
        return False  # its TMS key was only in memory; ours could belong to another account
    conversation_id = conversation["conversation_id"]
    if conversation.get("human_takeover"):
        # A person answers here, but a STOP must still be recorded. The agent stays silent.
        pending = await _pending_messages(database, conversation_id)
        return any(detect_stop_intent(message["content"]) for message in pending)
    newest = (
        database["messages"]
        .find({"conversation_id": conversation_id})
        .sort([("created_at", DESCENDING), ("_id", DESCENDING)])
        .limit(1)
    )
    [last] = await newest.to_list(length=1)
    return last["role"] == "customer"


async def recover_unanswered_conversations(
    database: AsyncDatabase, tms_client: TMSClient | None = None
) -> list[str]:
    """Find customer messages that a restart left unanswered, and answer them.

    Returns the conversation ids. Without `tms_client` they are only logged. Safe to repeat:
    handled messages are marked, and turns of one conversation never overlap.
    """
    cutoff = _now() - RECOVERY_MAX_AGE
    waiting = {"role": "customer", "processed": False}
    cursor = (
        database["messages"]
        .find({**waiting, "created_at": {"$gte": cutoff}})
        .sort([("created_at", ASCENDING)])
        .limit(HISTORY_LIMIT)
    )
    ids = dict.fromkeys(m["conversation_id"] for m in await cursor.to_list(length=HISTORY_LIMIT))
    if too_old := await database["messages"].count_documents({**waiting, "created_at": {"$lt": cutoff}}):
        logger.warning("%d unanswered message(s) are too old to answer automatically", too_old)

    found: list[dict[str, Any]] = []
    for conversation_id in ids:
        conversation = await database["conversations"].find_one({"conversation_id": conversation_id})
        if await _needs_recovery(database, conversation):
            found.append(conversation)
    if len(found) > RECOVERY_LIMIT:
        logger.warning("recovering %d of %d unanswered conversations", RECOVERY_LIMIT, len(found))
        found = found[:RECOVERY_LIMIT]
    elif found:
        logger.info("recovering %d unanswered conversation(s)", len(found))
    if tms_client:
        for conversation in found:  # one at a time, to stay within the TMS and LLM limits
            await run_agent_turn_in_background(
                database, tms_client, conversation["awb"], conversation["conversation_id"]
            )
    return [conversation["conversation_id"] for conversation in found]


# --- Opening message ---------------------------------------------------------


def _cod_amount(shipment: dict[str, Any]) -> float | None:
    mode = str(shipment.get("payment_mode") or "").casefold().replace("_", " ")
    try:
        amount = float(shipment.get("cod_amount") or 0)
    except (TypeError, ValueError):
        return None
    return amount if mode in ("cod", "cash on delivery") and amount > 0 else None


def _opening_language(shipment: dict[str, Any], brand: BrandConfig) -> Language:
    try:
        language = Language(str(shipment.get("preferred_language") or "en").casefold())
    except ValueError:
        language = Language.EN
    return language if not brand.languages or language in brand.languages else brand.languages[0]


async def _mute(database: AsyncDatabase, conversation_id: str, awb: str) -> None:
    """Show an opt-out made elsewhere on the chat and the shipment, so both say why it is silent."""
    muted = {"$set": {"opted_out": True, "status": "opted_out", "updated_at": _now()}}
    await database["conversations"].update_one({"conversation_id": conversation_id}, muted)
    await database["shipments"].update_one({"awb": awb}, muted)


async def start_outreach(
    database: AsyncDatabase,
    tms_client: TMSClient,
    awb: str,
    *,
    api_key: str | None = None,
    conversation_id: str | None = None,
    tell_handled: bool = False,
) -> bool:
    """Send the first message of an empty chat. Returns True if it waits for an answer.

    A delivery that is already sorted out gets no question. With `tell_handled`, for someone who
    opened the chat, a message says so, because an empty chat looks broken.

    The TMS is read first, because an opt-out or a booking can be made there without us. If it does
    not answer, automatic outreach raises, while someone who opened the chat gets the message.

    Safe to call again: a chat with any message, or one that may not be contacted, is left alone.
    Call `schedule_outreach_reminder` after True.
    """
    conversation_id = (await ensure_conversation(database, awb, conversation_id))["conversation_id"]
    async with _lock_for(conversation_id):
        shipment, created = await ensure_shipment(database, tms_client, awb, api_key)
        conversation = await database["conversations"].find_one({"conversation_id": conversation_id})
        if created:
            await _record(database, conversation, TimelineStage.NDR_RECEIVED, source="chat")
        isolated = bool(conversation.get("isolated"))  # its caller has just read the TMS
        if shipment.get("opted_out") and not isolated or await is_customer_opted_out(database, conversation):
            await _mute(database, conversation_id, awb)
            return False
        handled = shipment.get("status") == "resolved"
        if shipment.get("status") == "delivered" or handled and not tell_handled:
            return False
        blocked = block_reason(conversation)
        if blocked and not (handled and blocked == "resolved"):
            return False
        if await database["messages"].find_one({"conversation_id": conversation_id}):
            return False
        in_tms: dict[str, Any] = {}
        if not isolated:
            in_tms = await _tms_shipment(tms_client, awb, api_key, required=not tell_handled)
        if in_tms.get("opted_out") is True:
            await _mute(database, conversation_id, awb)
            return False
        if not handled and _handled_in_tms(in_tms):
            handled = True
            await database["shipments"].update_one({"awb": awb}, {"$set": {"status": "resolved", "updated_at": _now()}})
            if not tell_handled:
                return False
        # Again, because the TMS can take a few seconds.
        conversation = await database["conversations"].find_one({"conversation_id": conversation_id})
        if block_reason(conversation) and not handled or await database["messages"].find_one(
            {"conversation_id": conversation_id}
        ):
            return False

        brand = await load_brand_config(database, shipment.get("brand_id"))
        language = _opening_language(shipment, brand)
        brand_name = shipment.get("brand_name") or brand.name
        content = build_handled_message(
            language, brand=brand_name, awb=awb, **_booked_slot(in_tms)
        ) if handled else build_opening_message(
            language,
            brand=brand_name,
            awb=awb,
            reason_code=shipment.get("reason_code") or (shipment.get("metadata") or {}).get("reason_code"),
            cod_amount=_cod_amount(shipment),
            offer_prepaid=ActionType.PREPAID in brand.allowed_actions,
        )
        now, message_id = _now(), f"{conversation_id}:opening"
        try:
            await database["messages"].insert_one(
                {
                    "_id": message_id,  # fixed, so MongoDB refuses a second opening
                    "conversation_id": conversation_id,
                    "awb": awb,
                    "role": "assistant",
                    "content": content,
                    "language": language.value,
                    "channel": "web_whatsapp",
                    "created_at": now,
                    "updated_at": now,
                }
            )
        except DuplicateKeyError:
            return False
        # The agent sees its own first message when the customer answers.
        entry = {"id": message_id, "role": "assistant", "content": content, "timestamp": now.isoformat()}
        await database["agent_states"].update_one(
            {"_id": conversation_id},
            {
                "$set": {
                    "conversation_id": conversation_id,
                    "state_snapshot": {"messages": [entry], "language": language.value},
                    "updated_at": now,
                },
                "$setOnInsert": {"created_at": now},
            },
            upsert=True,
        )
        await database["conversations"].update_one(
            {"conversation_id": conversation_id}, {"$set": {"language": language.value, "updated_at": now}}
        )
        await _record(database, conversation, TimelineStage.CONTACTED, channel="chat", reason="opening_message")
    return not handled


async def schedule_outreach_reminder(database: AsyncDatabase, awb: str) -> None:
    """Schedule the reminder for an unanswered opening message."""
    if conversation := await get_conversation(database, awb):
        await _schedule_reminder(database, conversation, None)


# --- Operators and history ---------------------------------------------------


async def set_takeover(database: AsyncDatabase, awb: str, active: bool) -> dict[str, Any]:
    """Pause the agent for a person, or release it. Returns the conversation."""
    conversation_id = (await ensure_conversation(database, awb))["conversation_id"]
    conversations, query = database["conversations"], {"conversation_id": conversation_id}
    if active:
        # Without the lock, so that a running turn is the agent's last.
        now = _now()
        await conversations.update_one(
            query, {"$set": {"human_takeover": True, "needs_human": False, "escalated_at": now, "updated_at": now}}
        )
        await cancel_reminder(database, conversation_id, "human_takeover")
        await database["shipments"].update_one(
            {"awb": awb, "opted_out": {"$ne": True}}, {"$set": {"status": "escalated"}}
        )
    else:
        # With the lock, because a silent turn that is still saving would switch it back on.
        async with _lock_for(conversation_id):
            released = {"human_takeover": False, "needs_human": False, "contact_change": False, "updated_at": _now()}
            await conversations.update_one(query, {"$set": released})
            await conversations.update_one({**query, "status": "escalated"}, {"$set": {"status": "open"}})
            await database["shipments"].update_one(
                {"awb": awb, "status": "escalated"}, {"$set": {"status": "in_progress"}}
            )
    return await conversations.find_one(query)


async def send_operator_message(database: AsyncDatabase, awb: str, content: str) -> str:
    """Store a reply written by a person and pause the agent. Returns the message id."""
    conversation = await get_conversation(database, awb)
    if not conversation:
        raise ResourceNotFoundError("Conversation", awb)
    conversation_id = conversation["conversation_id"]
    await set_takeover(database, awb, True)
    async with _lock_for(conversation_id):
        current = await database["conversations"].find_one({"conversation_id": conversation_id})
        if current.get("opted_out") or await is_customer_opted_out(database, current):
            raise AppError(
                "The customer opted out of messages.", status_code=409, error_code="customer_opted_out"
            )
        now, message_id = _now(), str(ObjectId())
        await database["messages"].insert_one(
            {
                "_id": message_id,
                "conversation_id": conversation_id,
                "awb": awb,
                "role": "operator",
                "content": content,
                "language": current.get("language"),
                "channel": "web_whatsapp",
                "created_at": now,
                "updated_at": now,
            }
        )
        # The agent sees this message if the operator later hands the chat back.
        entry = {"id": message_id, "role": "operator", "content": content, "timestamp": now.isoformat()}
        await database["agent_states"].update_one(
            {"_id": conversation_id}, {"$push": {"state_snapshot.messages": entry}}
        )
    return message_id


async def get_history(database: AsyncDatabase, awb: str) -> dict[str, Any]:
    """Return the chat for display. An unseen AWB has an empty history."""
    conversation = await get_conversation(database, awb)
    messages: list[dict[str, Any]] = []
    snapshot: dict[str, Any] = {}
    if conversation:
        conversation_id = conversation["conversation_id"]
        cursor = (
            database["messages"]
            .find({"conversation_id": conversation_id})
            .sort([("created_at", ASCENDING), ("_id", ASCENDING)])
        )
        messages = await cursor.to_list(length=HISTORY_LIMIT)
        saved = await database["agent_states"].find_one({"_id": conversation_id})
        snapshot = saved["state_snapshot"] if saved else {}
    return {
        "awb": awb,
        "conversation_id": conversation["conversation_id"] if conversation else None,
        "turn_status": turn_status(conversation),
        "turn_error": conversation.get("turn_error") if conversation else None,
        "messages": [
            {
                "message_id": str(m["_id"]),
                "role": PUBLIC_ROLES[m["role"]],
                "content": m["content"],
                "language": m.get("language"),
                "timestamp": m["created_at"]
                if m["created_at"].tzinfo
                else m["created_at"].replace(tzinfo=timezone.utc),
            }
            for m in messages
            if m["role"] in PUBLIC_ROLES
        ],
        "extracted": {field: snapshot.get(field) for field in ("intent", "entities", "outcome")},
    }
