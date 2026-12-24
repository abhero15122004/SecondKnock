"""Tests for the chat service and endpoints (in-memory MongoDB, mocked TMS and LLM)."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from functools import partial
from unittest.mock import AsyncMock

import httpx
import pytest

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
async def test_rapid_messages_are_answered_together(chat) -> None:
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
    await stopped.say("STOP")
    escalated.tms.schedule_reattempt.side_effect = TMSTimeoutError("x")
    await escalated.confirm()
    assert [reminders(c) for c in (resolved, stopped, escalated)] == [["cancelled"], [], ["cancelled"]]
    assert stopped.db["shipments"].docs[0]["opted_out"]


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
async def test_post_then_history(api, unseen) -> None:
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
