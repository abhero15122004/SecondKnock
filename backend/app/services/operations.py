"""Operations desk services: NDR sync from the TMS and dashboard metrics."""

import hashlib
import json
import re
import statistics
from collections import Counter
from datetime import datetime, timezone
from typing import Any

from pymongo.asynchronous.database import AsyncDatabase

from app.agent.schemas import ActionType
from app.core.config import Settings
from app.integrations.tms.client import TMSClient
from app.services.opt_outs import customer_key, record_opt_out
from app.services.timeline import COLLECTION as TIMELINE
from app.services.timeline import TimelineStage, record_stage, safe_metadata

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


async def save_event(database: AsyncDatabase, event: dict[str, Any], *, outreach: bool = False) -> bool:
    """Upsert one event and its shipment. Returns True when the event is new.

    `outreach` marks a new event for the poller, which then writes to the customer.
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
                "raw_payload": safe_metadata(event),  # names, phones and addresses are masked
                "updated_at": now,
            },
            "$setOnInsert": {
                "status": "ingested", "created_at": now, **({"outreach_status": "pending"} if outreach else {})
            },
        },
        upsert=True,
    )
    is_new = saved.upserted_id is not None
    await save_shipment(database, awb, fields, reopen=is_new)
    if is_new:
        await record_stage(
            database,
            awb,
            TimelineStage.NDR_RECEIVED,
            metadata={"source": "tms_poll", "reason_code": event.get("reason_code"),
                      "attempt_no": event.get("attempt_no")},
        )
    return is_new


async def save_shipment(
    database: AsyncDatabase, awb: str, fields: dict[str, Any], *, reopen: bool
) -> None:
    """Upsert a shipment from `read_tms_fields`. `reopen` makes a resolved one pending again."""
    now = datetime.now(timezone.utc)
    changes = {name: fields[name] for name in (*_SHIPMENT_FIELDS, "customer_key") if name in fields}
    defaults: dict[str, Any] = {"opted_out": False, "created_at": now}
    current = await database["shipments"].find_one({"awb": awb})
    if reopen and (current or {}).get("status") == "resolved":
        changes["status"] = "pending"
    else:
        defaults["status"] = "pending"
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


async def sync_ndr_events(
    database: AsyncDatabase,
    tms_client: TMSClient,
    *,
    scope: dict[str, str],
    status: str = "open",
    page: int = 1,
    per_page: int = 50,
    max_pages: int = 5,
    outreach: bool = False,
) -> dict[str, Any]:
    """Import NDR events page by page. `next_page` is set when more pages remain."""
    counts: Counter[str] = Counter()
    next_page: int | None = page
    for _ in range(max_pages):
        body = await tms_client.fetch_ndr_events(status=status, page=next_page, per_page=per_page)
        events, following = TMSClient.read_page(body)
        for event in events:
            counts["fetched"] += 1
            if not isinstance(event, dict) or not str(event.get("awb") or "").strip():
                counts["invalid"] += 1
            elif any(read_tms_fields(event).get(name) != value for name, value in scope.items()):
                counts["out_of_scope"] += 1
            else:
                counts["created" if await save_event(database, event, outreach=outreach) else "updated"] += 1
        next_page = following if following is None or following > next_page else None
        if next_page is None:
            break
    names = ("fetched", "created", "updated", "invalid", "out_of_scope")
    return {**{name: counts[name] for name in names}, "next_page": next_page}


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
