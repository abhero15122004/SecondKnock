"""Tests for the timeline, one-reminder policy and voice fallback (no Redis, Celery or MongoDB)."""

import asyncio
import copy
import hashlib
import logging
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pymongo.errors import DuplicateKeyError

from app.agent.safety import IST, guard_outbound_reply
from app.core.config import get_settings
from app.core.exceptions import AppError
from app.database.models.conversation import ReminderDocument
from app.integrations.tms.client import TMSClient
from app.services import chat
from app.services.operations import save_event
from app.services.opt_outs import customer_key, record_opt_out
from app.services.timeline import get_timeline, record_stage
from app.workers import reminders, voice_fallback
from app.workers.celery_app import celery_app
from app.workers.reminders import (
    REMINDER_TEXTS,
    auto_cancel_reminder,
    cancel_reminder,
    next_contact_time,
    schedule_reminder,
    send_reminder,
)
from app.workers.voice_fallback import run_voice_fallback
from tests.test_day4_api import Database


class FakeCollection:
    def __init__(self) -> None:
        self.docs: list[dict] = []

    @staticmethod
    def _matches(doc, query):
        return all(
            doc.get(k) >= v["$gte"] if isinstance(v, dict) else doc.get(k) == v for k, v in query.items()
        )

    def _find(self, query):
        return [d for d in self.docs if self._matches(d, query)]

    async def find_one(self, query):
        await asyncio.sleep(0)
        return copy.deepcopy(next(iter(self._find(query)), None))

    async def count_documents(self, query):
        return len(self._find(query))

    async def insert_one(self, doc):
        await asyncio.sleep(0)
        if "_id" in doc and self._find({"_id": doc["_id"]}):
            raise DuplicateKeyError("duplicate")
        self.docs.append(copy.deepcopy(doc))

    async def update_one(self, query, update):
        await asyncio.sleep(0)
        found = self._find(query)[:1]
        for doc in found:
            for path, value in update["$set"].items():
                *parents, leaf = path.split(".")
                target = doc
                for parent in parents:
                    target = target[parent]
                target[leaf] = value
        return SimpleNamespace(matched_count=len(found))

    async def delete_one(self, query):
        for doc in self._find(query)[:1]:
            self.docs.remove(doc)

    def find(self, query):
        docs = self._find(query)

        async def to_list(length):
            return docs[:length]

        cursor = SimpleNamespace(to_list=to_list)
        cursor.sort = lambda keys: cursor
        return cursor


class Harness:
    def __init__(self, **conversation) -> None:
        self.db = defaultdict(FakeCollection)
        self.conversation = {"conversation_id": "C1", "awb": "A1", "status": "open", "language": "en",
                             "opted_out": False, "human_takeover": False, **conversation}
        self.db["conversations"].docs.append(self.conversation)
        self.queued, self.voice_queued, self.sent, self.calls = [], [], [], []

    async def enqueue(self, conversation_id, when):
        self.queued.append(when)

    async def enqueue_voice(self, conversation_id, when):
        self.voice_queued.append(when)

    async def send(self, conversation_id, text):
        self.sent.append(text)

    async def place_call(self, conversation_id, awb):
        self.calls.append(awb)

    def reply(self):
        self.db["messages"].docs.append(
            {"conversation_id": "C1", "role": "customer", "created_at": datetime.now(timezone.utc)}
        )

    async def schedule(self):
        return await schedule_reminder(self.db, "C1", enqueue=self.enqueue)

    async def remind(self):
        return await send_reminder(self.db, "C1", send=self.send, enqueue_voice=self.enqueue_voice)

    async def voice(self):
        return await run_voice_fallback(self.db, "C1", place_call=self.place_call)

    @property
    def reminder(self):
        return self.db["reminders"].docs[0]


BLOCKS = [
    ({"opted_out": True}, "opted_out"),
    ({"status": "resolved"}, "resolved"),
    ({"human_takeover": True}, "human_takeover"),
]


@pytest.mark.asyncio
async def test_only_one_reminder_even_in_parallel() -> None:
    h = Harness()
    assert sorted(await asyncio.gather(h.schedule(), h.schedule(), h.schedule())) == [False, False, True]
    assert len(h.queued) == 1 and h.reminder["attempt_number"] == 1
    assert sorted(await asyncio.gather(h.remind(), h.remind())) == ["sent", "skipped"]
    assert not await h.schedule()
    assert h.sent == [REMINDER_TEXTS["en"]]
    ReminderDocument.model_validate({k: v for k, v in h.reminder.items() if k != "_id"})


@pytest.mark.asyncio
@pytest.mark.parametrize(("change", "reason"), BLOCKS)
async def test_blocked_conversation_is_not_scheduled_or_sent(change, reason) -> None:
    assert not await Harness(**change).schedule()

    cancelled = Harness()
    await cancelled.schedule()
    assert not await auto_cancel_reminder(cancelled.db, "C1")
    cancelled.conversation.update(change)
    assert await auto_cancel_reminder(cancelled.db, "C1")
    assert (cancelled.reminder["status"], cancelled.reminder["metadata"]) == ("cancelled", {"reason": reason})
    assert await cancelled.remind() == "skipped"

    unnoticed = Harness()  # auto_cancel_reminder was never called
    await unnoticed.schedule()
    unnoticed.conversation.update(change)
    assert await unnoticed.remind() == "cancelled"
    assert cancelled.sent == unnoticed.sent == unnoticed.voice_queued == []


@pytest.mark.asyncio
async def test_reply_before_reminder_cancels_it() -> None:
    h = Harness()
    await h.schedule()
    h.reply()
    assert await h.remind() == "cancelled" and h.sent == []


@pytest.mark.asyncio
async def test_cancelled_reminder_can_be_scheduled_again_until_one_is_sent() -> None:
    h = Harness()
    await h.schedule()
    h.reply()
    assert await cancel_reminder(h.db, "C1", "customer_replied")

    assert sorted(await asyncio.gather(h.schedule(), h.schedule())) == [False, True]
    assert len(h.db["reminders"].docs) == 1 and len(h.queued) == 2
    assert h.reminder["status"] == "scheduled" and h.reminder["metadata"] == {}
    assert await h.remind() == "sent"  # the reply before rescheduling does not cancel it

    assert not await h.schedule()
    h.reminder["status"] = "cancelled"  # sent_at alone is enough to block
    assert not await h.schedule()
    assert len(h.sent) == 1


@pytest.mark.asyncio
async def test_task_left_from_cancelled_reminder_does_not_send_early() -> None:
    h = Harness()
    await schedule_reminder(h.db, "C1", delay=timedelta(hours=1), enqueue=h.enqueue)
    await cancel_reminder(h.db, "C1", "customer_replied")
    await schedule_reminder(h.db, "C1", delay=timedelta(days=2), enqueue=h.enqueue)
    old, new = h.queued
    options = {"send": h.send, "enqueue_voice": h.enqueue_voice}
    assert await send_reminder(h.db, "C1", due_at=old, **options) == "skipped"
    assert h.sent == []
    assert await send_reminder(h.db, "C1", due_at=new, **options) == "sent"


@pytest.mark.asyncio
async def test_voice_call_after_unanswered_reminder_happens_once() -> None:
    h = Harness()
    await h.schedule()
    assert await h.voice() == "skipped"  # reminder not sent yet
    await h.remind()
    assert len(h.voice_queued) == 1
    assert sorted(await asyncio.gather(h.voice(), h.voice())) == ["called", "skipped"]
    assert h.calls == ["A1"]
    stages = await get_timeline(h.db, "A1")
    assert [s["metadata"]["channel"] for s in stages] == ["reminder", "voice"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("change", "reason"), BLOCKS)
async def test_voice_respects_blocks(change, reason) -> None:
    h = Harness()
    await h.schedule()
    await h.remind()
    h.conversation.update(change)
    assert await h.voice() == "cancelled" and h.calls == []
    assert h.reminder["metadata"]["voice_reason"] == reason


@pytest.mark.asyncio
async def test_no_voice_call_after_reply_or_failed_reminder() -> None:
    replied = Harness()
    await replied.schedule()
    await replied.remind()
    replied.reply()
    assert await replied.voice() == "cancelled"

    failed = Harness()
    await failed.schedule()

    async def broken(*_):
        raise TimeoutError

    assert await send_reminder(failed.db, "C1", send=broken, enqueue_voice=failed.enqueue_voice) == "failed"
    assert await failed.remind() == "skipped"  # may have been delivered, so never repeated
    assert await failed.voice() == "skipped" and failed.voice_queued == []


@pytest.mark.asyncio
async def test_broker_failure_frees_the_reminder() -> None:
    h = Harness()

    async def broken(*_):
        raise ConnectionError

    with pytest.raises(ConnectionError):
        await schedule_reminder(h.db, "C1", enqueue=broken)
    assert await h.schedule()


@pytest.mark.parametrize(
    ("hour", "expected_day", "expected_hour"), [(14, 22, 14), (22, 23, 9), (2, 22, 9), (21, 23, 9), (9, 22, 9)]
)
def test_contact_hours(hour: int, expected_day: int, expected_hour: int) -> None:
    result = next_contact_time(datetime(2026, 12, 22, hour, 0, tzinfo=IST)).astimezone(IST)
    assert (result.day, result.hour) == (expected_day, expected_hour)


def test_reminder_texts_are_safe() -> None:
    assert set(REMINDER_TEXTS) == {"en", "hi", "hinglish", "ta"}
    assert all(guard_outbound_reply(text)[0] for text in REMINDER_TEXTS.values())


@pytest.mark.asyncio
async def test_timeline_is_ordered_and_pii_safe() -> None:
    db = defaultdict(FakeCollection)
    await record_stage(db, "A1", "ndr_received")
    await record_stage(db, "A1", "extracted", conversation_id="C1", metadata={
        "intent": "reschedule", "date": "2026-12-23", "phone": "9876543210", "address_line1": "12 MG Road",
        "customer_name": "Ravi", "info": "call 9876543210", "items": [{"text": "hi", "mail": "a@b.com"}],
    })
    entries = await get_timeline(db, "A1")
    assert [e["stage"] for e in entries] == ["ndr_received", "extracted"]
    stored = str(entries)
    assert not any(pii in stored for pii in ("9876543210", "MG Road", "Ravi", "a@b.com", "'hi'"))
    assert entries[1]["metadata"]["intent"] == "reschedule" and entries[1]["metadata"]["date"] == "2026-12-23"
    with pytest.raises(ValueError):
        await record_stage(db, "A1", "unknown_stage")


def test_celery_configuration() -> None:
    settings = get_settings()
    assert celery_app.conf.broker_url == settings.celery_broker_url
    assert celery_app.conf.result_backend == settings.celery_result_backend
    assert {reminders.REMINDER_TASK, reminders.VOICE_TASK} <= set(celery_app.tasks)
    assert voice_fallback.voice_fallback_task.name == reminders.VOICE_TASK
    longest = max(reminders.REMINDER_DELAY, reminders.VOICE_DELAY) + timedelta(hours=12)
    assert celery_app.conf.broker_transport_options["visibility_timeout"] > longest.total_seconds()


@pytest.mark.asyncio
async def test_enqueue_uses_task_name_and_eta(monkeypatch: pytest.MonkeyPatch) -> None:
    published = []
    monkeypatch.setattr(celery_app, "send_task", lambda name, **options: published.append((name, options)))
    h = Harness()
    assert await schedule_reminder(h.db, "C1")
    assert await send_reminder(h.db, "C1") == "sent"
    assert [name for name, _ in published] == ["reminders.send", "voice_fallback.run"]
    reminder, voice = (options for _, options in published)
    assert reminder["args"] == ["C1", reminder["eta"].isoformat()] and voice["args"] == ["C1"]
    assert reminder["eta"] == h.reminder["due_at"] and voice["eta"].tzinfo


def test_tasks_run_with_their_own_database(monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness()
    asyncio.run(h.schedule())
    for module in (reminders, voice_fallback):
        monkeypatch.setattr(module, "run_with_database", lambda operation: asyncio.run(operation(h.db)))
    monkeypatch.setattr(celery_app, "send_task", lambda *args, **options: None)
    assert reminders.send_reminder_task.apply(args=["C1"]).get() == "sent"
    assert voice_fallback.voice_fallback_task.apply(args=["C1"]).get() == "called"


@pytest.mark.asyncio
@pytest.mark.parametrize("replied_after", [False, True])
async def test_replies_are_ordered_even_with_equal_timestamps(replied_after: bool) -> None:
    h = Harness()
    await h.schedule()
    h.reply()
    await cancel_reminder(h.db, "C1", "customer_replied")
    await h.schedule()
    if replied_after:
        h.reply()
    for message in h.db["messages"].docs:
        message["created_at"] = h.reminder["created_at"]
    assert await h.remind() == ("cancelled" if replied_after else "sent")


# --- Mock labels -------------------------------------------------------------


@pytest.mark.asyncio
async def test_mocked_dispatches_are_labelled(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    h = Harness()
    await h.schedule()
    assert await send_reminder(h.db, "C1", enqueue_voice=h.enqueue_voice) == "sent"
    assert await run_voice_fallback(h.db, "C1") == "called"
    assert "MOCKED reminder" in caplog.text and "MOCKED voice call" in caplog.text
    assert h.reminder["metadata"] == {
        "dry_run": True, "delivery": "mocked", "voice_dry_run": True, "voice_delivery": "mocked",
    }
    entries = await get_timeline(h.db, "A1")
    assert [(e["metadata"]["delivery"], e["metadata"]["dry_run"]) for e in entries] == [("mocked", True)] * 2


@pytest.mark.asyncio
async def test_real_dispatches_are_labelled_live() -> None:
    h = Harness()
    await h.schedule()
    await h.remind()
    await h.voice()
    assert h.reminder["metadata"]["delivery"] == h.reminder["metadata"]["voice_delivery"] == "live"


# --- Customer-wide STOP ------------------------------------------------------

PHONE = "+91 98765 43210"


def _event(awb: str, phone: str) -> dict:
    return {"ndr_id": f"N-{awb}", "awb": awb, "brand": "Acme", "customer": {"name": "Ravi", "phone": phone}}


@pytest.fixture
def customer_db():
    """A1 and A2 belong to one customer, written differently; B1 to another."""
    db = Database()
    for awb, phone in (("A1", PHONE), ("A2", "09876543210"), ("B1", "9123456789")):
        asyncio.run(save_event(db, _event(awb, phone)))
    return db


def _reminder(db, awb: str) -> str | None:
    return next((r["status"] for r in db["reminders"].docs if r["awb"] == awb), None)


@pytest.mark.asyncio
async def test_stop_covers_every_shipment_of_the_customer(customer_db) -> None:
    db, tms, enqueue, send = customer_db, AsyncMock(spec=TMSClient), AsyncMock(), AsyncMock()
    assert await chat.start_outreach(db, tms, "A2")
    assert await schedule_reminder(db, "conv-A2", "A2", enqueue=enqueue)

    await chat.accept_customer_message(db, "A1", "STOP")
    await chat.run_agent_turn(db, tms, "A1", llm=AsyncMock(), enqueue_reminder=enqueue)

    # The reminder already waiting for the other shipment is not sent, and none can be added.
    assert await send_reminder(db, "conv-A2", send=send, enqueue_voice=enqueue) == "cancelled"
    assert _reminder(db, "A2") == "cancelled" and not await schedule_reminder(db, "conv-A2", "A2", enqueue=enqueue)
    send.assert_not_awaited()

    # A shipment that appears later is muted too; another customer's is not.
    await save_event(db, _event("A3", "98765-43210"))
    assert not await chat.start_outreach(db, tms, "A3")
    assert (await chat.get_history(db, "A3"))["turn_status"] == "opted_out"
    with pytest.raises(AppError):
        await chat.send_operator_message(db, "A2", "hello")
    assert await chat.start_outreach(db, tms, "B1")


@pytest.mark.asyncio
async def test_only_a_hash_of_the_phone_is_stored(customer_db) -> None:
    db = customer_db
    await chat.accept_customer_message(db, "A1", "STOP")
    await chat.run_agent_turn(db, AsyncMock(spec=TMSClient), "A1", llm=AsyncMock())
    [record] = db["opt_outs"].docs
    assert record["_id"] == hashlib.sha256(b"919876543210").hexdigest() and record["awb"] == "A1"
    assert "9876543210" not in re.sub(r"[0-9a-f]{64}", "", str([c.docs for c in db.values()]))


@pytest.mark.asyncio
async def test_voice_call_respects_stop_on_another_shipment(customer_db) -> None:
    db, call = customer_db, AsyncMock()
    await chat.start_outreach(db, AsyncMock(spec=TMSClient), "A2")
    await schedule_reminder(db, "conv-A2", "A2", enqueue=AsyncMock())
    await send_reminder(db, "conv-A2", send=AsyncMock(), enqueue_voice=AsyncMock())
    await record_opt_out(db, customer_key(PHONE), "A1")
    assert await run_voice_fallback(db, "conv-A2", place_call=call) == "cancelled"
    call.assert_not_awaited()


@pytest.mark.asyncio
async def test_phone_learned_after_stop_still_counts() -> None:
    db, tms = Database(), AsyncMock(spec=TMSClient)
    tms.get_shipment.return_value = {"awb": "A1"}
    await chat.accept_customer_message(db, "A1", "STOP")
    await chat.run_agent_turn(db, tms, "A1", llm=AsyncMock())
    assert db["opt_outs"].docs == []
    await save_event(db, _event("A1", PHONE))
    await save_event(db, _event("A2", PHONE))
    assert not await chat.start_outreach(db, tms, "A2")


@pytest.mark.asyncio
async def test_isolated_conversations_do_not_mute_the_customer(customer_db) -> None:
    db, tms = customer_db, AsyncMock(spec=TMSClient)
    await chat.ensure_conversation(db, "A1", "eval-1", isolated=True)
    await chat.accept_customer_message(db, "A1", "STOP", conversation_id="eval-1")
    await chat.run_agent_turn(db, tms, "A1", llm=AsyncMock(), conversation_id="eval-1")
    assert db["opt_outs"].docs == []
    assert await chat.start_outreach(db, tms, "A2")


@pytest.mark.parametrize(
    "phone", ["9876543210", "09876543210", "+91-98765-43210", "91 9876543210", " (+91) 98765 43210", 9876543210]
)
def test_phone_formats_share_one_key(phone) -> None:
    assert customer_key(phone) == customer_key(PHONE)


@pytest.mark.parametrize("phone", [None, "", "98XXXXXX10", "********10", "12345", "not a phone"])
def test_masked_or_incomplete_phones_have_no_key(phone) -> None:
    assert customer_key(phone) is None
