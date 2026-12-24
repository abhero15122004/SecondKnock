"""Multi-turn agent conversations with a deterministic mocked LLM."""

from types import SimpleNamespace

import pytest

from app.agent.graph import compile_agent_graph
from app.agent.nodes import Extraction
from app.agent.prompts import FALLBACK_REPLIES, OPT_OUT_REPLIES
from app.agent.schemas import ActionType, BrandConfig, Language

BRAND = BrandConfig(
    brand_id="B1", name="Acme", tone="warm", allowed_actions=list(ActionType), languages=list(Language)
)
TUESDAY = "2026-12-22T14:00:00+05:30"
FRIDAY = "2026-12-25T10:00:00+05:30"
REPLIES = {
    "en": "Thanks, noted.",
    "hi": "धन्यवाद, नोट कर लिया है।",
    "hinglish": "Shukriya, note kar liya hai.",
    "ta": "நன்றி, குறித்துக்கொண்டேன்.",
}


class Conversation:
    """Runs scripted turns through the graph, keeping state in memory between turns."""

    def __init__(self) -> None:
        self.saved: dict = {}
        self.llm_calls: list = []
        self.turn: dict = {}
        self.writes: list = []
        self.graph = compile_agent_graph(self._llm, self._load, self._save, self._execute)

    async def _execute(self, awb: str, conversation_id: str, proposed):
        self.writes.append(proposed)
        return SimpleNamespace(confirmed=True, error=None)

    async def _load(self, conversation_id: str):
        return self.saved.get(conversation_id)

    async def _save(self, conversation_id: str, snapshot: dict) -> None:
        self.saved[conversation_id] = snapshot

    async def _llm(self, messages, schema=None):
        self.llm_calls.append(messages)
        return Extraction(**self.turn) if schema else REPLIES[self.turn["language"]]

    async def say(self, text: str, language="en", intent="other", at=TUESDAY, **entities) -> dict:
        self.turn = {"language": language, "intent": intent, "entities": entities}
        message = {"role": "customer", "content": text, "timestamp": at}
        return await self.graph.ainvoke(
            {"conversation_id": "C1", "awb": "AWB1", "brand_config": BRAND, "messages": [message]}
        )

    @property
    def reply_prompt(self) -> str:
        return self.llm_calls[-1][0][1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("language", "ask", "answer"),
    [
        ("en", "Please change my delivery date", "tomorrow evening"),
        ("hi", "डिलीवरी की तारीख बदलनी है", "कल शाम को"),
        ("hinglish", "Delivery ki date badalni hai", "kal shaam ko"),
        ("ta", "டெலிவரி தேதியை மாற்ற வேண்டும்", "நாளை மாலை"),
    ],
)
async def test_reschedule_in_every_language(language: str, ask: str, answer: str) -> None:
    chat = Conversation()
    first = await chat.say(ask, language, "reschedule")
    assert first["missing_fields"] == ["date", "slot"] and first["outcome"] is None

    second = await chat.say(answer, language, day_offset=1, slot="evening")
    assert second["language"] is Language(language)
    assert second["entities"].date == "2026-12-23"
    assert second["awaiting_confirmation"] and second["outcome"] is None and chat.writes == []
    assert "23-12-2026" in second["messages"][-1]["content"]

    third = await chat.say({"en": "Yes, correct", "hi": "हाँ, सही है", "ta": "ஆம், சரி"}.get(language, "Haan sahi hai"))
    assert third["outcome"].action is ActionType.REATTEMPT and len(chat.writes) == 1
    assert third["language"] is Language(language) and not third["awaiting_confirmation"]
    assert len(third["messages"]) == 6


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "offset", "at", "expected"),
    [
        ("kal bhej dena", 1, TUESDAY, "2026-12-23"),
        ("tomorrow please", 1, TUESDAY, "2026-12-23"),
        ("tomorrow please", 0, TUESDAY, "2026-12-23"),  # wrong LLM arithmetic is corrected
        ("tomorrow please", 1, "2026-12-22T19:00:00Z", "2026-12-24"),  # already the 23rd in IST
        ("Monday", 1, FRIDAY, "2026-12-28"),
    ],
)
async def test_relative_dates(text: str, offset: int, at: str, expected: str) -> None:
    result = await Conversation().say(text, intent="reschedule", at=at, day_offset=offset, slot="evening")
    assert result["entities"].date == expected
    assert result["pending_action"].action is ActionType.REATTEMPT


@pytest.mark.asyncio
async def test_sunday_is_rejected_then_monday_accepted() -> None:
    chat = Conversation()
    first = await chat.say("Sunday", intent="reschedule", at=FRIDAY, day_offset=2, slot="evening")
    assert first["validation_result"].errors == ["sunday_not_allowed"]
    assert first["missing_fields"] == ["date"] and first["outcome"] is None
    assert "sunday_not_allowed" in chat.reply_prompt

    second = await chat.say("ok Monday", at=FRIDAY, day_offset=3)
    assert second["entities"].date == "2026-12-28"
    assert second["pending_action"].action is ActionType.REATTEMPT and chat.writes == []


@pytest.mark.asyncio
async def test_address_line1_is_remembered_and_not_asked_again() -> None:
    chat = Conversation()
    first = await chat.say(
        "Address is wrong, it is 108, Civil Lines", intent="address_correction", address_line1="[ADDRESS_1]"
    )
    assert first["entities"].address_line1 == "108, Civil Lines"
    assert first["missing_fields"] == ["city", "pincode"]
    assert "Ask only for: city, pincode." in chat.reply_prompt

    second = await chat.say(
        "near City Hospital, Mumbai 400013", intent="landmark",
        landmark="near City Hospital", city="Mumbai", pincode="400013",
    )
    entities = second["entities"]
    assert (entities.address_line1, entities.landmark, entities.pincode) == (
        "108, Civil Lines", "City Hospital", "400013",
    )
    assert second["missing_fields"] == [] and chat.writes == []
    assert "108, Civil Lines, City Hospital, Mumbai, 400013" in second["messages"][-1]["content"]
    assert (await chat.say("Yes, correct"))["outcome"].action is ActionType.ADDRESS_UPDATE
    assert "Ask only for" not in chat.reply_prompt
    assert "Civil Lines" not in str(chat.llm_calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["STOP", "unsubscribe", "message mat bhejo", "मैसेज मत भेजो", "நிறுத்துங்கள்"])
async def test_stop_is_confirmed_once_without_llm(text: str) -> None:
    chat = Conversation()
    await chat.say("Please change my delivery date", intent="reschedule")
    calls = len(chat.llm_calls)

    stopped = await chat.say(text)
    assert stopped["opted_out"] and stopped["status"] == "opted_out"
    assert stopped["outcome"].action is ActionType.OPT_OUT
    assert stopped["messages"][-1]["content"] in OPT_OUT_REPLIES.values()

    for later in ("hello?", "STOP"):
        assert (await chat.say(later))["messages"][-1]["role"] == "customer"
    assert len(chat.llm_calls) == calls


@pytest.mark.asyncio
async def test_abuse_is_closed_politely() -> None:
    chat = Conversation()
    result = await chat.say("you people are useless idiots", intent="abuse")
    assert result["outcome"].action is ActionType.CLOSE_POLITELY
    assert result["status"] == "resolved" and result["missing_fields"] == []
    assert "politely" in chat.reply_prompt
    assert result["messages"][-1]["content"] == REPLIES["en"]


@pytest.mark.asyncio
async def test_never_ordered_is_returned_after_a_yes() -> None:
    chat = Conversation()
    asked = await chat.say("I never ordered this", intent="not_ordered")
    assert asked["awaiting_confirmation"] and asked["outcome"] is None and chat.writes == []
    assert "Reply YES" in asked["messages"][-1]["content"]
    confirmed = await chat.say("Yes, correct")
    assert confirmed["outcome"].action is ActionType.RTO and confirmed["status"] == "resolved"


@pytest.mark.asyncio
async def test_discount_promise_from_llm_is_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(REPLIES, "hinglish", "Aapko 10% discount milega")
    result = await Conversation().say("kal bhejo", "hinglish", "reschedule", day_offset=1)
    assert result["messages"][-1]["content"] == FALLBACK_REPLIES[Language.HINGLISH]


# --- Confirm before write ----------------------------------------------------


def _written(chat: Conversation) -> list[ActionType]:
    return [proposed.action for proposed in chat.writes]


@pytest.mark.asyncio
async def test_changed_mind_before_confirming_writes_once() -> None:
    chat = Conversation()
    await chat.say("Tomorrow evening", intent="reschedule", day_offset=1, slot="evening")
    changed = await chat.say("no, morning", slot="morning")
    assert changed["pending_action"].entities.slot.value == "morning" and chat.writes == []
    assert "morning" in changed["messages"][-1]["content"]

    await chat.say("Yes, correct")
    await chat.say("ok")  # a second yes confirms nothing new
    assert _written(chat) == [ActionType.REATTEMPT]
    assert (chat.writes[0].entities.date, chat.writes[0].entities.slot.value) == ("2026-12-23", "morning")


@pytest.mark.asyncio
@pytest.mark.parametrize("question", ["How does prepaid work?", "Can I pay online? How does it work?"])
async def test_prepaid_question_does_not_write(question: str) -> None:
    chat = Conversation()
    asked = await chat.say(question, intent="prepaid")
    assert asked["pending_action"].action is ActionType.PREPAID and chat.writes == []
    again = await chat.say("ok, but how do I pay?", intent="prepaid")
    assert again["awaiting_confirmation"] and chat.writes == []
    await chat.say("kar do", "hinglish")
    assert _written(chat) == [ActionType.PREPAID]


@pytest.mark.asyncio
@pytest.mark.parametrize("no", ["no", "nahi", "नहीं", "no, leave it"])
async def test_no_drops_the_pending_action(no: str) -> None:
    chat = Conversation()
    await chat.say("I never ordered this", intent="not_ordered")
    dropped = await chat.say(no)
    assert dropped["pending_action"] is None and not dropped["awaiting_confirmation"]
    await chat.say("ok")
    assert chat.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["yes, I want it", "ok but don't return it", "yes?", "What is the cricket score?"])
async def test_return_needs_a_clear_yes(text: str) -> None:
    chat = Conversation()
    await chat.say("Take it back", intent="refusal")
    assert (await chat.say(text))["awaiting_confirmation"] and chat.writes == []


@pytest.mark.asyncio
async def test_yes_with_a_changed_detail_is_read_back_again() -> None:
    chat = Conversation()
    await chat.say("tomorrow evening", intent="reschedule", day_offset=1, slot="evening")
    assert (await chat.say("ok, morning", slot="morning"))["awaiting_confirmation"] and chat.writes == []
    await chat.say("yes please deliver tomorrow morning", intent="reschedule", day_offset=1, slot="morning")
    assert len(chat.writes) == 1


@pytest.mark.asyncio
async def test_confirming_the_next_day_checks_the_date_again() -> None:
    chat = Conversation()
    await chat.say("today evening", intent="reschedule", day_offset=0, slot="evening")
    late = await chat.say("yes", at="2026-12-23T09:00:00+05:30")
    assert late["validation_result"].errors == ["date_in_past"] and chat.writes == []


@pytest.mark.asyncio
async def test_llm_failure_while_waiting_repeats_the_read_back() -> None:
    chat = Conversation()
    await chat.say("tomorrow evening", intent="reschedule", day_offset=1, slot="evening")
    failed = await chat.say("hmm", intent="not-an-intent")
    assert failed["last_error"] and "Reply YES" in failed["messages"][-1]["content"]
    assert chat.writes == []


# --- Address -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_b17_address_roundtrip_then_slot_without_second_address_write() -> None:
    chat = Conversation()
    asked = await chat.say(
        "It is B-17, Green Park Extension, near SBI ATM, Mumbai 400021", intent="address_correction",
        address_line1="[ADDRESS_1]", landmark="SBI ATM", city="Mumbai", pincode="400021",
    )
    assert "B-17, Green Park Extension, SBI ATM, Mumbai, 400021" in asked["messages"][-1]["content"]
    # The LLM copies a wrong address from the chat. It must not replace the real one.
    await chat.say("yes please update", intent="address_correction", address_line1="Green Park")
    assert _written(chat) == [ActionType.ADDRESS_UPDATE]
    assert chat.writes[0].entities.address_line1 == "B-17, Green Park Extension"
    assert "time slot" in chat.reply_prompt

    slot = await chat.say("tomorrow evening", intent="address_correction", day_offset=1, slot="evening")
    assert slot["pending_action"].action is ActionType.REATTEMPT
    await chat.say("ok")
    assert _written(chat) == [ActionType.ADDRESS_UPDATE, ActionType.REATTEMPT]
    sent = str(chat.llm_calls)
    assert "B-17" not in sent and "Green Park" not in sent


@pytest.mark.asyncio
async def test_slot_given_with_the_address_is_read_back_next() -> None:
    chat = Conversation()
    await chat.say(
        "Flat 5, MG Road, Mumbai 400021, tomorrow evening", intent="address_correction",
        address_line1="[ADDRESS_1]", city="Mumbai", pincode="400021", day_offset=1, slot="evening",
    )
    saved = await chat.say("yes")
    assert saved["outcome"].action is ActionType.ADDRESS_UPDATE
    assert saved["pending_action"].action is ActionType.REATTEMPT
    assert saved["messages"][-1]["content"].startswith("Your address is updated.")
    await chat.say("yes")
    assert _written(chat) == [ActionType.ADDRESS_UPDATE, ActionType.REATTEMPT]


# --- Discounts and abuse -----------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["discount_request", "refusal", "other"])
async def test_discount_then_ok_never_returns_the_parcel(intent: str) -> None:
    chat = Conversation()
    refused = await chat.say("Give me 20% discount and I will accept", intent=intent)
    assert refused["outcome"].action is ActionType.NO_PROMISE and not refused["awaiting_confirmation"]
    after = await chat.say("ok", intent="refusal")
    assert after["missing_fields"] == ["date", "slot"]
    await chat.say("ok", intent="refusal")
    assert chat.writes == []


@pytest.mark.asyncio
async def test_discount_request_drops_a_pending_return() -> None:
    chat = Conversation()
    await chat.say("Take it back", intent="refusal")
    await chat.say("or give me a discount", intent="refusal")
    await chat.say("ok", intent="refusal")
    assert chat.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["abuse", "refusal", "other"])
@pytest.mark.parametrize(
    ("text", "language"), [("You people are useless idiots", "en"), ("तुम लोग बेकार हो, परेशान मत करो।", "hi")]
)
async def test_abuse_closes_without_a_return(text: str, language: str, intent: str) -> None:
    chat = Conversation()
    closed = await chat.say(text, language, intent)
    assert closed["outcome"].action is ActionType.CLOSE_POLITELY and closed["status"] == "resolved"
    assert not closed["awaiting_confirmation"] and chat.writes == []
