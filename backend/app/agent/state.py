"""Typed state schema placeholder for the LangGraph NDR rescue workflow.

Status: FOUNDATION ONLY.
Extend on Day 2/3 once exact conversation turns, tool outputs, PII redaction
boundaries, and human-takeover transitions are designed.
"""

from typing import Any, Dict, List, Literal, Optional, TypedDict


SupportedLanguage = Literal["en", "hi", "hinglish", "ta", "unknown"]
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


class AgentState(TypedDict, total=False):
    """Shared graph state passed between LangGraph nodes."""

    conversation_id: str
    awb: str
    language: SupportedLanguage
    messages: List[AgentMessage]
    status: ResolutionStatus
    requires_human_takeover: bool
    opted_out: bool
    proposed_action: Optional[Dict[str, Any]]
    last_error: Optional[str]
