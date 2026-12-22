"""Provisional MongoDB document model for the `outcomes` collection."""

from typing import Any, Dict, Optional

from pydantic import Field

from app.database.models.brand import MongoDocument


class OutcomeDocument(MongoDocument):
    """Resolved NDR outcome linked to a conversation and shipment."""

    collection_name: str = Field(default="outcomes", exclude=True)
    conversation_id: str
    awb: Optional[str] = None
    action: Optional[str] = Field(
        default=None,
        description=(
            "Observed gold actions in sample_conversations.jsonl: reattempt, "
            "address_update, prepaid, rto, no_reply, close_politely, redirect, "
            "no_promise, opt_out."
        ),
    )
    status: str = "recorded"
    details: Dict[str, Any] = Field(default_factory=dict)
