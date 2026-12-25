"""Tests for the chat service and endpoints (in-memory MongoDB, mocked TMS and LLM)."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from functools import partial
from unittest.mock import AsyncMock

import httpx
import pytest

from app.agent.schemas import ActionType, Intent, ValidationResult
from app.api.dependencies import get_db
from app.api.routes.chat import get_tms_client
from app.core.exceptions import AppError, ResourceNotFoundError
from app.integrations.tms.client import (
    TMSClient,
    TMSConfigurationError,
    TMSNotFoundError,
    TMSTimeoutError,
)
from app.main import app
from app.services import chat as service
from app.services.chat import (
    accept_customer_message,
    get_history,
    load_brand_config,
    run_agent_turn,
    send_operator_message,
    turn_status,
)
from tests.test_agent_runner import RESCHEDULE, Chat, Extraction


@pytest.fixture
def chat():
    """The seeded conversation C1 for AWB A1."""
    return Chat()


@pytest.fixture
def unseen():
    """An empty database, as when a brand-new AWB writes in."""
    chat = Chat()
    chat.db.clear()
    return chat


def stages(chat) -> list[str]:
    return [entry["stage"] for entry in chat.db["shipment_timeline"].docs]


def reminders(chat) -> list[str]:
    return [reminder["status"] for reminder in chat.db["reminders"].docs]


# --- Unseen shipments --------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [TMSNotFoundError("x"), TMSConfigurationError("x"), TMSTimeoutError("x")])
async def test_unseen_awb_works_without_tms_details(unseen, error) -> None:
    unseen.tms.get_shipment.side_effect = error
    result = await unseen.confirm()
    assert result["outcome"].success
    shipment = unseen.db["shipments"].docs[0]
    assert shipment["metadata"] == {"provisional": True, "found_in_tms": False}
    assert unseen.conversation["conversation_id"] == "conv-A1"
    assert unseen.conversation["brand_id"] == "default"


@pytest.mark.asyncio
async def test_unseen_awb_copies_known_tms_fields_once(unseen) -> None:
    unseen.tms.get_shipment.return_value = {
        "shipment": {"city": "Pune", "pincode": 411001, "reason_code": "NEW_REASON", "phone": "9876543210"}
    }
    await unseen.say("hello")
    await unseen.say("hello again")
    unseen.tms.get_shipment.assert_awaited_once()
    shipment = unseen.db["shipments"].docs[0]
    assert (shipment["city"], shipment["pincode"]) == ("Pune", "411001")
    assert shipment["metadata"]["reason_code"] == "NEW_REASON"
    assert "9876543210" not in str(shipment)


@pytest.mark.asyncio
async def test_unseen_awb_reads_nested_tms_shipment(unseen) -> None:
    unseen.db["brands"].docs.append(
        {"brand_id": "acme-shoes", "name": "Acme Shoes", "allowed_actions": ["rto"]}
    )
    unseen.tms.get_shipment.return_value = {
        "awb": "A1", "brand": "Acme Shoes", "status": "undelivered",
        "customer": {"name": "Ravi Kumar", "phone": "9876543210"},
        "address": {"line1": "12 lotus villa", "city": "Chennai", "pincode": "600001"},
    }
    result = await unseen.say("tomorrow evening", **RESCHEDULE)
    await unseen.say("yes")
    shipment = unseen.db["shipments"].docs[0]
    assert {name: shipment[name] for name in ("brand_id", "brand_name", "city", "pincode")} == {
        "brand_id": "acme-shoes", "brand_name": "Acme Shoes", "city": "Chennai", "pincode": "600001",
    }
    # The brand's own limits apply from the first message.
    assert result["brand_config"].name == "Acme Shoes" and unseen.writes == []
    stored = str([collection.docs for collection in unseen.db.values()])
    assert not any(private in stored for private in ("Ravi", "9876543210", "lotus"))


@pytest.mark.asyncio
async def test_slow_tms_lookup_does_not_hold_the_chat(unseen, monkeypatch) -> None:
    async def never(*args, **kwargs):
        await asyncio.sleep(60)

    monkeypatch.setattr(service, "TMS_LOOKUP_TIMEOUT_SECONDS", 0.01)
    unseen.tms.get_shipment.side_effect = never
    assert (await unseen.say("hello"))["messages"][-1]["role"] == "assistant"


@pytest.mark.asyncio
async def test_parallel_first_messages_share_one_conversation(unseen) -> None:
    await asyncio.gather(unseen.say("hello"), unseen.say("anyone?"))
    assert len(unseen.db["conversations"].docs) == len(unseen.db["shipments"].docs) == 1


@pytest.mark.asyncio
async def test_brand_settings(chat) -> None:
    brands = chat.db["brands"].docs
    brands.append({"brand_id": "B1", "name": "Acme", "allowed_actions": ["reattempt"]})
    brands.append({"brand_id": "B2", "name": "Broken", "allowed_actions": ["refund"]})
    acme = await load_brand_config(chat.db, "B1")
    assert (acme.name, [a.value for a in acme.allowed_actions], len(acme.languages)) == ("Acme", ["reattempt"], 4)
    assert (await load_brand_config(chat.db, "B2")).allowed_actions == []
    assert (await load_brand_config(chat.db, "missing")).brand_id == "default"


@pytest.mark.asyncio
async def test_shipment_opt_out_covers_new_conversation(unseen) -> None:
    unseen.db["shipments"].docs.append({"awb": "A1", "opted_out": True})
    result = await unseen.say("hello")
    assert result["messages"][-1]["role"] == "customer" and unseen.conversation["opted_out"]


# --- Turns -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rapid_messages_are_answered_together(chat, monkeypatch) -> None:
    # On a Saturday "tomorrow" is a Sunday, and the agent would ask for another day.
    monkeypatch.setattr("app.agent.nodes.validate_reattempt_date", lambda *_: ValidationResult(is_valid=True))
    seen = []

    async def llm(messages, schema=None):
        await asyncio.sleep(0)
        if schema is None:
            return "Okay."
        seen.append(messages[-1][1])
        return Extraction(language="en", intent="reschedule", entities={"day_offset": 1, "slot": "evening"})

    for text in ("please come", "tomorrow", "evening"):
        await accept_customer_message(chat.db, "A1", text)
    turns = [run_agent_turn(chat.db, chat.tms, "A1", llm=llm, enqueue_reminder=chat.enqueue) for _ in range(3)]
    results = await asyncio.gather(*turns)
    assert seen == ["please come\ntomorrow\nevening"]
    assert [result is None for result in results] == [False, True, True]
    chat.tms.schedule_reattempt.assert_not_awaited()
    await accept_customer_message(chat.db, "A1", "yes")
    await run_agent_turn(chat.db, chat.tms, "A1", llm=llm, enqueue_reminder=chat.enqueue)
    chat.tms.schedule_reattempt.assert_awaited_once()
    assert turn_status(chat.conversation) == "idle"


@pytest.mark.asyncio
async def test_status_stays_processing_while_a_message_waits(chat) -> None:
    async def llm(messages, schema=None):
        if schema is None:
            await accept_customer_message(chat.db, "A1", "one more thing")
            return "Okay."
        return Extraction(language="en", intent="other", entities={})

    await accept_customer_message(chat.db, "A1", "hello")
    await run_agent_turn(chat.db, chat.tms, "A1", llm=llm, enqueue_reminder=chat.enqueue)
    assert turn_status(chat.conversation) == "processing"
    await chat.say("and another")
    assert turn_status(chat.conversation) == "idle"
    assert all(m["processed"] for m in chat.db["messages"].docs if m["role"] == "customer")


@pytest.mark.asyncio
async def test_failed_turn_is_reported_and_retried_with_next_message(chat, caplog) -> None:
    async def broken(messages, schema=None):
        raise service_error

    from app.agent.nodes import LLMConfigError

    service_error = LLMConfigError("9876543210")
    await accept_customer_message(chat.db, "A1", "tomorrow")
    with pytest.raises(LLMConfigError):
        await run_agent_turn(chat.db, chat.tms, "A1", llm=broken)
    history = await get_history(chat.db, "A1")
    assert (history["turn_status"], history["turn_error"]) == ("idle", "LLMConfigError")

    result = await chat.say("evening", **RESCHEDULE)
    assert [m["content"] for m in result["messages"][:2]] == ["tomorrow", "evening"]
    assert (await get_history(chat.db, "A1"))["turn_error"] is None


@pytest.mark.asyncio
async def test_message_saved_in_state_is_not_handled_twice(chat) -> None:
    await chat.confirm()
    [*_, answer] = [m for m in chat.db["messages"].docs if m["role"] == "customer"]
    answer["processed"] = False  # crash before it was marked
    assert await run_agent_turn(chat.db, chat.tms, "A1", llm=AsyncMock()) is None
    chat.tms.schedule_reattempt.assert_awaited_once()


def test_stale_processing_is_idle() -> None:
    now = datetime.now(timezone.utc)
    running = {"turn_status": "processing", "turn_started_at": now.replace(tzinfo=None)}
    assert turn_status(running) == "processing"
    assert turn_status({**running, "turn_started_at": now - timedelta(minutes=11)}) == "idle"
    assert turn_status({**running, "human_takeover": True, "opted_out": True}) == "opted_out"


# --- Timeline and reminders --------------------------------------------------


@pytest.mark.asyncio
async def test_timeline_of_a_resolved_chat(unseen) -> None:
    await unseen.say("tomorrow", "reschedule", day_offset=1)
    await unseen.confirm("evening", slot="evening")
    assert stages(unseen) == [
        "ndr_received", "contacted", "extracted", "extracted", "extracted", "op_attempted", "verified", "closed",
    ]


@pytest.mark.asyncio
async def test_unconfirmed_action_is_not_verified(chat) -> None:
    chat.tms.schedule_reattempt.side_effect = TMSTimeoutError("x")
    await chat.confirm()
    assert "op_attempted" in stages(chat)
    assert not {"verified", "closed"} & set(stages(chat))


@pytest.mark.asyncio
async def test_reminder_only_when_an_answer_is_expected(chat) -> None:
    await chat.say("tomorrow", "reschedule", day_offset=1)
    assert reminders(chat) == ["scheduled"]
    await accept_customer_message(chat.db, "A1", "evening")
    assert reminders(chat) == ["cancelled"]

    resolved, stopped, escalated = Chat(), Chat(), Chat()
    await resolved.say("tomorrow evening", **RESCHEDULE)
    assert reminders(resolved) == ["scheduled"]  # we are waiting for a yes
    await resolved.say("yes")
    await resolved.say("theeke thank u", intent="refusal")  # the chat stays closed, with no new reminder
    assert resolved.db["conversations"].docs[0]["status"] == "resolved"
    assert resolved.db["shipments"].docs[0]["status"] == "resolved"
    await stopped.say("STOP")
    escalated.tms.schedule_reattempt.side_effect = TMSTimeoutError("x")
    await escalated.confirm()
    assert [reminders(c) for c in (resolved, stopped, escalated)] == [["cancelled"], [], ["cancelled"]]
    assert stopped.db["shipments"].docs[0]["opted_out"]


@pytest.mark.asyncio
async def test_phone_change_waits_for_a_person_until_released(chat) -> None:
    await chat.say("my phone and whatsapp number are different", "address_correction")
    assert chat.conversation["needs_human"] and chat.conversation["human_takeover"]
    assert (chat.conversation["status"], chat.db["shipments"].docs[0]["status"]) == ("escalated", "escalated")
    assert reminders(chat) == [] and chat.writes == []

    await service.set_takeover(chat.db, "A1", False)
    resumed = await chat.say("tomorrow evening", **RESCHEDULE)
    assert resumed["awaiting_confirmation"] and not resumed["human_takeover"]


@pytest.mark.asyncio
async def test_booking_with_another_number_is_flagged_until_a_person_handled_it(chat) -> None:
    await chat.say("tomorrow evening, use a different number", **RESCHEDULE)
    assert chat.conversation["needs_human"] and not chat.conversation["human_takeover"]
    booked = await chat.say("yes")
    assert booked["status"] == "resolved" and chat.writes == ["schedule_reattempt"]
    await chat.say("thank you")
    assert chat.conversation["needs_human"] and chat.conversation["status"] == "resolved"

    await service.set_takeover(chat.db, "A1", True)
    await service.set_takeover(chat.db, "A1", False)
    await chat.say("thank you")
    assert not chat.conversation["needs_human"] and not chat.conversation["contact_change"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("language", "online", "slot"),
    [
        ("en", "pay online with a payment link", "a day and time"),
        ("hi", "पेमेंट लिंक से ऑनलाइन", "दिन और समय"),
        ("hinglish", "payment link se online", "din aur time"),
        ("ta", "கட்டண இணைப்பு மூலம் ஆன்லைனில்", "நாள் மற்றும் நேரத்தை"),
    ],
)
async def test_cod_not_ready_opening_offers_online_payment_or_a_new_slot(chat, language, online, slot) -> None:
    chat.db["shipments"].docs[0] |= {
        "reason_code": "COD_NOT_READY", "preferred_language": language, "payment_mode": "COD", "cod_amount": 1249
    }
    assert await service.start_outreach(chat.db, chat.tms, "A1")
    content = chat.db["messages"].docs[0]["content"]
    for part in (online, slot, "₹1,249", "STOP"):
        assert part in content


@pytest.mark.asyncio
async def test_cod_opening_offers_no_online_payment_when_the_brand_does_not_allow_it(chat) -> None:
    chat.db["shipments"].docs[0] |= {"reason_code": "COD_NOT_READY", "brand_id": "B1"}
    chat.db["brands"].docs.append({"brand_id": "B1", "name": "Acme", "allowed_actions": ["reattempt"]})
    assert await service.start_outreach(chat.db, chat.tms, "A1")
    content = chat.db["messages"].docs[0]["content"]
    assert "online" not in content.casefold() and "day and time" in content


async def _open_unreachable(chat, language: str = "en") -> str:
    chat.db["shipments"].docs[0] |= {"reason_code": "CUSTOMER_NOT_REACHABLE", "preferred_language": language}
    assert await service.start_outreach(chat.db, chat.tms, "A1")
    return chat.db["messages"].docs[0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("language", "tried", "number"),
    [
        ("en", "tried to call and message you", "phone number has changed"),
        ("hi", "कॉल और मैसेज किया", "फ़ोन नंबर बदल गया"),
        ("hinglish", "call aur message kiya", "phone number badal gaya"),
        ("ta", "அழைத்தோம், செய்தியும் அனுப்பினோம்", "தொலைபேசி எண் மாறியிருந்தால்"),
    ],
)
async def test_unreachable_opening_is_about_the_phone(chat, language, tried, number) -> None:
    content = await _open_unreachable(chat, language)
    assert tried in content and number in content and "STOP" in content


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["other", "status_enquiry"])
@pytest.mark.parametrize("text", ["Sorry, I was in a meeting", "My phone was switched off", "My number is the same"])
async def test_explained_missed_call_leads_to_a_slot(chat, text, intent) -> None:
    await _open_unreachable(chat)
    asked = await chat.say(text, intent)
    assert asked["missing_fields"] == ["date", "slot"] and not asked["human_takeover"]
    assert (await chat.confirm())["status"] == "resolved" and chat.writes == ["schedule_reattempt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["My number has changed", "Yes, my phone number is different now", "I have a new number"])
async def test_changed_number_after_a_missed_call_goes_to_a_person(chat, text) -> None:
    await _open_unreachable(chat)
    assert (await chat.say(text))["human_takeover"] and chat.conversation["needs_human"]


@pytest.mark.asyncio
async def test_other_answers_to_a_missed_call_keep_their_meaning(chat) -> None:
    await _open_unreachable(chat)
    assert (await chat.say("I don't want it", "refusal"))["pending_action"].action is ActionType.RTO

    moved = Chat()
    await _open_unreachable(moved)
    assert (await moved.say("I moved to a new house", "address_correction"))["missing_fields"][0] == "address_line1"

    asking = Chat()
    await _open_unreachable(asking)
    assert (await asking.say("Which parcel is this?", "status_enquiry"))["missing_fields"] == []


@pytest.mark.asyncio
async def test_chat_works_when_the_broker_is_down(chat) -> None:
    chat.enqueue.side_effect = ConnectionError
    assert (await chat.say("hello"))["messages"][-1]["role"] == "assistant"
    assert reminders(chat) == [] and turn_status(chat.conversation) == "idle"


@pytest.mark.asyncio
async def test_message_during_scheduling_cancels_the_reminder(chat) -> None:
    async def slow_enqueue(*_):
        await accept_customer_message(chat.db, "A1", "wait")
        chat.db["reminders"].docs[0]["status"] = "scheduled"  # as if inserted just after the message

    chat.enqueue = slow_enqueue
    await chat.say("hello")
    assert reminders(chat) == ["cancelled"]


# --- Operators ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_operator_message_pauses_agent_and_is_remembered(chat) -> None:
    await chat.say("hello")
    await send_operator_message(chat.db, "A1", "This is Asha from support.")
    assert turn_status(chat.conversation) == "human_takeover" and reminders(chat) == ["cancelled"]
    assert (await chat.say("thanks"))["messages"][-1]["role"] == "customer"

    chat.conversation["human_takeover"] = False
    result = await chat.say("tomorrow evening", **RESCHEDULE)
    assert [m["role"] for m in result["messages"]] == [
        "customer", "assistant", "operator", "customer", "customer", "assistant",
    ]


@pytest.mark.asyncio
async def test_operator_cannot_write_after_opt_out_or_to_unknown_awb(chat) -> None:
    await chat.say("STOP")
    with pytest.raises(AppError) as caught:
        await send_operator_message(chat.db, "A1", "hi")
    assert caught.value.status_code == 409
    with pytest.raises(ResourceNotFoundError):
        await send_operator_message(chat.db, "NOPE", "hi")


@pytest.mark.asyncio
async def test_stop_works_during_takeover(chat) -> None:
    chat.conversation["human_takeover"] = True
    await chat.say("STOP")
    assert turn_status(chat.conversation) == "opted_out"
    chat.tms.opt_out.assert_awaited_once()


# --- Endpoints ---------------------------------------------------------------


@pytest.fixture
def api(unseen, monkeypatch):
    async def llm(messages, schema=None):
        if schema is None:
            return "Which time suits you?"
        return Extraction(language="en", intent="reschedule", entities={"day_offset": 1})

    turn = partial(run_agent_turn, llm=llm, enqueue_reminder=unseen.enqueue)
    monkeypatch.setattr(service, "run_agent_turn", turn)
    app.dependency_overrides[get_db] = lambda: unseen.db
    app.dependency_overrides[get_tms_client] = lambda: unseen.tms
    yield httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_post_then_history(api, unseen, monkeypatch) -> None:
    # On a Saturday "tomorrow" is a Sunday, and the agent would ask for another day.
    monkeypatch.setattr("app.agent.nodes.validate_reattempt_date", lambda *_: ValidationResult(is_valid=True))
    empty = (await api.get("/api/chat/NEW1/history")).json()
    assert (empty["messages"], empty["turn_status"]) == ([], "idle")

    response = await api.post("/api/chat/NEW1/message", json={"content": " tomorrow ", "language": "en"})
    assert response.status_code == 202 and response.json()["status"] == "processing"

    history = (await api.get("/api/chat/NEW1/history")).json()
    assert [(m["role"], m["content"], m["language"]) for m in history["messages"]] == [
        ("customer", "tomorrow", "en"), ("agent", "Which time suits you?", "en"),
    ]
    assert history["messages"][0]["message_id"] == response.json()["message_id"]
    assert datetime.fromisoformat(history["messages"][0]["timestamp"]).tzinfo
    assert history["awb"] == "NEW1" and history["turn_status"] == "idle"
    assert history["extracted"]["intent"] == "reschedule"
    assert history["extracted"]["entities"]["date"] and history["extracted"]["outcome"] is None


@pytest.mark.asyncio
async def test_post_during_takeover_stores_without_reply(api, unseen) -> None:
    await api.post("/api/chat/NEW1/message", json={"content": "tomorrow"})
    await send_operator_message(unseen.db, "NEW1", "Asha here")
    response = await api.post("/api/chat/NEW1/message", json={"content": "hello"})
    assert response.status_code == 202 and response.json()["status"] == "human_takeover"
    history = (await api.get("/api/chat/NEW1/history")).json()
    assert [m["role"] for m in history["messages"]] == ["customer", "agent", "human_operator", "customer"]
    assert history["turn_status"] == "human_takeover"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("awb", "body"),
    [("A1", {"content": "  "}), ("A1", {}), ("A1", {"content": "x", "language": "fr"}), ("A$1", {"content": "x"})],
)
async def test_invalid_input_is_rejected(api, awb, body) -> None:
    assert (await api.post(f"/api/chat/{awb}/message", json=body)).status_code == 422


@pytest.mark.asyncio
async def test_background_failure_logs_type_only(chat, monkeypatch, caplog) -> None:
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(service, "run_agent_turn", AsyncMock(side_effect=ValueError("9876543210")))
    await service.run_agent_turn_in_background(chat.db, AsyncMock(spec=TMSClient), "A1")
    assert "agent turn failed: ValueError" in caplog.text and "9876543210" not in caplog.text


# --- POST /api/chat/{awb}/start ----------------------------------------------

UNAVAILABLE = {
    "en": ("courier came to deliver it but you were not available", "from today to 3 days ahead, except Sunday", "morning, afternoon or evening"),
    "hi": ("कूरियर डिलीवरी के लिए आया था", "3 दिन के अंदर का कोई भी दिन चुनें, रविवार को छोड़कर", "सुबह, दोपहर या शाम"),
    "hinglish": ("courier delivery ke liye aaya tha", "3 din ke andar ka koi bhi din chunein, Sunday chhodkar", "subah, dopahar ya shaam"),
    "ta": ("கூரியர் டெலிவரி செய்ய வந்தார்", "3 நாட்களுக்குள் ஒரு நாளைத் தேர்வு செய்யவும், ஞாயிறு தவிர", "காலை, மதியம் அல்லது மாலை"),
}


async def _start(api, awb: str = "A1") -> list[dict]:
    response = await api.post(f"/api/chat/{awb}/start")
    assert response.status_code == 200
    return response.json()["messages"]


def _new_ndr(unseen, status: str = "open", language: str = "en", **shipment) -> None:
    """A shipment and its NDR as the TMS returns them, not synced yet."""
    unseen.tms.get_shipment.return_value = {
        "awb": "A1", "brand": "Acme Shoes", "status": "NDR", "payment_mode": "COD", "cod_amount": 399, **shipment
    }
    unseen.tms.fetch_ndr_events.return_value = {
        "data": [{"ndr_id": "N1", "awb": "A1", "status": status, "reason_code": "CUSTOMER_UNAVAILABLE",
                  "customer": {"name": "Ravi", "preferred_language": language}}],
        "next_page": None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("synced", [True, False])
@pytest.mark.parametrize("language", list(UNAVAILABLE))
async def test_start_for_an_unavailable_customer(api, unseen, language, synced) -> None:
    _new_ndr(unseen, language=language)
    if synced:
        unseen.db["shipments"].docs.append({
            "awb": "A1", "status": "pending", "reason_code": "CUSTOMER_UNAVAILABLE", "preferred_language": language
        })
    [message] = await _start(api)
    for part in (*UNAVAILABLE[language], "STOP"):
        assert part in message["content"]
    assert unseen.db["shipments"].docs[0]["status"] == "pending"
    assert await _start(api) == [message]


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["DOG_AT_THE_GATE", None])
async def test_start_for_an_unknown_reason_asks_for_a_slot(api, unseen, reason) -> None:
    unseen.db["shipments"].docs.append({"awb": "A1", "status": "pending", "reason_code": reason})
    [message] = await _start(api)
    for part in ("We could not deliver it.", "day and time", "except Sunday", "STOP"):
        assert part in message["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("synced", [True, False])
async def test_start_of_a_handled_delivery_says_so_and_asks_nothing(api, unseen, synced) -> None:
    day = (datetime.now(timezone.utc) + timedelta(days=2)).date()
    _new_ndr(unseen, "closed", next_attempt={"date": day.isoformat(), "slot": "evening"})
    if synced:
        unseen.db["shipments"].docs.append({"awb": "A1", "status": "resolved"})
    [message] = await _start(api)
    assert f"already booked for {day:%d-%m-%Y}, evening" in message["content"] and "STOP" in message["content"]
    assert "When should we" not in message["content"] and reminders(unseen) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("attempt", [None, {"date": "2020-01-01", "slot": "evening"}])
async def test_start_of_a_handled_delivery_without_a_booking(api, unseen, attempt) -> None:
    unseen.db["shipments"].docs.append({"awb": "A1", "status": "resolved"})
    unseen.tms.get_shipment.return_value = {"awb": "A1", "status": "RTO_CONFIRMED", "next_attempt": attempt}
    [message] = await _start(api)
    assert "already been taken care of" in message["content"]


@pytest.mark.asyncio
async def test_automatic_outreach_leaves_a_handled_delivery_alone(unseen) -> None:
    unseen.db["shipments"].docs.append({"awb": "A1", "status": "resolved"})
    assert not await service.start_outreach(unseen.db, unseen.tms, "A1")
    assert unseen.db["messages"].docs == []


@pytest.mark.asyncio
async def test_cleared_chat_starts_fresh_but_keeps_a_stop(api, unseen) -> None:
    for awb in ("A1", "A2"):
        unseen.db["shipments"].docs.append({"awb": awb, "status": "pending", "reason_code": "CUSTOMER_UNAVAILABLE"})
        old = {"messages": [{"role": "customer", "content": "old"}] * 4, "status": "resolved", "opted_out": awb == "A2"}
        unseen.db["agent_states"].docs.append({"_id": f"conv-{awb}", "state_snapshot": old})
    [message] = await _start(api)
    saved = unseen.db["agent_states"].docs[0]["state_snapshot"]
    assert [m["content"] for m in saved["messages"]] == [message["content"]] and "status" not in saved
    assert await _start(api, "A2") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("opened", [True, False])
async def test_customer_who_opted_out_in_the_tms_is_not_contacted(unseen, opened) -> None:
    unseen.db["shipments"].docs.append({"awb": "A1", "status": "pending", "opted_out": False})
    unseen.tms.get_shipment.return_value = {"awb": "A1", "status": "NDR", "opted_out": True}
    assert not await service.start_outreach(unseen.db, unseen.tms, "A1", tell_handled=opened)
    assert unseen.db["messages"].docs == [] and unseen.db["shipments"].docs[0]["opted_out"]
    assert (await get_history(unseen.db, "A1"))["turn_status"] == "opted_out"


@pytest.mark.asyncio
async def test_outreach_waits_for_the_tms_but_an_opened_chat_does_not(unseen) -> None:
    unseen.db["shipments"].docs.append({"awb": "A1", "status": "pending"})
    unseen.tms.get_shipment.side_effect = TMSTimeoutError("slow")
    with pytest.raises(TMSTimeoutError):
        await service.start_outreach(unseen.db, unseen.tms, "A1")
    assert unseen.db["messages"].docs == []
    assert await service.start_outreach(unseen.db, unseen.tms, "A1", tell_handled=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "day", "handled"), [
    ("REATTEMPT_SCHEDULED", 1, True), ("REATTEMPT_SCHEDULED", -1, False), ("RTO_CONFIRMED", None, True),
    ("NDR", None, False), ("NDR", 1, False),  # it failed again, whatever was booked before
])
async def test_opening_follows_the_tms_not_an_old_local_status(unseen, status, day, handled) -> None:
    unseen.db["shipments"].docs.append({"awb": "A1", "status": "pending"})
    attempt = day and {"date": (datetime.now(timezone.utc) + timedelta(days=day)).date().isoformat(), "slot": "evening"}
    unseen.tms.get_shipment.return_value = {"awb": "A1", "status": status, "next_attempt": attempt}
    assert await service.start_outreach(unseen.db, unseen.tms, "A1", tell_handled=True) is not handled
    [message] = (await get_history(unseen.db, "A1"))["messages"]
    assert ("When should we" in message["content"]) is not handled
    assert unseen.db["shipments"].docs[0]["status"] == ("resolved" if handled else "pending")


@pytest.mark.asyncio
async def test_message_to_a_cleared_chat_is_answered(unseen) -> None:
    unseen.db["agent_states"].docs.append({"_id": "conv-A1", "state_snapshot": {"messages": [], "status": "resolved"}})
    await accept_customer_message(unseen.db, "A1", "tomorrow evening")
    result = await run_agent_turn(unseen.db, unseen.tms, "A1", llm=lambda messages, schema: RESCHEDULE if schema else "Ok.", remind=False)
    assert result["messages"][-1]["role"] == "assistant"


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["other", "status_enquiry"])
@pytest.mark.parametrize("text", [
    "What is the cricket score today?", "Aaj match kaun jeeta?", "Ek accha phone batao", "Can you recommend a good phone?",
    "आज मैच कौन जीता?", "இன்று மேட்ச் யார் ஜெயித்தார்?", "aaj match kaun jeeta",
])
async def test_off_topic_question_after_a_missed_call_is_no_explanation(chat, text, label) -> None:
    await _open_unreachable(chat)
    result = await chat.say(text, intent=label)
    assert result["outcome"].action is ActionType.REDIRECT and result["missing_fields"] == []


async def _open_not_ordered(chat, language: str = "en") -> str:
    chat.db["shipments"].docs[0] |= {"reason_code": "NOT_ORDERED", "preferred_language": language}
    assert await service.start_outreach(chat.db, chat.tms, "A1")
    return chat.db["messages"].docs[0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("language", "question", "refused"), [
    ("en", "Did you or someone at home order it?", "refused"),
    ("hi", "घर में किसी ने ऑर्डर किया था?", "मना किया"),
    ("hinglish", "ghar mein kisi ne order kiya tha?", "mana kiya"),
    ("ta", "ஆர்டர் செய்தீர்களா?", "மறுக்கப்பட்டதாக"),
])
async def test_not_ordered_opening_asks_who_ordered_it(chat, language, question, refused) -> None:
    opening = await _open_not_ordered(chat, language)
    assert question in opening and refused not in opening


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["other", "status_enquiry", "refusal", "not_ordered"])
@pytest.mark.parametrize("text", [
    "NOT ORDERED", "No", "I did not order this", "ORDER NAHI KIYA", "ऑर्डर नहीं किया", "ஆர்டர் செய்யவில்லை",
])
async def test_not_ordered_answer_asks_before_the_return(chat, text, label) -> None:
    await _open_not_ordered(chat)
    result = await chat.say(text, intent=label)
    assert result["pending_action"].action is ActionType.RTO and result["awaiting_confirmation"]


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["other", "status_enquiry"])
@pytest.mark.parametrize("text", ["Yes", "haan ji", "हाँ", "ஆம்"])
async def test_ordered_answer_asks_for_a_day_and_slot(chat, text, label) -> None:
    await _open_not_ordered(chat)
    result = await chat.say(text, intent=label)
    assert result["missing_fields"] == ["date", "slot"] and result["pending_action"] is None


@pytest.mark.asyncio
async def test_not_ordered_but_wanted_is_no_return(chat) -> None:
    await _open_not_ordered(chat)
    result = await chat.say("I didn't order it, but please deliver it anyway", intent="refusal")
    assert result["intent"] is Intent.RESCHEDULE and result["pending_action"] is None
