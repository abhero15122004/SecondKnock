"""Runs one customer message through the agent with MongoDB and the TMS connected."""

import asyncio
from datetime import datetime, timezone
from typing import Any
from weakref import WeakValueDictionary

from pymongo.asynchronous.database import AsyncDatabase

from app.agent.graph import compile_agent_graph
from app.agent.nodes import ExecuteFn, LLMCallable, LoadFn, SaveFn, openai_llm, parse_timestamp
from app.agent.schemas import BrandConfig, ProposedAction
from app.agent.state import AgentMessage, AgentState
from app.integrations.tms.client import TMSClient
from app.services.resolution import (
    OperationStatus,
    ResolutionResult,
    build_payload,
    execute_tms_resolution,
)
from app.workers.reminders import auto_cancel_reminder

# Turns of one conversation run one at a time, so two quick messages cannot overwrite each other.
# This covers a single process only.
_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

# The conversations collection uses "open" for anything unfinished.
_CONVERSATION_STATUS = {"pending": "open", "in_progress": "open"}


def make_execute(
    database: AsyncDatabase, tms_client: TMSClient, *, api_key: str | None = None
) -> ExecuteFn:
    async def execute(awb: str, conversation_id: str, proposed: ProposedAction) -> ResolutionResult:
        async def attempt() -> ResolutionResult:
            return await execute_tms_resolution(
                database,
                tms_client,
                awb,
                proposed.action,
                build_payload(proposed),
                conversation_id=conversation_id,
                api_key=api_key,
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
            snapshot["opted_out"] = bool(conversation.get("opted_out") or snapshot.get("opted_out"))
        return snapshot or None

    return load


def make_save(database: AsyncDatabase) -> SaveFn:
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
        await database["conversations"].update_one(
            {"conversation_id": conversation_id}, {"$set": changes, "$setOnInsert": defaults}, upsert=True
        )
        await auto_cancel_reminder(database, conversation_id)

        for sequence, message in enumerate(snapshot["messages"]):
            created_at = parse_timestamp(message.get("timestamp")).astimezone(timezone.utc)
            await database["messages"].update_one(
                {"_id": f"{conversation_id}:{sequence}"},
                {
                    "$setOnInsert": {
                        "conversation_id": conversation_id,
                        "sequence": sequence,
                        "role": message["role"],
                        "content": message["content"],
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


async def run_agent_turn(
    database: AsyncDatabase,
    tms_client: TMSClient,
    *,
    conversation_id: str,
    awb: str,
    brand_config: BrandConfig,
    text: str,
    timestamp: str | None = None,
    llm: LLMCallable = openai_llm,
    api_key: str | None = None,
) -> AgentState:
    """Process one customer message. The last message is the reply, if one was written."""
    message: AgentMessage = {
        "role": "customer",
        "content": text,
        "timestamp": timestamp or datetime.now(timezone.utc).isoformat(),
    }
    graph = compile_agent_graph(
        llm, make_load(database), make_save(database), make_execute(database, tms_client, api_key=api_key)
    )
    lock = _locks.setdefault(conversation_id, asyncio.Lock())
    async with lock:
        return await graph.ainvoke(
            {
                "conversation_id": conversation_id,
                "awb": awb,
                "brand_config": brand_config,
                "messages": [message],
            }
        )
