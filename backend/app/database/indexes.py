"""MongoDB index initialization for Dellivery NDR Rescue.

Assumptions for unique vs non-unique indexes (based on dataset analysis):
- `ndr_events.jsonl` (2,000 records) has 2,000 unique `ndr_id` values and 2,000
  unique `awb` values. In production, a single AWB could experience multiple
  NDR events across delivery attempts, so:
  * `ndr_events.ndr_event_id` is unique (each NDR event ID is distinct).
  * `shipments.awb` is unique (one current shipment record per AWB).
- `sample_conversations.jsonl` (300 records) has 300 unique `conversation_id`
  values, so `conversations.conversation_id` is unique.
- `tms_operations.idempotency_key` is unique to prevent duplicate mutating TMS
  writes (courier double-booking constraint).
- Tenant-scoped, status, and timestamp fields use non-unique indexes to support
  dashboard filtering and chronological sorting.
"""

import logging
from typing import Any

from pymongo import ASCENDING, DESCENDING
from pymongo.asynchronous.database import AsyncDatabase

logger = logging.getLogger(__name__)


async def ensure_indexes(database: AsyncDatabase) -> int:
    """Create MongoDB indexes across core collections. Returns count of index calls."""
    created = 0

    # brands
    await database["brands"].create_index([("tenant_id", ASCENDING), ("brand_id", ASCENDING)])
    created += 1

    # shipments
    await database["shipments"].create_index([("awb", ASCENDING)], unique=True)
    await database["shipments"].create_index([("tenant_id", ASCENDING), ("status", ASCENDING)])
    await database["shipments"].create_index([("brand_id", ASCENDING), ("created_at", DESCENDING)])
    created += 3

    # ndr_events
    await database["ndr_events"].create_index([("ndr_event_id", ASCENDING)], unique=True)
    await database["ndr_events"].create_index([("awb", ASCENDING), ("created_at", DESCENDING)])
    await database["ndr_events"].create_index([("tenant_id", ASCENDING), ("status", ASCENDING)])
    created += 3

    # conversations
    await database["conversations"].create_index([("conversation_id", ASCENDING)], unique=True)
    await database["conversations"].create_index([("awb", ASCENDING)])
    await database["conversations"].create_index([("tenant_id", ASCENDING), ("status", ASCENDING)])
    await database["conversations"].create_index([("created_at", DESCENDING)])
    created += 4

    # messages
    await database["messages"].create_index([("conversation_id", ASCENDING), ("created_at", ASCENDING)])
    await database["messages"].create_index([("tenant_id", ASCENDING)])
    created += 2

    # outcomes
    await database["outcomes"].create_index([("conversation_id", ASCENDING)])
    await database["outcomes"].create_index([("awb", ASCENDING)])
    await database["outcomes"].create_index([("tenant_id", ASCENDING), ("created_at", DESCENDING)])
    created += 3

    # tms_operations
    await database["tms_operations"].create_index([("idempotency_key", ASCENDING)], unique=True)
    await database["tms_operations"].create_index([("awb", ASCENDING), ("status", ASCENDING)])
    await database["tms_operations"].create_index([("tenant_id", ASCENDING), ("created_at", DESCENDING)])
    created += 3

    # shipment_timeline
    await database["shipment_timeline"].create_index([("awb", ASCENDING), ("created_at", ASCENDING)])
    created += 1

    # reminders
    await database["reminders"].create_index([("conversation_id", ASCENDING)])
    await database["reminders"].create_index([("status", ASCENDING), ("created_at", ASCENDING)])
    created += 2

    # audit_logs
    await database["audit_logs"].create_index([("tenant_id", ASCENDING), ("created_at", DESCENDING)])
    await database["audit_logs"].create_index([("entity_type", ASCENDING), ("entity_id", ASCENDING)])
    created += 2

    # eval_results
    await database["eval_results"].create_index([("run_id", ASCENDING), ("created_at", DESCENDING)])
    created += 1

    logger.info("MongoDB indexes ensured (%d index definitions verified).", created)
    return created


def serialize_mongo_doc(doc: dict[str, Any]) -> dict[str, Any]:
    """Convert MongoDB ObjectId `_id` into string `id` for safe JSON responses."""
    serialized = dict(doc)
    if "_id" in serialized:
        serialized["id"] = str(serialized.pop("_id"))
    return serialized
