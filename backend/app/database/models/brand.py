"""Provisional MongoDB document models for the `brands` collection."""

from datetime import datetime, timezone
from typing import Any, Dict, Optional

from pydantic import BaseModel, ConfigDict, Field


class MongoDocument(BaseModel):
    """Base model for MongoDB documents."""

    model_config = ConfigDict(
        populate_by_name=True,
        extra="allow",
    )

    id: Optional[str] = Field(default=None, alias="_id", description="Stringified MongoDB ObjectId")
    tenant_id: Optional[str] = Field(default=None, description="Tenant identifier for multi-tenant isolation")
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class BrandDocument(MongoDocument):
    """Provisional document model for the `brands` collection."""

    collection_name: str = Field(default="brands", exclude=True)
    brand_id: Optional[str] = None
    name: Optional[str] = None
    active: bool = True
    policy_notes: Optional[str] = Field(
        default=None,
        description="Brand-specific constraints (e.g. no refunds/discounts).",
    )
    metadata: Dict[str, Any] = Field(default_factory=dict)
