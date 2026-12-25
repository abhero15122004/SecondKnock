"""Provisional MongoDB document models for `conversations` and supporting ops/eval collections."""

from typing import Any, Dict, Optional

from pydantic import Field

from app.database.models.brand import MongoDocument


class ConversationDocument(MongoDocument):
    """Customer NDR rescue conversation lifecycle."""

    collection_name: str = Field(default="conversations", exclude=True)
    conversation_id: str
    awb: Optional[str] = None
    ndr_event_id: Optional[str] = None
    brand_id: Optional[str] = None
    language: Optional[str] = Field(
        default=None,
        description="Observed languages in sample_conversations.jsonl: en, hi, hinglish, ta.",
    )
    status: str = "open"
    human_takeover: bool = False
    needs_human: bool = False
    contact_change: bool = False
    opted_out: bool = False
    metadata: Dict[str, Any] = Field(default_factory=dict)


class AgentStateDocument(MongoDocument):
    """LangGraph workflow state snapshot."""

    collection_name: str = Field(default="agent_states", exclude=True)
    conversation_id: str
    thread_id: Optional[str] = None
    state_snapshot: Dict[str, Any] = Field(default_factory=dict)
    schema_version: str = "0.1.0-provisional"


class ReminderDocument(MongoDocument):
    """Single follow-up reminder tracking for non-responders."""

    collection_name: str = Field(default="reminders", exclude=True)
    conversation_id: str
    awb: Optional[str] = None
    status: str = "scheduled"
    attempt_number: int = Field(
        default=1,
        description="Client brief allows at most one reminder before escalating to the NDR desk.",
    )
    metadata: Dict[str, Any] = Field(default_factory=dict)


class AuditLogDocument(MongoDocument):
    """Immutable operational and compliance audit trail."""

    collection_name: str = Field(default="audit_logs", exclude=True)
    actor: Optional[str] = None
    action: Optional[str] = None
    entity_type: Optional[str] = None
    entity_id: Optional[str] = None
    details: Dict[str, Any] = Field(default_factory=dict)


class EvalResultDocument(MongoDocument):
    """Per-sample evaluation outcome for the 300-conversation benchmark."""

    collection_name: str = Field(default="eval_results", exclude=True)
    run_id: Optional[str] = None
    sample_id: Optional[str] = None
    predicted_outcome: Optional[str] = None
    expected_outcome: Optional[str] = None
    passed: Optional[bool] = None
    metrics: Dict[str, Any] = Field(default_factory=dict)
