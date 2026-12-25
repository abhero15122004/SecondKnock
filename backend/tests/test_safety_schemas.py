"""Tests for safety guardrails and agent schemas."""

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from app.agent.safety import (
    SAFE_FALLBACK_REPLY,
    detect_abuse_intent,
    detect_stop_intent,
    guard_outbound_reply,
    is_offer_request,
    mask_pii,
    mask_pii_with_map,
    merge_unit,
    drop_copied,
    restore_address,
    split_landmark,
    validate_reattempt_date,
)
from app.agent.schemas import ActionType, BrandConfig, DeliverySlot, ExtractedEntities, ProposedAction

TUESDAY = datetime(2026, 12, 22, 14, 0)
FRIDAY = datetime(2026, 12, 25, 10, 0)


@pytest.mark.parametrize(
    ("text", "secret", "token"),
    [
        ("Call me at 9167021521", "9167021521", "[REDACTED_PHONE]"),
        ("Call +91-91670 21521 now", "91670", "[REDACTED_PHONE]"),
        ("Mail ravi.k@example.com", "ravi.k@example.com", "[REDACTED_EMAIL]"),
        ("Pay to ravi@okaxis", "ravi@okaxis", "[REDACTED_UPI]"),
        ("Card 4111-1111-1111-1111", "1111", "[REDACTED_CARD]"),
        ("Flat 12B is home", "12B", "[REDACTED_ADDRESS]"),
        ("Come to MG Road", "MG Road", "[REDACTED_ADDRESS]"),
        ("108, Civil Lines, 400013", "Civil Lines", "[REDACTED_ADDRESS]"),
        ("108, Indiranagar, Bengaluru", "Indiranagar", "[REDACTED_ADDRESS]"),
    ],
)
def test_mask_pii_redacts(text: str, secret: str, token: str) -> None:
    masked = mask_pii(text)
    assert secret not in masked
    assert token in masked


def test_mask_pii_keeps_pincode_and_dates() -> None:
    assert mask_pii("108, Civil Lines, 400013").endswith("400013")
    for text in ("deliver on 25, December", "come 23, Wednesday please", "I ordered 2, not 3"):
        assert mask_pii(text) == text


@pytest.mark.parametrize(
    "text", ["STOP", "stop messages", "unsubscribe", "mat bhejo", "band karo", "मैसेज मत भेजो", "நிறுத்துங்கள்"]
)
def test_detect_stop_intent(text: str) -> None:
    assert detect_stop_intent(text)


@pytest.mark.parametrize("text", ["near the bus stop", "parcel kal bhejo", "deliver tomorrow"])
def test_detect_stop_intent_ignores_delivery_text(text: str) -> None:
    assert not detect_stop_intent(text)


@pytest.mark.parametrize(
    "text",
    ["We will refund you", "Here is a discount", "20% off for you", "Apply coupon NEW20", "Free delivery today"],
)
def test_guard_blocks_unauthorized_promises(text: str) -> None:
    assert guard_outbound_reply(text) == (False, SAFE_FALLBACK_REPLY)


def test_guard_passes_safe_reply_unchanged() -> None:
    text = "Your reattempt request for 2026-12-23 is noted."
    assert guard_outbound_reply(text) == (True, text)


@pytest.mark.parametrize("day", [22, 23, 24, 25])
def test_reattempt_date_accepts_today_to_plus_three(day: int) -> None:
    assert validate_reattempt_date(f"2026-12-{day}", TUESDAY).is_valid


@pytest.mark.parametrize(
    ("date_str", "now", "errors"),
    [
        ("2026-12-26", TUESDAY, ["date_beyond_window"]),
        ("2026-12-21", TUESDAY, ["date_in_past"]),
        ("2026-12-27", FRIDAY, ["sunday_not_allowed"]),
        ("2026-12-27", TUESDAY, ["date_beyond_window", "sunday_not_allowed"]),
        ("tomorrow", TUESDAY, ["invalid_date_format"]),
    ],
)
def test_reattempt_date_rejections(date_str: str, now: datetime, errors: list[str]) -> None:
    result = validate_reattempt_date(date_str, now)
    assert not result.is_valid
    assert result.errors == errors


def test_reattempt_window_uses_ist_day() -> None:
    utc_evening = datetime(2026, 12, 22, 19, 0, tzinfo=timezone.utc)  # 00:30 IST on the 23rd
    assert not validate_reattempt_date("2026-12-22", utc_evening).is_valid
    assert validate_reattempt_date("2026-12-26", utc_evening).is_valid


def test_schemas_coerce_enums_and_reject_bad_values() -> None:
    entities = ExtractedEntities(date="2026-12-23", slot="evening")
    assert entities.slot is DeliverySlot.EVENING and entities.pincode is None
    assert ProposedAction(action="rto").action is ActionType.RTO
    for bad in ({"date": "23-12-2026"}, {"date": "2026-02-30"}, {"slot": "night"}):
        with pytest.raises(ValidationError):
            ExtractedEntities(**bad)
    with pytest.raises(ValidationError):
        BrandConfig(brand_id="b", name="n", tone="t", allowed_actions=["refund"], languages=["en"])


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("108, civil lines", "[REDACTED_ADDRESS]"),
        ("108, civil lines, 400013", "[REDACTED_ADDRESS], 400013"),
        ("flat 12, mg road", "[REDACTED_ADDRESS], [REDACTED_ADDRESS]"),
        ("sector 21, noida", "[REDACTED_ADDRESS], noida"),
        ("flat 5 rajiv gandhi nagar", "[REDACTED_ADDRESS] [REDACTED_ADDRESS]"),
        ("12 lotus villa, pune 411001", "[REDACTED_ADDRESS], pune 411001"),
        ("108, koramangala, bangalore", "[REDACTED_ADDRESS], bangalore"),
        ("108, old temple area 400013", "[REDACTED_ADDRESS] 400013"),
        ("8-2-120 jubilee hills road", "[REDACTED_ADDRESS]"),
        ("2026-12-23 mg road", "2026-12-23 [REDACTED_ADDRESS]"),
        ("mg road 2 baje", "[REDACTED_ADDRESS] 2 baje"),
    ],
)
def test_mask_pii_redacts_lowercase_addresses(text: str, expected: str) -> None:
    assert mask_pii(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "411001 par bhejo", "23-12-2026 ko aana", "deliver on 23 dec evening", "25, december",
        "kal 5 baje shaam ko", "2 days baad bhejo", "2, haan, ok", "24 ko main available hoon",
        "10 minutes main aata hoon", "24 ko market jaunga", "order 12345 kal bhejo",
    ],
)
def test_mask_pii_keeps_lowercase_dates_and_replies(text: str) -> None:
    assert mask_pii(text) == text


@pytest.mark.parametrize(
    "landmark", ["SBI Bank", "Hanuman Mandir", "Government School", "Reliance Fresh", "near the bus stop"]
)
def test_public_landmarks_stay_readable(landmark: str) -> None:
    """Deliberate, and open for legal review: the agent needs landmarks to correct addresses."""
    assert mask_pii(f"flat 12, mg road, {landmark}, 411001") == (
        f"[REDACTED_ADDRESS], [REDACTED_ADDRESS], {landmark}, 411001"
    )


# --- Reversible address masking ----------------------------------------------


@pytest.mark.parametrize("text", ["B-17", "House no is B-17", "b-17 green park extension", "B-17, Green Park Extension"])
def test_letter_house_number_is_masked_whole(text: str) -> None:
    masked = mask_pii(text)
    assert "17" not in masked and "b-" not in masked.lower()
    assert "17" not in mask_pii_with_map(text)[0]


@pytest.mark.parametrize(
    "line1",
    [
        "B-17, Green Park Extension",
        "Flat 302, Shanti Apartments, Sector 21",
        "House 14, 2nd Cross, Kamaraj Nagar",
        "Plot 9, Lane 4, Shivaji Colony",
    ],
)
def test_address_survives_dropped_and_reordered_tokens(line1: str) -> None:
    masked, token_map = mask_pii_with_map(f"The address is wrong. It is {line1}, near SBI ATM, pincode 560038")
    tokens = list(token_map)
    assert tokens == [f"[ADDRESS_{n}]" for n in range(1, len(tokens) + 1)]
    assert all(part not in masked for part in line1.split(", "))
    for value in (", ".join(tokens), ", ".join(reversed(tokens)), tokens[0], f"{tokens[-1]}, near SBI ATM, 560038"):
        assert restore_address(value, masked, token_map, landmark="SBI ATM") == line1


@pytest.mark.parametrize(
    ("address", "landmark", "expected"),
    [
        ("[ADDRESS_1], [ADDRESS_2], Reliance Fresh ke paas", None, ("[ADDRESS_1], [ADDRESS_2]", "Reliance Fresh")),
        ("[ADDRESS_1], Government school के पास", None, ("[ADDRESS_1]", "Government school")),
        ("[ADDRESS_1], Apollo Pharmacy அருகில்", None, ("[ADDRESS_1]", "Apollo Pharmacy")),
        ("[ADDRESS_1] SBI ATM ke paas, Andheri East", None, ("[ADDRESS_1], Andheri East", "SBI ATM")),
        ("[ADDRESS_1], HDFC Bank ke saamne", None, ("[ADDRESS_1]", "HDFC Bank ke saamne")),
        ("[ADDRESS_1], opposite City Mall", None, ("[ADDRESS_1]", "opposite City Mall")),
        ("SBI ATM ke paas", None, (None, "SBI ATM")),
        ("[ADDRESS_1], near City Mall", None, ("[ADDRESS_1]", "City Mall")),
        ("[ADDRESS_1]", "near City Mall", ("[ADDRESS_1]", "City Mall")),
        ("[ADDRESS_1], Rose Villa", "SBI ATM ke paas", ("[ADDRESS_1], Rose Villa", "SBI ATM")),
        ("[ADDRESS_1], Rose Villa", None, ("[ADDRESS_1], Rose Villa", None)),
        ("[ADDRESS_1] ke paas", None, ("[ADDRESS_1] ke paas", None)),  # hidden text stays in the address
        (None, None, (None, None)),
    ],
)
def test_landmark_is_moved_out_of_the_address_line(address, landmark, expected) -> None:
    assert split_landmark(address, landmark) == expected


@pytest.mark.parametrize("near", ["Reliance Fresh ke paas", "Government school के पास"])
def test_misplaced_landmark_does_not_reach_the_street_line(near) -> None:
    masked, token_map = mask_pii_with_map(f"Flat 302, Shanti Apartments, Sector 21, {near}, pincode 226010")
    line, landmark = split_landmark(f"[ADDRESS_1], [ADDRESS_2], [ADDRESS_3], {near}", None)
    assert restore_address(line, masked, token_map, landmark=landmark) == "Flat 302, Shanti Apartments, Sector 21"
    assert near.startswith(landmark)


@pytest.mark.parametrize(
    ("new", "known", "expected"),
    [
        ("Flat 14", "Flat 12, Rose Villa, Sector 21", "Flat 14, Rose Villa, Sector 21"),
        ("house no 9A", "House 9, Lake View Colony", "house no 9A, Lake View Colony"),
        ("Flat 14, Green Park", "Flat 12, Rose Villa", "Flat 14, Green Park"),  # a full new address
        ("Plot 3", "Flat 12, Rose Villa", "Plot 3"),  # a different kind of place
        ("Green Park", "Flat 12, Rose Villa", "Green Park"),
        ("Flat 14", None, "Flat 14"),
    ],
)
def test_corrected_house_number_keeps_the_rest_of_the_line(new, known, expected) -> None:
    assert merge_unit(new, known) == expected


READ_BACK = "Please check: new delivery address [REDACTED_ADDRESS], City Mall, Pune, 400021. Reply YES to confirm."


@pytest.mark.parametrize(
    ("value", "masked", "kept"),
    [
        ("[REDACTED_ADDRESS], City Mall, Pune", "Nahi, pincode 400051 hai", None),
        ("[REDACTED_ADDRESS] City Mall", "No, the pincode is 400051", None),
        ("City Mall Pune", "No, the pincode is 400051", None),
        ("Pune", "It is in pune", "Pune"),  # the customer repeated it
        ("Mumbai", "No, Mumbai", "Mumbai"),
        ("[ADDRESS_1], City Mall", "No, [ADDRESS_1]", "[ADDRESS_1]"),
        ("[ADDRESS_1], [ADDRESS_2]", "No, [ADDRESS_1], [ADDRESS_2]", "[ADDRESS_1], [ADDRESS_2]"),
        ("Green Park", "नहीं, ग्रीन पार्क", "Green Park"),  # transliterated by the LLM, not copied from us
        ("Pun", "x", "Pun"),  # whole words only
        (None, "x", None),
    ],
)
def test_details_copied_from_our_own_message_are_dropped(value, masked, kept) -> None:
    assert drop_copied(value, masked, READ_BACK) == kept
    assert drop_copied(value, masked, "") == value


def test_only_the_address_the_llm_chose_is_restored() -> None:
    masked, token_map = mask_pii_with_map("Not Flat 12, MG Road. Send it to Flat 14, Park Street please")
    assert len(token_map) == 4
    assert restore_address("[ADDRESS_3]", masked, token_map) == "Flat 14, Park Street"
    assert restore_address("[ADDRESS_9]", masked, token_map) is None


def test_typed_token_and_phone_are_not_restored() -> None:
    masked, token_map = mask_pii_with_map("[ADDRESS_1] Flat 5, call 9876543210")
    assert "9876543210" not in masked and "9876543210" not in str(token_map)
    assert token_map == {"[ADDRESS_1]": "Flat 5"}


# --- STOP, offers and abuse --------------------------------------------------


@pytest.mark.parametrize(
    "text", ["dont call me", "Don't call me!", "Don\u2019t call me", "leave me alone", "mujhe pareshan mat karo"]
)
def test_new_stop_phrases(text: str) -> None:
    assert detect_stop_intent(text)


@pytest.mark.parametrize("text", ["don't call me before 5, deliver tomorrow", "dont call me now", "leave it with the guard"])
def test_call_timing_is_not_an_opt_out(text: str) -> None:
    assert not detect_stop_intent(text)


@pytest.mark.parametrize(
    "text",
    [
        "I will give you Rs 50 less", "50 rupees less for you", "You will get 100 rupees back",
        "Your money will be returned in 3 days", "Aapka paisa wapas milega",
    ],
)
def test_guard_blocks_new_promises(text: str) -> None:
    assert not guard_outbound_reply(text)[0]


@pytest.mark.parametrize(
    "text",
    [
        "Call mat karna, seedha kal shaam ko aa jao", "call mat karna seedha aa jao", "Call mat karo, kal bhej do",
        "Kal subah bhej dena, call mat karna", "Don't call me, just come tomorrow evening",
        "Dont call me. Deliver it tomorrow morning", "Please don't call me, leave it with the guard",
    ],
)
def test_no_call_but_deliver_is_not_an_opt_out(text: str) -> None:
    assert not detect_stop_intent(text)


@pytest.mark.parametrize(
    "text",
    [
        "Call mat karna", "call mat karo mujhe", "Don't call me", "Don't call me, I don't want the delivery",
        "Don't call me and don't come", "Call mat karo, parcel mat bhejo", "Don't call me, send it back",
        "Don't call me, I will come to your office", "Don't call me or message me, just deliver it",
        "Message mat karo, kal bhej do", "Call mat karna, message mat karna, seedha aa jao",
        "STOP. Just deliver it", "Don't call me, just deliver it and stop messaging", "Leave me alone, just come tomorrow",
    ],
)
def test_real_opt_outs_still_count(text: str) -> None:
    assert detect_stop_intent(text)


@pytest.mark.parametrize(
    "text",
    ["No more messages please", "no more msgs", "Ok, no more messages", "please no more messages!",
     "मुझे परेशान मत करो", "मुझे और परेशान मत करो।", "Rehne do, no more msgs"],
)
def test_no_more_messages_is_an_opt_out(text: str) -> None:
    assert detect_stop_intent(text)


@pytest.mark.parametrize(
    "text",
    ["I got no more messages from you, where is my parcel?", "No more messages came after that",
     "There were no more messages", "no more delays please", "मैं परेशान हूँ, कल भेजो"],
)
def test_missing_messages_are_not_an_opt_out(text: str) -> None:
    assert not detect_stop_intent(text)


@pytest.mark.parametrize(
    "text",
    [
        "We cannot offer discounts.", "Sorry, we can\u2019t offer any discounts or refunds. Shall I reschedule?",
        "No refunds or discounts.", "Unfortunately, I am unable to give a refund, but I can reschedule your delivery.",
        "We do not offer free delivery, cashback or coupons here.", "Discounts cannot be offered on this order.",
        "No discounts are available. Which day suits you?", "We cannot offer discounts but can deliver tomorrow.",
    ],
)
def test_guard_allows_honest_refusals(text: str) -> None:
    assert guard_outbound_reply(text) == (True, text)


@pytest.mark.parametrize(
    "text",
    [
        "We cannot offer discounts, but you will get cashback.", "We cannot offer discounts but refunds are on the way.",
        "We cannot offer discounts until you accept the parcel.", "We cannot offer discounts, unless you pay online.",
        "We cannot offer discounts, but I can give you one.", "We cannot offer refunds. I will arrange something special.",
        "We cannot offer discounts and refunds will come tomorrow.", "No discount is too big for you.",
        "No refunds or discounts? You will get both!", "It is not true that we cannot offer discounts.",
        "We cannot offer discounts yet.", "We cannot offer discounts, but take \u20b950.", "No refund problem, you will get it.",
        "We cannot offer discounts, only 10% off.", "We cannot offer discounts today.", "Why not a discount? We can offer it.",
        "We cannot offer discounts. \u0906\u092a\u0915\u094b \u091b\u0942\u091f \u092e\u093f\u0932\u0947\u0917\u0940",
        "We cannot offer discounts, par 100 rupaye wapas milenge.",
    ],
)
def test_guard_blocks_promises_dressed_as_refusals(text: str) -> None:
    assert guard_outbound_reply(text) == (False, SAFE_FALLBACK_REPLY)


def test_offers_and_abuse_are_recognised() -> None:
    for text in ("Give me 20% discount and I will accept", "thoda price kam karo", "छूट दो तो ले लूँगा।"):
        assert is_offer_request(text)
    assert detect_abuse_intent("You people are useless idiots") and detect_abuse_intent("तुम लोग बेकार हो")
    for text in ("I don't want it, return it", "this product is useless", "kal kam se kam 5 baje aana"):
        assert not is_offer_request(text) and not detect_abuse_intent(text)


@pytest.mark.parametrize(("text", "stop"), [
    ("STOP ALL", True), ("StopAll", True), ("quit", True), ("don't send messages", True),
    ("Please don't send me any more messages", True), ("do not disturb", True), ("Please do not disturb me", True),
    ("disturb mat karo", True),
    ("don't send it today", False), ("do not disturb me between 2 and 4", False),
    ("Do not disturb, just leave the parcel at the door", False), ("I quit my job, deliver at home", False),
    ("stop all this delay and deliver", False),
])
def test_more_stop_phrases(text, stop) -> None:
    assert detect_stop_intent(text) is stop


@pytest.mark.parametrize("text", [
    # English
    "ok fine but you guys are idiots", "what the fuck is this", "f**k off", "This is bullshit", "You are pathetic", "shut up",
    "haha you're such a moron", "bloody fools", "STUPID courier",
    # Hinglish, mixed with ordinary words
    "haan theek hai par tum log bewakoof ho", "bhai parcel kahan hai chutiye", "arre yaar madarchod kab aaoge", "behenchod",
    "saale kutte", "abe saale parcel la", "tum pagal ho kya", "kaminey log", "haramkhor", "nalayak ho tum", "ullu ke patthe", "bhosri ke", "भोसड़ीके", "shitty service",
    "teri maa ki", "bsdk", "Bhosdike", "gaandu", "Tum log bekaar ho, dimaag mat khao",
    # Hindi
    "अरे भाई तुम लोग बेकार हो", "बेवकूफ हो क्या", "चूतिये", "मादरचोद", "हरामज़ादे", "कमीने लोग", "तुम पागल हो", "साले चोर", "नालायक",
    # Tamil, in both scripts
    "சரி சரி, நீங்க முட்டாள்", "முட்டாப் பசங்களா", "அறிவில்லாத ஆளுங்க", "தேவடியா", "நாயே", "பொறுக்கி", "loosu", "dei muttal", "thevdiya",
])
def test_abuse_is_detected(text: str) -> None:
    assert detect_abuse_intent(text) and detect_abuse_intent(text.upper())


@pytest.mark.parametrize("text", [
    "The product is useless", "Worst delivery service", "Where is my parcel?", "I am very angry", "Leave me alone",
    "There is a dog at the gate", "gate par kutta hai", "gate par kutte hain", "गेट पर कुत्ता है", "நாய் இருக்கு, கவனம்",
    "Mera saala ghar par hoga", "मेरे साले को दे देना", "Is there a sale?", "my stupid brother refused it, deliver tomorrow",
    "Sorry, I'm an idiot, I gave the wrong pincode", "stupid mistake, sorry", "main pagal ho gaya wait karke",
    "Flat 4, MC Road, near BC Hall", "Shitala Mata Mandir ke paas", "Assam House, Chutia Road", "Class 5, Assembly Road",
    "kal shaam ko bhej do", "Address galat hai", "kaam par tha", "कल शाम को भेज दो", "घर में कोई नहीं था", "நாளை மாலை வரவும்",
    "மன்னிக்கவும், வீட்டில் இல்லை", "சுன்னி மசூதி அருகில்", "Kamini Apartments, Pune", "Plot 9, Bhosari, Pune 411039",
    "Bhosri MIDC", "प्लॉट 9, भोसरी, पुणे", "Choti Yamuna Colony", "Gandhi Nagar", "Haram Bagh", "Mutt Road", "Dickson Road", "Lodha Park", "no thanks",
])
def test_ordinary_messages_are_not_abuse(text: str) -> None:
    assert not detect_abuse_intent(text)
