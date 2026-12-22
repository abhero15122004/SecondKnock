"""LangGraph graph builder placeholder for Dellivery NDR Rescue.

Status: FOUNDATION ONLY.
This module defines the minimal compilation hook using LangGraph's `StateGraph`
without adding LLM calls, routing logic, or side-effecting tool nodes.
"""

from langgraph.graph import END, START, StateGraph

from app.agent.nodes import placeholder_entry_node
from app.agent.state import AgentState


def build_agent_graph() -> StateGraph:
    """Construct the uncompiled skeleton StateGraph for future Day 2/3 extension."""
    workflow = StateGraph(AgentState)
    workflow.add_node("entry", placeholder_entry_node)
    workflow.add_edge(START, "entry")
    workflow.add_edge("entry", END)
    return workflow


def compile_agent_graph():
    """Compile and return the skeleton LangGraph runnable."""
    return build_agent_graph().compile()
