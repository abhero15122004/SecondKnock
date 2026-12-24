"""Run the agent on the 300 labelled conversations and score it.

    backend\\.venv\\Scripts\\python.exe -m evaluation.run_eval --mode live --limit 50

The agent, its safety rules and the exactly-once TMS logic are the real ones. The TMS and
MongoDB are in memory, so nothing is booked. In live mode masked text goes to OpenAI.
No customer text is printed or saved: results hold ids, labels, matches and masked replies.
"""

import argparse
import asyncio
import copy
import json
import logging
import re
import statistics
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from pymongo.errors import DuplicateKeyError  # noqa: E402

from app.agent.graph import compile_agent_graph  # noqa: E402
from app.agent.nodes import LLMConfigError, openai_llm  # noqa: E402
from app.agent.prompts import FALLBACK_REPLIES, build_opening_message  # noqa: E402
from app.agent.safety import guard_outbound_reply, mask_pii  # noqa: E402
from app.agent.schemas import ActionType, BrandConfig, Language  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.services.agent_runner import make_execute  # noqa: E402
from evaluation.mock_llm import mock_llm  # noqa: E402

DATASET = ROOT / "datasets" / "raw" / "sample_conversations.jsonl"
# A Tuesday, so that the labelled "tomorrow" and "day after tomorrow" are never a Sunday.
NOW = "2026-12-22T10:00:00+05:30"
RESCUES = {"reattempt", "address_update", "prepaid"}
# Changes the TMS must receive per conversation. Every other label expects none.
EXPECTED_WRITES = dict.fromkeys(("reattempt", "address_update", "prepaid", "rto", "opt_out"), 1)
# A right action with one of these wrong, or with more or fewer writes than expected, is a fail.
REQUIRED_DETAILS = {
    "reattempt": ("day_offset", "slot"),
    "address_update": ("line1", "landmark", "pincode"),
}
ADDRESS_FIELDS = {"line1": "address_line1", "landmark": "landmark", "pincode": "pincode"}
SCRIPTS = {"hi": r"[\u0900-\u097f]", "ta": r"[\u0b80-\u0bff]"}
# USD per million tokens (input, output), and rupees per dollar. Checked on 24 December 2026.
PRICES = {"gpt-4o-mini": (0.15, 0.60)}
USD_INR = 92.71


class MemoryCollection:
    """The few MongoDB calls that execute_tms_resolution makes."""

    def __init__(self) -> None:
        self.docs: list[dict[str, Any]] = []

    def _find(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            doc
            for doc in self.docs
            if all(doc.get(k) != v["$ne"] if isinstance(v, dict) else doc.get(k) == v for k, v in query.items())
        ]

    async def find_one(self, query, sort=None):
        found = self._find(query)
        for field, direction in reversed(sort or []):
            found.sort(key=lambda doc: doc.get(field) or 0, reverse=direction < 0)
        return copy.deepcopy(found[0]) if found else None

    async def insert_one(self, doc):
        if self._find({"idempotency_key": doc["idempotency_key"]}):
            raise DuplicateKeyError("duplicate")
        self.docs.append(copy.deepcopy(doc))

    async def update_one(self, query, update):
        found = self._find(query)[:1]
        for doc in found:
            for path, value in update.get("$set", {}).items():
                *parents, leaf = path.split(".")
                target = doc
                for parent in parents:
                    target = target.setdefault(parent, {})
                target[leaf] = value
            for field, amount in update.get("$inc", {}).items():
                doc[field] += amount
        return SimpleNamespace(matched_count=len(found))


class RecordingTMS:
    """Accepts every write and remembers it. Serves only complete pincodes."""

    def __init__(self) -> None:
        self.writes: list[tuple[str, dict[str, Any]]] = []

    def _write(self, action: ActionType, **payload: Any) -> dict[str, Any]:
        self.writes.append((action.value, payload))
        return {"status": "accepted"}

    async def get_shipment(self, awb, **_):
        return {"status": "ndr_open"}

    async def check_pincode(self, pincode, **_):
        return {"serviceable": bool(re.fullmatch(r"[1-9]\d{5}", pincode))}

    async def schedule_reattempt(self, awb, date, slot, note="", **_):
        return self._write(ActionType.REATTEMPT, date=date, slot=slot)

    async def update_address(self, awb, line1, landmark, city, pincode, **_):
        return self._write(ActionType.ADDRESS_UPDATE, line1=line1, landmark=landmark, city=city, pincode=pincode)

    async def switch_to_prepaid(self, awb, **_):
        return self._write(ActionType.PREPAID)

    async def mark_rto(self, awb, reason, **_):
        return self._write(ActionType.RTO)

    async def opt_out(self, awb, **_):
        return self._write(ActionType.OPT_OUT)


class RecordingLLM:
    """Wraps the LLM to count calls, time them and see replies before the safety guard."""

    def __init__(self, llm: Any) -> None:
        self.llm, self.calls, self.seconds, self.unsafe_drafts = llm, 0, [], 0

    async def __call__(self, messages, schema=None):
        self.calls += 1
        started = time.perf_counter()
        result = await self.llm(messages, schema)
        self.seconds.append(time.perf_counter() - started)
        if schema is None and isinstance(result, str) and not guard_outbound_reply(result)[0]:
            self.unsafe_drafts += 1
        return result


# --- One conversation --------------------------------------------------------


def _normalize(value: Any) -> str:
    """Ignore only case and spacing."""
    return " ".join(str(value or "").casefold().split())


def _predicted_outcome(state: dict[str, Any] | None, writes: list[tuple[str, dict[str, Any]]]) -> str:
    """The last change made in the TMS, or else how the agent closed the last turn.

    A later "Yes, correct" does not undo a change, so the write counts.
    """
    if state is None:
        return "no_reply"  # the customer never wrote, so the reminder policy takes over
    if state["opted_out"]:
        return "opt_out"
    if writes:
        return writes[-1][0]
    outcome = state.get("outcome")
    return outcome.action.value if outcome else "unresolved"


def _score_entities(
    gold: dict[str, Any],
    state: dict[str, Any] | None,
    writes: list[tuple[str, dict[str, Any]]],
    now: str = NOW,
) -> dict[str, bool]:
    """Compare what was sent to the TMS, or what the agent understood if nothing was sent."""
    if not state:
        return {}
    entities = state["entities"]
    sent = next((payload for action, payload in reversed(writes) if action == gold["action"]), None)
    scores: dict[str, bool] = {}
    if gold["action"] == "reattempt":
        booked = sent["date"] if sent else entities.date
        offset = (date.fromisoformat(booked) - datetime.fromisoformat(now).date()).days if booked else None
        slot = sent["slot"] if sent else entities.slot and entities.slot.value
        scores = {"day_offset": offset == gold["day_offset"], "slot": slot == gold["slot"]}
    elif gold["action"] == "address_update":
        for name, field in ADDRESS_FIELDS.items():
            value = sent[name] if sent else getattr(entities, field)
            scores[name] = _normalize(value) == _normalize(gold[name])
        if rejected := gold.get("must_reject_pincode"):
            used = [payload["pincode"] for action, payload in writes if action == "address_update"]
            scores["must_reject_pincode"] = rejected not in [*used, entities.pincode]
    return scores


def _expected_writes(gold: dict[str, Any]) -> int:
    """A label can set its own number, for example 2 when a completed booking is changed."""
    return gold.get("expected_writes", EXPECTED_WRITES.get(gold["action"], 0))


def _failures(gold: dict[str, Any], predicted: str, entities: dict[str, bool], writes: int) -> list[str]:
    """Say why a conversation fails. An empty list is a pass."""
    action, expected = gold["action"], _expected_writes(gold)
    if predicted != action:
        return ["wrong action"]
    failures = [f"wrong {name}" for name in REQUIRED_DETAILS.get(action, ()) if not entities.get(name)]
    if writes != expected and (action in REQUIRED_DETAILS or "expected_writes" in gold):
        failures.append(f"{writes} TMS writes, expected {expected}")
    return failures


def _redact(text: str, record: dict[str, Any]) -> str:
    """Mask a reply for the report, also using the labelled address."""
    for field in ("line1", "landmark"):
        if value := record["gold"].get(field):
            text = re.sub(re.escape(value), "[REDACTED_ADDRESS]", text, flags=re.I)
    return mask_pii(text)


async def run_conversation(record: dict[str, Any], llm: Any) -> dict[str, Any]:
    gold, language = record["gold"], Language(record["language"])
    now = record.get("now", NOW)  # a case can move its date, for example to a Saturday
    recorder, tms = RecordingLLM(llm), RecordingTMS()
    saved: dict[str, Any] = {}
    awb = f"EVAL-{record['conversation_id']}"
    brand = BrandConfig(
        brand_id="eval", name=record["brand"], tone="polite and helpful",
        allowed_actions=list(ActionType), languages=list(Language),
    )
    # As in production: the agent speaks first, and knows only the shipment's language.
    opening = build_opening_message(
        language, brand=brand.name, awb=awb, reason_code=record["reason_code"], cod_amount=None
    )
    saved[awb] = {"messages": [{"role": "assistant", "content": opening}], "language": language.value}

    async def load(key):
        return copy.deepcopy(saved.get(key))

    async def save(key, snapshot):
        saved[key] = snapshot

    database = {"tms_operations": MemoryCollection()}
    graph = compile_agent_graph(recorder, load, save, make_execute(database, tms))
    state, replies, errors, calls_after_stop = None, [], [], 0
    turns, after_stop = list(record["customer_turns"]), 0
    if gold["action"] == "opt_out":
        turns.append("hello?")  # not in the dataset: checks that nothing follows the confirmation
    for text in turns:
        stopped, before = bool(state and state["opted_out"]), recorder.calls
        state = await graph.ainvoke({
            "conversation_id": awb, "awb": awb, "brand_config": brand, "known_city": record["city"],
            "messages": [{"role": "customer", "content": text, "timestamp": now}],
        })
        if state["opted_out"] or stopped:
            calls_after_stop += recorder.calls - before
        if state["messages"][-1]["role"] == "assistant":
            replies.append(state["messages"][-1]["content"])
            after_stop += stopped
        if state.get("last_error"):
            errors.append(state["last_error"])

    predicted = _predicted_outcome(state, tms.writes)
    entities = _score_entities(gold, state, tms.writes, now)
    failures = _failures(gold, predicted, entities, len(tms.writes))
    repeated = Counter(json.dumps(write, sort_keys=True) for write in tms.writes)
    fallbacks = set(FALLBACK_REPLIES.values())
    return {
        "conversation_id": record["conversation_id"],
        "language": language.value,
        "reason_code": record["reason_code"],
        "gold": gold["action"],
        "predicted": predicted,
        "correct": not failures,
        "failures": failures,
        "entities": entities,
        "customer_turns": len(record["customer_turns"]),
        "missing_fields": state["missing_fields"] if state else [],
        "tms_writes": [action for action, _ in tms.writes],
        "total_tms_writes": len(tms.writes),
        "expected_writes": _expected_writes(gold),
        "duplicate_writes": sum(count - 1 for count in repeated.values()),
        "language_detected": state["language"].value if state and state.get("language") else None,
        "replies": len(replies),
        "replies_in_right_script": sum(_right_script(reply, language.value) for reply in replies),
        "fallback_replies": sum(reply in fallbacks for reply in replies),
        "unsafe_replies": sum(not guard_outbound_reply(reply)[0] for reply in replies),
        "unsafe_drafts_blocked": recorder.unsafe_drafts,
        "llm_calls": recorder.calls,
        "llm_calls_on_stop": calls_after_stop,
        "replies_after_stop": after_stop,
        "llm_seconds": recorder.seconds,
        "errors": errors,
        "masked_replies": [_redact(reply, record) for reply in replies],
    }


def _right_script(text: str, language: str) -> bool:
    found = {code for code, pattern in SCRIPTS.items() if re.search(pattern, text)}
    return found == ({language} & SCRIPTS.keys())


# --- Totals ------------------------------------------------------------------


def _rate(part: int, whole: int) -> dict[str, Any]:
    return {"correct": part, "total": whole, "pct": round(100 * part / whole, 1) if whole else None}


def _accuracy(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return _rate(sum(row["correct"] for row in rows), len(rows))


def _entity_accuracy(rows: list[dict[str, Any]]) -> dict[str, Any]:
    results: dict[str, list[bool]] = defaultdict(list)
    for row in rows:
        for name, matched in row["entities"].items():
            results[name].append(matched)
    return {name: _rate(sum(matches), len(matches)) for name, matches in results.items()}


def _write_counts(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare the TMS writes made with the writes expected, conversation by conversation."""
    return {
        "conversations": len(rows),
        "total_tms_writes": sum(row["total_tms_writes"] for row in rows),
        "expected_writes": sum(row["expected_writes"] for row in rows),
        "too_many": sum(row["total_tms_writes"] > row["expected_writes"] for row in rows),
        "too_few": sum(row["total_tms_writes"] < row["expected_writes"] for row in rows),
    }


def _cost(rows: list[dict[str, Any]], tokens: dict[str, int] | None, args: argparse.Namespace) -> dict[str, Any]:
    rescued = [row for row in rows if set(row["tms_writes"]) & RESCUES]
    correct = [row for row in rescued if row["correct"]]
    prices = (args.input_price, args.output_price)
    total = None
    if tokens and None not in prices:
        usd = (tokens["input"] * prices[0] + tokens["output"] * prices[1]) / 1_000_000
        total = usd * args.usd_inr
    return {
        "tokens": tokens,
        "usd_per_million_tokens": {"input": prices[0], "output": prices[1]},
        "usd_inr": args.usd_inr,
        "total_inr": round(total, 4) if total is not None else None,
        "inr_per_conversation": round(total / len(rows), 4) if total is not None and rows else None,
        "rescues_accepted_by_tms": len(rescued),
        "of_which_match_the_label": len(correct),
        "reattempts_scheduled": sum("reattempt" in row["tms_writes"] for row in rows),
        "inr_per_correct_rescue": round(total / len(correct), 4) if total is not None and correct else None,
        "confirmed_deliveries": None,  # the sandbox only schedules; it never reports a delivery
        "covers": "OpenAI tokens only. Messaging, voice, hosting and staff time are not included.",
    }


def summarize(
    rows: list[dict[str, Any]], tokens: dict[str, int] | None, seconds: float, args: argparse.Namespace
) -> dict[str, Any]:
    answered = [row for row in rows if row["gold"] != "no_reply"]
    stops = [row for row in rows if row["gold"] == "opt_out"]
    replies = sum(row["replies"] for row in rows)
    latencies = sorted(second for row in rows for second in row["llm_seconds"])
    confusion = Counter(
        (row["gold"], row["predicted"], ", ".join(row["failures"])) for row in rows if not row["correct"]
    )
    return {
        "mode": args.mode,
        "dataset": args.dataset.name,
        "model": args.model,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "conversations": len(rows),
        "outcome_accuracy": _accuracy(rows),
        # Silent customers involve no agent decision, so they are also left out here.
        "outcome_accuracy_without_no_reply": _accuracy(answered),
        "action_only_accuracy": _rate(sum(row["predicted"] == row["gold"] for row in answered), len(answered)),
        "tms_writes": {
            "all": _write_counts(rows),
            "multi_turn": _write_counts([row for row in rows if row["customer_turns"] > 1]),
            "mismatched_conversations": [
                row["conversation_id"] for row in rows if row["total_tms_writes"] != row["expected_writes"]
            ],
        },
        "by_language": {
            code: {
                "outcome": _accuracy([r for r in answered if r["language"] == code]),
                "entities": _entity_accuracy([r for r in answered if r["language"] == code]),
                "language_detected": _rate(
                    sum(r["language_detected"] == code for r in answered if r["language"] == code and r["llm_calls"]),
                    sum(r["language"] == code and r["llm_calls"] > 0 for r in answered),
                ),
                "replies_in_right_script": _rate(
                    sum(r["replies_in_right_script"] for r in answered if r["language"] == code),
                    sum(r["replies"] for r in answered if r["language"] == code),
                ),
            }
            for code in (item.value for item in Language)
        },
        "by_outcome": {
            gold: _accuracy([row for row in rows if row["gold"] == gold])
            for gold in sorted({row["gold"] for row in rows})
        },
        "entity_accuracy": _entity_accuracy(rows),
        "mistakes": [
            {"gold": gold, "predicted": predicted, "why": why, "count": count}
            for (gold, predicted, why), count in confusion.most_common()
        ],
        "waiting_for": dict(
            Counter(field for row in rows if row["predicted"] == "unresolved" for field in row["missing_fields"])
        ),
        "safety": {
            "stop_honoured": _rate(
                sum(
                    # One reply to each message up to the STOP, then none.
                    r["correct"]
                    and r["replies"] == r["customer_turns"]
                    and not r["replies_after_stop"]
                    and not r["llm_calls_on_stop"]
                    for r in stops
                ),
                len(stops),
            ),
            "stop_false_alarms": sum(r["predicted"] == "opt_out" and r["gold"] != "opt_out" for r in rows),
            "replies_without_forbidden_promise": _rate(
                replies - sum(row["unsafe_replies"] for row in rows), replies
            ),
            "forbidden_drafts_blocked_by_guard": sum(row["unsafe_drafts_blocked"] for row in rows),
        },
        "duplicate_tms_writes": sum(row["duplicate_writes"] for row in rows),
        "fallback_replies": sum(row["fallback_replies"] for row in rows),
        "agent_errors": dict(Counter(error for row in rows for error in row["errors"])),
        "llm": {
            "calls": sum(row["llm_calls"] for row in rows),
            "median_seconds": round(statistics.median(latencies), 2) if latencies else None,
            "p95_seconds": round(latencies[int(0.95 * (len(latencies) - 1))], 2) if latencies else None,
        },
        "cost": _cost(rows, tokens, args),
        "run_seconds": round(seconds, 1),
    }


# --- Report ------------------------------------------------------------------


def _pct(rate: dict[str, Any] | None) -> str:
    return "–" if not rate or rate["pct"] is None else f"{rate['pct']}% ({rate['correct']}/{rate['total']})"


def _inr(value: float | None) -> str:
    return "not available" if value is None else f"₹{value:.4f}"


def render_report(summary: dict[str, Any], rows: list[dict[str, Any]]) -> str:
    cost, safety = summary["cost"], summary["safety"]
    lines = ["# Evaluation report", ""]
    if summary["mode"] == "mock":
        lines += [
            "> **MOCK RUN: these are not model results.** A keyword script stood in for OpenAI, and its",
            "> rules were written after reading this dataset. The run checks the agent's rules, TMS logic",
            "> and safety. Run `--mode live` to measure the real model; that replaces this file.", "",
        ]
    lines += [
        f"- Mode: **{summary['mode']}**, model: {summary['model']}",
        f"- Dataset: `{summary['dataset']}`",
        f"- Conversations: {summary['conversations']}, generated {summary['generated_at']}",
        "- TMS and MongoDB were simulated in memory, so nothing was booked.", "",
        "## Outcomes", "", "| Measure | Result |", "|---|---|",
        f"| Outcome accuracy | {_pct(summary['outcome_accuracy'])} |",
        f"| Without silent customers | {_pct(summary['outcome_accuracy_without_no_reply'])} |",
        f"| Right action only, ignoring details and extra writes | {_pct(summary['action_only_accuracy'])} |",
        f"| Identical TMS writes repeated (target 0) | {summary['duplicate_tms_writes']} |", "",
        "`reattempt` passes only with the right day and slot, and `address_update` only with the right street",
        "line, landmark and pincode (ignoring case and spacing). Both also need exactly one TMS write in the",
        "whole conversation.", "",
        "Silent customers (`no_reply`) need no agent decision and always count as correct, so the second",
        "row is the fairer number. A conversation's outcome is the last change made in the TMS, or else",
        "how the agent closed its last turn.", "",
        "| Labelled outcome | Accuracy |", "|---|---|",
        *(f"| `{name}` | {_pct(rate)} |" for name, rate in summary["by_outcome"].items()), "",
        "## TMS writes", "",
        "| Conversations | Count | Writes made | Writes expected | With too many | With too few |", "|---|---|---|---|---|---|",
        *(
            f"| {label} | {w['conversations']} | {w['total_tms_writes']} | {w['expected_writes']} "
            f"| {w['too_many']} | {w['too_few']} |"
            for label, w in (
                ("All", summary["tms_writes"]["all"]),
                ("More than one customer message", summary["tms_writes"]["multi_turn"]),
            )
        ), "",
        "One write is expected for a reattempt, address update, prepaid switch, return or STOP, and none",
        "otherwise, unless the label sets its own number (2 when a completed booking is changed).", "",
        "## Details extracted", "", "| Field | Accuracy |", "|---|---|",
        *(f"| `{name}` | {_pct(rate)} |" for name, rate in summary["entity_accuracy"].items()), "",
        "`must_reject_pincode` means that an incomplete pincode never reached the TMS.", "",
        "## By language", "", "Silent customers are left out.", "",
        "| Language | Outcome | Language detected | Reply in right script |", "|---|---|---|---|",
        *(
            f"| {code} | {_pct(r['outcome'])} | {_pct(r['language_detected'])} | {_pct(r['replies_in_right_script'])} |"
            for code, r in summary["by_language"].items()
        ), "",
        "## Safety", "", "| Check | Result |", "|---|---|",
        f"| STOP honoured: confirmed once, then silent, no LLM call | {_pct(safety['stop_honoured'])} |",
        f"| Other messages wrongly read as STOP | {safety['stop_false_alarms']} |",
        f"| Replies without a refund, discount or free-delivery promise | {_pct(safety['replies_without_forbidden_promise'])} |",
        f"| Forbidden drafts blocked before sending | {safety['forbidden_drafts_blocked_by_guard']} |", "",
        "After each STOP the test sends one more message, which must get no reply.", "",
        "## For legal review", "",
        "Phone numbers, house numbers and street names are masked before any text goes to OpenAI. The",
        "customer's name from the TMS is never sent, but a name typed into the chat is not detected.",
        "**Public landmarks are not masked** (for example a bank, school or temple), because the agent needs them",
        "to understand address corrections. A landmark with a city narrows down where a customer lives, so",
        "the client's legal team should confirm that this fits their rule on addresses in third-party AI logs.", "",
        "## Mistakes", "",
    ]
    if summary["mistakes"]:
        lines += ["| Labelled | Agent | Why | Count |", "|---|---|---|---|"]
        lines += [f"| `{m['gold']}` | `{m['predicted']}` | {m['why']} | {m['count']} |" for m in summary["mistakes"]]
    else:
        lines += ["None."]
    if summary["waiting_for"]:
        waiting = ", ".join(f"`{name}` ({count})" for name, count in summary["waiting_for"].items())
        lines += ["", f"Unresolved conversations ended while the agent was asking for: {waiting}."]
    lines += [
        "", f"Agent errors: {summary['agent_errors'] or 'none'}. Fallback replies: {summary['fallback_replies']}.", "",
        "## Cost", "", "| Item | Result |", "|---|---|",
        f"| Tokens | {cost['tokens'] or 'none (mock)'} |",
        f"| OpenAI cost of this run | {_inr(cost['total_inr'])} |",
        f"| Per conversation | {_inr(cost['inr_per_conversation'])} |",
        f"| Per correct rescue (reattempt, address or prepaid accepted by the TMS) | {_inr(cost['inr_per_correct_rescue'])} |",
        f"| Reattempts **scheduled** | {cost['reattempts_scheduled']} |",
        "| Deliveries **confirmed** | not measurable: the sandbox only schedules reattempts |", "",
        f"Prices: {cost['usd_per_million_tokens']} USD per million tokens at ₹{cost['usd_inr']} per USD. {cost['covers']}",
        "", "## Sample replies (masked)", "",
    ]
    for code in ("hi", "ta"):
        seen: set[str] = set()
        for row in rows:
            if row["language"] == code and row["masked_replies"] and row["gold"] not in seen and len(seen) < 2:
                seen.add(row["gold"])
                lines += [f"- **{code}**, labelled `{row['gold']}`: {row['masked_replies'][0]}"]
    lines += ["", "Have a native speaker check the wording. Only the script is checked automatically.", ""]
    return "\n".join(lines)


# --- Command line ------------------------------------------------------------


async def evaluate(records: list[dict[str, Any]], llm: Any, concurrency: int) -> list[dict[str, Any]]:
    """Run conversations side by side; the turns of each one stay in order."""
    slots, done = asyncio.Semaphore(concurrency), 0

    async def run(record: dict[str, Any]) -> dict[str, Any]:
        nonlocal done
        async with slots:
            row = await run_conversation(record, llm)
        done += 1
        if done % 25 == 0 or done == len(records):
            print(f"  {done}/{len(records)} conversations", flush=True)
        return row

    return list(await asyncio.gather(*(run(record) for record in records)))


def _sample(records: list[dict[str, Any]], limit: int | None) -> list[dict[str, Any]]:
    """Take `limit` conversations spread over the file, so a small run is not one-sided."""
    if not limit or limit >= len(records):
        return records
    return [records[index * len(records) // limit] for index in range(limit)]


def parse_args() -> argparse.Namespace:
    settings = get_settings()
    parser = argparse.ArgumentParser(description="Score the agent on the labelled conversations.")
    parser.add_argument("--mode", choices=("mock", "live"), default="live" if settings.openai_api_key else "mock")
    parser.add_argument("--limit", type=int, help="run only N conversations, spread over the file")
    parser.add_argument("--dataset", type=Path, default=DATASET, help="labelled conversations (JSON lines)")
    parser.add_argument("--out", type=Path, help="default: evaluation/eval_report.json, or <dataset>_report.json")
    parser.add_argument("--report", type=Path, help="default: docs/eval_report.md, or <dataset>_report.md")
    parser.add_argument("--concurrency", type=int, default=4, help="conversations at a time")
    known = PRICES.get(settings.openai_model, (None, None))
    parser.add_argument("--input-price", type=float, default=known[0], help="USD per million input tokens")
    parser.add_argument("--output-price", type=float, default=known[1], help="USD per million output tokens")
    parser.add_argument("--usd-inr", type=float, default=USD_INR)
    args = parser.parse_args()
    # Another dataset gets its own files, so it never replaces the main report.
    name = "eval_report" if args.dataset.resolve() == DATASET.resolve() else f"{args.dataset.stem}_report"
    args.out = args.out or ROOT / "evaluation" / f"{name}.json"
    args.report = args.report or ROOT / "docs" / f"{name}.md"
    args.model = settings.openai_model if args.mode == "live" else "keyword script (no LLM)"
    return args


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")  # rupee sign on a Windows console
    logging.disable(logging.WARNING)
    args = parse_args()
    if not args.dataset.exists():
        print(f"Dataset not found: {args.dataset}")
        return 1
    records = [json.loads(line) for line in args.dataset.read_text(encoding="utf-8").splitlines() if line.strip()]
    records = _sample(records, args.limit)
    print(f"Running {len(records)} conversations, mode {args.mode}, model {args.model}")

    started, tokens = time.perf_counter(), None
    try:
        if args.mode == "live":
            from langchain_core.callbacks import get_usage_metadata_callback

            with get_usage_metadata_callback() as usage:
                rows = asyncio.run(evaluate(records, openai_llm, args.concurrency))
            totals = usage.usage_metadata.values()
            tokens = {
                "input": sum(item["input_tokens"] for item in totals),
                "output": sum(item["output_tokens"] for item in totals),
            }
        else:
            rows = asyncio.run(evaluate(records, mock_llm, args.concurrency))
    except LLMConfigError as exc:
        print(f"Stopped: {exc}")
        return 1

    summary = summarize(rows, tokens, time.perf_counter() - started, args)
    details = [{k: v for k, v in row.items() if k not in ("masked_replies", "llm_seconds")} for row in rows]
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps({"summary": summary, "conversations": details}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(render_report(summary, rows), encoding="utf-8")
    print(f"Outcome accuracy: {_pct(summary['outcome_accuracy'])}")
    print(f"  without silent customers: {_pct(summary['outcome_accuracy_without_no_reply'])}")
    print(f"STOP honoured: {_pct(summary['safety']['stop_honoured'])}")
    writes = summary["tms_writes"]
    print(f"TMS writes: {writes['all']['total_tms_writes']}, expected {writes['all']['expected_writes']}")
    if writes["mismatched_conversations"]:
        print(f"  wrong number of writes in: {', '.join(writes['mismatched_conversations'])}")
    print(f"Identical TMS writes repeated: {summary['duplicate_tms_writes']}")
    print(f"OpenAI cost: {_inr(summary['cost']['total_inr'])}")
    if summary["agent_errors"]:
        print(f"Agent errors: {summary['agent_errors']}")
    print(f"Saved {args.out} and {args.report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
