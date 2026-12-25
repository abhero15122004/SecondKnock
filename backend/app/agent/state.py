"""Typed state shared between LangGraph nodes in the NDR rescue workflow."""

from typing import Literal, NotRequired, TypedDict

from app.agent.schemas import (
    BrandConfig,
    ExtractedEntities,
    Intent,
    Language,
    Outcome,
    ProposedAction,
    ValidationResult,
)


ResolutionStatus = Literal[
    "pending",
    "in_progress",
    "resolved",
    "escalated",
    "opted_out",
]


class AgentMessage(TypedDict):
    """Minimal message structure for agent state transitions."""

    role: Literal["customer", "assistant", "operator", "system"]
    content: str
    timestamp: NotRequired[str]  # ISO 8601; naive values are IST
    language: NotRequired[Language]  # set when the customer chose it; never overridden
    id: NotRequired[str]  # set when the message is already in the messages collection


class AgentState(TypedDict, total=False):
    """Shared graph state; nodes return partial updates."""

    conversation_id: str
    awb: str
    brand_config: BrandConfig
    known_city: str | None  # from the shipment, so the customer is not asked for it
    known_pincode: str | None
    messages: list[AgentMessage]
    language: Language | None
    intent: Intent | None
    entities: ExtractedEntities
    missing_fields: list[str]
    proposed_action: ProposedAction | None
    pending_action: ProposedAction | None  # read back to the customer, not sent to the TMS yet
    awaiting_confirmation: bool  # the last reply asked the customer to confirm `pending_action`
    validation_result: ValidationResult | None
    outcome: Outcome | None
    status: ResolutionStatus
    human_takeover: bool
    contact_change: bool  # they gave or asked for another phone number, which a person has to update
    opted_out: bool
    last_error: str | None
