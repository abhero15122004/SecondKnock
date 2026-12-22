"""Provisional MongoDB document model for the `messages` collection."""

from typing import Any, Dict, Optional

from pydantic import Field

from app.database.models.brand import MongoDocument


class MessageDocument(MongoDocument):
    """Ordered message record within a customer NDR rescue conversation."""

    collection_name: str = Field(default="messages", exclude=True)
    conversation_id: str
    sequence: Optional[int] = None
    role: str = Field(
        description="Message sender role: customer, assistant, operator, or system.",
    )
    content: str
    language: Optional[str] = None
    channel: str = "web_whatsapp"
    metadata: Dict[str, Any] = Field(default_factory=dict)
