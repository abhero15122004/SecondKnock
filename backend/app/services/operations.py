"""Operations desk services: NDR sync from the TMS and dashboard metrics."""

import asyncio
import hashlib
import json
import re
import statistics
from collections import Counter
from datetime import datetime, timezone
from typing import Any

from pymongo import DESCENDING
from pymongo.asynchronous.database import AsyncDatabase

from app.agent.schemas import ActionType
from app.core.config import Settings
from app.integrations.tms.client import TMSClient
from app.services.opt_outs import customer_key, record_opt_out
from app.services.resolution import OperationStatus
from app.services.timeline import COLLECTION as TIMELINE
from app.services.timeline import TimelineStage, record_stage, safe_metadata
from app.workers.reminders import block_reason, cancel_reminder

# Fields copied when present. Any reason_code is accepted as is.
_EVENT_FIELDS = (
    "brand_id", "brand_name", "tenant_id", "reason_code", "courier_remark", "attempt_no",
    "attempted_at", "payment_mode", "cod_amount",
)
_SHIPMENT_FIELDS = (
    "brand_id", "brand_name", "tenant_id", "reason_code", "attempt_no", "payment_mode", "cod_amount",
    "city", "pincode", "preferred_language", "items",
)
_RESCUE_ACTIONS = {ActionType.REATTEMPT.value, ActionType.ADDRESS_UPDATE.value, ActionType.PREPAID.value}


# --- NDR sync ----------------------------------------------------------------


def _event_id(event: dict[str, Any]) -> str:
    for name in ("ndr_id", "ndr_event_id", "event_id", "id"):
        if event.get(name):
            return str(event[name])
    # Without an id, identical content means the same event.
    canonical = json.dumps(event, sort_keys=True, default=str)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _nested(event: dict[str, Any], group: str, name: str) -> str | None:
    """Return event[group][name], or the flat event[name], as text."""
    parent = event.get(group)
    value = parent.get(name) if isinstance(parent, dict) else None
    value = value or event.get(name)
    return str(value).strip() or None if isinstance(value, (str, int)) else None


def read_tms_fields(record: dict[str, Any]) -> dict[str, Any]:
    """Return the fields to store from a TMS NDR event or shipment, nested or flat.

    Nested values are picked one by one, so the customer's name, phone and street
    address are never copied. The phone is kept only as a hash, for opt-outs.
    """
    fields = {name: record[name] for name in {*_EVENT_FIELDS, *_SHIPMENT_FIELDS} if record.get(name) is not None}
    if fields.get("courier_remark"):
        fields["courier_remark"] = safe_metadata(fields["courier_remark"])
    if isinstance(brand := record.get("brand"), str) and brand.strip():
        fields.setdefault("brand_name", brand.strip())
        # "Acme Shoes" -> "acme-shoes", which also works in /api/brands/{brand_id}
        if slug := re.sub(r"[\W_]+", "-", brand.casefold()).strip("-"):
            fields.setdefault("brand_id", slug)
    found = {
        "preferred_language": _nested(record, "customer", "preferred_language") or record.get("language"),
        "city": _nested(record, "address", "city"),
        "pincode": _nested(record, "address", "pincode"),
        "customer_key": customer_key(_nested(record, "customer", "phone") or record.get("customer_phone")),
    }
    return fields | {name: value for name, value in found.items() if value}


async def save_event(
    database: AsyncDatabase, event: dict[str, Any], *, outreach: bool = False, closed: bool = False
) -> bool:
    """Upsert one event and its shipment. Returns True when the event is new.

    `outreach` marks a new event for the poller, which then writes to the customer.
    `closed` is for an event the TMS has closed: it never reopens a shipment.
    """
    fields = read_tms_fields(event)
    now, awb, event_id = datetime.now(timezone.utc), str(event["awb"]).strip(), _event_id(event)
    saved = await database["ndr_events"].update_one(
        {"ndr_event_id": event_id},
        {
            "$set": {
                **{name: fields[name] for name in _EVENT_FIELDS if name in fields},
                "awb": awb,
                "source": "tms_poll",
                "tms_status": "closed" if closed else "open",
                "raw_payload": safe_metadata(event),  # names, phones and addresses are masked
                "updated_at": now,
            },
            "$setOnInsert": {
                "status": "ingested", "created_at": now,
                **({"outreach_status": "pending", "outreach_tries": 0} if outreach else {})
            },
        },
        upsert=True,
    )
    is_new = saved.upserted_id is not None
    await save_shipment(database, awb, fields, reopen=is_new and not closed, closed=closed)
    if is_new:
        await record_stage(
            database,
            awb,
            TimelineStage.NDR_RECEIVED,
            metadata={"source": "tms_poll", "reason_code": event.get("reason_code"),
                      "attempt_no": event.get("attempt_no")},
        )
        if not closed and await _failed_again(database, awb, event_id):
            await _start_next_chat(database, awb, event_id)
    return is_new


async def _failed_again(database: AsyncDatabase, awb: str, event_id: str) -> bool:
    """Return True when an earlier delivery of this parcel failed too, or was already rebooked by us."""
    if event_id.startswith("sha256:"):
        return False  # without an id, a changed remark would look like another failure
    rebooked = {
        "awb": awb, "operation_type": ActionType.REATTEMPT.value, "status": OperationStatus.SUCCEEDED.value,
    }
    return bool(
        await database["ndr_events"].find_one({"awb": awb, "ndr_event_id": {"$ne": event_id}})
        or await database["tms_operations"].find_one(rebooked)
    )


async def _start_next_chat(database: AsyncDatabase, awb: str, event_id: str) -> None:
    """Give a parcel that failed again an empty chat, so its customer gets a new opening message.

    A chat that is empty, stopped, with a person or being answered right now stays the current one.
    """
    conversations, now = database["conversations"], datetime.now(timezone.utc)
    old = await conversations.find_one({"awb": awb}, sort=[("created_at", DESCENDING)])
    if not old or old.get("turn_status") == "processing" or block_reason(old) not in (None, "resolved", "closed"):
        return
    if not await database["messages"].find_one({"conversation_id": old["conversation_id"]}):
        return
    await cancel_reminder(database, old["conversation_id"], "delivery_failed_again")
    changes = {"needs_human": False} | ({} if old.get("status") == "resolved" else {"status": "closed"})
    await conversations.update_one({"conversation_id": old["conversation_id"]}, {"$set": changes})
    # Named after the event, so saving the event twice cannot make two.
    conversation_id = f"conv-{awb}-{hashlib.sha256(event_id.encode()).hexdigest()[:8]}"
    defaults = {
        "awb": awb, "ndr_event_id": event_id, "status": "open", "turn_status": "idle", "human_takeover": False, "opted_out": False,
        "isolated": False, "created_at": now, "updated_at": now,
        # A person still has to update the phone number.
        **{name: bool(old.get("contact_change")) for name in ("contact_change", "needs_human")},
    }
    await conversations.update_one({"conversation_id": conversation_id}, {"$setOnInsert": defaults}, upsert=True)
    await database["shipments"].update_one({"awb": awb, "status": "in_progress"}, {"$set": {"status": "pending"}})


async def save_shipment(
    database: AsyncDatabase, awb: str, fields: dict[str, Any], *, reopen: bool, closed: bool = False
) -> None:
    """Upsert a shipment from `read_tms_fields`. `reopen` makes a resolved one pending again.

    With `closed`, a shipment nobody is working on is resolved, unless another of its NDRs is open.
    """
    now = datetime.now(timezone.utc)
    changes = {name: fields[name] for name in (*_SHIPMENT_FIELDS, "customer_key") if name in fields}
    defaults: dict[str, Any] = {"opted_out": False, "created_at": now}
    current = await database["shipments"].find_one({"awb": awb})
    if reopen and (current or {}).get("status") == "resolved":
        changes["status"] = "pending"
    elif (
        closed and current and current.get("status") == "pending"
        and not await database["ndr_events"].find_one({"awb": awb, "tms_status": "open"})
    ):
        changes["status"] = "resolved"
    else:
        defaults["status"] = "resolved" if closed else "pending"
    await database["shipments"].update_one(
        {"awb": awb},
        {
            "$set": {**changes, "metadata.provisional": False, "updated_at": now},
            "$setOnInsert": defaults,
        },
        upsert=True,
    )
    # STOP may have come before we knew whose shipment this was.
    key = changes.get("customer_key")
    if key and current and current.get("opted_out") and not current.get("customer_key"):
        await record_opt_out(database, key, awb)


async def _save_page(
    database: AsyncDatabase,
    events: list[Any],
    counts: Counter[str],
    *,
    scope: dict[str, str],
    outreach: bool = False,
    closed: bool = False,
) -> None:
    """Save one page. Shipments are saved in parallel, and events of the same shipment in order."""
    by_awb: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        counts["fetched"] += 1
        if not isinstance(event, dict) or not (awb := str(event.get("awb") or "").strip()):
            counts["invalid"] += 1
        elif any(read_tms_fields(event).get(name) != value for name, value in scope.items()):
            counts["out_of_scope"] += 1
        else:
            by_awb.setdefault(awb, []).append(event)

    async def save(group: list[dict[str, Any]]) -> None:
        for event in group:
            is_new = await save_event(database, event, outreach=outreach, closed=closed)
            counts["created" if is_new else "updated"] += 1

    await asyncio.gather(*(save(group) for group in by_awb.values()))


_COUNTS = ("fetched", "created", "updated", "invalid", "out_of_scope")


def _summary(counts: Counter[str], next_page: int | None) -> dict[str, Any]:
    return {**{name: counts[name] for name in _COUNTS}, "next_page": next_page}


async def sync_ndr_events(
    database: AsyncDatabase,
    tms_client: TMSClient,
    *,
    scope: dict[str, str],
    status: str = "open",
    page: int = 1,
    per_page: int = 50,
    max_pages: int | None = None,
    outreach: bool = False,
) -> dict[str, Any]:
    """Import NDR events page by page, up to `max_pages` or all of them. `next_page` is set when pages remain."""
    counts: Counter[str] = Counter()
    next_page: int | None = page
    pages = 0
    while next_page is not None and (max_pages is None or pages < max_pages):
        pages += 1
        body = await tms_client.fetch_ndr_events(status=status, page=next_page, per_page=per_page)
        events, following = TMSClient.read_page(body)
        await _save_page(database, events, counts, scope=scope, outreach=outreach, closed=status == "closed")
        next_page = following if following is None or following > next_page else None
    return _summary(counts, next_page)


async def sync_all_ndrs(database: AsyncDatabase, tms_client: TMSClient) -> dict[str, Any]:
    """Make the stored NDRs match the TMS, open and closed, with as few requests as possible.

    The TMS gives 50 records a page and about 30 requests a minute, so reading everything takes a
    minute. It adds new records at the end, so this reads backwards from the last page and stops
    once we hold as many open NDRs as the TMS counts. Backwards also means that an NDR closed
    meanwhile, which moves later records one place forward, cannot make us skip one.
    """
    stored, counts = database["ndr_events"], Counter()
    seen: set[str] = set()

    async def read(page: int) -> tuple[int | None, int | None]:
        body = await tms_client.fetch_ndr_events(status="open", page=page, per_page=50)
        events, following = TMSClient.read_page(body)
        await _save_page(database, events, counts, scope={})
        seen.update(_event_id(event) for event in events if isinstance(event, dict))
        total, size = body.get("total"), body.get("per_page")
        last = -(-total // size) if type(total) is int and type(size) is int and size > 0 else None
        return (total if last is not None else None), (last if last is not None else following)

    async def holds(total: int) -> bool:
        return await stored.count_documents({"tms_status": "open"}) == total

    async def read_closed() -> int:
        result = await sync_ndr_events(database, tms_client, scope={}, status="closed")
        counts.update({name: result[name] for name in _COUNTS})
        return result["fetched"]

    closed = await read_closed()
    total, last = await read(1)
    if total is None:  # no count to compare with, so read every page
        rest = await sync_ndr_events(database, tms_client, scope={}, page=last) if last else {}
        counts.update({name: rest[name] for name in _COUNTS if name in rest})
        return {**_summary(counts, rest.get("next_page")), "tms_open": None, "tms_closed": None, "missing": None}

    before = total
    for page in range(last or 0, 1, -1):
        total = (await read(page))[0] or total
        if total == before and await holds(total):  # a count that moved could match by chance
            break
    else:
        if total < before:  # some were closed meanwhile: read those, and what moved up to page 1
            closed = await read_closed()
            total = (await read(1))[0] or total
        # Every page was read. An open NDR that was in none of them has left the TMS list.
        for event in await stored.find({"tms_status": "open"}, {"ndr_event_id": 1}).to_list(length=None):
            if event["ndr_event_id"] not in seen:
                await stored.update_one({"ndr_event_id": event["ndr_event_id"]}, {"$set": {"tms_status": "gone"}})
    return {
        **_summary(counts, None),
        "tms_open": total,
        "tms_closed": closed,
        "missing": max(0, total - await stored.count_documents({"tms_status": "open"})),
    }


# --- Metrics -----------------------------------------------------------------


async def _read(database: AsyncDatabase, name: str, query: dict[str, Any], *fields: str) -> list[dict]:
    return await database[name].find(query, dict.fromkeys(fields, 1)).to_list(length=None)


def _distribution(counts: Counter[str]) -> list[dict[str, Any]]:
    """Shape counts for Recharts, largest first."""
    return [{"name": name, "value": value} for name, value in counts.most_common()]


async def compute_metrics(
    database: AsyncDatabase, settings: Settings, scope: dict[str, str]
) -> dict[str, Any]:
    """Compute dashboard numbers from stored records. One NDR case is counted per AWB.

    Records are combined in memory, which suits the pilot's thousands of shipments.
    """
    events = await _read(database, "ndr_events", scope, "awb", "reason_code")
    shipments = await _read(
        database, "shipments", scope, "awb", "reason_code", "metadata.reason_code", "preferred_language"
    )
    reasons = {s["awb"]: s.get("reason_code") or (s.get("metadata") or {}).get("reason_code") for s in shipments}
    for event in events:
        reasons[event["awb"]] = reasons.get(event["awb"]) or event.get("reason_code")
    awbs = set(reasons)
    # With a scope, read only its AWBs, because the other collections may not carry the brand.
    within: dict[str, Any] = {"awb": {"$in": sorted(awbs)}} if scope else {}

    conversations = [
        c
        for c in await _read(
            database, "conversations", within,
            "awb", "conversation_id", "status", "human_takeover", "escalated_at", "language", "created_at",
        )
        if c.get("awb") in awbs
    ]
    resolved = {c["awb"] for c in conversations if c.get("status") == "resolved"}
    escalated = {
        c["awb"]
        for c in conversations
        if c.get("human_takeover") or c.get("escalated_at") or c.get("status") == "escalated"
    }

    started = {c["awb"]: c["created_at"] for c in conversations if c.get("created_at")}
    received: dict[str, datetime] = {}
    closed: dict[str, datetime] = {}
    contacted: set[str] = set()
    for entry in await _read(database, TIMELINE, within, "awb", "stage", "created_at", "metadata.status"):
        awb, stage, at = entry["awb"], entry["stage"], entry["created_at"]
        if awb not in awbs:
            continue
        if stage == TimelineStage.CONTACTED.value:
            contacted.add(awb)
        elif stage == TimelineStage.NDR_RECEIVED.value:
            received[awb] = min(at, received.get(awb, at))
        elif stage == TimelineStage.CLOSED.value and (entry.get("metadata") or {}).get("status") == "resolved":
            closed[awb] = min(at, closed.get(awb, at))
    minutes = [
        (end - start).total_seconds() / 60
        for awb, end in closed.items()
        if (start := received.get(awb) or started.get(awb)) and end >= start
    ]

    # The latest confirmed TMS action decides the outcome; chats without one use the agent's own.
    actions: dict[str, tuple[datetime, str]] = {}
    for op in await _read(
        database, "tms_operations", {**within, "status": "SUCCEEDED"}, "awb", "operation_type", "completed_at"
    ):
        done = (op["completed_at"], op["operation_type"])
        if op["awb"] in awbs and (op["awb"] not in actions or done[0] > actions[op["awb"]][0]):
            actions[op["awb"]] = done
    conversation_awb = {c["conversation_id"]: c["awb"] for c in conversations}
    outcomes = {awb: action for awb, (_, action) in actions.items()}
    for saved in await _read(database, "agent_states", {}, "conversation_id", "state_snapshot.outcome"):
        awb = conversation_awb.get(saved.get("conversation_id"))
        outcome = (saved.get("state_snapshot") or {}).get("outcome")
        if awb and outcome and awb not in outcomes:
            outcomes[awb] = outcome["action"] if outcome["success"] else "unconfirmed"
    rescued = {awb for awb, action in outcomes.items() if awb in actions and action in _RESCUE_ACTIONS}

    languages: dict[str, str | None] = {s["awb"]: s.get("preferred_language") for s in shipments}
    languages |= {c["awb"]: c["language"] for c in conversations if c.get("language")}

    replies = await database["messages"].count_documents({**within, "role": "assistant"})
    calls = await database["reminders"].count_documents(
        {**within, "voice_status": "called", "metadata.voice_dry_run": {"$ne": True}}  # mocked calls are free
    )
    cost = replies * settings.cost_per_agent_reply_inr + calls * settings.cost_per_voice_call_inr
    total = len(awbs)
    return {
        "total_ndrs": total,
        "contacted_count": len(contacted),
        "resolved_count": len(resolved),
        "rescued_count": len(rescued),
        "rescued_pct": round(100 * len(rescued) / total, 1) if total else 0.0,
        "avg_resolution_minutes": round(sum(minutes) / len(minutes), 1) if minutes else None,
        "median_resolution_minutes": round(statistics.median(minutes), 1) if minutes else None,
        "escalations": len(escalated),
        "estimated_cost_inr": round(cost, 2),
        "cost_per_rescue_inr": round(cost / len(rescued), 2) if rescued else 0.0,
        "ndr_reasons": _distribution(Counter(reason or "unknown" for reason in reasons.values())),
        "outcomes": _distribution(Counter(outcomes.values())),
        "languages": _distribution(Counter(languages.get(awb) or "unknown" for awb in awbs)),
    }
