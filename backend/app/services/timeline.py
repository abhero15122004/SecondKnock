"""Append-only shipment timeline with PII-safe metadata."""

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pymongo import ASCENDING
from pymongo.asynchronous.database import AsyncDatabase

from app.agent.safety import mask_pii
from app.core.logging import sanitize_log_context

COLLECTION = "shipment_timeline"

# Free text or personal fields that sanitize_log_context does not know by name.
_PRIVATE_KEYS = frozenset({"address_line1", "customer_name", "name", "text", "note", "reply"})


class TimelineStage(str, Enum):
    """Usual order. Not enforced, because a shipment can repeat stages."""

    NDR_RECEIVED = "ndr_received"
    CONTACTED = "contacted"
    EXTRACTED = "extracted"
    OP_ATTEMPTED = "op_attempted"
    VERIFIED = "verified"
    CLOSED = "closed"


def safe_metadata(value: Any) -> Any:
    """Mask private fields by name, then PII inside any remaining text, at every depth."""
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {
            key: "[REDACTED]" if str(key).lower() in _PRIVATE_KEYS else safe_metadata(item)
            for key, item in sanitize_log_context(value).items()
        }
    if isinstance(value, (list, tuple, set)):
        return [safe_metadata(item) for item in value]
    return mask_pii(value) if isinstance(value, str) else value


async def record_stage(
    database: AsyncDatabase,
    awb: str,
    stage: TimelineStage | str,
    *,
    conversation_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    """Append one entry. Existing entries are never changed."""
    await database[COLLECTION].insert_one(
        {
            "awb": awb,
            "conversation_id": conversation_id,
            "stage": TimelineStage(stage).value,
            "metadata": safe_metadata(metadata or {}),
            "created_at": datetime.now(timezone.utc),
        }
    )


async def get_timeline(database: AsyncDatabase, awb: str, limit: int = 200) -> list[dict[str, Any]]:
    """Return a shipment's entries, oldest first."""
    cursor = database[COLLECTION].find({"awb": awb}).sort([("created_at", ASCENDING), ("_id", ASCENDING)])
    return await cursor.to_list(length=limit)
