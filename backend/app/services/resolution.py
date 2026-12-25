"""Exactly-once execution of customer resolutions against the TMS."""

import hashlib
import json
import logging
import re
from collections.abc import Iterator
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, computed_field
from pymongo import ASCENDING, DESCENDING
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError, PyMongoError

from app.agent.schemas import ActionType, ProposedAction
from app.integrations.tms.client import (
    TMSAuthenticationError,
    TMSClient,
    TMSClientError,
    TMSNotFoundError,
)
from app.services.timeline import TimelineStage, record_stage

logger = logging.getLogger(__name__)


class OperationStatus(str, Enum):
    IN_PROGRESS = "IN_PROGRESS"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"  # rejected or never sent
    UNKNOWN = "UNKNOWN"  # may or may not have reached the TMS


class ResolutionResult(BaseModel):
    """Result of a TMS action. Tell the customer it is done only when `confirmed` is True."""

    action: ActionType
    status: OperationStatus
    idempotency_key: str
    cached: bool = False
    error: str | None = None
    tms_response: dict[str, Any] | None = None

    @computed_field
    @property
    def confirmed(self) -> bool:
        return self.status is OperationStatus.SUCCEEDED


# Fields the TMS body needs. Actions not listed here are not TMS writes.
REQUIRED_PAYLOAD: dict[ActionType, tuple[str, ...]] = {
    ActionType.REATTEMPT: ("date", "slot"),
    ActionType.ADDRESS_UPDATE: ("line1", "city", "pincode"),
    ActionType.PREPAID: (),
    ActionType.RTO: ("reason",),
    ActionType.OPT_OUT: (),
}

_STATUS_KEYS = frozenset({"status", "state", "current_status", "shipment_status", "event", "type"})
_NOT_DONE_RE = re.compile(r"fail|reject|cancel|undeliver")


# --- Payload and key ---------------------------------------------------------


def build_payload(proposed: ProposedAction) -> dict[str, Any]:
    """Map the agent's proposed action to the TMS request fields."""
    entities = proposed.entities
    if proposed.action is ActionType.REATTEMPT:
        return {"date": entities.date, "slot": entities.slot}
    if proposed.action is ActionType.ADDRESS_UPDATE:
        return {
            "line1": entities.address_line1,
            "landmark": entities.landmark,
            "city": entities.city,
            "pincode": entities.pincode,
        }
    if proposed.action is ActionType.RTO:
        return {"reason": proposed.reason or "customer_refused"}
    return {}


def _normalize(value: Any) -> Any:
    """Collapse whitespace, unwrap enums and drop None so equal requests get equal keys."""
    if isinstance(value, Enum):
        value = value.value
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, dict):
        return {str(k).strip(): _normalize(v) for k, v in value.items() if v is not None}
    if isinstance(value, (list, tuple)):
        return [_normalize(item) for item in value]
    return value


def compute_idempotency_key(awb: str, action_type: ActionType, payload: dict[str, Any]) -> str:
    """Return the SHA-256 of the canonical JSON of the AWB, action and payload."""
    canonical = json.dumps(
        {"awb": awb.strip(), "action_type": action_type.value, "payload": _normalize(payload)},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# --- Reading TMS responses ---------------------------------------------------
# Response shapes are not verified yet, so these look for strict evidence only.
# A missed match just repeats the write with the same Idempotency-Key.


def _dicts(node: Any, include_lists: bool) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _dicts(value, include_lists)
    elif isinstance(node, list) and include_lists:
        for item in node:
            yield from _dicts(item, include_lists)


def _fold(value: Any) -> str:
    return re.sub(r"[\s_-]+", "_", str(value).strip().casefold())


def shipment_reflects(
    shipment: dict[str, Any], action: ActionType, payload: dict[str, Any], *, include_history: bool = True
) -> bool:
    """Return True when the shipment clearly shows the action was applied."""
    wanted = {_fold(v) for k, v in payload.items() if v and k not in ("note", "reason")}
    for node in _dicts(shipment, include_history):
        scalars = {
            _fold(k): _fold(v) for k, v in node.items() if v is not None and not isinstance(v, (dict, list))
        }
        if any(_NOT_DONE_RE.search(v) for k, v in scalars.items() if k in _STATUS_KEYS):
            continue
        labels = [v for k, v in scalars.items() if k in _STATUS_KEYS]
        if action in (ActionType.REATTEMPT, ActionType.ADDRESS_UPDATE):
            found = wanted <= set(scalars.values())
        elif action is ActionType.PREPAID:
            # "PREPAID_PENDING" once the payment link is sent.
            found = any(v.startswith("prepaid") and (k == "mode" or "payment" in k) for k, v in scalars.items())
        elif action is ActionType.RTO:
            found = any(v.startswith(("rto", "return_to_origin")) for v in labels)
        else:
            found = any(v == "true" and k in ("opted_out", "opt_out") for k, v in scalars.items()) or any(
                v.startswith(("opt_out", "opted_out")) for v in labels
            )
        if found:
            return True
    return False


def _is_serviceable(body: dict[str, Any]) -> bool | None:
    """Return the serviceability flag, or None when the response has no clear one."""
    for node in _dicts(body, include_lists=False):
        for name in ("serviceable", "is_serviceable"):
            if isinstance(node.get(name), bool):
                return node[name]
    return None


# --- Execution ---------------------------------------------------------------


async def _write(
    client: TMSClient, awb: str, action: ActionType, payload: dict[str, Any], key: str, api_key: str | None
) -> dict[str, Any]:
    options = {"idempotency_key": key, "api_key": api_key}
    if action is ActionType.REATTEMPT:
        return await client.schedule_reattempt(
            awb, payload["date"], payload["slot"], payload.get("note", ""), **options
        )
    if action is ActionType.ADDRESS_UPDATE:
        return await client.update_address(
            awb, payload["line1"], payload.get("landmark", ""), payload["city"], payload["pincode"], **options
        )
    if action is ActionType.PREPAID:
        return await client.switch_to_prepaid(awb, **options)
    if action is ActionType.RTO:
        return await client.mark_rto(awb, payload["reason"], **options)
    return await client.opt_out(awb, **options)


async def _pincode_error(client: TMSClient, pincode: str, api_key: str | None) -> str | None:
    try:
        serviceable = _is_serviceable(await client.check_pincode(pincode, api_key=api_key))
    except TMSNotFoundError:
        serviceable = False
    if serviceable is None:
        return "pincode_serviceability_unclear"
    return None if serviceable else "pincode_unserviceable"


def _cached_result(action: ActionType, operation: dict[str, Any]) -> ResolutionResult:
    return ResolutionResult(
        action=action,
        status=OperationStatus.SUCCEEDED,
        idempotency_key=operation["idempotency_key"],
        cached=True,
        tms_response=(operation.get("metadata") or {}).get("tms_response"),
    )


async def _latest_success(
    operations: AsyncCollection, awb: str, tenant_id: str | None, action: ActionType
) -> dict[str, Any] | None:
    """Return the shipment's last confirmed operation of this type.

    `sequence` counts them in order. Timestamps cannot, because two can be equal.
    """
    return await operations.find_one(
        {
            "awb": awb,
            "tenant_id": tenant_id,  # None also matches a missing field
            "operation_type": action.value,
            "status": OperationStatus.SUCCEEDED.value,
        },
        sort=[("sequence", DESCENDING), ("completed_at", DESCENDING)],
    )


def _sequence(operation: dict[str, Any] | None) -> int:
    return (operation or {}).get("sequence") or 0


async def _finish(
    operations: AsyncCollection,
    awb: str,
    tenant_id: str | None,
    action: ActionType,
    key: str,
    status: OperationStatus,
    *,
    error: str | None = None,
    response: dict[str, Any] | None = None,
    reconciled: bool = False,
) -> ResolutionResult:
    """Store the final status. A failure never overwrites a success saved by a parallel call."""
    now = datetime.now(timezone.utc)
    query: dict[str, Any] = {"idempotency_key": key}
    changes: dict[str, Any] = {"status": status.value, "last_error": error, "updated_at": now}
    if status is OperationStatus.SUCCEEDED:
        latest = await _latest_success(operations, awb, tenant_id, action)
        changes |= {"sequence": _sequence(latest) + 1, "completed_at": now}
        changes |= {"metadata.tms_response": response, "reconciled": reconciled}
    else:
        query["status"] = {"$ne": OperationStatus.SUCCEEDED.value}
    updated = await operations.update_one(query, {"$set": changes})
    if not updated.matched_count and status is not OperationStatus.SUCCEEDED:
        return _cached_result(action, await operations.find_one({"idempotency_key": key}))
    logger.info("TMS operation %s %s: %s", action.value, status.value, error or "ok")
    return ResolutionResult(
        action=action, status=status, idempotency_key=key, error=error, tms_response=response
    )


async def execute_tms_resolution(
    database: AsyncDatabase,
    tms_client: TMSClient,
    awb: str,
    action_type: ActionType,
    payload: dict[str, Any],
    *,
    conversation_id: str | None = None,
    tenant_id: str | None = None,
    api_key: str | None = None,
    ndr_event_id: str | None = None,
) -> ResolutionResult:
    """Apply an action in the TMS at most once and report whether it is confirmed.

    `tenant_id` separates TMS accounts that use the same AWB, so that one account's
    finished operation is never taken for another's. `ndr_event_id` does the same for a delivery
    that failed again: booking the same day and slot once more is a new request.
    """
    if action_type not in REQUIRED_PAYLOAD:
        raise ValueError(f"{action_type.value} is not a TMS action")
    awb, payload = awb.strip(), _normalize(payload)
    operations = database["tms_operations"]
    keyed = {**payload, "tenant": tenant_id} if tenant_id else payload
    if ndr_event_id:
        keyed = {**keyed, "ndr": ndr_event_id}
    base_key = key = compute_idempotency_key(awb, action_type, keyed)

    missing = [field for field in REQUIRED_PAYLOAD[action_type] if not payload.get(field)]
    if missing:  # nothing to send, so nothing is recorded
        return ResolutionResult(
            action=action_type,
            status=OperationStatus.FAILED,
            idempotency_key=key,
            error=f"missing_fields:{','.join(missing)}",
        )

    existing = await operations.find_one({"idempotency_key": key})
    latest = await _latest_success(operations, awb, tenant_id, action_type)
    if latest and (latest.get("metadata") or {}).get("base_key") == base_key:
        return _cached_result(action_type, latest)

    # 24th -> 25th -> 24th again: the first key is spent, so the third request needs its own.
    superseded = bool(
        existing
        and latest
        and latest["idempotency_key"] != key
        and _sequence(latest) > (existing.get("started_after") or 0)
    )
    if superseded:
        key = compute_idempotency_key(
            awb, action_type, {**keyed, "supersedes": latest["idempotency_key"]}
        )
        existing = await operations.find_one({"idempotency_key": key})

    now = datetime.now(timezone.utc)
    if existing is None:
        try:
            await operations.insert_one(
                {
                    "idempotency_key": key,
                    "operation_type": action_type.value,
                    "awb": awb,
                    "conversation_id": conversation_id,
                    "tenant_id": tenant_id,
                    "status": OperationStatus.IN_PROGRESS.value,
                    "attempt_count": 1,
                    "started_after": _sequence(latest),
                    "last_error": None,
                    # The payload is what reconcile_unknown_operations looks for in the TMS.
                    "metadata": {"base_key": base_key, "payload": payload, "ndr_event_id": ndr_event_id},
                    "created_at": now,
                    "updated_at": now,
                }
            )
        except DuplicateKeyError:  # a parallel call inserted it first
            existing = await operations.find_one({"idempotency_key": key})

    if existing:
        if existing["status"] == OperationStatus.SUCCEEDED.value:
            return _cached_result(action_type, existing)
        if existing["status"] in (OperationStatus.IN_PROGRESS.value, OperationStatus.UNKNOWN.value):
            try:
                shipment = await tms_client.get_shipment(awb, api_key=api_key)
            except TMSClientError as exc:
                return await _finish(
                    operations, awb, tenant_id, action_type, key, OperationStatus.UNKNOWN, error=f"reconcile:{exc.error_code}"
                )
            # After a supersede or another failure, history also holds the older identical request, so it proves nothing.
            if shipment_reflects(shipment, action_type, payload, include_history=not (superseded or ndr_event_id)):
                return await _finish(
                    operations, awb, tenant_id, action_type, key, OperationStatus.SUCCEEDED, response=shipment, reconciled=True
                )
        await operations.update_one(
            {"idempotency_key": key, "status": {"$ne": OperationStatus.SUCCEEDED.value}},
            {
                "$set": {"status": OperationStatus.IN_PROGRESS.value, "updated_at": now},
                "$inc": {"attempt_count": 1},
            },
        )

    try:
        if action_type is ActionType.ADDRESS_UPDATE:
            if error := await _pincode_error(tms_client, payload["pincode"], api_key):
                return await _finish(operations, awb, tenant_id, action_type, key, OperationStatus.FAILED, error=error)
        response = await _write(tms_client, awb, action_type, payload, key, api_key)
    except TMSClientError as exc:
        # An unreadable 2xx may have been applied, and a 409 may be the replay of an applied write.
        status_code = exc.status_code or 0
        unsure = exc.retryable or 200 <= status_code < 300 or status_code == 409
        status = OperationStatus.UNKNOWN if unsure else OperationStatus.FAILED
        return await _finish(operations, awb, tenant_id, action_type, key, status, error=exc.error_code)
    except ValueError:  # the client refused the arguments before sending
        return await _finish(
            operations, awb, tenant_id, action_type, key, OperationStatus.FAILED, error="invalid_payload"
        )
    return await _finish(operations, awb, tenant_id, action_type, key, OperationStatus.SUCCEEDED, response=response)


async def _recheck(
    database: AsyncDatabase, tms_client: TMSClient, operation: dict[str, Any]
) -> bool:
    """Confirm one UNKNOWN operation if the TMS shows it. Never writes to the TMS."""
    operations = database["tms_operations"]
    awb, key = operation["awb"], operation["idempotency_key"]
    action, metadata = ActionType(operation["operation_type"]), operation.get("metadata") or {}
    payload = metadata.get("payload") or {}
    if any(not payload.get(field) for field in REQUIRED_PAYLOAD[action] if field != "reason"):
        return False  # saved before payloads were stored, so there is nothing to compare
    latest = await _latest_success(operations, awb, operation.get("tenant_id"), action)
    if _sequence(latest) > (operation.get("started_after") or 0):
        return False  # a newer request replaced this one; confirming it now would hide that

    shipment = await tms_client.get_shipment(awb)
    # A request repeated after a change has an older twin in the history, which proves nothing.
    repeated = metadata.get("base_key") not in (None, key) or bool(metadata.get("ndr_event_id"))
    if not shipment_reflects(shipment, action, payload, include_history=not repeated):
        return False
    await _finish(
        operations, awb, operation.get("tenant_id"), action, key,
        OperationStatus.SUCCEEDED, response=shipment, reconciled=True,
    )
    await record_stage(
        database, awb, TimelineStage.VERIFIED,
        conversation_id=operation.get("conversation_id"),
        metadata={"action": action.value, "source": "reconciliation"},
    )
    return True


async def reconcile_unknown_operations(
    database: AsyncDatabase, tms_client: TMSClient, limit: int = 20
) -> dict[str, int]:
    """Check UNKNOWN operations against the TMS and mark the ones it shows as SUCCEEDED.

    It only reads from the TMS, so it can never book anything twice. Operations that are not
    confirmed stay UNKNOWN and move to the back of the queue. Operations made with another
    TMS account (graded chats) are skipped, because this client cannot see them.
    """
    operations = database["tms_operations"]
    cursor = (
        operations.find({"status": OperationStatus.UNKNOWN.value, "tenant_id": None})
        .sort([("updated_at", ASCENDING)])
        .limit(limit)
    )
    counts = {"checked": 0, "confirmed": 0, "errors": 0}
    for operation in await cursor.to_list(length=limit):
        counts["checked"] += 1
        try:
            confirmed = await _recheck(database, tms_client, operation)
        except TMSAuthenticationError as exc:
            counts["errors"] += 1
            logger.error("reconciliation stopped: %s", exc.error_code)
            break  # every other check would fail the same way
        except (TMSClientError, PyMongoError) as exc:
            counts["errors"] += 1
            logger.warning("reconciliation of one operation failed: %s", type(exc).__name__)
            confirmed = False
        counts["confirmed"] += confirmed
        if not confirmed:
            await operations.update_one(
                {"idempotency_key": operation["idempotency_key"], "status": OperationStatus.UNKNOWN.value},
                {"$set": {"updated_at": datetime.now(timezone.utc)}},
            )
    if counts["checked"]:
        logger.info("reconciled UNKNOWN TMS operations: %s", counts)
    return counts
