"""End-to-end agent graph tests with a fake LLM (no OPENAI_API_KEY)."""

import asyncio
from datetime import datetime

import pytest

from app.agent.graph import compile_agent_graph
from app.agent.nodes import Extraction, resolve_date
from app.agent.prompts import FALLBACK_REPLIES, OPT_OUT_REPLIES, build_reply_prompt, build_system_prompt
from app.agent.safety import guard_outbound_reply
from app.agent.schemas import ActionType, BrandConfig, ExtractedEntities, Intent, Language

BRAND = BrandConfig(
    brand_id="b1", name="Acme", tone="friendly",
    allowed_actions=["reattempt", "address_update", "rto"], languages=list(Language),
)
TUESDAY = "2026-12-22T14:00:00+05:30"


class FakeLLM:
    """Returns queued extractions and one fixed reply, and records what it was sent."""

    def __init__(self, *turns, reply="Noted, thank you."):
        self.turns, self.reply, self.calls = list(turns), reply, []

    async def __call__(self, messages, schema=None):
        self.calls.append(messages)
        if schema is None:
            return self.reply
        turn = self.turns.pop(0)
        if isinstance(turn, Exception):
            raise turn
        language, intent, entities = turn
        return Extraction(language=language, intent=intent, entities=entities)


class Store:
    def __init__(self):
        self.data = {}

    async def load(self, key):
        return self.data.get(key)

    async def save(self, key, snapshot):
        self.data[key] = snapshot


def send(llm, text, store=None, timestamp=TUESDAY, **extra):
    store = store or Store()
    graph = compile_agent_graph(llm, store.load, store.save)
    message = {"role": "customer", "content": text, "timestamp": timestamp}
    state = {"conversation_id": "c1", "awb": "A1", "brand_config": BRAND, "messages": [message]}
    return asyncio.run(graph.ainvoke({**state, **extra}))


def test_reschedule_records_action():
    store, llm = Store(), FakeLLM(("hinglish", "reschedule", {"day_offset": 1, "slot": "evening"}))
    asked = send(llm, "kal shaam ko bhejo", store)
    assert asked["outcome"] is None and asked["awaiting_confirmation"]
    assert "23-12-2026 ko, shaam" in asked["messages"][-1]["content"]
    out = send(llm, "haan sahi hai", store)
    assert out["outcome"].action is ActionType.REATTEMPT
    assert (out["entities"].date, out["status"]) == ("2026-12-23", "resolved")
    assert out["messages"][-1] == {"role": "assistant", "content": "Noted, thank you."}


def test_stop_skips_llm_even_during_takeover():
    llm = FakeLLM()
    out = send(llm, "STOP", human_takeover=True)
    assert out["opted_out"] and out["status"] == "opted_out"
    assert llm.calls == [] and [m["role"] for m in out["messages"]] == ["customer", "assistant"]
    assert out["messages"][-1]["content"] == OPT_OUT_REPLIES[Language.EN]


def test_takeover_and_saved_opt_out_stay_silent():
    assert len(send(FakeLLM(), "hello", human_takeover=True)["messages"]) == 1
    store, llm = Store(), FakeLLM()
    send(llm, "stop", store)
    out = send(llm, "hello?", store, opted_out=False)
    assert out["opted_out"] and llm.calls == []


def test_llm_opt_out_is_confirmed_once():
    out = send(FakeLLM(("en", "opt_out", {})), "I never want to hear from you")
    assert out["opted_out"]
    assert [m["content"] for m in out["messages"][1:]] == [OPT_OUT_REPLIES[Language.EN]]


def test_known_fields_are_kept_across_turns():
    store = Store()
    llm = FakeLLM(
        ("en", "address_correction", {"address_line1": "[ADDRESS_1], [ADDRESS_2]"}),
        ("en", "other", {"city": "Bengaluru", "pincode": "560 001"}),
    )
    first = send(llm, "wrong address, it is Flat 204, MG Road", store)
    assert first["missing_fields"] == ["city", "pincode"] and first["outcome"] is None
    assert "Ask only for: city, pincode" in llm.calls[1][0][1]
    second = send(llm, "Bengaluru 560 001", store)
    assert second["missing_fields"] == [] and second["awaiting_confirmation"]
    assert "Flat 204, MG Road, Bengaluru, 560001" in second["messages"][-1]["content"]
    assert second["entities"].address_line1 == "Flat 204, MG Road"
    assert second["entities"].pincode == "560001"
    assert send(llm, "Yes, correct", store)["outcome"].action is ActionType.ADDRESS_UPDATE
    assert "MG Road" not in str(llm.calls)


def test_llm_never_sees_pii():
    llm = FakeLLM(("en", "address_correction", {"address_line1": "[ADDRESS_1], [ADDRESS_2]"}))
    send(llm, "Flat 204, MG Road. Call 9876543210 or a@b.com")
    sent = str(llm.calls)
    assert len(llm.calls) == 2
    assert not any(pii in sent for pii in ("204", "MG Road", "9876543210", "a@b.com"))


def test_invented_address_token_is_dropped():
    out = send(FakeLLM(("en", "address_correction", {"address_line1": "[ADDRESS_7]"})), "address is wrong")
    assert out["missing_fields"] == ["address_line1", "city", "pincode"]


def test_repeat_request_without_details_asks_again():
    store = Store()
    llm = FakeLLM(("en", "reschedule", {"day_offset": 1, "slot": "evening"}), ("en", "reschedule", {}),
                  ("en", "reschedule", {"day_offset": 2, "slot": "evening"}), ("en", "reschedule", {"slot": "morning"}))
    send(llm, "tomorrow", store)
    assert send(llm, "yes", store)["outcome"].action is ActionType.REATTEMPT
    assert send(llm, "change it again", store)["missing_fields"] == ["date", "slot"]
    assert send(llm, "day after tomorrow", store)["entities"].date == "2026-12-24"
    assert send(llm, "make it morning", store)["entities"].date == "2026-12-24"


def test_sunday_is_rejected_and_date_asked_again():
    out = send(FakeLLM(("en", "reschedule", {"day_offset": 2, "slot": "evening"})), "Sunday please",
               timestamp="2026-12-25T10:00:00")
    assert out["validation_result"].errors == ["sunday_not_allowed"]
    assert out["missing_fields"] == ["date"] and out["entities"].date is None


def test_action_not_allowed_by_brand():
    out = send(FakeLLM(("en", "prepaid", {})), "can I pay online")
    assert out["outcome"].action is ActionType.REDIRECT
    assert out["validation_result"].errors == ["action_not_allowed:prepaid"]


def test_refund_request_becomes_no_promise():
    out = send(FakeLLM(("en", "other", {})), "give me a refund")
    assert out["outcome"].action is ActionType.NO_PROMISE


@pytest.mark.parametrize("reply", ["आपको 10% छूट मिलेगी", "Sure, noted", "", "पता [REDACTED_ADDRESS]"])
def test_unsafe_or_wrong_script_reply_uses_fallback(reply):
    out = send(FakeLLM(("hi", "other", {}), reply=reply), "नमस्ते")
    assert out["messages"][-1]["content"] == FALLBACK_REPLIES[Language.HI]


def test_llm_failure_keeps_pending_question():
    store = Store()
    llm = FakeLLM(("hinglish", "reschedule", {}), TimeoutError("9876543210"),
                  ("hinglish", "reschedule", {"day_offset": 1, "slot": "evening"}))
    send(llm, "date badalni hai", store)
    failed = send(llm, "kal", store)
    assert failed["last_error"] == "llm_extract:TimeoutError"
    assert failed["messages"][-1]["content"] == FALLBACK_REPLIES[Language.HINGLISH]
    assert failed["missing_fields"] == ["date", "slot"]
    recovered = send(llm, "kal bhejo", store)
    assert recovered["last_error"] is None
    assert recovered["pending_action"].action is ActionType.REATTEMPT


@pytest.mark.parametrize(
    ("text", "entities", "expected"),
    [
        ("kal bhejna", {"day_offset": 1}, "2026-12-23"),
        ("parso", {"day_offset": 1}, "2026-12-24"),
        ("day after tomorrow", {"day_offset": 1}, "2026-12-24"),
        ("கொஞ்சம் நாளைக்கு", {"day_offset": 1}, "2026-12-23"),
        ("நாளை மறுநாள்", {"day_offset": 1}, "2026-12-24"),
        ("कल भेजो", {"day_offset": 1}, "2026-12-23"),
        ("Friday", {"date": "2026-12-26"}, "2026-12-25"),
        ("25 Dec", {"date": "2026-12-25"}, "2026-12-25"),
        ("kal koi nahi aaya", {}, None),
        ("kal nahi aaya, aaj bhejo", {"day_offset": 0}, "2026-12-22"),
        ("in 2 days", {"day_offset": 2}, "2026-12-24"),
    ],
)
def test_resolve_date(text, entities, expected):
    assert resolve_date(text, ExtractedEntities(**entities), datetime(2026, 12, 22, 14)) == expected


def test_day_uses_ist_timestamp():
    out = send(FakeLLM(("en", "reschedule", {"day_offset": 0})), "today", timestamp="2026-12-22T20:00:00Z")
    assert out["entities"].date == "2026-12-23"


@pytest.mark.parametrize("language", list(Language))
def test_fallbacks_are_safe_and_prompt_has_brand_config(language):
    assert guard_outbound_reply(FALLBACK_REPLIES[language])[0]
    prompt = build_reply_prompt(BRAND, language, "Ask only for: date.")
    assert all(part in prompt for part in ("friendly", "reattempt, address_update, rto", "en, hi, hinglish, ta"))
    assert "none" in build_system_prompt("now", None)
    assert "reschedule" in build_system_prompt("now", Intent.RESCHEDULE)


# --- Known city --------------------------------------------------------------


def _address(**entities):
    return ("en", "address_correction", {"address_line1": "[ADDRESS_1]", **entities})


def test_shipment_city_is_used_instead_of_asking():
    out = send(FakeLLM(_address(pincode="411002")), "it is 12 lotus villa, 411002",
               known_city="Pune", known_pincode="411001")
    assert out["missing_fields"] == [] and out["pending_action"].action is ActionType.ADDRESS_UPDATE
    assert out["entities"].city == "Pune"


def test_only_the_pincode_is_asked_when_the_city_is_known():
    store, llm = Store(), FakeLLM(_address(), ("en", "other", {"pincode": "411002"}))
    assert send(llm, "it is 12 lotus villa", store, known_city="Pune")["missing_fields"] == ["pincode"]
    assert send(llm, "411002", store, known_city="Pune")["entities"].city == "Pune"


def test_city_is_asked_when_the_pincode_is_from_elsewhere():
    known = {"known_city": "Pune", "known_pincode": "411001"}
    store = Store()
    llm = FakeLLM(_address(pincode="700001"), ("en", "other", {"city": "Kolkata"}))
    assert send(llm, "it is 12 lotus villa, 700001", store, **known)["missing_fields"] == ["city"]
    assert send(llm, "Kolkata", store, **known)["entities"].city == "Kolkata"


@pytest.mark.parametrize(("pincode", "city"), [
    ("400021", "Mumbai"), ("110016", "Delhi"), ("560038", "Bengaluru"), ("302001", "Jaipur"), ("641001", "Coimbatore"),
    ("226010", "Lucknow"), ("500001", "Hyderabad"), ("600001", "Chennai"), ("800001", "Patna"), ("411021", "Pune"),
])
def test_city_comes_from_a_pincode_in_another_pilot_city(pincode, city):
    known = {"known_city": "Kolkata", "known_pincode": "700001"}
    out = send(FakeLLM(_address(pincode=pincode)), f"it is 12 lotus villa, {pincode}", **known)
    assert out["missing_fields"] == [] and out["entities"].city == city
    assert out["pending_action"].action is ActionType.ADDRESS_UPDATE and city in out["messages"][-1]["content"]


def test_navi_mumbai_is_not_called_mumbai():
    known = {"known_city": "Pune", "known_pincode": "411001"}
    assert send(FakeLLM(_address(pincode="400703")), "12 lotus villa, 400703", **known)["missing_fields"] == ["city"]


@pytest.mark.parametrize(("second", "city", "missing"), [("560001", "Bengaluru", []), ("700001", None, ["city"])])
def test_filled_city_follows_a_corrected_pincode(second, city, missing):
    known, store = {"known_city": "Mumbai", "known_pincode": "400013"}, Store()
    llm = FakeLLM(_address(pincode="411021"), ("en", "address_correction", {"pincode": second}))
    assert send(llm, "it is 12 lotus villa, 411021", store, **known)["entities"].city == "Pune"
    out = send(llm, f"sorry, pincode is {second}", store, **known)
    assert out["entities"].city == city and out["missing_fields"] == missing


def test_city_typed_by_the_customer_stays_when_the_pincode_is_corrected():
    known, store = {"known_city": "Pune", "known_pincode": "411001"}, Store()
    llm = FakeLLM(_address(city="Thane", pincode="400601"), ("en", "address_correction", {"pincode": "400602"}))
    send(llm, "it is 12 lotus villa, Thane, 400601", store, **known)
    assert send(llm, "sorry, pincode is 400602", store, **known)["entities"].city == "Thane"


def test_customer_city_wins_over_the_shipment():
    out = send(FakeLLM(_address(city="Mumbai", pincode="400001")), "it is 12 lotus villa", known_city="Pune")
    assert out["entities"].city == "Mumbai"


@pytest.mark.parametrize("language", list(Language))
def test_opt_out_replies_are_safe(language):
    assert guard_outbound_reply(OPT_OUT_REPLIES[language])[0]
