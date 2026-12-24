"""Tests for safety guardrails and agent schemas."""

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from app.agent.safety import (
    SAFE_FALLBACK_REPLY,
    detect_stop_intent,
    guard_outbound_reply,
    mask_pii,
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
