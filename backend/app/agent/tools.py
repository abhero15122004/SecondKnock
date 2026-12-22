"""Validated backend tool specifications placeholder for the NDR rescue agent.

Status: FOUNDATION ONLY.
Do NOT implement TMS mutations, delivery rescheduling, address correction,
prepaid conversion, or opt-out calls until the TMS API contract is verified.
"""

from typing import Any, Callable, List


def get_registered_tools() -> List[Callable[..., Any]]:
    """Return the list of agent tools available to the LangGraph workflow.

    Currently returns an empty list because tool execution is out of scope for
    initial project setup.
    """
    return []
