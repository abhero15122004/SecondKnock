"""Customer chat endpoints. Agent turns run in the background, so clients poll the history."""

from datetime import datetime
from functools import lru_cache
from typing import Annotated, Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Path, status
from pydantic import BaseModel, Field, StringConstraints
from pymongo.errors import PyMongoError

from app.agent.schemas import Language
from app.api.dependencies import Database, Scope, get_scoped_shipment
from app.core.config import get_settings
from app.core.exceptions import DatabaseUnavailableError
from app.integrations.tms.client import TMSClient
from app.services.chat import (
    accept_customer_message,
    get_history,
    run_agent_turn_in_background,
    schedule_outreach_reminder,
    start_outreach,
)

router = APIRouter(prefix="/chat", tags=["Chat"])

TurnStatus = Literal["processing", "idle", "human_takeover", "opted_out"]
Awb = Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]{1,64}$")]


class CustomerMessage(BaseModel):
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
    language: Language | None = Field(default=None, description="Chosen by the customer. Omit to detect it.")
    timestamp: datetime | None = Field(default=None, description="When it was sent. No offset means IST.")


class MessageAccepted(BaseModel):
    message_id: str
    status: TurnStatus


class ChatMessage(BaseModel):
    message_id: str
    role: Literal["customer", "agent", "human_operator"]
    content: str
    language: str | None
    timestamp: datetime


class Extracted(BaseModel):
    intent: str | None
    entities: dict[str, Any] | None
    outcome: dict[str, Any] | None


class ChatHistory(BaseModel):
    awb: str
    conversation_id: str | None
    turn_status: TurnStatus
    turn_error: str | None = Field(description="Error type if the last turn failed and got no reply.")
    messages: list[ChatMessage]
    extracted: Extracted


@lru_cache(maxsize=1)
def get_tms_client() -> TMSClient:
    return TMSClient.from_settings(get_settings())


@router.post(
    "/{awb}/message", status_code=status.HTTP_202_ACCEPTED, summary="Send a customer message"
)
async def post_message(
    awb: Awb,
    message: CustomerMessage,
    background: BackgroundTasks,
    database: Database,
    scope: Scope,
    tms_client: Annotated[TMSClient, Depends(get_tms_client)],
) -> MessageAccepted:
    """Store the message and answer it in the background. During takeover the agent stays silent."""
    try:
        if scope.query:  # an unseen AWB has no brand yet, so only unscoped callers can start one
            await get_scoped_shipment(database, awb, scope)
        message_id, turn = await accept_customer_message(
            database, awb, message.content, language=message.language, timestamp=message.timestamp
        )
    except PyMongoError as exc:
        raise DatabaseUnavailableError(f"Failed to save message: {type(exc).__name__}") from exc
    background.add_task(run_agent_turn_in_background, database, tms_client, awb)
    return MessageAccepted(message_id=message_id, status=turn)


@router.post("/{awb}/start", summary="Send the opening message of an empty chat")
async def start_chat(
    awb: Awb,
    background: BackgroundTasks,
    database: Database,
    scope: Scope,
    tms_client: Annotated[TMSClient, Depends(get_tms_client)],
) -> ChatHistory:
    """Return the chat, after writing the first message if it was empty. Safe to repeat."""
    try:
        if scope.query:
            await get_scoped_shipment(database, awb, scope)
        if await start_outreach(database, tms_client, awb, tell_handled=True):
            # In the background, because an unreachable Redis can take a while to fail.
            background.add_task(schedule_outreach_reminder, database, awb)
        return ChatHistory.model_validate(await get_history(database, awb))
    except PyMongoError as exc:
        raise DatabaseUnavailableError(f"Failed to start chat: {type(exc).__name__}") from exc


@router.get("/{awb}/history", summary="Get the chat, turn status and extracted details")
async def read_history(awb: Awb, database: Database, scope: Scope) -> ChatHistory:
    try:
        if scope.query:
            await get_scoped_shipment(database, awb, scope)
        return ChatHistory.model_validate(await get_history(database, awb))
    except PyMongoError as exc:
        raise DatabaseUnavailableError(f"Failed to fetch chat: {type(exc).__name__}") from exc
