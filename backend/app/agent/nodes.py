"""LangGraph nodes for the NDR rescue workflow. TMS writes happen only through `execute`."""

import inspect
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from langgraph.graph import END
from pydantic import BaseModel, TypeAdapter

from app.agent.prompts import (
    FALLBACK_REPLIES,
    OPT_OUT_REPLIES,
    UNCONFIRMED_REPLIES,
    build_reply_prompt,
    build_system_prompt,
)
from app.agent.safety import (
    _HOUSE_RE,
    _STREET_RE,
    IST,
    detect_stop_intent,
    guard_outbound_reply,
    mask_pii,
    validate_reattempt_date,
)
from app.agent.schemas import (
    ActionType,
    ExtractedEntities,
    Intent,
    Language,
    Outcome,
    ProposedAction,
    ValidationResult,
)
from app.agent.state import AgentMessage, AgentState
from app.core.config import get_settings

if TYPE_CHECKING:
    from app.services.resolution import ResolutionResult

logger = logging.getLogger(__name__)

ChatMessages = list[tuple[str, str]]
# llm(messages, schema) returns a schema instance, or reply text when schema is None. Sync or async.
LLMCallable = Callable[[ChatMessages, type[BaseModel] | None], Any]
LoadFn = Callable[[str], Awaitable[dict[str, Any] | None]]
SaveFn = Callable[[str, dict[str, Any]], Awaitable[None]]
# execute(awb, conversation_id, proposed) runs the action in the TMS.
ExecuteFn = Callable[[str, str, ProposedAction], Awaitable["ResolutionResult"]]

STATE_ADAPTER = TypeAdapter(AgentState)
HISTORY_LIMIT = 6

INTENT_ACTIONS: dict[Intent, ActionType] = {
    Intent.RESCHEDULE: ActionType.REATTEMPT,
    Intent.ADDRESS_CORRECTION: ActionType.ADDRESS_UPDATE,
    Intent.LANDMARK: ActionType.ADDRESS_UPDATE,
    Intent.PREPAID: ActionType.PREPAID,
    Intent.REFUSAL: ActionType.RTO,
    Intent.NOT_ORDERED: ActionType.RTO,
    Intent.STATUS_ENQUIRY: ActionType.REDIRECT,
    Intent.OPT_OUT: ActionType.OPT_OUT,
    Intent.ABUSE: ActionType.CLOSE_POLITELY,
    Intent.OTHER: ActionType.REDIRECT,
}
REQUIRED_FIELDS: dict[Intent, tuple[str, ...]] = {
    Intent.RESCHEDULE: ("date", "slot"),
    Intent.ADDRESS_CORRECTION: ("address_line1", "city", "pincode"),
    # The TMS replaces the whole address, so a landmark alone cannot be sent.
    Intent.LANDMARK: ("landmark", "address_line1", "city", "pincode"),
}
# Pseudo-field: the customer must say yes before a parcel is returned.
RETURN_CONFIRMATION = "return_confirmation"
MOCK_DETAIL = "mock"
# Actions that change the shipment, so the brand must allow them.
BRAND_GATED_ACTIONS = frozenset(
    {ActionType.REATTEMPT, ActionType.ADDRESS_UPDATE, ActionType.PREPAID, ActionType.RTO}
)

_RELATIVE_DAY_RE = re.compile(
    r"(?P<d2>day after tomorrow|\bparso\w*|(?<![\u0900-\u097f])परसों|நாளை\s*மறுநாள்|நாளன்னைக்கு)"
    r"|(?P<d1>\btomorrow\b|\bkal\b|\bna+lai?(?:kku)?\b|(?<![\u0900-\u097f])कल(?![\u0900-\u097f])|நாளை)"
    r"|(?P<d0>\btoday\b|\ba+j\b|\binnaikku\b|\bindru\b|(?<![\u0900-\u097f])आज(?![\u0900-\u097f])|இன்று|இன்னைக்கு)",
    re.IGNORECASE,
)
_WEEKDAY_RES = [
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\bmonday\b|\bsomva+r\b|सोमवार|திங்கள்|திங்கட்",
        r"\btuesday\b|\bmangalva+r\b|मंगलवार|செவ்வாய்",
        r"\bwednesday\b|\bbudhva+r\b|बुधवार|புதன்",
        r"\bthursday\b|\bguruva+r\b|गुरुवार|வியாழ",
        r"\bfriday\b|\bshukrava+r\b|शुक्रवार|வெள்ளி",
        r"\bsaturday\b|\bshaniva+r\b|शनिवार|சனி",
        r"\bsunday\b|\braviva+r\b|\bitva+r\b|रविवार|इतवार|ஞாயிறு|ஞாயிற்று",
    )
]
_YES_RE = re.compile(
    r"\W*(?:(?:yes|yep|yeah|ya|ok|okay|sure|confirm\w*|haa?n?|ji|theek|thik|aama?m?|sari)\b"
    r"|हाँ|हां|जी|ठीक|कन्फर्म|ஆம்|ஆமா|சரி)",
    re.IGNORECASE,
)
# "ok, but don't return it": ask again instead of reading the "ok" as a yes.
_NEGATED_RE = re.compile(r"\b(?:don['’]?t|not|no|mat)\b|मत|வேண்டாம்", re.IGNORECASE)
_NO_RE = re.compile(r"\W*(?:(?:no|nope|nahi|nahin|mat|illai|venda+m?)\b|नहीं|मत|இல்லை|வேண்டாம்)", re.IGNORECASE)
_ADDRESS_TOKEN_RE = re.compile(r"\[ADDRESS_\d+\]")


class Extraction(BaseModel):
    """Structured LLM output for one customer turn."""

    language: Language
    intent: Intent
    entities: ExtractedEntities


class LLMConfigError(RuntimeError):
    """OpenAI settings are missing. Raised, not hidden behind a fallback reply."""


# --- LLM ---------------------------------------------------------------------


@lru_cache(maxsize=1)
def _chat_model() -> Any:
    settings = get_settings()
    if not settings.openai_api_key or not settings.openai_model:
        raise LLMConfigError("Set OPENAI_API_KEY and OPENAI_MODEL")
    from langchain_openai import ChatOpenAI  # imported late so tests need no OpenAI setup

    return ChatOpenAI(
        model=settings.openai_model, api_key=settings.openai_api_key, temperature=0, timeout=20
    )


async def openai_llm(messages: ChatMessages, schema: type[BaseModel] | None = None) -> Any:
    model = _chat_model()
    if schema:
        return await model.with_structured_output(schema).ainvoke(messages)
    return (await model.ainvoke(messages)).content


async def _call_llm(llm: LLMCallable, messages: ChatMessages, schema: type[BaseModel] | None) -> Any:
    result = llm(messages, schema)
    return await result if inspect.isawaitable(result) else result


# --- Pure helpers ------------------------------------------------------------


def _new_customer_messages(state: AgentState) -> list[AgentMessage]:
    """Customer messages received since the last reply."""
    pending: list[AgentMessage] = []
    for message in reversed(state.get("messages", [])):
        if message["role"] != "customer":
            break
        pending.insert(0, message)
    return pending


def _customer_text(state: AgentState) -> str:
    return "\n".join(m["content"] for m in _new_customer_messages(state))


def parse_timestamp(raw: str | None) -> datetime:
    """Parse an ISO 8601 message time as IST, or return now when there is none."""
    if not raw:
        return datetime.now(IST)
    parsed = datetime.fromisoformat(raw)
    return parsed.astimezone(IST) if parsed.tzinfo else parsed.replace(tzinfo=IST)


def _chosen_language(state: AgentState) -> Language | None:
    """Return the language the customer picked for the latest message that has one."""
    chosen = [m["language"] for m in _new_customer_messages(state) if m.get("language")]
    return Language(chosen[-1]) if chosen else None


def _message_time(state: AgentState) -> datetime:
    """IST time of the latest customer message, or now if it has no timestamp."""
    messages = _new_customer_messages(state)
    return parse_timestamp(messages[-1].get("timestamp") if messages else None)


def _tokenize_addresses(text: str) -> tuple[str, dict[str, str]]:
    """Swap address text for numbered tokens that only Python can turn back."""
    originals: dict[str, str] = {}

    def swap(match: re.Match[str]) -> str:
        token = f"[ADDRESS_{len(originals) + 1}]"
        originals[token] = match.group()
        return token

    return _STREET_RE.sub(swap, _HOUSE_RE.sub(swap, text)), originals


def _restore_addresses(value: str | None, originals: dict[str, str]) -> str | None:
    if not value:
        return None
    restored = _ADDRESS_TOKEN_RE.sub(lambda m: originals.get(m.group(), m.group()), value)
    return None if _ADDRESS_TOKEN_RE.search(restored) or "[REDACTED" in restored else restored


def _script_language(text: str) -> Language | None:
    if re.search(r"[\u0b80-\u0bff]", text):
        return Language.TA
    return Language.HI if re.search(r"[\u0900-\u097f]", text) else None


def _resolve_language(text: str, detected: Language, previous: Language | None) -> Language:
    """Let the script decide; keep the previous language for replies such as '25' or an emoji."""
    if script := _script_language(text):
        return script
    if previous and not re.search(r"[A-Za-z]", text):
        return previous
    return Language.HINGLISH if detected is Language.HI else detected


def resolve_date(text: str, entities: ExtractedEntities, now: datetime) -> str | None:
    """Turn the requested day into YYYY-MM-DD.

    The LLM only decides whether a day was requested ("kal" can also mean yesterday).
    A single unambiguous day word in the text overrides the LLM's arithmetic.
    """
    offset = entities.day_offset
    if offset is None and entities.date is None:
        return None
    relative = {int(m.lastgroup[1]) for m in _RELATIVE_DAY_RE.finditer(text) if m.lastgroup}
    weekdays = [day for day, pattern in enumerate(_WEEKDAY_RES) if pattern.search(text)]
    if len(relative) == 1:
        offset = relative.pop()
    elif not relative and len(weekdays) == 1:
        offset = (weekdays[0] - now.weekday()) % 7 or 7
    if offset is None:
        return entities.date
    return (now + timedelta(days=offset)).date().isoformat() if 0 <= offset <= 365 else None


def _clean_entities(
    entities: ExtractedEntities, text: str, originals: dict[str, str], now: datetime
) -> dict[str, Any]:
    """Return only the usable fields stated in this turn."""
    pincode = re.sub(r"\D", "", entities.pincode or "")
    found = {
        "date": resolve_date(text, entities, now),
        "slot": entities.slot,
        "address_line1": _restore_addresses(entities.address_line1, originals),
        "landmark": _restore_addresses(entities.landmark, originals),
        "city": _restore_addresses(entities.city, originals),
        "pincode": pincode if re.fullmatch(r"[1-9][0-9]{5}", pincode) else None,
    }
    return {field: value for field, value in found.items() if value}


def _reply_language(state: AgentState) -> Language:
    language = state.get("language") or _script_language(_customer_text(state)) or Language.EN
    supported = state["brand_config"].languages
    return language if not supported or language in supported else supported[0]


def _reply_task(state: AgentState) -> str:
    entities = state["entities"]
    validation = state.get("validation_result")
    errors = ", ".join(validation.errors) if validation else ""
    if state.get("missing_fields") == [RETURN_CONFIRMATION]:
        return "Ask the customer to reply YES to confirm returning this parcel to the seller."
    if missing := state.get("missing_fields"):
        known = [name for name, value in entities.model_dump().items() if value and name not in missing]
        return (
            f"Ask only for: {', '.join(missing)}. Problem: {errors}. "
            f"Already known, do not ask: {', '.join(known) or 'none'}. "
            "Dates must be within 3 days from today and not a Sunday."
        )
    outcome = state["outcome"]
    if outcome is None:
        return "Offer help with the delivery."
    done = "noted" if outcome.detail == MOCK_DETAIL else "confirmed"
    if outcome.action is ActionType.REATTEMPT:
        slot = f", {entities.slot.value}" if entities.slot else ""
        return f"Say the reattempt request for {entities.date}{slot} is {done}."
    return {
        ActionType.ADDRESS_UPDATE: f"Say the address update is {done}.",
        ActionType.PREPAID: f"Say the switch to online payment is {done}.",
        ActionType.RTO: f"Say the return of the parcel to the seller is {done}.",
        ActionType.CLOSE_POLITELY: "Close the conversation calmly and politely.",
        ActionType.NO_PROMISE: "Say you cannot help with payment or offer requests; point to brand support.",
    }.get(
        outcome.action,
        "Say this request is not available here and point to brand support."
        if errors
        else "Say you can help reschedule or fix the address; point to brand support for the rest.",
    )


# --- Nodes -------------------------------------------------------------------


async def load_state(state: AgentState, load: LoadFn | None = None) -> AgentState:
    """Merge the saved snapshot with new input and reset per-turn fields.

    With `load`, pass only new messages: they are appended to the saved history.
    """
    saved = (await load(state["conversation_id"]) if load else None) or {}
    merged: dict[str, Any] = {
        "language": None, "intent": None, "entities": {}, "missing_fields": [], "outcome": None,
        "status": "pending", "human_takeover": False, "opted_out": False,
    }
    merged |= {**saved, **state}
    merged["messages"] = [*saved.get("messages", []), *state.get("messages", [])]
    # A stale caller must not undo an opt-out or a takeover that is already saved.
    for flag in ("opted_out", "human_takeover"):
        merged[flag] = bool(saved.get(flag) or state.get(flag))
    merged |= {"proposed_action": None, "validation_result": None, "last_error": None}
    if not merged.get("brand_config"):
        raise ValueError("brand_config is required")
    return STATE_ADAPTER.validate_python(merged)


def _opt_out_update(state: AgentState) -> AgentState:
    """Record the opt-out, with one last message to confirm it."""
    language = _chosen_language(state) or _reply_language(state)
    confirmation: AgentMessage = {"role": "assistant", "content": OPT_OUT_REPLIES[language]}
    return {
        "messages": [*state["messages"], confirmation],
        "intent": Intent.OPT_OUT,
        "opted_out": True,
        "status": "opted_out",
        "missing_fields": [],
        "outcome": Outcome(action=ActionType.OPT_OUT, success=True),
    }


def pre_safety_stop(state: AgentState) -> AgentState:
    """Honour opt-out before any LLM call, even during human takeover."""
    if state["opted_out"]:
        return {}  # confirmed before, so nothing more is sent
    if any(detect_stop_intent(m["content"]) for m in _new_customer_messages(state)):
        return _opt_out_update(state)
    return {}


def route_after_safety(state: AgentState) -> str:
    silent = state["opted_out"] or state["human_takeover"] or not _new_customer_messages(state)
    return "persist_state" if silent else "llm_extract"


async def llm_extract(state: AgentState, llm: LLMCallable = openai_llm) -> AgentState:
    """Extract intent and entities from masked text, then merge into known entities."""
    text, now = _customer_text(state), _message_time(state)
    tokenized, originals = _tokenize_addresses(text)
    previous_intent = state.get("intent")
    pending = previous_intent if state.get("missing_fields") else None

    history = state["messages"][: -len(_new_customer_messages(state))]
    messages: ChatMessages = [("system", build_system_prompt(f"{now:%A %Y-%m-%d %H:%M}", pending))]
    if history and history[-1]["role"] == "assistant":
        messages.append(("ai", mask_pii(history[-1]["content"])))
    messages.append(("human", mask_pii(tokenized)))

    try:
        result: Extraction = await _call_llm(llm, messages, Extraction)
        intent, language, entities = result.intent, result.language, result.entities
    except LLMConfigError:
        raise
    except Exception as exc:  # provider errors, refusals and invalid output all get a safe reply
        # Type only: provider and validation messages can contain customer text.
        logger.warning("llm_extract failed: %s", type(exc).__name__)
        return {
            "last_error": f"llm_extract:{type(exc).__name__}",
            "outcome": None,
            "language": _chosen_language(state) or state.get("language"),
        }

    declined_return = state.get("missing_fields") == [RETURN_CONFIRMATION] and _NO_RE.match(text)
    if pending and intent in (Intent.OTHER, Intent.LANDMARK) and not declined_return:
        intent = pending
    found = _clean_entities(entities, text, originals, now)
    merged = state["entities"].model_copy(update=found)

    # "Change it again" after a completed action needs new details, not a repeat of the old ones.
    done = state.get("outcome")
    if done and done.action is INTENT_ACTIONS[intent] and not found:
        merged = merged.model_copy(update=dict.fromkeys(REQUIRED_FIELDS.get(intent, ())))

    return {
        "intent": intent,
        "language": _chosen_language(state) or _resolve_language(text, language, state.get("language")),
        "entities": merged,
        "outcome": None,
        "status": "in_progress",
    }


def _shipment_city(state: AgentState, pincode: str | None) -> str | None:
    """Return the shipment's city, unless the new pincode belongs to another postal district."""
    known = state.get("known_pincode")
    if pincode and known and pincode[:3] != known[:3]:
        return None
    return state.get("known_city")


def policy_check(state: AgentState) -> AgentState:
    """Map the intent to an action and validate it with deterministic rules."""
    intent, entities = state.get("intent"), state["entities"]
    if state.get("last_error") or intent is None:
        return {}

    action = INTENT_ACTIONS[intent]
    if action is ActionType.REDIRECT and not guard_outbound_reply(_customer_text(state))[0]:
        action = ActionType.NO_PROMISE

    if action in BRAND_GATED_ACTIONS and action not in state["brand_config"].allowed_actions:
        error = f"action_not_allowed:{action.value}"
        return {
            "proposed_action": ProposedAction(action=ActionType.REDIRECT, reason=error),
            "validation_result": ValidationResult(is_valid=False, errors=[error]),
            "missing_fields": [],
        }

    if action is ActionType.RTO:
        asked = state.get("missing_fields") == [RETURN_CONFIRMATION]
        text = _customer_text(state)
        confirmed = asked and _YES_RE.match(text) and not _NEGATED_RE.search(text)
        return {
            "proposed_action": ProposedAction(action=action, reason=intent.value),
            "validation_result": ValidationResult(
                is_valid=bool(confirmed), errors=[] if confirmed else [f"missing_{RETURN_CONFIRMATION}"]
            ),
            "missing_fields": [] if confirmed else [RETURN_CONFIRMATION],
        }

    missing = [field for field in REQUIRED_FIELDS.get(intent, ()) if not getattr(entities, field)]
    if "city" in missing and (city := _shipment_city(state, entities.pincode)):
        missing.remove("city")
        if entities.pincode:  # filled in only now, because a later pincode can change the city
            entities = entities.model_copy(update={"city": city})
    errors = [f"missing_{field}" for field in missing]
    if action is ActionType.REATTEMPT and entities.date:
        date_errors = validate_reattempt_date(entities.date, _message_time(state)).errors
        if date_errors:
            errors = [*date_errors, *errors]
            missing = ["date", *missing]
            entities = entities.model_copy(update={"date": None})
    return {
        "entities": entities,
        "proposed_action": ProposedAction(action=action, entities=entities, reason=intent.value),
        "validation_result": ValidationResult(is_valid=not errors, errors=errors),
        "missing_fields": missing,
    }


def route_after_policy(state: AgentState) -> str:
    return "clarify_missing" if state.get("missing_fields") else "tool_call"


def clarify_missing(state: AgentState) -> AgentState:
    """Hold the action until the customer gives the missing fields."""
    return {"status": "in_progress", "outcome": None}


async def tool_call(state: AgentState, execute: ExecuteFn | None = None) -> AgentState:
    """Run the action in the TMS. Without `execute`, only record it (mock)."""
    proposed = state.get("proposed_action")
    if proposed is None:
        return {"outcome": None}
    if proposed.action is ActionType.OPT_OUT:
        return _opt_out_update(state)
    if proposed.action not in BRAND_GATED_ACTIONS:
        closed = proposed.action is ActionType.CLOSE_POLITELY
        return {
            "outcome": Outcome(action=proposed.action, success=True),
            "status": "resolved" if closed else "in_progress",
        }
    if execute is None:
        logger.info("mock action %s for %s", proposed.action.value, state["conversation_id"])
        return {
            "outcome": Outcome(action=proposed.action, success=True, detail=MOCK_DETAIL),
            "status": "resolved",
        }

    try:
        result = await execute(state["awb"], state["conversation_id"], proposed)
        confirmed, error = result.confirmed, result.error
    except Exception as exc:  # e.g. MongoDB is down: the action cannot be called done
        logger.warning("tool_call failed: %s", type(exc).__name__)
        confirmed, error = False, type(exc).__name__
    if confirmed:
        return {
            "outcome": Outcome(action=proposed.action, success=True, detail="confirmed"),
            "status": "resolved",
        }
    if error == "pincode_unserviceable":  # the customer can fix this one
        return {
            # The city goes too if it came from the shipment: the next pincode may be elsewhere.
            "entities": state["entities"].model_copy(
                update={"pincode": None}
                | ({"city": None} if state["entities"].city == state.get("known_city") else {})
            ),
            "validation_result": ValidationResult(is_valid=False, errors=[error]),
            "missing_fields": ["pincode"],
            "outcome": None,
        }
    return {
        "outcome": Outcome(action=proposed.action, success=False, detail=error or "unconfirmed"),
        "status": "escalated",
        "human_takeover": True,
        "last_error": f"tool_call:{error or 'unconfirmed'}",
    }


def _is_sendable(reply: Any, language: Language) -> bool:
    if not isinstance(reply, str) or not reply.strip() or "[REDACTED" in reply or "[ADDRESS" in reply:
        return False
    expected = language if language in (Language.HI, Language.TA) else None
    return _script_language(reply) is expected and guard_outbound_reply(reply)[0]


async def reply_generator(state: AgentState, llm: LLMCallable = openai_llm) -> AgentState:
    """Write a guarded reply in the customer's language. An opt-out already has its last message."""
    if state["opted_out"]:
        return {}
    language, error = _reply_language(state), state.get("last_error")
    outcome = state.get("outcome")
    if outcome and not outcome.success:
        content = UNCONFIRMED_REPLIES[language]
        return {"messages": [*state["messages"], {"role": "assistant", "content": content}]}
    reply: Any = None
    if not error:
        prompt = build_reply_prompt(state["brand_config"], language, _reply_task(state))
        history: ChatMessages = [
            ("human" if m["role"] == "customer" else "ai", mask_pii(m["content"]))
            for m in state["messages"][-HISTORY_LIMIT:]
            if m["role"] != "system"
        ]
        try:
            reply = await _call_llm(llm, [("system", prompt), *history], None)
        except LLMConfigError:
            raise
        except Exception as exc:
            logger.warning("reply_generator failed: %s", type(exc).__name__)
            error = f"reply_generator:{type(exc).__name__}"
    content = reply.strip() if _is_sendable(reply, language) else FALLBACK_REPLIES[language]
    return {
        "messages": [*state["messages"], {"role": "assistant", "content": content}],
        "last_error": error,
    }


async def persist_state(state: AgentState, save: SaveFn | None = None) -> AgentState:
    """Save a JSON-safe snapshot. Without `save`, the caller keeps the returned state."""
    if save:
        await save(state["conversation_id"], STATE_ADAPTER.dump_python(state, mode="json"))
    return {}


def route_after_persist(state: AgentState) -> str:
    return "sync_opt_out" if state["opted_out"] else END


async def sync_opt_out(state: AgentState, execute: ExecuteFn | None = None) -> AgentState:
    """Tell the TMS about an opt-out, after it is saved here so a TMS failure cannot lose it.

    Runs again on later messages: a success is served from cache, a failure is retried.
    """
    if execute:
        try:
            proposed = ProposedAction(action=ActionType.OPT_OUT)
            await execute(state["awb"], state["conversation_id"], proposed)
        except Exception as exc:
            logger.warning("sync_opt_out failed: %s", type(exc).__name__)
    return {}
