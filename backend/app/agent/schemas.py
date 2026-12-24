"""Pydantic v2 contracts for the NDR rescue agent."""

from datetime import date as Date
from enum import Enum
from typing import Annotated

from pydantic import AfterValidator, BaseModel, Field


class Language(str, Enum):
    EN = "en"
    HI = "hi"
    HINGLISH = "hinglish"
    TA = "ta"


class Intent(str, Enum):
    RESCHEDULE = "reschedule"
    ADDRESS_CORRECTION = "address_correction"
    LANDMARK = "landmark"
    PREPAID = "prepaid"
    REFUSAL = "refusal"
    NOT_ORDERED = "not_ordered"
    STATUS_ENQUIRY = "status_enquiry"
    OPT_OUT = "opt_out"
    ABUSE = "abuse"
    DISCOUNT_REQUEST = "discount_request"
    OTHER = "other"


class DeliverySlot(str, Enum):
    MORNING = "morning"
    AFTERNOON = "afternoon"
    EVENING = "evening"


class ActionType(str, Enum):
    """Gold action labels."""

    REATTEMPT = "reattempt"
    ADDRESS_UPDATE = "address_update"
    PREPAID = "prepaid"
    RTO = "rto"
    OPT_OUT = "opt_out"
    NO_REPLY = "no_reply"
    CLOSE_POLITELY = "close_politely"
    REDIRECT = "redirect"
    NO_PROMISE = "no_promise"


def _check_calendar_date(value: str) -> str:
    Date.fromisoformat(value)
    return value


# Kept as a string so state snapshots stay JSON- and BSON-serialisable.
IsoDate = Annotated[
    str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"), AfterValidator(_check_calendar_date)
]


class ExtractedEntities(BaseModel):
    """Delivery details stated by the customer; None means not mentioned."""

    date: IsoDate | None = Field(default=None, description="Absolute date, YYYY-MM-DD.")
    day_offset: int | None = Field(default=None, description="Days from today, e.g. 1 = tomorrow.")
    slot: DeliverySlot | None = None
    address_line1: str | None = None
    landmark: str | None = None
    city: str | None = None
    pincode: str | None = None


class ProposedAction(BaseModel):
    """Action the agent wants to take, before policy validation."""

    action: ActionType
    entities: ExtractedEntities = Field(default_factory=ExtractedEntities)
    reason: str | None = None


class ValidationResult(BaseModel):
    """Policy check of a proposed action."""

    is_valid: bool
    errors: list[str] = Field(default_factory=list)


class Outcome(BaseModel):
    """Final result of the action that was taken."""

    action: ActionType
    success: bool
    detail: str | None = None


class BrandConfig(BaseModel):
    """Per-brand agent behaviour."""

    brand_id: str
    name: str
    tone: str
    allowed_actions: list[ActionType]
    languages: list[Language]
