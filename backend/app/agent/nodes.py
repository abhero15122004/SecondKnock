"""LangGraph node function placeholders for the NDR rescue workflow.

Status: FOUNDATION ONLY.
No intent classification, LLM invocations, customer messaging, or TMS actions
are performed here yet.
"""

from app.agent.state import AgentState


async def placeholder_entry_node(state: AgentState) -> AgentState:
    """No-op entry node demonstrating typed state flow for future graph wiring."""
    return state
