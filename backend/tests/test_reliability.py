"""Reliability tests: idempotent TMS writes, timeline, reminders and voice fallback.

MongoDB is an in-memory fake and TMSClient a spec'd mock, so nothing leaves the process.
"""

import copy
from collections import defaultdict
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pymongo.errors import DuplicateKeyError

from app.agent.schemas import ActionType
from app.integrations.tms.client import TMSClient, TMSTimeoutError
from app.services.resolution import OperationStatus, compute_idempotency_key, execute_tms_resolution
from app.services.timeline import TimelineStage, get_timeline, record_stage
from app.workers.reminders import auto_cancel_reminder, schedule_reminder, send_reminder
from app.workers.voice_fallback import run_voice_fallback

REATTEMPT = {"date": "2026-12-24", "slot": "evening"}
ADDRESS = {"line1": "12 MG Road", "landmark": "Temple", "city": "Pune", "pincode": "411001"}
OPERATORS = {"$ne": lambda a, b: a != b, "$gte": lambda a, b: a is not None and a >= b}


class FakeCollection:
    """The MongoDB calls used by the services, with unique `_id` and `idempotency_key`."""

    def __init__(self) -> None:
        self.docs: list[dict] = []

    def _find(self, query: dict) -> list[dict]:
        def matches(doc: dict) -> bool:
            return all(
                all(OPERATORS[op](doc.get(field), value) for op, value in expected.items())
                if isinstance(expected, dict)
                else doc.get(field) == expected
                for field, expected in query.items()
            )

        return [doc for doc in self.docs if matches(doc)]

    async def find_one(self, query, sort=None):
        found = self._find(query)
        if sort:
            found.sort(key=lambda doc: doc[sort[0][0]], reverse=sort[0][1] < 0)
        return copy.deepcopy(found[0]) if found else None

    async def count_documents(self, query):
        return len(self._find(query))

    async def insert_one(self, doc):
        for field in ("_id", "idempotency_key"):
            if field in doc and self._find({field: doc[field]}):
                raise DuplicateKeyError(field)
        self.docs.append(copy.deepcopy(doc))

    async def update_one(self, query, update):
        found = self._find(query)[:1]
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

    def find(self, query):
        found = copy.deepcopy(self._find(query))
        cursor = SimpleNamespace(to_list=AsyncMock(side_effect=lambda length: found[:length]))

        def sort(keys):
            found.sort(key=lambda doc: doc[keys[0][0]], reverse=keys[0][1] < 0)
            return cursor

        cursor.sort = sort
        return cursor


@pytest.fixture
def db():
    return defaultdict(FakeCollection)


@pytest.fixture
def tms():
    client = AsyncMock(spec=TMSClient)
    client.schedule_reattempt.return_value = {"status": "scheduled"}
    client.update_address.return_value = {"status": "updated"}
    return client


# --- Idempotent writes -------------------------------------------------------


def test_idempotency_key_is_deterministic() -> None:
    key = compute_idempotency_key("A1", ActionType.REATTEMPT, REATTEMPT)
    # Fixed value: a changed algorithm would orphan keys already stored in MongoDB.
    assert key == "5a539e90db472f35b922665e902359f351d135a2ee45b481c0adbf33d0a62a9b"
    assert key == compute_idempotency_key("A1 ", ActionType.REATTEMPT, {"slot": "evening ", "date": " 2026-12-24"})
    assert key != compute_idempotency_key("A1", ActionType.REATTEMPT, {**REATTEMPT, "slot": "morning"})


@pytest.mark.asyncio
async def test_duplicate_request_is_served_from_cache(db, tms) -> None:
    first = await execute_tms_resolution(db, tms, "A1", ActionType.REATTEMPT, REATTEMPT)
    second = await execute_tms_resolution(db, tms, "A1", ActionType.REATTEMPT, REATTEMPT)

    assert first.confirmed and not first.cached
    assert second.confirmed and second.cached and second.status is OperationStatus.SUCCEEDED
    assert second.tms_response == {"status": "scheduled"}
    tms.schedule_reattempt.assert_awaited_once_with(
        "A1", "2026-12-24", "evening", "", idempotency_key=first.idempotency_key, api_key=None
    )
    tms.get_shipment.assert_not_awaited()


@pytest.mark.asyncio
async def test_lost_response_already_applied_is_not_rescheduled(db, tms) -> None:
    tms.schedule_reattempt.side_effect = TMSTimeoutError("lost")
    tms.get_shipment.return_value = {"awb": "A1", "reattempt": REATTEMPT}

    first = await execute_tms_resolution(db, tms, "A1", ActionType.REATTEMPT, REATTEMPT)
    assert first.status is OperationStatus.UNKNOWN and not first.confirmed
    assert db["tms_operations"].docs[0]["status"] == "UNKNOWN"

    second = await execute_tms_resolution(db, tms, "A1", ActionType.REATTEMPT, REATTEMPT)
    assert second.confirmed
    assert db["tms_operations"].docs[0]["status"] == "SUCCEEDED"
    tms.get_shipment.assert_awaited_once()
    tms.schedule_reattempt.assert_awaited_once()


@pytest.mark.asyncio
async def test_lost_response_not_applied_is_retried_after_reconcile(db, tms) -> None:
    tms.schedule_reattempt.side_effect = [TMSTimeoutError("lost"), {"status": "scheduled"}]
    tms.get_shipment.return_value = {"awb": "A1", "status": "ndr_open"}

    await execute_tms_resolution(db, tms, "A1", ActionType.REATTEMPT, REATTEMPT)
    second = await execute_tms_resolution(db, tms, "A1", ActionType.REATTEMPT, REATTEMPT)

    assert second.confirmed
    assert [call[0] for call in tms.mock_calls] == ["schedule_reattempt", "get_shipment", "schedule_reattempt"]
    keys = {call.kwargs["idempotency_key"] for call in tms.schedule_reattempt.await_args_list}
    assert keys == {second.idempotency_key}


@pytest.mark.asyncio
async def test_address_update_checks_pincode_first(db, tms) -> None:
    tms.check_pincode.return_value = {"serviceable": False}
    blocked = await execute_tms_resolution(db, tms, "A1", ActionType.ADDRESS_UPDATE, ADDRESS)
    assert (blocked.confirmed, blocked.status, blocked.error) == (
        False, OperationStatus.FAILED, "pincode_unserviceable",
    )
    tms.update_address.assert_not_awaited()

    tms.reset_mock()
    tms.check_pincode.return_value = {"serviceable": True}
    assert (await execute_tms_resolution(db, tms, "A2", ActionType.ADDRESS_UPDATE, ADDRESS)).confirmed
    assert [call[0] for call in tms.mock_calls] == ["check_pincode", "update_address"]


# --- Timeline ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_timeline_appends_every_stage_in_order(db) -> None:
    for stage in TimelineStage:
        before = copy.deepcopy(db["shipment_timeline"].docs)
        await record_stage(db, "A1", stage, metadata={"phone": "9876543210"})
        assert db["shipment_timeline"].docs[:-1] == before  # earlier entries are untouched
    await record_stage(db, "A2", TimelineStage.NDR_RECEIVED)

    entries = await get_timeline(db, "A1")
    assert [entry["stage"] for entry in entries] == [
        "ndr_received", "contacted", "extracted", "op_attempted", "verified", "closed",
    ]
    times = [entry["created_at"] for entry in entries]
    assert times == sorted(times)
    assert "9876543210" not in str(entries)


# --- Reminder and voice fallback ---------------------------------------------


class Outreach:
    """One open conversation with mocked queueing, messaging and calling."""

    def __init__(self, db) -> None:
        self.db = db
        self.conversation = {"conversation_id": "C1", "awb": "A1", "status": "open", "language": "hi"}
        db["conversations"].docs.append(self.conversation)
        self.enqueue, self.enqueue_voice, self.send, self.call = (AsyncMock() for _ in range(4))

    async def schedule(self) -> bool:
        return await schedule_reminder(self.db, "C1", enqueue=self.enqueue)

    async def remind(self) -> str:
        return await send_reminder(self.db, "C1", send=self.send, enqueue_voice=self.enqueue_voice)

    async def voice(self) -> str:
        return await run_voice_fallback(self.db, "C1", place_call=self.call)


@pytest.fixture
def outreach(db):
    return Outreach(db)


BLOCKS = pytest.mark.parametrize(
    "change", [{"opted_out": True}, {"status": "resolved"}, {"human_takeover": True}],
    ids=["stop", "resolved", "takeover"],
)


@pytest.mark.asyncio
async def test_only_one_reminder_per_conversation(outreach) -> None:
    assert await outreach.schedule() is True
    assert await outreach.schedule() is False
    assert await outreach.remind() == "sent"
    assert await outreach.remind() == "skipped"
    assert await outreach.schedule() is False
    outreach.enqueue.assert_awaited_once()
    outreach.send.assert_awaited_once()
    assert [doc["attempt_number"] for doc in outreach.db["reminders"].docs] == [1]


@pytest.mark.asyncio
@BLOCKS
async def test_pending_reminder_is_auto_cancelled(outreach, change) -> None:
    await outreach.schedule()
    outreach.conversation.update(change)
    assert await auto_cancel_reminder(outreach.db, "C1") is True
    assert outreach.db["reminders"].docs[0]["status"] == "cancelled"
    assert await outreach.remind() == "skipped"
    assert await outreach.voice() == "skipped"
    outreach.send.assert_not_awaited()
    outreach.call.assert_not_awaited()


@pytest.mark.asyncio
async def test_voice_call_only_after_unanswered_reminder(outreach) -> None:
    assert await outreach.voice() == "skipped"  # no reminder
    await outreach.schedule()
    assert await outreach.voice() == "skipped"  # reminder not sent
    await outreach.remind()
    outreach.enqueue_voice.assert_awaited_once()
    assert await outreach.voice() == "called"
    assert await outreach.voice() == "skipped"
    outreach.call.assert_awaited_once_with("C1", "A1")


@pytest.mark.asyncio
async def test_no_voice_call_when_customer_replied(outreach) -> None:
    await outreach.schedule()
    await outreach.remind()
    outreach.db["messages"].docs.append(
        {"conversation_id": "C1", "role": "customer", "created_at": datetime.now(timezone.utc)}
    )
    assert await outreach.voice() == "cancelled"
    outreach.call.assert_not_awaited()


@pytest.mark.asyncio
@BLOCKS
async def test_no_voice_call_when_blocked_after_reminder(outreach, change) -> None:
    await outreach.schedule()
    await outreach.remind()
    outreach.conversation.update(change)
    assert await outreach.voice() == "cancelled"
    outreach.call.assert_not_awaited()
