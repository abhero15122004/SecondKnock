"""Checks the unseen evaluation cases without an LLM: valid labels and the fixed STOP rules."""

import json
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from app.agent.safety import detect_stop_intent, validate_reattempt_date
from app.agent.schemas import ActionType, DeliverySlot, Language

FILE = Path(__file__).resolve().parents[2] / "evaluation" / "unseen_eval.jsonl"
DEFAULT_NOW = "2026-12-22T10:00:00+05:30"  # the same Tuesday as NOW in run_eval.py
# Known gap: "Call mat karna, seedha ... aa jao" (don't call, just come) is read as STOP.
FALSE_STOPS = {"UNSEEN26"}

if not FILE.exists():  # the Docker image holds only the backend
    pytest.skip("evaluation files are not here", allow_module_level=True)
CASES = [json.loads(line) for line in FILE.read_text(encoding="utf-8").splitlines()]


def test_there_are_30_valid_cases() -> None:
    assert len({case["conversation_id"] for case in CASES}) == len(CASES) == 30
    assert {case["language"] for case in CASES} == {language.value for language in Language}
    for case in CASES:
        assert ActionType(case["gold"]["action"]) and all(case["customer_turns"])


def test_labelled_dates_are_bookable() -> None:
    for case in CASES:
        if case["gold"]["action"] == "reattempt":
            now = datetime.fromisoformat(case.get("now", DEFAULT_NOW))
            day: date = now.date() + timedelta(days=case["gold"]["day_offset"])
            assert validate_reattempt_date(day.isoformat(), now).is_valid, case["conversation_id"]
            assert DeliverySlot(case["gold"]["slot"])


@pytest.mark.parametrize(
    "case",
    [
        # strict: the test fails once the gap is closed, as a reminder to remove it from FALSE_STOPS.
        pytest.param(case, marks=pytest.mark.xfail(strict=True)) if case["conversation_id"] in FALSE_STOPS else case
        for case in CASES
    ],
    ids=[case["conversation_id"] for case in CASES],
)
def test_only_opt_outs_are_read_as_stop(case: dict) -> None:
    stopped = any(detect_stop_intent(text) for text in case["customer_turns"])
    assert stopped == (case["gold"]["action"] == "opt_out")
