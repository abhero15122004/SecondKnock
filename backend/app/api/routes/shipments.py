"""Shipment list, full shipment view and human takeover."""

import re
from datetime import date, datetime, time, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Query, status as http_status
from pydantic import BaseModel, StringConstraints
from pymongo import ASCENDING, DESCENDING
from pymongo.errors import PyMongoError

from app.agent.safety import IST
from app.agent.schemas import Language
from app.api.dependencies import Database, Scope, forbidden, get_scoped_shipment
from app.core.exceptions import DatabaseUnavailableError
from app.database.indexes import serialize_mongo_doc
from app.database.mongodb import mongo_manager
from app.services.chat import get_history, send_operator_message, set_takeover, turn_status
from app.services.timeline import get_timeline

router = APIRouter(prefix="/shipments", tags=["Shipments"])

_OPERATION_FIELDS = (
    "idempotency_key", "operation_type", "status", "reconciled", "attempt_count", "last_error",
    "created_at", "updated_at", "completed_at",
)


def _public_shipment(shipment: dict[str, Any]) -> dict[str, Any]:
    """Leave out the phone hash, which could be reversed by trying every number."""
    return serialize_mongo_doc({name: value for name, value in shipment.items() if name != "customer_key"})


def _needs_human(shipment: dict[str, Any], conversation: dict[str, Any] | None) -> bool:
    """The rule of the `needs_human` filter: flagged for a person, taken over by one, or escalated."""
    chat = conversation or {}
    return bool(chat.get("human_takeover") or chat.get("needs_human")) or "escalated" in (chat.get("status"), shipment.get("status"))


class TakeoverRequest(BaseModel):
    active: bool


class OperatorReply(BaseModel):
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


@router.get("", summary="List shipments with pagination and optional filters")
async def list_shipments(
    scope: Scope,
    awb: Annotated[str | None, Query(max_length=64, description="Part of an AWB")] = None,
    brand: Annotated[str | None, Query(description="Brand ID or name")] = None,
    ndr_reason: str | None = None,
    language: Language | None = None,
    status: str | None = None,
    needs_human: Annotated[bool, Query(description="Only cases flagged for a person, escalated or taken over")] = False,
    has_chat: Annotated[bool, Query(description="Only shipments with a chat, latest chat activity first")] = False,
    date_from: Annotated[date | None, Query(description="First day, IST")] = None,
    date_to: Annotated[date | None, Query(description="Last day, IST, included")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    skip: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    """Return one page of shipments, newest first, each with its conversation status."""
    database = mongo_manager.database
    page = {"items": [], "total": 0, "limit": limit, "skip": skip, "database_connected": database is not None}
    if database is None:
        return page

    clauses: list[dict[str, Any]] = [scope.query] if scope.query else []
    if status:
        clauses.append({"status": status})
    if awb:
        clauses.append({"awb": {"$regex": re.escape(awb.strip()), "$options": "i"}})
    if brand:
        clauses.append({"$or": [{"brand_id": brand}, {"brand_name": brand}]})
    if ndr_reason:
        clauses.append({"$or": [{"reason_code": ndr_reason}, {"metadata.reason_code": ndr_reason}]})
    if language:
        clauses.append({"preferred_language": language.value})
    if date_from:
        clauses.append({"created_at": {"$gte": datetime.combine(date_from, time.min, IST)}})
    if date_to:
        next_day = datetime.combine(date_to, time.min, IST) + timedelta(days=1)
        clauses.append({"created_at": {"$lt": next_day}})

    try:
        if needs_human:
            waiting = {"$or": [{"human_takeover": True}, {"needs_human": True}, {"status": "escalated"}]}
            chats = await database["conversations"].find(waiting, {"awb": 1}).to_list(length=None)
            awbs = sorted({chat["awb"] for chat in chats if chat.get("awb")})
            clauses.append({"$or": [{"status": "escalated"}, {"awb": {"$in": awbs}}]})
        query = {"$and": clauses} if clauses else {}
        # A brand outside the scope is refused, not shown as an empty list.
        if brand and scope.brand_id and brand != scope.brand_id:
            own = await database["shipments"].find_one({**scope.query, "brand_name": brand})
            if own is None:
                raise forbidden("The requested brand does not match your scope.")
        if has_chat:
            chats = await database["conversations"].find({}, {"awb": 1, "updated_at": 1}).to_list(length=None)
            active = {}
            for chat in chats:
                if chat.get("awb") and chat.get("updated_at"):
                    active[chat["awb"]] = max(chat["updated_at"], active.get(chat["awb"], chat["updated_at"]))
            query = {"$and": [*clauses, {"awb": {"$in": sorted(active)}}]}
            matching = await database["shipments"].find(query, {"awb": 1}).to_list(length=None)
            recent = sorted((s["awb"] for s in matching), key=lambda awb: active[awb], reverse=True)
            query, total = {"awb": {"$in": recent[skip : skip + limit]}}, len(recent)
        page["total"] = total if has_chat else await database["shipments"].count_documents(query)
        cursor = (
            database["shipments"]
            .find(query)
            .sort([("created_at", DESCENDING), ("_id", DESCENDING)])
            .skip(0 if has_chat else skip)
            .limit(limit)
        )
        shipments = await cursor.to_list(length=limit)
        if has_chat:
            shipments.sort(key=lambda shipment: active[shipment["awb"]], reverse=True)
        found = (
            database["conversations"]
            .find({"awb": {"$in": [shipment["awb"] for shipment in shipments]}})
            .sort([("created_at", ASCENDING)])  # the latest one wins below
        )
        conversations = {c["awb"]: c for c in await found.to_list(length=None)}
    except PyMongoError as exc:
        raise DatabaseUnavailableError(f"Failed to query shipments: {type(exc).__name__}") from exc

    for shipment in shipments:
        item, conversation = _public_shipment(shipment), conversations.get(shipment["awb"])
        item["conversation"] = conversation and {
            **{name: conversation.get(name) for name in ("conversation_id", "status", "language", "updated_at")},
            "turn_status": turn_status(conversation),
        }
        item["needs_human"] = _needs_human(shipment, conversation)
        page["items"].append(item)
    return page


@router.get("/{awb}", summary="Get a shipment with its chat, timeline and TMS operations")
async def get_shipment(awb: str, scope: Scope, database: Database) -> dict[str, Any]:
    """Return everything stored about one shipment, or 404."""
    try:
        shipment = await get_scoped_shipment(database, awb, scope)
        chat = await get_history(database, awb)
        timeline = await get_timeline(database, awb)
        cursor = database["tms_operations"].find({"awb": awb}).sort([("created_at", ASCENDING)])
        operations = await cursor.to_list(length=None)
    except PyMongoError as exc:
        raise DatabaseUnavailableError(f"Failed to fetch shipment: {type(exc).__name__}") from exc
    return {
        "data": _public_shipment(shipment),
        **{name: value for name, value in chat.items() if name != "awb"},
        "timeline": [serialize_mongo_doc(entry) for entry in timeline],
        # The stored TMS response is left out because it can hold customer details.
        "tms_operations": [{name: op.get(name) for name in _OPERATION_FIELDS} for op in operations],
    }


@router.post("/{awb}/takeover", summary="Pause the agent for a person, or release it")
async def takeover(awb: str, body: TakeoverRequest, scope: Scope, database: Database) -> dict[str, Any]:
    try:
        await get_scoped_shipment(database, awb, scope)
        conversation = await set_takeover(database, awb, body.active)
    except PyMongoError as exc:
        raise DatabaseUnavailableError(f"Failed to update takeover: {type(exc).__name__}") from exc
    return {
        "awb": awb,
        "human_takeover": bool(conversation["human_takeover"]),
        "turn_status": turn_status(conversation),
    }


@router.post(
    "/{awb}/reply", status_code=http_status.HTTP_201_CREATED, summary="Send a reply written by a person"
)
async def reply(awb: str, body: OperatorReply, scope: Scope, database: Database) -> dict[str, str]:
    """Store the reply and pause the agent. Returns 409 when the customer has opted out."""
    try:
        await get_scoped_shipment(database, awb, scope)
        return {"message_id": await send_operator_message(database, awb, body.content)}
    except PyMongoError as exc:
        raise DatabaseUnavailableError(f"Failed to send reply: {type(exc).__name__}") from exc
