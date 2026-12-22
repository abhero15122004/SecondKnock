"""Provisional MongoDB document model for the `tms_operations` collection."""

from typing import Any, Dict, Optional

from pydantic import Field

from app.database.models.brand import MongoDocument


class TmsOperationDocument(MongoDocument):
    """Tracks outbound TMS write attempts with Idempotency-Key deduplication."""

    collection_name: str = Field(default="tms_operations", exclude=True)
    idempotency_key: str
    operation_type: str
    awb: Optional[str] = None
    conversation_id: Optional[str] = None
    status: str = "pending"
    attempt_count: int = 0
    last_error: Optional[str] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)
