"""Tests for the grading endpoints (in-memory MongoDB, mocked TMS and LLM)."""

import logging
from functools import partial
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.agent.prompts import OPT_OUT_REPLIES
from app.agent.schemas import Language, ValidationResult
from app.api.routes import eval_hooks
from app.api.routes.chat import get_tms_client
from app.core.config import Settings, get_settings
from app.database.mongodb import mongo_manager
from app.integrations.tms.client import (
    TMSAuthenticationError,
    TMSClient,
    TMSNotFoundError,
    TMSTimeoutError,
)
from app.main import app
from app.services import chat as chat_service
from tests.test_day4_api import Database, fake_llm

KEY = "grader-secret-key"
SHIPMENT = {
    "awb": "A1", "brand": "Acme Shoes", "status": "undelivered", "payment_mode": "COD", "cod_amount": 1499,
    "customer": {"name": "Ravi Kumar", "phone": "9876543210", "preferred_language": "hinglish"},
    "address": {"line1": "12 lotus villa", "city": "Pune", "pincode": "411001"},
}
EVENTS = [
    {"ndr_id": "N0", "awb": "A1", "status": "closed", "reason_code": "CUSTOMER_REFUSED"},
    {"ndr_id": "N1", "awb": "A1", "status": "open", "reason_code": "WRONG_ADDRESS"},
]


@pytest.fixture
def db():
    return Database()


@pytest.fixture
def tms():
    client = AsyncMock(spec=TMSClient)
    client.get_shipment.return_value = SHIPMENT
    client.fetch_ndr_events.return_value = {"events": EVENTS, "next_page": None}
    client.schedule_reattempt.return_value = {"status": "scheduled"}
    client.opt_out.return_value = {"ok": True}
    return client


@pytest.fixture
def configure():
    # A key is required everywhere else, to prove that these routes do not need it.
    def use(enabled: bool) -> None:
        settings = Settings(enable_eval_hooks=enabled, app_api_key="app-key", app_env="production")
        app.dependency_overrides[get_settings] = lambda: settings

    yield use
    app.dependency_overrides.clear()


@pytest.fixture
def api(db, tms, configure, monkeypatch):
    configure(True)
    app.dependency_overrides[get_tms_client] = lambda: tms
    monkeypatch.setattr(chat_service, "run_agent_turn", partial(chat_service.run_agent_turn, llm=fake_llm))
    with patch.object(mongo_manager, "_database", db):
        yield httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    eval_hooks._sessions.clear()


async def start(api, key=KEY):
    response = await api.post("/api/eval/conversations", json={"awb": "A1", "tms_api_key": key})
    assert response.status_code == 200, response.text
    return response.json()


async def say(api, conversation_id, text):
    return await api.post(f"/api/eval/conversations/{conversation_id}/messages", json={"text": text})


@pytest.mark.asyncio
async def test_disabled_returns_404(api, configure, tms, db) -> None:
    configure(False)
    body = {"awb": "A1", "tms_api_key": KEY}
    for path, payload in (("conversations", body), ("conversations", {}), ("conversations/x/messages", {"text": "hi"})):
        assert (await api.post(f"/api/eval/{path}", json=payload)).status_code == 404
    tms.get_shipment.assert_not_awaited()
    assert not any(collection.docs for collection in db.values())
    assert Settings.model_fields["enable_eval_hooks"].default is False


@pytest.mark.asyncio
async def test_start_reads_tms_and_returns_the_opening(api, db, tms) -> None:
    started = await start(api)
    assert set(started) == {"conversation_id", "messages"}
    [message] = started["messages"]
    assert set(message) == {"text"}
    for part in ("Acme Shoes", "Address adhoora", "₹1,499"):  # brand, open NDR reason, COD, Hinglish
        assert part in message["text"]
    tms.get_shipment.assert_awaited_once_with("A1", api_key=KEY)
    tms.fetch_ndr_events.assert_awaited_once_with(awb="A1", api_key=KEY)
    assert db["conversations"].docs[0]["isolated"]  # a graded STOP must not mute other chats
    assert (await api.get("/api/shipments")).status_code == 401  # other routes stay protected


@pytest.mark.asyncio
async def test_message_waits_for_the_tms_write(api, db, tms, monkeypatch) -> None:
    # On a Saturday "tomorrow" is a Sunday, and the agent would ask for another day.
    monkeypatch.setattr("app.agent.nodes.validate_reattempt_date", lambda *_: ValidationResult(is_valid=True))
    conversation_id = (await start(api))["conversation_id"]
    await say(api, conversation_id, "tomorrow evening")
    tms.schedule_reattempt.assert_not_awaited()  # only read back so far
    response = await say(api, conversation_id, "yes")
    operations = db["tms_operations"].docs
    assert response.status_code == 200 and set(response.json()) == {"messages"}
    [reply] = response.json()["messages"]
    assert set(reply) == {"text"} and reply["text"]
    assert operations[0]["status"] == "SUCCEEDED"
    assert tms.schedule_reattempt.await_args.kwargs["api_key"] == KEY
    assert db["reminders"].docs == []


@pytest.mark.asyncio
async def test_key_and_private_data_are_never_stored_or_logged(api, db, tms, caplog, monkeypatch) -> None:
    monkeypatch.setattr("app.agent.nodes.validate_reattempt_date", lambda *_: ValidationResult(is_valid=True))
    caplog.set_level(logging.DEBUG)
    tms.schedule_reattempt.side_effect = TMSTimeoutError("lost")
    conversation_id = (await start(api))["conversation_id"]
    await say(api, conversation_id, "tomorrow evening")
    await say(api, conversation_id, "yes")
    tms.schedule_reattempt.assert_awaited()
    stored = str([collection.docs for collection in db.values()])
    for private in (KEY, "Ravi", "9876543210", "lotus"):
        assert private not in stored and private not in caplog.text
    assert KEY not in repr(eval_hooks._sessions)
    invalid = await api.post("/api/eval/conversations", json={"tms_api_key": KEY})
    assert invalid.status_code == 422 and KEY not in invalid.text


@pytest.mark.asyncio
async def test_stop_is_confirmed_once_and_reaches_tms(api, tms) -> None:
    conversation_id = (await start(api))["conversation_id"]
    stopped = (await say(api, conversation_id, "STOP")).json()
    assert stopped == {"messages": [{"text": OPT_OUT_REPLIES[Language.HINGLISH]}]}
    assert tms.opt_out.await_args.kwargs["api_key"] == KEY
    assert (await say(api, conversation_id, "hello?")).json() == {"messages": []}


@pytest.mark.asyncio
async def test_every_start_is_a_fresh_conversation(api, db) -> None:
    first, second = await start(api), await start(api)
    assert first["conversation_id"] != second["conversation_id"]
    assert first["messages"] == second["messages"]
    await say(api, first["conversation_id"], "hello")  # goes to the older one, not the latest
    replies = [m["conversation_id"] for m in db["messages"].docs if m["role"] == "customer"]
    assert replies == [first["conversation_id"]]


@pytest.mark.asyncio
async def test_same_request_from_another_tms_account_is_sent_again(api, tms, monkeypatch) -> None:
    async def llm(messages, schema=None):
        return await fake_llm([*messages[:-1], ("human", "tomorrow evening")] if schema else messages, schema)

    monkeypatch.setattr("app.agent.nodes.validate_reattempt_date", lambda *_: ValidationResult(is_valid=True))
    monkeypatch.setattr(chat_service, "run_agent_turn", partial(chat_service.run_agent_turn, llm=llm))
    for key in ("account-1", "account-1", "account-2"):
        conversation_id = (await start(api, key))["conversation_id"]
        await say(api, conversation_id, "tomorrow evening")
        await say(api, conversation_id, "yes")
    keys = [call.kwargs["api_key"] for call in tms.schedule_reattempt.await_args_list]
    assert keys == ["account-1", "account-2"]  # repeated within an account: cached


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "status"), [(TMSAuthenticationError("bad key"), 401), (TMSNotFoundError("no AWB"), 404)]
)
async def test_tms_refusal_starts_nothing(api, db, tms, error, status) -> None:
    tms.get_shipment.side_effect = error
    response = await api.post("/api/eval/conversations", json={"awb": "A1", "tms_api_key": KEY})
    assert response.status_code == status
    assert db["conversations"].docs == [] and db["shipments"].docs == []


@pytest.mark.asyncio
async def test_unknown_conversation_and_agent_failure(api, db, monkeypatch) -> None:
    assert (await say(api, "eval-unknown", "hi")).status_code == 404
    conversation_id = (await start(api))["conversation_id"]
    monkeypatch.setattr(chat_service, "run_agent_turn", AsyncMock(side_effect=RuntimeError("9876543210")))
    failed = await say(api, conversation_id, "hi")
    assert failed.status_code == 503 and "RuntimeError" in failed.text and "9876543210" not in failed.text


@pytest.mark.asyncio
async def test_shipment_without_ndr_event_still_starts(api, db, tms) -> None:
    tms.fetch_ndr_events.side_effect = TMSNotFoundError("none")
    assert (await start(api))["messages"]
    assert db["shipments"].docs[0]["city"] == "Pune" and db["ndr_events"].docs == []


@pytest.mark.asyncio
async def test_graded_stop_does_not_silence_the_next_run(api, db, tms) -> None:
    first = await start(api)
    assert (await say(api, first["conversation_id"], "STOP")).json()["messages"]
    assert not db["shipments"].docs[0].get("opted_out")
    second = await start(api, "another-account")
    assert second["messages"] and (await say(api, second["conversation_id"], "tomorrow evening")).json()["messages"]


@pytest.mark.asyncio
async def test_graded_chat_obeys_an_opt_out_in_the_tms(api, tms) -> None:
    tms.get_shipment.return_value = {**SHIPMENT, "opted_out": True}
    assert (await start(api))["messages"] == []
