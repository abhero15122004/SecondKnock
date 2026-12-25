"""Day 4 API tests: chat turns, reminders, operations views and brand isolation.

MongoDB is in memory, and the LLM, TMS and reminder queue are mocked.
"""

import asyncio
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from functools import partial
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from pymongo.errors import DuplicateKeyError

from app.agent.nodes import Extraction
from app.agent.prompts import FALLBACK_REPLIES, build_opening_message
from app.agent.safety import guard_outbound_reply
from app.agent.schemas import Language
from app.api.routes.chat import get_tms_client
from app.database.mongodb import mongo_manager
from app.integrations.tms.client import TMSClient, TMSNotFoundError
from app.main import app
from app.services import chat as chat_service
from app.workers.celery_app import celery_app
from tests.test_ops import QueryCollection

T0 = datetime(2026, 12, 20, 6, 0, tzinfo=timezone.utc)
ACME, OTHER = {"X-Brand-Id": "ACME"}, {"X-Brand-Id": "OTHER"}

# Customer text -> what the mocked LLM extracts from it.
EXTRACTIONS = {
    "please come tomorrow": ("reschedule", {"day_offset": 1}),
    "evening": ("other", {"slot": "evening"}),
    "tomorrow evening": ("reschedule", {"day_offset": 1, "slot": "evening"}),
}


class Collection(QueryCollection):
    """Adds the unique indexes that the services rely on."""

    UNIQUE = ("_id", "conversation_id:conversations", "awb:shipments", "idempotency_key:tms_operations")

    def __init__(self, name: str) -> None:
        super().__init__()
        self.unique = [f.split(":")[0] for f in self.UNIQUE if ":" not in f or f.endswith(f":{name}")]

    async def insert_one(self, doc):
        for field in self.unique:
            if field in doc and self._find({field: doc[field]}):
                raise DuplicateKeyError(field)
        await super().insert_one(doc)

    async def delete_one(self, query):
        for doc in self._find(query)[:1]:
            self.docs.remove(doc)


class Database(defaultdict):
    def __missing__(self, name):
        self[name] = Collection(name)
        return self[name]


async def fake_llm(messages, schema=None):
    if schema is None:
        return "Thank you, which time suits you?"
    intent, entities = EXTRACTIONS.get(messages[-1][1], ("other", {}))
    return Extraction(language="en", intent=intent, entities=entities)


@pytest.fixture
def db():
    return Database()


@pytest.fixture
def tms():
    client = AsyncMock(spec=TMSClient)
    client.get_shipment.side_effect = TMSNotFoundError("unknown AWB")
    client.schedule_reattempt.return_value = {"status": "scheduled"}
    client.opt_out.return_value = {"status": "opted_out"}
    return client


@pytest.fixture
def queue():
    return AsyncMock()


@pytest.fixture
def api(db, tms, queue, monkeypatch):
    turn = partial(chat_service.run_agent_turn, llm=fake_llm, enqueue_reminder=queue)
    monkeypatch.setattr(chat_service, "run_agent_turn", turn)
    app.dependency_overrides[get_tms_client] = lambda: tms
    with patch.object(mongo_manager, "_database", db):
        yield httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    app.dependency_overrides.clear()


async def send(api, text, awb="A1"):
    # A fixed Tuesday, so "tomorrow" is never a Sunday.
    body = {"content": text, "timestamp": "2026-12-22T14:00:00+05:30"}
    response = await api.post(f"/api/chat/{awb}/message", json=body)
    assert response.status_code == 202
    return response.json()


def seed(db, awb, brand="ACME", **extra):
    db["shipments"].docs.append({
        "_id": awb, "awb": awb, "brand_id": brand, "brand_name": brand.title(), "status": "pending",
        "reason_code": "WRONG_ADDRESS", "preferred_language": "en", "created_at": T0, **extra,
    })


# --- Chat --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_message_is_accepted_answered_and_followed_by_a_reminder(api, db, queue) -> None:
    seed(db, "A1")
    accepted = await send(api, "please come tomorrow")
    assert accepted["status"] == "processing"

    customer, agent = db["messages"].docs
    assert (customer["_id"], customer["content"], customer["processed"]) == (
        accepted["message_id"], "please come tomorrow", True,
    )
    assert agent["role"] == "assistant"
    history = (await api.get("/api/chat/A1/history")).json()
    assert history["turn_status"] == "idle" and history["extracted"]["intent"] == "reschedule"
    assert db["reminders"].docs[0]["status"] == "scheduled"
    queue.assert_awaited_once()


@pytest.mark.asyncio
async def test_unseen_awb_starts_cleanly(api, db) -> None:
    await send(api, "hello", awb="NEVER-SEEN-1")
    assert db["shipments"].docs[0]["metadata"] == {"provisional": True, "found_in_tms": False}
    detail = (await api.get("/api/shipments/NEVER-SEEN-1")).json()
    assert [message["role"] for message in detail["messages"]] == ["customer", "agent"]
    assert detail["timeline"][0]["stage"] == "ndr_received"


@pytest.mark.asyncio
async def test_unknown_reason_code_works_from_sync_to_resolution(api, db, tms) -> None:
    tms.fetch_ndr_events.return_value = {
        "events": [{"ndr_id": "N1", "awb": "A1", "brand_id": "ACME", "reason_code": "BRAND_NEW_REASON"}],
        "next_page": None,
    }
    assert (await api.post("/api/ops/sync-ndr")).json()["created"] == 1
    await send(api, "tomorrow evening")
    await send(api, "yes")
    detail = (await api.get("/api/shipments/A1")).json()
    assert detail["data"]["reason_code"] == "BRAND_NEW_REASON" and detail["data"]["status"] == "resolved"
    assert (await api.get("/api/metrics")).json()["ndr_reasons"] == [{"name": "BRAND_NEW_REASON", "value": 1}]


# --- Reminder cancellation ---------------------------------------------------


@pytest.mark.asyncio
async def test_new_reply_cancels_the_waiting_reminder(api, db) -> None:
    await send(api, "please come tomorrow")
    await chat_service.accept_customer_message(db, "A1", "wait")  # stored, before the agent answers
    assert db["reminders"].docs[0]["status"] == "cancelled"
    assert db["reminders"].docs[0]["metadata"] == {"reason": "customer_replied"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("text", "write"), [("STOP", "opt_out"), ("yes", "schedule_reattempt")])
async def test_stop_and_resolution_leave_no_reminder(api, db, tms, queue, text, write) -> None:
    await send(api, "tomorrow evening")
    getattr(tms, write).assert_not_awaited()
    await send(api, text)
    getattr(tms, write).assert_awaited_once()
    assert db["reminders"].docs[0]["status"] == "cancelled"
    queue.assert_awaited_once()  # nothing was scheduled after the second turn


@pytest.mark.asyncio
async def test_takeover_cancels_the_reminder_and_silences_the_agent(api, db, queue) -> None:
    await send(api, "please come tomorrow")
    response = await api.post("/api/shipments/A1/takeover", json={"active": True})
    assert response.json()["turn_status"] == "human_takeover"
    assert db["reminders"].docs[0]["status"] == "cancelled"

    assert (await send(api, "evening"))["status"] == "human_takeover"
    assert [m["role"] for m in db["messages"].docs] == ["customer", "assistant", "customer"]
    queue.assert_awaited_once()

    await api.post("/api/shipments/A1/takeover", json={"active": False})
    await send(api, "evening")
    assert db["messages"].docs[-1]["role"] == "assistant"


# --- Operations --------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({}, ["DL3", "DL2", "DL1"]),
        ({"awb": "l2"}, ["DL2"]),
        ({"brand": "OTHER"}, ["DL3"]),
        ({"ndr_reason": "REFUSED"}, ["DL2"]),
        ({"language": "ta"}, ["DL2"]),
        ({"status": "resolved"}, ["DL3"]),
        ({"date_from": "2026-12-21", "date_to": "2026-12-21"}, ["DL2"]),
        ({"language": "ta", "status": "resolved"}, []),
        ({"limit": 1, "skip": 2}, ["DL1"]),
    ],
)
async def test_shipment_search_and_filters(api, db, params, expected) -> None:
    seed(db, "DL1")
    seed(db, "DL2", reason_code="REFUSED", preferred_language="ta", created_at=T0 + timedelta(days=1))
    seed(db, "DL3", brand="OTHER", status="resolved", created_at=T0 + timedelta(days=2))
    response = await api.get("/api/shipments", params=params)
    assert [item["awb"] for item in response.json()["items"]] == expected


@pytest.mark.asyncio
async def test_detail_shows_the_whole_story(api, db) -> None:
    seed(db, "A1")
    await send(api, "tomorrow evening")
    await send(api, "yes")
    detail = (await api.get("/api/shipments/A1")).json()
    assert detail["extracted"]["entities"]["date"] == "2026-12-23"
    assert detail["extracted"]["outcome"] == {"action": "reattempt", "success": True, "detail": "confirmed"}
    assert [entry["stage"] for entry in detail["timeline"]] == [
        "contacted", "extracted", "extracted", "op_attempted", "verified", "closed",
    ]
    assert [op["status"] for op in detail["tms_operations"]] == ["SUCCEEDED"]
    assert (await api.get("/api/shipments/MISSING")).status_code == 404


@pytest.mark.asyncio
async def test_metrics_follow_a_resolved_chat(api, db) -> None:
    seed(db, "A1")
    seed(db, "A2")
    await send(api, "tomorrow evening")
    assert (await api.get("/api/metrics")).json()["rescued_count"] == 0  # not confirmed yet
    await send(api, "yes")
    metrics = (await api.get("/api/metrics")).json()
    assert (metrics["total_ndrs"], metrics["contacted_count"], metrics["resolved_count"]) == (2, 1, 1)
    assert metrics["rescued_pct"] == 50.0 and metrics["estimated_cost_inr"] > 0
    assert metrics["outcomes"] == [{"name": "reattempt", "value": 1}]


@pytest.mark.asyncio
async def test_brand_config_changes_what_the_agent_may_do(api, db, tms) -> None:
    seed(db, "A1")
    assert "reattempt" in (await api.get("/api/brands/ACME/config", headers=ACME)).json()["allowed_actions"]
    updated = await api.put("/api/brands/ACME/config", headers=ACME, json={"allowed_actions": ["rto"]})
    assert updated.json()["allowed_actions"] == ["rto"]
    await send(api, "tomorrow evening")
    await send(api, "yes")
    tms.schedule_reattempt.assert_not_awaited()


@pytest.mark.asyncio
async def test_other_brands_cannot_read_or_change_anything(api, db) -> None:
    seed(db, "A1")
    await send(api, "please come tomorrow")
    before = len(db["messages"].docs)

    assert (await api.get("/api/shipments", headers=OTHER)).json()["items"] == []
    assert (await api.get("/api/metrics", headers=OTHER)).json()["total_ndrs"] == 0
    for method, path, body, status in (
        ("GET", "/api/shipments/A1", None, 404),
        ("GET", "/api/chat/A1/history", None, 404),
        ("GET", "/api/conversations/conv-A1", None, 404),
        ("POST", "/api/chat/A1/message", {"content": "hi"}, 404),
        ("POST", "/api/shipments/A1/takeover", {"active": True}, 404),
        ("POST", "/api/shipments/A1/reply", {"content": "hi"}, 404),
        ("GET", "/api/brands/ACME/config", None, 403),
        ("PUT", "/api/brands/ACME/config", {"tone": "rude"}, 403),
    ):
        assert (await api.request(method, path, json=body, headers=OTHER)).status_code == status, path
    assert len(db["messages"].docs) == before and db["brands"].docs == []
    assert (await api.get("/api/shipments/A1", headers=ACME)).status_code == 200


# --- Chosen language ---------------------------------------------------------


@pytest.mark.asyncio
async def test_chosen_language_is_not_overridden(api, db, monkeypatch) -> None:
    async def says_hinglish(messages, schema=None):
        if schema is None:
            prompts.append(messages[0][1])
            return "Okay."
        return Extraction(language="hinglish", intent="other", entities={})

    prompts: list[str] = []
    monkeypatch.setattr(chat_service, "run_agent_turn", partial(chat_service.run_agent_turn, llm=says_hinglish))
    await api.post("/api/chat/A1/message", json={"content": "ok ji", "language": "en"})
    assert db["messages"].docs[-1]["language"] == "en" and "sentences in English." in prompts[-1]
    # The choice covers that message only; without one, detection decides.
    await api.post("/api/chat/A1/message", json={"content": "theek hai"})
    assert db["messages"].docs[-1]["language"] == "hinglish" and "in Hinglish" in prompts[-1]


@pytest.mark.asyncio
async def test_chosen_language_is_used_when_the_llm_fails(api, db, monkeypatch) -> None:
    failing = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(chat_service, "run_agent_turn", partial(chat_service.run_agent_turn, llm=failing))
    await api.post("/api/chat/A1/message", json={"content": "hello", "language": "ta"})
    assert db["messages"].docs[-1]["content"] == FALLBACK_REPLIES[Language.TA]


# --- Opening message ---------------------------------------------------------


@pytest.fixture
def published(monkeypatch):
    """Reminder tasks sent to Celery."""
    tasks: list = []
    monkeypatch.setattr(celery_app, "send_task", lambda name, **options: tasks.append(name))
    return tasks


@pytest.mark.asyncio
async def test_start_sends_one_opening_message(api, db, published) -> None:
    seed(db, "A1", preferred_language="hinglish", reason_code="WRONG_ADDRESS", payment_mode="COD", cod_amount=1499)
    first = await api.post("/api/chat/A1/start")
    assert first.status_code == 200
    [message] = first.json()["messages"]
    assert (message["role"], message["language"]) == ("agent", "hinglish")
    for part in ("Acme", "A1", "Address adhoora", "₹1,499", "STOP"):
        assert part in message["content"]

    again = await asyncio.gather(*(api.post("/api/chat/A1/start") for _ in range(3)))
    assert all(response.json()["messages"] == [message] for response in again)
    assert [entry["stage"] for entry in db["shipment_timeline"].docs] == ["contacted"]
    assert [reminder["status"] for reminder in db["reminders"].docs] == ["scheduled"]
    assert published == ["reminders.send"]


@pytest.mark.asyncio
async def test_parallel_first_starts_send_one_message(api, db, published) -> None:
    await asyncio.gather(*(api.post("/api/chat/NEW-1/start") for _ in range(4)))
    assert [m["role"] for m in db["messages"].docs] == ["assistant"]
    assert "We could not deliver it." in db["messages"].docs[0]["content"]
    assert published == ["reminders.send"]


@pytest.mark.asyncio
async def test_answer_to_the_opening_message(api, db, published) -> None:
    seen = []

    async def llm(messages, schema=None):
        seen.append(messages)
        return await fake_llm(messages, schema)

    seed(db, "A1")
    await api.post("/api/chat/A1/start")
    with patch.object(chat_service, "run_agent_turn", partial(chat_service.run_agent_turn, llm=llm)):
        await send(api, "tomorrow evening")
        await send(api, "yes")
    assert "address was incomplete" in seen[0][1][1]  # the agent knows what it asked
    assert [m["role"] for m in db["messages"].docs] == ["assistant", "customer"] * 2 + ["assistant"]
    assert db["reminders"].docs[0]["status"] == "cancelled"
    assert [entry["stage"] for entry in db["shipment_timeline"].docs].count("contacted") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra", [{"opted_out": True}, {"status": "resolved", "opted_out": True}, {"status": "delivered"}]
)
async def test_start_respects_finished_and_opted_out_shipments(api, db, published, extra) -> None:
    seed(db, "A1", **extra)
    assert (await api.post("/api/chat/A1/start")).json()["messages"] == []
    assert db["reminders"].docs == [] and published == []


@pytest.mark.asyncio
async def test_start_keeps_existing_chat_and_takeover(api, db, published) -> None:
    await send(api, "hello")
    before = len(db["messages"].docs)
    assert len((await api.post("/api/chat/A1/start")).json()["messages"]) == before

    seed(db, "A2")
    await api.post("/api/shipments/A2/takeover", json={"active": True})
    assert (await api.post("/api/chat/A2/start")).json()["messages"] == []
    assert (await api.post("/api/chat/A2/start", headers=OTHER)).status_code == 404


@pytest.mark.parametrize("language", list(Language))
@pytest.mark.parametrize(
    ("code", "differs"),
    [("CUSTOMER_UNAVAILABLE", True), ("CUSTOMER_NOT_REACHABLE", True), ("COD-not ready", True), ("Refused by customer", True),
     ("FUTURE_DELIVERY", True), ("SOMETHING_NEW", False), (None, False)],
)
def test_opening_text_is_safe_in_every_language(language, code, differs) -> None:
    def text(reason):
        return build_opening_message(language, brand="Acme", awb="A1", reason_code=reason, cod_amount=99.5)

    assert guard_outbound_reply(text(code))[0]
    assert "₹99.50" in text(code) and "{" not in text(code)
    assert (text(code) != text("OTHER")) is differs
