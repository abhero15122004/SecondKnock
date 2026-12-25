"""Multi-turn agent conversations with a deterministic mocked LLM."""

from types import SimpleNamespace

import pytest

from app.agent.graph import compile_agent_graph
from app.agent.nodes import Extraction
from app.agent.prompts import CONTACT_CHANGE_REPLIES, FALLBACK_REPLIES, OPT_OUT_REPLIES, SIGN_OFF_REPLIES
from app.agent.schemas import ActionType, BrandConfig, Intent, Language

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
@pytest.mark.parametrize("text", ["yes?", "What is the cricket score?", "ok wait"])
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


# --- Thanks, closings and rejected returns -----------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["refusal", "other"])  # the LLM has mistaken these for a refusal
async def test_closing_words_never_start_a_return(intent: str) -> None:
    chat = Conversation()
    for text in ("theeke thank u", "nothing else bas ho gaya"):
        closed = await chat.say(text, "hinglish", intent)
        assert closed["pending_action"] is None and not closed["awaiting_confirmation"]
        assert closed["outcome"].action is ActionType.CLOSE_POLITELY and closed["status"] == "resolved"
        assert closed["messages"][-1]["content"] in SIGN_OFF_REPLIES.values()
    assert chat.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "language"),
    [
        ("Nahi nahi deliver kijiye", "hinglish"), ("no, deliver it", "en"), ("yes, I want it", "en"),
        ("wapas mat karo, bhej do", "hinglish"), ("नहीं नहीं, डिलीवर कर दीजिए", "hi"),
    ],
)
@pytest.mark.parametrize("intent", ["refusal", "not_ordered", "other", "reschedule"])
async def test_rejected_return_asks_for_a_delivery_slot(text: str, language: str, intent: str) -> None:
    chat = Conversation()
    assert (await chat.say("theek nahi hai", "hinglish", "refusal"))["awaiting_confirmation"]
    rejected = await chat.say(text, language, intent)
    assert rejected["pending_action"] is None and not rejected["awaiting_confirmation"]
    assert rejected["intent"] is Intent.RESCHEDULE and rejected["missing_fields"] == ["date", "slot"]
    assert "Ask only for: date, slot" in chat.reply_prompt

    await chat.say("kal shaam", "hinglish", day_offset=1, slot="evening")
    await chat.say("haan")
    assert _written(chat) == [ActionType.REATTEMPT]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["kuch mat badalna", "ok but don't return it", "nothing else, bas ho gaya"])
async def test_return_is_dropped_without_asking_again(text: str) -> None:
    chat = Conversation()
    await chat.say("Take it back", intent="refusal")
    dropped = await chat.say(text, intent="refusal")
    assert dropped["pending_action"] is None and not dropped["awaiting_confirmation"]
    await chat.say("ok")
    assert chat.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    ["no, return it", "nahi, wapas bhej do", "nahi chahiye", "don't deliver it", "deliver mat karo", "delivery nahi chahiye",
     "no no, I don't want it, send it back", "I did not order return it", "haan bhej do", "don't want it return it"],
)
async def test_a_repeated_refusal_keeps_the_return(text: str) -> None:
    chat = Conversation()
    await chat.say("Take it back", intent="refusal")
    kept = await chat.say(text, intent="refusal")
    assert kept["pending_action"].action is ActionType.RTO and chat.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["theeke thank u", "nothing else bas ho gaya", "ok bye", "ok", "धन्यवाद", "நன்றி", "no, that's all"])
async def test_closing_after_a_booking_stays_resolved(text: str) -> None:
    chat = Conversation()
    await chat.say("tomorrow evening", intent="reschedule", day_offset=1, slot="evening")
    booked = await chat.say("yes")
    assert booked["status"] == "resolved" and booked["outcome"].success
    calls = len(chat.llm_calls)
    closed = await chat.say(text, intent="refusal")
    assert closed["status"] == "resolved" and closed["outcome"].action is ActionType.REATTEMPT
    assert closed["messages"][-1]["content"] in SIGN_OFF_REPLIES.values()
    assert _written(chat) == [ActionType.REATTEMPT] and len(chat.llm_calls) == calls


@pytest.mark.asyncio
async def test_customer_can_still_change_the_booking_after_thanks() -> None:
    chat = Conversation()
    await chat.say("tomorrow evening", intent="reschedule", day_offset=1, slot="evening")
    await chat.say("yes")
    await chat.say("thank you")
    changed = await chat.say("Please change my delivery date", intent="reschedule")
    assert changed["status"] == "in_progress" and changed["missing_fields"] == ["date", "slot"]


@pytest.mark.asyncio
async def test_thanks_while_a_slot_is_missing_keeps_asking() -> None:
    chat = Conversation()
    await chat.say("tomorrow", intent="reschedule", day_offset=1)
    asked = await chat.say("ok thank you", intent="refusal")
    assert asked["missing_fields"] == ["slot"] and asked["status"] == "in_progress"


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["thanks but I don't want it", "bas cancel kar do", "Thank you, take it back, not needed"])
async def test_polite_refusal_is_still_a_refusal(text: str) -> None:
    refused = await Conversation().say(text, intent="refusal")
    assert refused["pending_action"].action is ActionType.RTO


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["not_ordered", "refusal"])  # wrong labels from the LLM
@pytest.mark.parametrize(
    ("text", "language", "entities"),
    [
        ("My brother ordered it, not me. Deliver it tomorrow evening", "en", {"day_offset": 1, "slot": "evening"}),
        ("I did not order it, my brother did. Tomorrow evening is fine", "en", {"day_offset": 1, "slot": "evening"}),
        ("Not me, my sister. Can you deliver it tomorrow?", "en", {"day_offset": 1}),
        ("Maine nahi, bhai ne order kiya tha, bhej do", "hinglish", {}),
        ("Maine nahi, bhai ne kiya tha, kal deliver kar dijiye", "hinglish", {"day_offset": 1}),
        ("मैंने नहीं, भाई ने ऑर्डर किया था, डिलीवर कर दीजिए", "hi", {}),
        ("நான் இல்லை, என் தம்பி ஆர்டர் செய்தான், டெலிவரி செய்யுங்கள்", "ta", {}),
    ],
)
async def test_delivery_request_never_becomes_a_return(text: str, language: str, entities: dict, intent: str) -> None:
    chat = Conversation()
    asked = await chat.say(text, language, intent, **entities)
    assert asked["intent"] is Intent.RESCHEDULE
    assert not asked["pending_action"] or asked["pending_action"].action is ActionType.REATTEMPT
    await chat.say("yes")
    assert ActionType.RTO not in _written(chat)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "entities"),
    [
        ("I never ordered this", {}),
        ("Why did you deliver it? I never ordered this", {}),
        ("Your delivery boy came but I did not order anything", {}),
        ("I didn't order it, don't deliver it tomorrow evening", {"day_offset": 1, "slot": "evening"}),
        ("I don't want it, don't come tomorrow evening", {"day_offset": 1, "slot": "evening"}),
        ("Nahi chahiye, kal shaam mat aana", {"day_offset": 1, "slot": "evening"}),
        ("My brother ordered it but he does not want it, send it back tomorrow evening", {"day_offset": 1, "slot": "evening"}),
        ("Maine order nahi kiya, wapas bhej do", {}),
        ("I don't want it, tomorrow I am away", {"day_offset": 1}),
    ],
)
@pytest.mark.parametrize("intent", ["not_ordered", "refusal"])
async def test_real_refusal_still_asks_about_a_return(text: str, entities: dict, intent: str) -> None:
    chat = Conversation()
    refused = await chat.say(text, "en", intent, **entities)
    assert refused["pending_action"].action is ActionType.RTO and chat.writes == []


PHONE_CHANGES = [
    ("my phone and whatsapp number are different", "en"),
    ("Sorry my phone and whatsapp number are different this is my whatsapp number", "en"),
    ("Please use my alternate number", "en"),
    ("You have the wrong number", "en"),
    ("Call this number", "en"),
    ("This is a whatsapp only number", "en"),
    ("Yeh number sirf WhatsApp ke liye hai", "hinglish"),
    ("Please call me on 9876543210", "en"),
    ("My phone number is different, I am not at home now", "en"),
    ("Mera phone number alag hai, ye WhatsApp number hai", "hinglish"),
    ("Mera number badal gaya hai", "hinglish"),
    ("मेरा फोन नंबर अलग है", "hi"),
    ("என் போன் நம்பர் வேற", "ta"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["other", "status_enquiry", "reschedule"])
@pytest.mark.parametrize(("text", "language"), PHONE_CHANGES)
async def test_phone_change_goes_to_a_person(text: str, language: str, intent: str) -> None:
    chat = Conversation()
    handed = await chat.say(text, language, intent)
    assert handed["human_takeover"] and handed["status"] == "escalated"
    assert handed["intent"] is Intent.OTHER and handed["missing_fields"] == []
    assert handed["messages"][-1]["content"] == CONTACT_CHANGE_REPLIES[Language(language)]
    assert chat.writes == [] and "9876543210" not in str(chat.llm_calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["address_correction", "landmark"])  # wrong labels from the LLM
async def test_phone_change_is_never_an_address_correction(intent: str) -> None:
    handed = await Conversation().say("my phone and whatsapp number are different", intent=intent)
    assert handed["human_takeover"] and handed["status"] == "escalated"
    assert handed["intent"] is not Intent.ADDRESS_CORRECTION and handed["pending_action"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["reschedule", "other", "address_correction"])
async def test_delivery_time_with_a_phone_change_is_still_booked(intent: str) -> None:
    chat = Conversation()
    text = "deliver tomorrow evening, btw my call number is different"
    asked = await chat.say(text, intent=intent, day_offset=1, slot="evening")
    assert asked["awaiting_confirmation"] and not asked["human_takeover"] and asked["contact_change"]
    assert "Our team will help update your contact number." in asked["messages"][-1]["content"]
    done = await chat.say("yes")
    assert done["contact_change"]
    assert done["status"] == "resolved" and _written(chat) == [ActionType.REATTEMPT]


@pytest.mark.asyncio
async def test_phone_change_during_a_booking_writes_nothing_unless_confirmed() -> None:
    chat = Conversation()
    await chat.say("tomorrow evening", intent="reschedule", day_offset=1, slot="evening")
    handed = await chat.say("wait, my phone number is wrong", intent="other")
    assert handed["human_takeover"] and handed["pending_action"] is None and chat.writes == []

    chat = Conversation()
    await chat.say("tomorrow evening", intent="reschedule", day_offset=1, slot="evening")
    booked = await chat.say("yes, call this number", intent="reschedule")
    assert _written(chat) == [ActionType.REATTEMPT] and not booked["human_takeover"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("My address and phone number are both wrong", "address_correction"),
        ("My flat number is different, call my phone", "address_correction"),
        ("Mera phone number aur pata dono galat hai", "address_correction"),
        ("My phone was off yesterday", "other"),
        ("When will my new phone arrive?", "status_enquiry"),
        ("What is my order number? The old message is gone", "status_enquiry"),
        ("Wrong number, I never ordered this", "not_ordered"),
    ],
)
async def test_other_messages_are_not_taken_for_a_phone_change(text: str, intent: str) -> None:
    result = await Conversation().say(text, intent=intent)
    assert not result["human_takeover"] and result["intent"] is Intent(intent)
    assert result["contact_change"] is ("phone number" in text)  # still noted next to a wrong address


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "language", "note"),
    [
        ("tomorrow afternoon, use a different number 9876543210", "en", "contact number"),
        ("kal dopahar ko, dusre number pe call karna", "hinglish", "contact number"),
        ("कल दोपहर को, दूसरे नंबर पर कॉल करना", "hi", "संपर्क नंबर"),
        ("நாளை மதியம், வேற நம்பர்ல கூப்பிடுங்க", "ta", "தொடர்பு எண்"),
    ],
)
async def test_booking_notes_the_other_number_without_showing_it(text: str, language: str, note: str) -> None:
    chat = Conversation()
    asked = await chat.say(text, language, "reschedule", day_offset=1, slot="afternoon")
    reply = asked["messages"][-1]["content"]
    assert asked["awaiting_confirmation"] and asked["contact_change"] and note in reply
    assert "9876543210" not in reply + str(chat.llm_calls)


@pytest.mark.asyncio
async def test_plain_booking_has_no_contact_note() -> None:
    asked = await Conversation().say("tomorrow evening", intent="reschedule", day_offset=1, slot="evening")
    assert not asked["contact_change"] and "contact number" not in asked["messages"][-1]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "ok let me check", "yes let me ask my wife first", "ok I will tell you later", "ok maybe", "sure, later",
    "ok who is this", "haan dekhta hoon", "haan sochta hoon", "ठीक है बाद में बताता हूँ", "சரி, பிறகு சொல்கிறேன்",
])
async def test_undecided_yes_books_nothing(text) -> None:
    chat = Conversation()
    await chat.say("tomorrow evening", intent="reschedule", day_offset=1, slot="evening")
    held = await chat.say(text)
    assert chat.writes == [] and held["awaiting_confirmation"]
    await chat.say("yes")
    assert [w.action for w in chat.writes] == [ActionType.REATTEMPT]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "yes please deliver tomorrow", "ok book it", "yes, tomorrow evening works", "ok thanks", "sure, noted", "haan bhej do",
    "haan bhai kal shaam ko aa jao", "yes I will be at home", "हाँ, कल शाम को भेज दीजिए", "ஆம், நாளை மாலை வாருங்கள்",
    "yes, my phone number is different now",
])
async def test_clear_yes_with_more_words_books(text) -> None:
    chat = Conversation()
    await chat.say("tomorrow evening", intent="reschedule", day_offset=1, slot="evening")
    await chat.say(text)
    assert [w.action for w in chat.writes] == [ActionType.REATTEMPT]


@pytest.mark.asyncio
async def test_undecided_yes_returns_nothing() -> None:
    chat = Conversation()
    await chat.say("I don't want it", intent="refusal")
    await chat.say("ok I will think about the return")
    assert chat.writes == []
    await chat.say("yes, return it", intent="refusal")
    assert [w.action for w in chat.writes] == [ActionType.RTO]


@pytest.mark.asyncio
@pytest.mark.parametrize(("hour", "slot", "missing"), [
    (11, "morning", []), (12, "morning", ["slot"]), (16, "afternoon", []), (17, "afternoon", ["slot"]),
    (20, "evening", []), (21, "evening", ["date", "slot"]),
])
async def test_a_slot_of_today_that_is_over_is_not_offered(hour, slot, missing) -> None:
    chat = Conversation()
    result = await chat.say(
        f"today {slot}", intent="reschedule", at=f"2026-12-22T{hour}:00:00+05:30", day_offset=0, slot=slot
    )
    assert result["missing_fields"] == missing and result["awaiting_confirmation"] is (not missing)


@pytest.mark.asyncio
async def test_a_late_yes_does_not_book_a_slot_that_is_over() -> None:
    chat = Conversation()
    await chat.say("today morning", intent="reschedule", at="2026-12-22T11:00:00+05:30", day_offset=0, slot="morning")
    await chat.say("yes", at="2026-12-22T15:00:00+05:30")
    assert chat.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["other", "status_enquiry", "reschedule", "prepaid"])
@pytest.mark.parametrize("text", [
    "नकद नहीं था। क्या मैं ऑनलाइन भुगतान कर सकता हूँ?", "No cash. Can I pay online?", "PAY ONLINE", "ONLINE PAYMENT",
    "ऑनलाइन पेमेंट", "ஆன்லைன் பேமெண்ட்", "cash nahi hai, online payment karna hai", "Can I pay by UPI?",
])
async def test_online_payment_is_seen_whatever_the_llm_calls_it(text, label) -> None:
    chat = Conversation()
    assert (await chat.say(text, intent=label))["pending_action"].action is ActionType.PREPAID
    await chat.say("हाँ, सही है")
    assert [w.action for w in chat.writes] == [ActionType.PREPAID]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "I can't pay online", "online payment nahi karna", "I already paid online", "ऑनलाइन पेमेंट नहीं करना", "I will pay cash",
])
async def test_no_wish_to_pay_online_changes_nothing(text) -> None:
    assert (await Conversation().say(text))["pending_action"] is None


@pytest.mark.asyncio
async def test_day_and_slot_with_online_payment_still_book_the_slot() -> None:
    result = await Conversation().say(
        "I will pay online, come tomorrow evening", intent="reschedule", day_offset=1, slot="evening"
    )
    assert result["pending_action"].action is ActionType.REATTEMPT


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "Maine order hi nahi kiya. Cancel karo", "Aaj match kaun jeeta?", "Discount do toh le lunga",
    "Sorry phone band tha. kal dopahar ko bhej do", "Flat 302, Reliance Fresh ke paas, bhaiya", "Haan sahi hai",
    "Tum log bekaar ho", "Rehne do, no more help",
])
async def test_hinglish_is_answered_in_hinglish_when_the_llm_says_english(text) -> None:
    assert (await Conversation().say(text, language="en"))["language"] is Language.HINGLISH


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "hi, please do deliver tomorrow", "The main gate is next to the band stand", "Leave it on the door mat",
    "Near Chai ki Tapri, MG Road", "Ram Kumar, 12 Gandhi Nagar, Pune 411001", "Yes, that is correct",
])
async def test_english_stays_english(text) -> None:
    assert (await Conversation().say(text, language="en"))["language"] is Language.EN


@pytest.mark.asyncio
async def test_language_of_script_menu_and_stop() -> None:
    assert (await Conversation().say("मुझे कल चाहिए", language="en"))["language"] is Language.HI
    chat = Conversation()
    await chat.say("Hello there", language="en")
    stopped = await chat.say("mujhe message mat karo")
    assert stopped["messages"][-1]["content"] == OPT_OUT_REPLIES[Language.HINGLISH]


ABUSIVE = [
    ("ok whatever, you people are idiots", "en"),
    ("haan bhai theek hai par tum log chutiye ho", "hinglish"),
    ("अरे भाई, तुम लोग बेवकूफ हो", "hi"),
    ("சரி, நீங்க எல்லாம் முட்டாள்", "ta"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["other", "reschedule", "refusal", "address_correction", "prepaid", "not_ordered"])
@pytest.mark.parametrize(("text", "language"), ABUSIVE)
async def test_abuse_closes_politely_whatever_the_llm_says(text: str, language: str, label: str) -> None:
    chat = Conversation()
    result = await chat.say(text, language, label)
    assert result["intent"] is Intent.ABUSE and (result["language"] or Language.EN) is Language(language)
    assert result["outcome"].action is ActionType.CLOSE_POLITELY and result["status"] == "resolved"
    assert result["pending_action"] is None and result["missing_fields"] == [] and chat.writes == []
    assert len(result["messages"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("text", "language"), [*ABUSIVE, ("yes, correct, you idiots", "en"), ("haan bhej do saale kutte", "hinglish")])
async def test_abuse_drops_the_action_waiting_for_a_yes(text: str, language: str) -> None:
    chat = Conversation()
    assert (await chat.say("tomorrow evening", language, "reschedule", day_offset=1, slot="evening"))["awaiting_confirmation"]
    result = await chat.say(text, language, "reschedule")
    assert result["outcome"].action is ActionType.CLOSE_POLITELY
    assert result["pending_action"] is None and not result["awaiting_confirmation"]
    await chat.say("yes", language)  # a later yes must not bring the dropped booking back
    assert chat.writes == []


@pytest.mark.asyncio
async def test_stop_wins_over_abuse() -> None:
    chat = Conversation()
    result = await chat.say("STOP messaging me you idiots")
    assert result["opted_out"] and result["messages"][-1]["content"] == OPT_OUT_REPLIES[Language.EN]


@pytest.mark.asyncio
async def test_customer_can_still_book_after_abuse() -> None:
    chat = Conversation()
    await chat.say("you idiots", intent="abuse")
    await chat.say("ok sorry, tomorrow evening", intent="reschedule", day_offset=1, slot="evening")
    await chat.say("yes")
    assert [w.action for w in chat.writes] == [ActionType.REATTEMPT]


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["abuse", "reschedule", "other", "refusal"])
@pytest.mark.parametrize(("text", "language"), [
    ("You idiots, deliver tomorrow evening", "en"),
    ("saale kutte, kal shaam ko bhej do", "hinglish"),
    ("बेवकूफ लोग, कल शाम को भेज दो", "hi"),
    ("முட்டாள்களா, நாளை மாலை கொண்டு வாங்க", "ta"),
])
async def test_abuse_with_a_day_and_slot_is_read_back(text: str, language: str, label: str) -> None:
    chat = Conversation()
    result = await chat.say(text, language, label, day_offset=1, slot="evening")
    assert result["awaiting_confirmation"] and result["pending_action"].action is ActionType.REATTEMPT
    assert "23-12-2026" in result["messages"][-1]["content"] and chat.writes == []
    await chat.say("yes", language)
    assert [(w.action, w.entities.date) for w in chat.writes] == [(ActionType.REATTEMPT, "2026-12-23")]


@pytest.mark.asyncio
async def test_abusive_yes_with_the_same_slot_is_read_back_again() -> None:
    chat = Conversation()
    await chat.say("tomorrow evening", intent="reschedule", day_offset=1, slot="evening")
    result = await chat.say("yes tomorrow evening you idiots", intent="reschedule", day_offset=1, slot="evening")
    assert result["awaiting_confirmation"] and chat.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("text", "entities"), [
    ("come tomorrow you idiots", {"day_offset": 1}),
    ("evening, you idiots", {"slot": "evening"}),
    ("you idiots, return it, don't come tomorrow evening", {"day_offset": 1, "slot": "evening"}),
    ("idiots, it is 12 MG Road 411001, tomorrow evening",
     {"day_offset": 1, "slot": "evening", "address_line1": "[ADDRESS_1]", "pincode": "411001"}),
])
async def test_abuse_without_a_clear_delivery_closes(text: str, entities: dict) -> None:
    chat = Conversation()
    result = await chat.say(text, intent="reschedule", **entities)
    assert result["outcome"].action is ActionType.CLOSE_POLITELY and chat.writes == []
    assert result["entities"].slot is None and result["entities"].date is None


@pytest.mark.asyncio
async def test_abuse_with_a_sunday_asks_for_another_day() -> None:
    chat = Conversation()
    result = await chat.say("Sunday evening, idiots", intent="reschedule", at=FRIDAY, day_offset=2, slot="evening")
    assert result["missing_fields"] == ["date"] and chat.writes == []


@pytest.mark.asyncio
async def test_abuse_closes_when_the_llm_is_down() -> None:
    chat = Conversation()

    async def broken(messages, schema=None):
        raise RuntimeError("down")

    chat.graph = compile_agent_graph(broken, chat._load, chat._save, chat._execute)
    result = await chat.say("You idiots, deliver tomorrow evening")
    assert result["outcome"].action is ActionType.CLOSE_POLITELY and chat.writes == []


# --- Wrong pincode -----------------------------------------------------------


async def _asked_for_pincode() -> Conversation:
    chat = Conversation()
    result = await chat.say(
        "Address is wrong, it is 108, Civil Lines, Bengaluru", intent="address_correction",
        address_line1="[ADDRESS_1]", city="Bengaluru",
    )
    assert result["missing_fields"] == ["pincode"]
    assert "provided is invalid" not in chat.reply_prompt  # none was given yet
    return chat


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["address_correction", "other", "status_enquiry", "reschedule"])
@pytest.mark.parametrize(("text", "extracted"), [
    ("56004", "56004"), ("56004", None), ("5600431", "560043"), ("pincode is 5600", "5600"), ("056004", "056004"),
])
async def test_wrong_pincode_is_asked_again(monkeypatch, text, extracted, label) -> None:
    chat = await _asked_for_pincode()
    monkeypatch.setitem(REPLIES, "en", "Thank you! We will proceed with the delivery to pincode 56004.")
    result = await chat.say(text, intent=label, pincode=extracted)
    reply = result["messages"][-1]["content"]
    assert "valid 6-digit pincode" in reply and "proceed with" not in reply
    assert "The pincode provided is invalid or incomplete." in chat.reply_prompt
    assert result["missing_fields"] == ["pincode"] and result["entities"].pincode is None
    assert result["entities"].address_line1 == "108, Civil Lines" and chat.writes == []

    fixed = await chat.say("560043", pincode="560043")
    assert fixed["pending_action"].action is ActionType.ADDRESS_UPDATE
    assert fixed["entities"].pincode == "560043"


@pytest.mark.asyncio
async def test_good_llm_reply_to_a_wrong_pincode_is_kept(monkeypatch) -> None:
    chat = await _asked_for_pincode()
    good = "Sorry, a pincode must have 6 digits. Could you send the correct one?"
    monkeypatch.setitem(REPLIES, "en", good)
    assert (await chat.say("56004", pincode="56004"))["messages"][-1]["content"] == good


@pytest.mark.asyncio
@pytest.mark.parametrize(("language", "text", "six"), [
    ("hi", "पिनकोड 56004 है", "6 अंकों"), ("hinglish", "pincode 56004 hai", "6-digit"), ("ta", "பின்கோடு 56004", "6 இலக்க"),
])
async def test_wrong_pincode_in_other_languages(language, text, six) -> None:
    chat = Conversation()
    result = await chat.say(text, language, "address_correction", pincode="56004")
    assert result["language"] is Language(language) and six in result["messages"][-1]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("reply", "kept"), [
    ("Your delivery is confirmed for tomorrow.", False),
    ("We will proceed with the delivery.", False),
    ("Once confirmed, we will book it. Which time slot suits you?", True),
    ("Morning, afternoon or evening?", True),
])
async def test_reply_cannot_claim_success_while_a_detail_is_missing(monkeypatch, reply, kept) -> None:
    monkeypatch.setitem(REPLIES, "en", reply)
    result = await Conversation().say("tomorrow please", intent="reschedule", day_offset=1)
    assert result["missing_fields"] == ["slot"]
    assert result["messages"][-1]["content"] == (reply if kept else "Please send: time slot.")
