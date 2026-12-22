"""Provisional MongoDB document model for the `shipments` collection."""

from typing import Any, Dict, List, Optional

from pydantic import Field

from app.database.models.brand import MongoDocument


class ShipmentDocument(MongoDocument):
    """Internal shipment state derived from NDR events and TMS updates."""

    collection_name: str = Field(default="shipments", exclude=True)
    awb: str
    brand_id: Optional[str] = None
    brand_name: Optional[str] = None
    payment_mode: Optional[str] = Field(
        default=None,
        description="Observed in ndr_events.jsonl as 'COD' (100% of pilot events).",
    )
    cod_amount: Optional[float] = None
    status: str = "pending"
    attempt_no: Optional[int] = None
    city: Optional[str] = None
    pincode: Optional[str] = None
    preferred_language: Optional[str] = None
    opted_out: bool = Field(
        default=False,
        description="Legal STOP opt-out flag; blocks all outbound messaging.",
    )
    items: List[Dict[str, Any]] = Field(default_factory=list)
    metadata: Dict[str, Any] = Field(default_factory=dict)
