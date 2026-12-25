"""Endpoints for automated grading, open without the app key while ENABLE_EVAL_HOOKS is true.

A caller proves access to a shipment with its own TMS key. The key is kept only in this
process's memory: never stored in MongoDB and never logged. Sessions end with the process.
"""

import hashlib
import hmac
import secrets
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, SecretStr, StringConstraints
from pymongo.errors import PyMongoError

from app.api.dependencies import Database
from app.api.routes.chat import get_tms_client
from app.core.config import Settings, get_settings
from app.core.exceptions import AppError, DatabaseUnavailableError, ResourceNotFoundError
from app.integrations.tms.client import TMSClient, TMSNotFoundError
from app.services import chat
from app.services.operations import read_tms_fields, save_event, save_shipment

MAX_SESSIONS = 2000


def require_eval_hooks(settings: Annotated[Settings, Depends(get_settings)]) -> None:
    if not settings.enable_eval_hooks:
        raise AppError("Not found.", status_code=404, error_code="not_found")


router = APIRouter(prefix="/eval", tags=["Evaluation"], dependencies=[Depends(require_eval_hooks)])


class StartRequest(BaseModel):
    awb: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9_-]{1,64}$")]
    tms_api_key: Annotated[SecretStr, Field(min_length=1)]


class MessageRequest(BaseModel):
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


class TextMessage(BaseModel):
    text: str


class Messages(BaseModel):
    messages: list[TextMessage]


class Started(Messages):
    conversation_id: str


@dataclass(frozen=True)
class EvalSession:
    awb: str
    tms_api_key: str = field(repr=False)


_sessions: OrderedDict[str, EvalSession] = OrderedDict()
_tag_secret = secrets.token_bytes(32)


def _account_tag(tms_api_key: str) -> str:
    """Tell TMS accounts apart in stored operations. The secret is random, so it reveals nothing."""
    return "eval-" + hmac.new(_tag_secret, tms_api_key.encode(), hashlib.sha256).hexdigest()[:16]


def _find_events(body: Any, awb: str) -> list[dict[str, Any]]:
    """Return the AWB's events from a list or from any list field of the response."""
    lists = [body] if isinstance(body, list) else [v for v in body.values() if isinstance(v, list)]
    return [e for items in lists for e in items if isinstance(e, dict) and str(e.get("awb")) == awb]


async def _import_shipment(database: Database, tms_client: TMSClient, awb: str, api_key: str) -> bool:
    """Copy the shipment and its open NDR from the TMS. Returns True if it is opted out there. TMS errors go back to the caller."""
    body = await tms_client.get_shipment(awb, api_key=api_key)
    nested = body.get("shipment") or body.get("data")
    shipment = nested if isinstance(nested, dict) else body
    try:
        events = _find_events(await tms_client.fetch_ndr_events(awb=awb, api_key=api_key), awb)
    except TMSNotFoundError:
        events = []
    if events:
        event = next((e for e in events if str(e.get("status")).lower() == "open"), events[0])
        await save_event(database, event, closed=str(event.get("status")).lower() == "closed")
    else:
        event = {}
    # The event wins; the shipment fills in what it does not have.
    await save_shipment(
        database, awb, {**read_tms_fields(shipment), **read_tms_fields(event)}, reopen=True
    )
    return shipment.get("opted_out") is True


@router.post("/conversations", summary="Start a graded conversation")
async def start_conversation(
    body: StartRequest, database: Database, tms_client: Annotated[TMSClient, Depends(get_tms_client)]
) -> Started:
    """Open a new conversation for the AWB and return the agent's first message."""
    api_key = body.tms_api_key.get_secret_value().strip()
    # Always new, so an earlier run cannot affect this one. Random, so it cannot be guessed.
    conversation_id = f"eval-{body.awb}-{secrets.token_hex(8)}"
    try:
        opted_out = await _import_shipment(database, tms_client, body.awb, api_key)
        await chat.ensure_conversation(database, body.awb, conversation_id, isolated=True)
        if opted_out:  # the TMS decides, not what an earlier run left in our database
            await database["conversations"].update_one(
                {"conversation_id": conversation_id}, {"$set": {"opted_out": True, "status": "opted_out"}}
            )
        started = await chat.start_outreach(
            database, tms_client, body.awb, api_key=api_key, conversation_id=conversation_id
        )
        opening = await database["messages"].find_one({"conversation_id": conversation_id}) if started else None
    except PyMongoError as exc:
        raise DatabaseUnavailableError(f"Failed to start conversation: {type(exc).__name__}") from exc

    _sessions[conversation_id] = EvalSession(body.awb, api_key)
    while len(_sessions) > MAX_SESSIONS:
        _sessions.popitem(last=False)
    return Started(
        conversation_id=conversation_id,
        messages=[TextMessage(text=opening["content"])] if opening else [],
    )


@router.post("/conversations/{conversation_id}/messages", summary="Send a customer message and wait")
async def send_message(
    conversation_id: str,
    body: MessageRequest,
    database: Database,
    tms_client: Annotated[TMSClient, Depends(get_tms_client)],
) -> Messages:
    """Run the whole turn, TMS write included, and return the agent's reply."""
    session = _sessions.get(conversation_id)
    if session is None:
        raise ResourceNotFoundError("Conversation", conversation_id)
    try:
        await chat.accept_customer_message(database, session.awb, body.text, conversation_id=conversation_id)
        result = await chat.run_agent_turn(
            database,
            tms_client,
            session.awb,
            api_key=session.tms_api_key,
            conversation_id=conversation_id,
            tenant_id=_account_tag(session.tms_api_key),
            remind=False,  # no customer is waiting, and an unreachable Redis would delay the answer
        )
    except PyMongoError as exc:
        raise DatabaseUnavailableError(f"Failed to run turn: {type(exc).__name__}") from exc
    except Exception as exc:
        # Type only, because the message could hold customer text.
        raise AppError(
            f"The agent could not answer ({type(exc).__name__}).", status_code=503, error_code="agent_error"
        ) from None
    last = result["messages"][-1] if result else None
    replied = last is not None and last["role"] == "assistant"
    return Messages(messages=[TextMessage(text=last["content"])] if replied else [])
