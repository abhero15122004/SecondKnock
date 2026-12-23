"""Basic conversation read endpoint backed by MongoDB (no agent execution)."""

from typing import Any, Dict

from fastapi import APIRouter
from pymongo import ASCENDING
from pymongo.errors import PyMongoError

from app.api.dependencies import Scope
from app.core.exceptions import DatabaseUnavailableError, ResourceNotFoundError
from app.database.indexes import serialize_mongo_doc
from app.database.mongodb import Collections, mongo_manager

router = APIRouter(prefix="/conversations", tags=["Conversations"])


@router.get("/{conversation_id}", summary="Get conversation and message history")
async def get_conversation(conversation_id: str, scope: Scope) -> Dict[str, Any]:
    """Return the conversation and its ordered message history, or 404 if not found."""
    db = mongo_manager.database
    if db is None:
        raise DatabaseUnavailableError("MongoDB is not initialized.")

    try:
        conv_doc = await db[Collections.CONVERSATIONS].find_one(
            {"conversation_id": conversation_id}
        )
        if conv_doc is None:
            raise ResourceNotFoundError("Conversation", conversation_id)
        if scope.query:
            # The shipment holds the real brand; a conversation may only have the default one.
            shipment = await db[Collections.SHIPMENTS].find_one({"awb": conv_doc.get("awb")})
            if not scope.includes(shipment or conv_doc):
                raise ResourceNotFoundError("Conversation", conversation_id)

        msg_cursor = (
            db[Collections.MESSAGES]
            .find({"conversation_id": conversation_id})
            .sort("created_at", ASCENDING)
        )
        messages = await msg_cursor.to_list(length=500)
    except PyMongoError as exc:
        raise DatabaseUnavailableError(
            f"Failed to fetch conversation: {type(exc).__name__}"
        ) from exc

    return {
        "conversation": serialize_mongo_doc(conv_doc),
        "messages": [serialize_mongo_doc(msg) for msg in messages],
    }
