"""Provisional MongoDB document model for the `ndr_events` collection."""

from datetime import datetime
from typing import Any, Dict, Optional

from pydantic import Field

from app.database.models.brand import MongoDocument


class NdrEventDocument(MongoDocument):
    """Ingested NDR event aligned with observed `ndr_events.jsonl` fields."""

    collection_name: str = Field(default="ndr_events", exclude=True)
    ndr_event_id: str = Field(description="Maps to `ndr_id` in ndr_events.jsonl")
    awb: str
    brand_id: Optional[str] = None
    brand_name: Optional[str] = None
    reason_code: Optional[str] = None
    courier_remark: Optional[str] = None
    attempt_no: Optional[int] = None
    attempted_at: Optional[datetime] = None
    payment_mode: Optional[str] = None
    cod_amount: Optional[float] = None
    source: str = "tms_poll"
    status: str = "ingested"
    raw_payload: Dict[str, Any] = Field(default_factory=dict)
