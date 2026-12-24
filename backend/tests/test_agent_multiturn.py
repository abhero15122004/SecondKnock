"""Multi-turn agent conversations with a deterministic mocked LLM."""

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
        self.graph = compile_agent_graph(self._llm, self._load, self._save)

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
    assert second["outcome"].action is ActionType.REATTEMPT
    assert second["messages"][-1]["content"] == REPLIES[language]
    assert len(second["messages"]) == 4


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
    assert result["outcome"].action is ActionType.REATTEMPT


@pytest.mark.asyncio
async def test_sunday_is_rejected_then_monday_accepted() -> None:
    chat = Conversation()
    first = await chat.say("Sunday", intent="reschedule", at=FRIDAY, day_offset=2, slot="evening")
    assert first["validation_result"].errors == ["sunday_not_allowed"]
    assert first["missing_fields"] == ["date"] and first["outcome"] is None
    assert "sunday_not_allowed" in chat.reply_prompt

    second = await chat.say("ok Monday", at=FRIDAY, day_offset=3)
    assert second["entities"].date == "2026-12-28"
    assert second["outcome"].action is ActionType.REATTEMPT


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
        "108, Civil Lines", "near City Hospital", "400013",
    )
    assert second["missing_fields"] == []
    assert second["outcome"].action is ActionType.ADDRESS_UPDATE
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
    assert asked["missing_fields"] == ["return_confirmation"] and asked["outcome"] is None
    assert "reply YES" in chat.reply_prompt
    confirmed = await chat.say("Yes, correct")
    assert confirmed["outcome"].action is ActionType.RTO and confirmed["status"] == "resolved"


@pytest.mark.asyncio
async def test_discount_promise_from_llm_is_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(REPLIES, "hinglish", "Aapko 10% discount milega")
    result = await Conversation().say("kal bhejo", "hinglish", "reschedule", day_offset=1)
    assert result["messages"][-1]["content"] == FALLBACK_REPLIES[Language.HINGLISH]
