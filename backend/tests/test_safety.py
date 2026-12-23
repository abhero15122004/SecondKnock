"""Tests for deterministic agent safety checks."""

from datetime import datetime, timezone

import pytest

from app.agent.safety import (
    SAFE_FALLBACK_REPLY,
    detect_stop_intent,
    guard_outbound_reply,
    mask_pii,
    validate_reattempt_date,
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("call 9876543210", "call [REDACTED_PHONE]"),
        ("+919876543210", "[REDACTED_PHONE]"),
        ("+91 98765 43210 ok", "[REDACTED_PHONE] ok"),
        ("09876543210", "[REDACTED_PHONE]"),
        ("987-654-3210", "[REDACTED_PHONE]"),
        ("९८७६५४३२१०", "[REDACTED_PHONE]"),
        ("mail a.b+c@mail.co.in.", "mail [REDACTED_EMAIL]."),
        ("pay 9876543210@ybl", "pay [REDACTED_UPI]"),
        ("abhi.n@okhdfcbank", "[REDACTED_UPI]"),
        ("4111 1111 1111 1111", "[REDACTED_CARD]"),
        ("3782 822463 10005", "[REDACTED_CARD]"),
        ("3056 930902 5904", "[REDACTED_CARD]"),
        ("123456789012", "[REDACTED_CARD]"),
        ("Flat No. B-204, MG Road, Pune 411001", "[REDACTED_ADDRESS], [REDACTED_ADDRESS], Pune 411001"),
        ("h.no 12/3 kal aana", "[REDACTED_ADDRESS] kal aana"),
        ("Kal Rajiv Gandhi Road pe", "Kal [REDACTED_ADDRESS] pe"),
        ("मकान नंबर 12 में", "[REDACTED_ADDRESS] में"),
        ("அண்ணா சாலை", "[REDACTED_ADDRESS]"),
    ],
)
def test_mask_pii(text: str, expected: str) -> None:
    assert mask_pii(text) == expected


@pytest.mark.parametrize(
    "text",
    ["", "deliver on 2026-12-23 at 5 pm", "pin 560001", "flat 50% off", "main ghar pe hoon",
     "I am on the road", "shop 5 baje band hoti hai", "house 6pm ke baad"],
)
def test_mask_pii_keeps_non_pii(text: str) -> None:
    assert mask_pii(text) == text


@pytest.mark.parametrize(
    "text",
    ["STOP", "stop.", "Please stop!", "stop messages", "Stop sending me these messages", "unsubscribe",
     "opt-out", "don’t message me", "mat bhejo", "message mat bhejo", "Band karo yeh sab",
     "kal se msg mat bhejo", "मैसेज मत भेजो", "बंद करो", "மெசேஜ் அனுப்ப வேண்டாம்",
     "அனுப்பாதீர்கள்", "நிறுத்துங்கள்", "message anuppa vendam", "ok, STOP"],
)
def test_detect_stop_intent(text: str) -> None:
    assert detect_stop_intent(text)


@pytest.mark.parametrize(
    "text",
    ["", "near the bus stop", "BUS STOP ke paas", "non-stop rain today", "stop at the gate",
     "aaj mat bhejo, kal bhejna", "parcel mat bhejo", "आज मत भेजो", "பேருந்து நிறுத்தம் அருகில்",
     "deliver tomorrow", "shop band hai"],
)
def test_detect_stop_intent_negative(text: str) -> None:
    assert not detect_stop_intent(text)


@pytest.mark.parametrize(
    "text",
    ["You will get a full refund", "Enjoy a discount", "Get 10% off", "10 percent off", "₹50 off today",
     "Use coupon SAVE10", "FREE delivery for you", "Delivery will be free", "no delivery charges",
     "cash-back milega", "paise wapas milenge", "re\u200bfund done", "आपको रिफंड मिलेगा", "10% छूट",
     "मुफ़्त डिलीवरी", "தள்ளுபடி உண்டு"],
)
def test_guard_blocks_promises(text: str) -> None:
    assert guard_outbound_reply(text) == (False, SAFE_FALLBACK_REPLY)


@pytest.mark.parametrize(
    "text",
    ["Your delivery is set for tomorrow evening.", "Are you free for delivery tomorrow?",
     "Feel free to reply here.", "डिलीवरी छूट गई थी", SAFE_FALLBACK_REPLY],
)
def test_guard_allows_safe_text(text: str) -> None:
    assert guard_outbound_reply(text) == (True, text)


TUESDAY = datetime(2026, 12, 22, 14, 0)
FRIDAY = datetime(2026, 12, 25, 9, 0)


@pytest.mark.parametrize(
    ("date_str", "now", "errors"),
    [
        ("2026-12-22", TUESDAY, []),
        ("2026-12-25", TUESDAY, []),
        ("2026-12-26", TUESDAY, ["date_beyond_window"]),
        ("2026-12-21", TUESDAY, ["date_in_past"]),
        ("2026-12-27", FRIDAY, ["sunday_not_allowed"]),
        ("2026-12-28", FRIDAY, []),
        ("20261223", TUESDAY, ["invalid_date_format"]),
        ("2026-02-30", TUESDAY, ["invalid_date_format"]),
        # 20:00 UTC on the 22nd is already the 23rd in IST.
        ("2026-12-22", datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc), ["date_in_past"]),
    ],
)
def test_validate_reattempt_date(date_str: str, now: datetime, errors: list[str]) -> None:
    result = validate_reattempt_date(date_str, now)
    assert result.errors == errors
    assert result.is_valid is (not errors)
