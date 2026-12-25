"""Agent turns connected to MongoDB and the TMS (both mocked, with a scripted LLM)."""

import asyncio
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.agent.nodes import Extraction
from app.agent.prompts import OPT_OUT_REPLIES, UNCONFIRMED_REPLIES
from app.agent.safety import guard_outbound_reply
from app.agent.schemas import ActionType, Language
from app.integrations.tms.client import TMSClient, TMSServerError, TMSTimeoutError, TMSValidationError
from app.services.chat import accept_customer_message, run_agent_turn
from app.workers.reminders import send_reminder
from tests.test_reliability import FakeCollection

NOW = "2026-12-22T14:00:00+05:30"
RESCHEDULE = {"intent": "reschedule", "day_offset": 1, "slot": "evening"}
ADDRESS = {"intent": "address_correction", "address_line1": "[ADDRESS_1]", "city": "Pune", "pincode": "411001"}


class Collection(FakeCollection):
    """Adds the upserts that the save step uses."""

    async def update_one(self, query, update, upsert=False):
        await asyncio.sleep(0)
        for path, entry in update.get("$push", {}).items():
            for doc in self._find(query):
                parent, field = path.split(".")
                doc[parent][field].append(entry)
        if upsert and not self._find(query):
            self.docs.append({**query, **update.get("$set", {}), **update.get("$setOnInsert", {})})
            return SimpleNamespace(matched_count=0)
        return await super().update_one(query, update)


    async def delete_one(self, query):
        for doc in self._find(query)[:1]:
            self.docs.remove(doc)


class Chat:
    def __init__(self) -> None:
        self.db = defaultdict(Collection)
        self.tms = AsyncMock(spec=TMSClient)
        self.tms.check_pincode.return_value = {"serviceable": True}
        self.tms.get_shipment.return_value = {"status": "ndr_open"}
        for write in ("schedule_reattempt", "update_address", "switch_to_prepaid", "mark_rto", "opt_out"):
            getattr(self.tms, write).return_value = {"ok": True}
        self.prompts: list[str] = []
        self.enqueue = AsyncMock()
        self.db["conversations"].docs.append({
            "conversation_id": "C1", "awb": "A1", "status": "open", "opted_out": False,
            "human_takeover": False, "created_at": datetime.now(timezone.utc),
        })
        self.db["shipments"].docs.append({"awb": "A1", "status": "pending"})

    async def say(self, text, intent="other", at=NOW, language="en", **entities):
        async def llm(messages, schema=None):
            await asyncio.sleep(0)
            if schema:
                return Extraction(language=language, intent=intent, entities=entities)
            self.prompts.append(messages[0][1])
            return "Okay."

        await accept_customer_message(self.db, "A1", text, timestamp=datetime.fromisoformat(at))
        return await run_agent_turn(self.db, self.tms, "A1", llm=llm, enqueue_reminder=self.enqueue)

    async def confirm(self, text="tomorrow evening", yes="Yes, correct", **turn):
        """Send a request, check that it is only read back, then say yes."""
        before = len(self.writes)
        asked = await self.say(text, **(turn or RESCHEDULE))
        assert asked["awaiting_confirmation"] and asked["outcome"] is None and len(self.writes) == before
        return await self.say(yes)

    @property
    def conversation(self):
        return self.db["conversations"].docs[0]

    @property
    def writes(self):
        return [c[0] for c in self.tms.mock_calls if c[0] not in ("get_shipment", "check_pincode", "fetch_ndr_events")]


@pytest.fixture
def chat():
    return Chat()


# --- 1. Real execution, "done" only when confirmed ---------------------------


@pytest.mark.asyncio
async def test_reschedule_reaches_tms_and_is_confirmed(chat) -> None:
    result = await chat.confirm()
    args = chat.tms.schedule_reattempt.await_args
    assert args.args == ("A1", "2026-12-23", "evening", "")
    assert args.kwargs["idempotency_key"] == chat.db["tms_operations"].docs[0]["idempotency_key"]
    assert result["outcome"].success and result["status"] == "resolved"
    assert "2026-12-23, evening is confirmed" in chat.prompts[-1]
    assert chat.conversation["status"] == "resolved"


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [TMSTimeoutError("x"), TMSServerError("x"), TMSValidationError("x")])
async def test_unconfirmed_action_is_never_called_done(chat, error) -> None:
    chat.tms.schedule_reattempt.side_effect = error
    result = await chat.confirm()
    assert not result["outcome"].success
    assert result["messages"][-1]["content"] == UNCONFIRMED_REPLIES[Language.EN]
    assert chat.prompts == []  # the LLM did not write this reply
    assert chat.conversation["status"] == "escalated" and chat.conversation["human_takeover"]
    assert len((await chat.say("hello?"))["messages"]) == 5  # a person answers from here


@pytest.mark.asyncio
async def test_lost_response_is_settled_in_the_same_turn(chat) -> None:
    chat.tms.schedule_reattempt.side_effect = TMSTimeoutError("lost")
    chat.tms.get_shipment.return_value = {"reattempt": {"date": "2026-12-23", "slot": "evening"}}
    result = await chat.confirm()
    assert result["outcome"].success
    chat.tms.schedule_reattempt.assert_awaited_once()


@pytest.mark.asyncio
async def test_database_error_during_action_is_unconfirmed(chat) -> None:
    chat.db["tms_operations"].find_one = AsyncMock(side_effect=ConnectionError)
    result = await chat.confirm()
    assert not result["outcome"].success and result["last_error"] == "tool_call:ConnectionError"


@pytest.mark.asyncio
async def test_unserviceable_pincode_asks_for_another(chat) -> None:
    chat.tms.check_pincode.side_effect = [{"serviceable": False}, {"serviceable": True}]
    first = await chat.confirm("It is 12 MG Road, Pune 411001", **ADDRESS)
    assert first["missing_fields"] == ["pincode"] and first["outcome"] is None
    assert "pincode_unserviceable" in chat.prompts[-1] and chat.writes == []
    second = await chat.confirm("411002", pincode="411002")
    assert second["outcome"].success
    assert chat.tms.update_address.await_args.args == ("A1", "12 MG Road", "", "Pune", "411002")


# --- 2. Everything the TMS needs is collected ---------------------------------


@pytest.mark.asyncio
async def test_slot_and_city_are_asked_before_any_write(chat) -> None:
    first = await chat.say("tomorrow", "reschedule", day_offset=1)
    assert first["missing_fields"] == ["slot"] and chat.writes == []
    assert (await chat.confirm("evening", slot="evening"))["outcome"].success

    other = Chat()
    first = await other.say("12 MG Road 700001", **{**ADDRESS, "city": None, "pincode": "700001"})
    assert first["missing_fields"] == ["city"] and other.writes == []
    assert (await other.confirm("Kolkata", city="Kolkata"))["outcome"].success


@pytest.mark.asyncio
async def test_bad_date_and_missing_slot_are_asked_together(chat) -> None:
    result = await chat.say("Sunday", "reschedule", at="2026-12-25T10:00:00", day_offset=2)
    assert result["missing_fields"] == ["date", "slot"]
    assert result["validation_result"].errors == ["sunday_not_allowed", "missing_slot"]


@pytest.mark.asyncio
@pytest.mark.parametrize("yes", ["YES", "haan kar do", "हाँ", "ஆம்"])
async def test_return_needs_a_yes(chat, yes) -> None:
    first = await chat.say("I don't want it", "refusal")
    assert first["awaiting_confirmation"] and chat.writes == []
    assert "Reply YES" in first["messages"][-1]["content"]
    assert (await chat.say(yes))["outcome"].action is ActionType.RTO
    chat.tms.mark_rto.assert_awaited_once()


@pytest.mark.asyncio
async def test_return_is_not_made_without_a_yes(chat) -> None:
    await chat.say("I don't want it", "refusal")
    assert (await chat.say("I said I don't want it", "refusal"))["awaiting_confirmation"]
    assert not (await chat.say("ok but don't return it"))["awaiting_confirmation"] and chat.writes == []
    await chat.say("I don't want it", "refusal")
    declined = await chat.say("no")
    assert not declined["awaiting_confirmation"] and declined["outcome"].action is ActionType.REDIRECT
    await chat.say("yes")  # no longer an answer to the return question
    assert chat.writes == []
    await chat.say("I don't want it", "refusal")
    assert (await chat.confirm("ok tomorrow evening", **RESCHEDULE))["outcome"].action is ActionType.REATTEMPT
    assert chat.writes == ["schedule_reattempt"]


# --- 3. Saved where reminders and the dashboard look --------------------------


@pytest.mark.asyncio
async def test_turns_are_saved_once_each(chat) -> None:
    await chat.say("tomorrow", "reschedule", day_offset=1, language="hinglish")
    assert (chat.conversation["status"], chat.conversation["language"]) == ("open", "hinglish")
    assert not chat.conversation["opted_out"] and not chat.conversation["human_takeover"]
    await chat.say("evening", slot="evening")
    saved = chat.db["messages"].docs
    assert [m["role"] for m in saved] == ["customer", "assistant", "customer", "assistant"]
    assert [m["language"] for m in saved] == ["hinglish", "hinglish", "en", "en"]
    assert datetime.fromisoformat(saved[0]["sent_at"]) == datetime.fromisoformat(NOW)
    assert len(chat.db["conversations"].docs) == len(chat.db["agent_states"].docs) == 1


@pytest.mark.asyncio
async def test_stop_is_saved_cancels_reminder_and_reaches_tms(chat) -> None:
    await chat.say("hello")
    assert chat.db["reminders"].docs[0]["status"] == "scheduled"
    result = await chat.say("STOP")
    assert chat.conversation["opted_out"] and chat.conversation["status"] == "opted_out"
    assert chat.db["reminders"].docs[0]["metadata"] == {"reason": "customer_replied"}
    assert chat.db["messages"].docs[-1]["content"] == OPT_OUT_REPLIES[Language.EN]
    chat.tms.opt_out.assert_awaited_once()
    silent = await chat.say("hello?")
    assert silent["messages"][-1]["role"] == "customer"  # nothing after the confirmation
    chat.tms.opt_out.assert_awaited_once()  # served from cache


@pytest.mark.asyncio
async def test_stop_survives_tms_failure_and_is_retried(chat) -> None:
    chat.tms.opt_out.side_effect = TMSServerError("down")
    await chat.say("STOP")
    assert chat.conversation["opted_out"]
    chat.tms.opt_out.side_effect = None
    await chat.say("hello?")
    assert chat.db["tms_operations"].docs[0]["status"] == "SUCCEEDED"


@pytest.mark.asyncio
async def test_customer_reply_replaces_the_reminder(chat) -> None:
    await chat.say("hello")
    # As if the first reminder had been scheduled an hour earlier.
    first_due = chat.db["reminders"].docs[0]["due_at"] - timedelta(hours=1)
    chat.db["reminders"].docs[0]["due_at"] = first_due
    await chat.say("I will tell you later")

    reminder = chat.db["reminders"].docs[0]
    assert len(chat.db["reminders"].docs) == 1
    assert reminder["status"] == "scheduled" and reminder["due_at"] > first_due
    send = AsyncMock()
    options = {"send": send, "enqueue_voice": AsyncMock()}
    assert await send_reminder(chat.db, "C1", due_at=first_due, **options) == "skipped"
    send.assert_not_awaited()
    assert await send_reminder(chat.db, "C1", due_at=reminder["due_at"], **options) == "sent"
    await chat.say("ok")  # already sent, so no second one
    assert reminder["status"] == "sent"


@pytest.mark.asyncio
async def test_operator_takeover_and_release_are_respected(chat) -> None:
    await chat.say("hello")
    chat.conversation["human_takeover"] = True
    silent = await chat.say("tomorrow evening", **RESCHEDULE)
    assert silent["messages"][-1]["role"] == "customer" and chat.writes == []
    assert chat.conversation["human_takeover"]
    chat.conversation["human_takeover"] = False
    assert (await chat.confirm())["outcome"].success


@pytest.mark.asyncio
async def test_parallel_messages_are_not_lost(chat) -> None:
    await asyncio.gather(chat.say("hello"), chat.say("anyone?"), chat.say("tomorrow evening", **RESCHEDULE))
    contents = [m["content"] for m in chat.db["messages"].docs if m["role"] == "customer"]
    assert sorted(contents) == ["anyone?", "hello", "tomorrow evening"]


@pytest.mark.parametrize("language", list(Language))
def test_unconfirmed_replies_are_safe(language) -> None:
    assert guard_outbound_reply(UNCONFIRMED_REPLIES[language])[0]


@pytest.mark.asyncio
async def test_shipment_city_reaches_the_tms(chat) -> None:
    chat.db["shipments"].docs[0].update(city="Pune", pincode="411001")
    result = await chat.confirm("It is 12 MG Road, 411002", **{**ADDRESS, "city": None, "pincode": "411002"})
    assert result["outcome"].success
    assert chat.tms.update_address.await_args.args == ("A1", "12 MG Road", "", "Pune", "411002")


@pytest.mark.asyncio
async def test_city_is_not_kept_when_the_first_pincode_was_refused(chat) -> None:
    chat.db["shipments"].docs[0].update(city="Pune", pincode="411001")
    chat.tms.check_pincode.side_effect = [{"serviceable": False}, {"serviceable": True}]
    await chat.confirm("It is 12 MG Road, 411002", **{**ADDRESS, "city": None, "pincode": "411002"})
    assert (await chat.say("700001", pincode="700001"))["missing_fields"] == ["city"]
    assert chat.writes == []
    result = await chat.say("560001", pincode="560001")
    assert result["missing_fields"] == [] and result["pending_action"].entities.city == "Bengaluru"


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["other", "status_enquiry"])
async def test_address_without_a_clear_intent_is_read_back(chat, intent) -> None:
    details = {**ADDRESS, "address_line1": "[ADDRESS_1], SBI ATM ke paas"}
    result = await chat.confirm("Main 12 MG Road, SBI ATM ke paas, Pune 411001", **{**details, "intent": intent})
    assert result["outcome"].success
    assert chat.tms.update_address.await_args.args == ("A1", "12 MG Road", "SBI ATM", "Pune", "411001")


@pytest.mark.asyncio
@pytest.mark.parametrize("copied", ["[REDACTED_ADDRESS], City Mall, Pune", "[REDACTED_ADDRESS] City Mall", "City Mall"])
async def test_new_pincode_keeps_the_street_line(chat, copied) -> None:
    first = await chat.say("12 MG Road, City Mall ke paas, Pune 411001", **{**ADDRESS, "landmark": "City Mall"})
    assert "12 MG Road, City Mall, Pune, 411001" in first["messages"][-1]["content"]
    # The LLM copies what it can see of our read-back.
    result = await chat.confirm(
        "Nahi, pincode 411002 hai", intent="address_correction", address_line1=copied, city="Pune", pincode="411002"
    )
    assert result["outcome"].success
    assert chat.writes == ["update_address"]
    assert chat.tms.update_address.await_args.args == ("A1", "12 MG Road", "City Mall", "Pune", "411002")


@pytest.mark.asyncio
async def test_new_flat_number_keeps_the_building(chat) -> None:
    await chat.say("Flat 12, Rose Villa, Pune 411001", **{**ADDRESS, "address_line1": "[ADDRESS_1], [ADDRESS_2]"})
    await chat.confirm("Flat 14, not 12", intent="address_correction", address_line1="[ADDRESS_1]")
    assert chat.tms.update_address.await_args.args == ("A1", "Flat 14, Rose Villa", "", "Pune", "411001")
