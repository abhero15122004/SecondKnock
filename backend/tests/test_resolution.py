"""Tests for idempotent TMS resolution (in-memory MongoDB and TMS fakes)."""

import asyncio
import copy
from types import SimpleNamespace

import httpx
import pytest
from pymongo.errors import DuplicateKeyError

from app.agent.schemas import ActionType, ExtractedEntities, ProposedAction
from app.database.models.tms_operation import TmsOperationDocument
from app.integrations.tms.client import (
    TMSAuthenticationError,
    TMSClient,
    TMSClientError,
    TMSNotFoundError,
    TMSServerError,
    TMSTimeoutError,
    TMSValidationError,
)
from app.services.resolution import (
    OperationStatus,
    build_payload,
    compute_idempotency_key,
    execute_tms_resolution,
    shipment_reflects,
)

REATTEMPT = {"date": "2026-12-24", "slot": "evening"}
OTHER_DAY = {"date": "2026-12-25", "slot": "evening"}
ADDRESS = {"line1": "12 MG Road", "landmark": "Temple", "city": "Pune", "pincode": "411001"}


class FakeOperations:
    """The few collection methods used, with a unique idempotency_key."""

    def __init__(self) -> None:
        self.docs: list[dict] = []

    @staticmethod
    def _matches(doc: dict, query: dict) -> bool:
        return all(
            doc.get(k) != v["$ne"] if isinstance(v, dict) else doc.get(k) == v for k, v in query.items()
        )

    async def find_one(self, query, sort=None):
        await asyncio.sleep(0)
        found = [d for d in self.docs if self._matches(d, query)]
        if sort:
            found.sort(key=lambda d: d[sort[0][0]], reverse=True)
        return copy.deepcopy(found[0]) if found else None

    async def insert_one(self, doc):
        await asyncio.sleep(0)
        if any(d["idempotency_key"] == doc["idempotency_key"] for d in self.docs):
            raise DuplicateKeyError("duplicate")
        self.docs.append(copy.deepcopy(doc))

    async def update_one(self, query, update):
        await asyncio.sleep(0)
        found = [d for d in self.docs if self._matches(d, query)][:1]
        for doc in found:
            for path, value in update.get("$set", {}).items():
                *parents, leaf = path.split(".")
                target = doc
                for parent in parents:
                    target = target[parent]
                target[leaf] = value
            for field, amount in update.get("$inc", {}).items():
                doc[field] += amount
        return SimpleNamespace(matched_count=len(found))


class FakeTMS:
    """Returns or raises queued results per method and records calls."""

    def __init__(self, **results) -> None:
        self.results = {name: list(queue) for name, queue in results.items()}
        self.calls: list[str] = []
        self.keys: list[str] = []

    def __getattr__(self, name):
        async def call(*args, idempotency_key=None, api_key=None):
            await asyncio.sleep(0)
            self.calls.append(name)
            if idempotency_key:
                self.keys.append(idempotency_key)
            queue = self.results.get(name)
            result = queue.pop(0) if queue else {"ok": True}
            if isinstance(result, Exception):
                raise result
            return result

        return call


class Harness:
    def __init__(self, tms) -> None:
        self.tms, self.operations = tms, FakeOperations()

    async def run(self, action=ActionType.REATTEMPT, payload=REATTEMPT):
        return await execute_tms_resolution({"tms_operations": self.operations}, self.tms, "A1", action, payload)


def test_key_is_canonical() -> None:
    key = compute_idempotency_key("A1", ActionType.REATTEMPT, REATTEMPT)
    assert len(key) == 64
    same = {"slot": " evening ", "date": "2026-12-24", "note": None}
    assert compute_idempotency_key(" A1 ", ActionType.REATTEMPT, same) == key
    assert compute_idempotency_key("A2", ActionType.REATTEMPT, REATTEMPT) != key
    assert compute_idempotency_key("A1", ActionType.RTO, REATTEMPT) != key
    assert compute_idempotency_key("A1", ActionType.REATTEMPT, OTHER_DAY) != key


@pytest.mark.asyncio
async def test_success_is_confirmed_and_repeat_is_cached() -> None:
    run = Harness(FakeTMS())
    first, second = await run.run(), await run.run()
    assert first.confirmed and not first.cached
    assert second.confirmed and second.cached and second.tms_response == {"ok": True}
    assert run.tms.calls == ["schedule_reattempt"]
    assert run.tms.keys == [first.idempotency_key]
    TmsOperationDocument.model_validate(run.operations.docs[0])


@pytest.mark.asyncio
async def test_lost_response_is_reconciled_without_second_write() -> None:
    run = Harness(FakeTMS(
        schedule_reattempt=[TMSTimeoutError("lost")],
        get_shipment=[{"status": "reattempt_scheduled", "reattempt": dict(REATTEMPT)}],
    ))
    first = await run.run()
    assert first.status is OperationStatus.UNKNOWN and not first.confirmed
    assert (await run.run()).confirmed
    assert run.tms.calls == ["schedule_reattempt", "get_shipment"]


@pytest.mark.asyncio
async def test_unknown_not_in_tms_is_retried_with_same_key() -> None:
    run = Harness(FakeTMS(schedule_reattempt=[TMSServerError("down")], get_shipment=[{"status": "ndr"}]))
    await run.run()
    assert (await run.run()).confirmed
    assert run.tms.calls == ["schedule_reattempt", "get_shipment", "schedule_reattempt"]
    assert len(set(run.tms.keys)) == 1
    assert run.operations.docs[0]["attempt_count"] == 2


@pytest.mark.asyncio
async def test_crashed_in_progress_is_reconciled() -> None:
    run = Harness(FakeTMS(schedule_reattempt=[RuntimeError("crash")], get_shipment=[{"reattempt": REATTEMPT}]))
    with pytest.raises(RuntimeError):
        await run.run()
    assert run.operations.docs[0]["status"] == "IN_PROGRESS"
    assert (await run.run()).confirmed
    assert run.tms.calls == ["schedule_reattempt", "get_shipment"]


@pytest.mark.asyncio
async def test_failed_reconcile_does_not_write() -> None:
    run = Harness(FakeTMS(schedule_reattempt=[TMSTimeoutError("lost")], get_shipment=[TMSServerError("down")]))
    await run.run()
    result = await run.run()
    assert result.status is OperationStatus.UNKNOWN and result.error == "reconcile:tms_server_error"
    assert run.tms.calls == ["schedule_reattempt", "get_shipment"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "status"),
    [
        (TMSValidationError("bad"), OperationStatus.FAILED),
        (TMSAuthenticationError("no"), OperationStatus.FAILED),
        (TMSNotFoundError("none"), OperationStatus.FAILED),
        (TMSValidationError("not json", status_code=200), OperationStatus.UNKNOWN),
        (TMSClientError("conflict", status_code=409), OperationStatus.UNKNOWN),
    ],
)
async def test_error_status(error: Exception, status: OperationStatus) -> None:
    run = Harness(FakeTMS(schedule_reattempt=[error]))
    result = await run.run()
    assert result.status is status and not result.confirmed
    assert run.operations.docs[0]["status"] == status.value


@pytest.mark.asyncio
async def test_failed_operation_can_be_tried_again() -> None:
    run = Harness(FakeTMS(schedule_reattempt=[TMSAuthenticationError("bad key")]))
    await run.run()
    assert (await run.run()).confirmed
    assert "get_shipment" not in run.tms.calls


@pytest.mark.asyncio
async def test_switching_back_to_an_earlier_date_is_sent_again() -> None:
    run = Harness(FakeTMS(
        schedule_reattempt=[{}, {}, TMSTimeoutError("lost"), {}],
        get_shipment=[{"reattempt": OTHER_DAY, "timeline": [REATTEMPT, OTHER_DAY]}],
    ))
    await run.run(payload=REATTEMPT)
    await run.run(payload=OTHER_DAY)
    assert not (await run.run(payload=REATTEMPT)).confirmed
    assert (await run.run(payload=REATTEMPT)).confirmed  # old timeline entry is not taken as proof
    assert (await run.run(payload=REATTEMPT)).cached
    assert run.tms.calls.count("schedule_reattempt") == 4
    assert run.tms.keys[0] != run.tms.keys[2] == run.tms.keys[3]


@pytest.mark.asyncio
async def test_parallel_calls_share_one_key_and_keep_success() -> None:
    run = Harness(FakeTMS(schedule_reattempt=[{"ok": True}, TMSTimeoutError("lost")], get_shipment=[{}]))
    results = await asyncio.gather(run.run(), run.run())
    assert all(r.confirmed for r in results)
    assert len(run.operations.docs) == 1 and run.operations.docs[0]["status"] == "SUCCEEDED"
    assert len(set(run.tms.keys)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "status", "error"),
    [
        ({"serviceable": False}, OperationStatus.FAILED, "pincode_unserviceable"),
        (TMSNotFoundError("none"), OperationStatus.FAILED, "pincode_unserviceable"),
        ({"city": "Pune"}, OperationStatus.FAILED, "pincode_serviceability_unclear"),
        (TMSTimeoutError("slow"), OperationStatus.UNKNOWN, "tms_timeout_error"),
    ],
)
async def test_address_is_not_written_unless_serviceable(reply, status, error) -> None:
    run = Harness(FakeTMS(check_pincode=[reply]))
    result = await run.run(ActionType.ADDRESS_UPDATE, ADDRESS)
    assert (result.status, result.error, result.confirmed) == (status, error, False)
    assert run.tms.calls == ["check_pincode"]


@pytest.mark.asyncio
async def test_serviceable_address_is_written() -> None:
    run = Harness(FakeTMS(check_pincode=[{"data": {"serviceable": True}}]))
    assert (await run.run(ActionType.ADDRESS_UPDATE, ADDRESS)).confirmed
    assert run.tms.calls == ["check_pincode", "update_address"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "payload", "method"),
    [
        (ActionType.PREPAID, {}, "switch_to_prepaid"),
        (ActionType.RTO, {"reason": "refusal"}, "mark_rto"),
        (ActionType.OPT_OUT, {}, "opt_out"),
    ],
)
async def test_other_actions(action: ActionType, payload: dict, method: str) -> None:
    run = Harness(FakeTMS())
    assert (await run.run(action, payload)).confirmed
    assert run.tms.calls == [method]


@pytest.mark.asyncio
async def test_missing_fields_and_non_tms_actions() -> None:
    run = Harness(FakeTMS())
    result = await run.run(payload={"date": "2026-12-24", "slot": None})
    assert result.error == "missing_fields:slot" and not result.confirmed
    with pytest.raises(ValueError):
        await run.run(ActionType.REDIRECT, {})
    assert run.tms.calls == [] and run.operations.docs == []


@pytest.mark.parametrize(
    ("shipment", "action", "payload", "expected"),
    [
        ({"timeline": [{"event": "reattempt", **REATTEMPT}]}, ActionType.REATTEMPT, REATTEMPT, True),
        ({"attempts": [{"status": "undelivered", **REATTEMPT}]}, ActionType.REATTEMPT, REATTEMPT, False),
        ({"reattempt": OTHER_DAY}, ActionType.REATTEMPT, REATTEMPT, False),
        ({"address": {**ADDRESS, "pincode": 411001}}, ActionType.ADDRESS_UPDATE, ADDRESS, True),
        ({"address": {**ADDRESS, "line1": "9 Old Road"}}, ActionType.ADDRESS_UPDATE, ADDRESS, False),
        ({"payment_mode": "Prepaid"}, ActionType.PREPAID, {}, True),
        ({"payment_mode": "COD"}, ActionType.PREPAID, {}, False),
        ({"status": "RTO Initiated"}, ActionType.RTO, {"reason": "x"}, True),
        ({"status": "rto_cancelled"}, ActionType.RTO, {"reason": "x"}, False),
        ({"opted_out": True}, ActionType.OPT_OUT, {}, True),
        ({"opted_out": False}, ActionType.OPT_OUT, {}, False),
    ],
)
def test_shipment_reflects(shipment, action, payload, expected) -> None:
    assert shipment_reflects(shipment, action, payload) is expected


def test_build_payload_from_proposed_action() -> None:
    proposed = ProposedAction(action="reattempt", entities=ExtractedEntities(date="2026-12-24", slot="evening"))
    assert compute_idempotency_key("A1", proposed.action, build_payload(proposed)) == compute_idempotency_key(
        "A1", ActionType.REATTEMPT, REATTEMPT
    )


@pytest.mark.asyncio
async def test_with_real_client_key_reaches_tms() -> None:
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["Idempotency-Key"])
        return httpx.Response(200, json={"status": "scheduled"})

    run = Harness(TMSClient("http://tms.test", transport=httpx.MockTransport(handler)))
    result = await run.run()
    assert result.confirmed and seen == [result.idempotency_key]


@pytest.mark.asyncio
async def test_switching_back_works_with_equal_timestamps() -> None:
    run = Harness(FakeTMS())
    for payload in (REATTEMPT, OTHER_DAY, REATTEMPT, OTHER_DAY):
        assert not (await run.run(payload=payload)).cached
        for doc in run.operations.docs:
            doc["created_at"] = doc["completed_at"] = run.operations.docs[0]["created_at"]
        assert (await run.run(payload=payload)).cached
    assert len(set(run.tms.keys)) == 4


@pytest.mark.asyncio
async def test_lost_prepaid_answer_is_confirmed_by_the_pending_payment() -> None:
    shipment = {"payment_mode": "PREPAID_PENDING", "status": "NDR", "timeline": [{"event": "PAYMENT_LINK_SENT"}]}
    run = Harness(FakeTMS(switch_to_prepaid=[TMSTimeoutError("lost")], get_shipment=[shipment]))
    assert not (await run.run(ActionType.PREPAID, {})).confirmed
    assert (await run.run(ActionType.PREPAID, {})).confirmed
    assert run.tms.calls == ["switch_to_prepaid", "get_shipment"]


@pytest.mark.asyncio
async def test_same_slot_is_booked_again_after_another_failure() -> None:
    run = Harness(FakeTMS())
    await run.run()
    for _ in range(2):
        again = await execute_tms_resolution(
            {"tms_operations": run.operations}, run.tms, "A1", ActionType.REATTEMPT, REATTEMPT, ndr_event_id="N2"
        )
        assert again.confirmed
    assert run.tms.calls == ["schedule_reattempt"] * 2 and len(set(run.tms.keys)) == 2
