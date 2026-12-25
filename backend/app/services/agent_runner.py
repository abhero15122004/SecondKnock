"""Connects the agent graph to MongoDB and the TMS. Chat turns are run by app/services/chat.py."""

from datetime import datetime, timezone
from typing import Any

from pymongo.asynchronous.database import AsyncDatabase

from app.agent.nodes import ExecuteFn, LoadFn, SaveFn, parse_timestamp
from app.agent.schemas import ProposedAction
from app.integrations.tms.client import TMSClient
from app.services.resolution import (
    OperationStatus,
    ResolutionResult,
    build_payload,
    execute_tms_resolution,
)
from app.services.opt_outs import record_opt_out
from app.workers.reminders import auto_cancel_reminder

# The conversations collection uses "open" for anything unfinished.
_CONVERSATION_STATUS = {"pending": "open", "in_progress": "open"}


def make_execute(
    database: AsyncDatabase,
    tms_client: TMSClient,
    *,
    api_key: str | None = None,
    tenant_id: str | None = None,
    ndr_event_id: str | None = None,
) -> ExecuteFn:
    """`ndr_event_id` is set only for the chat about a delivery that failed again."""

    async def execute(awb: str, conversation_id: str, proposed: ProposedAction) -> ResolutionResult:
        async def attempt() -> ResolutionResult:
            return await execute_tms_resolution(
                database,
                tms_client,
                awb,
                proposed.action,
                build_payload(proposed),
                conversation_id=conversation_id,
                tenant_id=tenant_id,
                api_key=api_key,
                ndr_event_id=ndr_event_id,
            )

        result = await attempt()
        # A lost response is usually settled at once by checking the shipment.
        return await attempt() if result.status is OperationStatus.UNKNOWN else result

    return execute


def make_load(database: AsyncDatabase) -> LoadFn:
    async def load(conversation_id: str) -> dict[str, Any] | None:
        saved = await database["agent_states"].find_one({"_id": conversation_id})
        snapshot = dict(saved["state_snapshot"]) if saved else {}
        # Operators change these on the conversation, so it wins over the agent's copy.
        conversation = await database["conversations"].find_one({"conversation_id": conversation_id})
        if conversation:
            snapshot["human_takeover"] = bool(conversation.get("human_takeover"))
            snapshot["contact_change"] = bool(conversation.get("contact_change"))
            snapshot["opted_out"] = bool(conversation.get("opted_out") or snapshot.get("opted_out"))
        return snapshot or None

    return load


def make_save(database: AsyncDatabase, customer_key: str | None = None) -> SaveFn:
    """Save a turn. With `customer_key`, a STOP also covers the customer's other shipments."""

    async def save(conversation_id: str, snapshot: dict[str, Any]) -> None:
        now = datetime.now(timezone.utc)

        # First, so that a STOP is visible even if a later write fails.
        changes: dict[str, Any] = {"brand_id": snapshot["brand_config"]["brand_id"], "updated_at": now}
        changes |= {field: snapshot[field] for field in ("awb", "language") if snapshot.get(field)}
        if not snapshot["human_takeover"] or snapshot["status"] in ("escalated", "opted_out"):
            changes["status"] = _CONVERSATION_STATUS.get(snapshot["status"], snapshot["status"])
        defaults: dict[str, Any] = {"created_at": now}
        for flag in ("opted_out", "human_takeover"):
            # Only ever switched on here: an operator may have taken over during this turn.
            (changes if snapshot[flag] else defaults)[flag] = snapshot[flag]
        if snapshot["status"] == "escalated":
            changes |= {"escalated_at": now, "needs_human": True}
        if snapshot.get("contact_change"):  # the agent goes on, but a person has to update the number
            changes |= {"contact_change": True, "needs_human": True}
        await database["conversations"].update_one(
            {"conversation_id": conversation_id}, {"$set": changes, "$setOnInsert": defaults}, upsert=True
        )
        if snapshot["opted_out"] and customer_key:
            await record_opt_out(database, customer_key, snapshot["awb"])
        await auto_cancel_reminder(database, conversation_id)

        for sequence, message in enumerate(snapshot["messages"]):
            if message.get("id"):
                continue  # stored when it arrived
            created_at = parse_timestamp(message.get("timestamp")).astimezone(timezone.utc)
            await database["messages"].update_one(
                {"_id": f"{conversation_id}:{sequence}"},
                {
                    "$setOnInsert": {
                        "conversation_id": conversation_id,
                        "sequence": sequence,
                        "role": message["role"],
                        "content": message["content"],
                        "awb": snapshot.get("awb"),
                        "language": snapshot.get("language"),
                        "channel": "web_whatsapp",
                        "created_at": created_at,
                        "updated_at": now,
                    }
                },
                upsert=True,
            )

        await database["agent_states"].update_one(
            {"_id": conversation_id},
            {
                "$set": {
                    "conversation_id": conversation_id,
                    "state_snapshot": snapshot,
                    "updated_at": now,
                },
                "$setOnInsert": {"created_at": now},
            },
            upsert=True,
        )

    return save
