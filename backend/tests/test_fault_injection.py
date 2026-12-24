"""Fault injection: lost TMS responses, rate limits, restarts, duplicates, LLM and MongoDB failures."""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from pymongo.errors import ServerSelectionTimeoutError

from app import main
from app.agent.prompts import FALLBACK_REPLIES
from app.agent.schemas import ActionType, Language
from app.api.routes.chat import get_tms_client
from app.core.config import Settings
from app.database.mongodb import mongo_manager
from app.integrations.tms import retry
from app.integrations.tms.client import (
    TMSAuthenticationError,
    TMSClient,
    TMSServerError,
    TMSTimeoutError,
)
from app.integrations.tms.rate_limiter import RateLimiter
from app.services import chat
from app.services.operations import save_event
from app.services.resolution import (
    OperationStatus,
    execute_tms_resolution,
    reconcile_unknown_operations,
)
from tests.test_day4_api import Database, fake_llm

REATTEMPT = {"date": "2026-12-24", "slot": "evening"}
OTHER_DAY = {"date": "2026-12-25", "slot": "evening"}
APPLIED = {"status": "reattempt_scheduled", "reattempt": REATTEMPT}


@pytest.fixture
def db():
    return Database()


@pytest.fixture
def tms():
    client = AsyncMock(spec=TMSClient)
    client.is_configured, client.api_key = True, "key"
    client.get_shipment.return_value = {"status": "ndr_open"}
    client.schedule_reattempt.return_value = {"status": "scheduled"}
    client.opt_out.return_value = {"ok": True}
    return client


async def reattempt(db, tms, payload=REATTEMPT, **options):
    return await execute_tms_resolution(db, tms, "A1", ActionType.REATTEMPT, payload, **options)


async def turn(db, tms, llm=fake_llm, awb="A1"):
    return await chat.run_agent_turn(db, tms, awb, llm=llm, enqueue_reminder=AsyncMock())


# --- Lost TMS responses ------------------------------------------------------


@pytest.mark.asyncio
async def test_lost_response_is_reconciled_without_booking_twice(db, tms) -> None:
    tms.schedule_reattempt.side_effect = TMSTimeoutError("lost")
    assert (await reattempt(db, tms)).status is OperationStatus.UNKNOWN

    tms.get_shipment.return_value = APPLIED
    assert await reconcile_unknown_operations(db, tms) == {"checked": 1, "confirmed": 1, "errors": 0}
    operation = db["tms_operations"].docs[0]
    assert (operation["status"], operation["reconciled"]) == ("SUCCEEDED", True)
    assert db["shipment_timeline"].docs[-1]["stage"] == "verified"

    again = await reattempt(db, tms)
    assert again.confirmed and again.cached
    tms.schedule_reattempt.assert_awaited_once()
    assert (await reconcile_unknown_operations(db, tms))["checked"] == 0


@pytest.mark.asyncio
async def test_unconfirmed_operation_stays_unknown_and_nothing_is_written(db, tms) -> None:
    tms.schedule_reattempt.side_effect = TMSTimeoutError("lost")
    await reattempt(db, tms)
    assert await reconcile_unknown_operations(db, tms) == {"checked": 1, "confirmed": 0, "errors": 0}
    assert db["tms_operations"].docs[0]["status"] == "UNKNOWN"
    tms.schedule_reattempt.assert_awaited_once()


@pytest.mark.asyncio
async def test_replaced_request_is_not_confirmed_later(db, tms) -> None:
    tms.schedule_reattempt.side_effect = [TMSTimeoutError("lost"), {"ok": True}]
    await reattempt(db, tms, REATTEMPT)
    await reattempt(db, tms, OTHER_DAY)
    tms.get_shipment.return_value = {"reattempt": OTHER_DAY, "timeline": [REATTEMPT, OTHER_DAY]}
    assert (await reconcile_unknown_operations(db, tms))["confirmed"] == 0


@pytest.mark.asyncio
async def test_reconciliation_survives_tms_errors(db, tms) -> None:
    tms.schedule_reattempt.side_effect = TMSTimeoutError("lost")
    for awb in ("A1", "A2", "A3"):
        await execute_tms_resolution(db, tms, awb, ActionType.REATTEMPT, REATTEMPT)
    await reattempt(db, tms, OTHER_DAY, tenant_id="eval-x")  # another TMS account: never checked

    tms.get_shipment.side_effect = [TMSServerError("down"), APPLIED, APPLIED]
    assert await reconcile_unknown_operations(db, tms) == {"checked": 3, "confirmed": 2, "errors": 1}

    tms.get_shipment.reset_mock(side_effect=True)
    tms.get_shipment.side_effect = TMSAuthenticationError("bad key")
    assert await reconcile_unknown_operations(db, tms) == {"checked": 1, "confirmed": 0, "errors": 1}


@pytest.mark.asyncio
async def test_reconciliation_respects_the_limit_and_rotates(db, tms) -> None:
    tms.schedule_reattempt.side_effect = TMSTimeoutError("lost")
    for number in range(3):
        await execute_tms_resolution(db, tms, f"A{number}", ActionType.REATTEMPT, REATTEMPT)
        db["tms_operations"].docs[-1]["updated_at"] = datetime(2026, 12, 1, number, tzinfo=timezone.utc)
    for _ in range(2):
        await reconcile_unknown_operations(db, tms, limit=2)
    checked = [call.args[0] for call in tms.get_shipment.await_args_list]
    assert checked[:3] == ["A0", "A1", "A2"]


# --- TMS HTTP failures -------------------------------------------------------


class FlakyTMS:
    """A real client on a scripted transport, with fake time."""

    def __init__(self, monkeypatch, *replies) -> None:
        self.replies, self.requests, self.now, self.backoffs = list(replies), [], 0.0, []

        async def pause(seconds):
            self.now += seconds

        async def backoff(operation, **options):
            return await real_retry(operation, **{**options, "base_delay": 0})

        real_retry = retry.retry_async
        monkeypatch.setattr("app.integrations.tms.client.retry_async", backoff)
        monkeypatch.setattr(retry, "backoff_delay", lambda attempt, base: self.backoffs.append(attempt) or 0)
        self.client = TMSClient(
            "http://tms.test", "key", auth_header_name="Authorization", auth_scheme="Bearer",
            transport=httpx.MockTransport(self._handle),
            rate_limiter=RateLimiter(clock=lambda: self.now, sleep=pause),
        )

    def _handle(self, request):
        self.requests.append(request)
        return self.replies.pop(0) if self.replies else httpx.Response(200, json={"ok": True})


@pytest.mark.asyncio
async def test_429_then_5xx_then_success_books_once(db, monkeypatch) -> None:
    flaky = FlakyTMS(
        monkeypatch, httpx.Response(429, headers={"Retry-After": "30"}), httpx.Response(503), httpx.Response(500)
    )
    assert (await reattempt(db, flaky.client)).confirmed
    assert flaky.now == 30 and flaky.backoffs == [0, 1, 2]  # waited as told, then backed off
    assert len({request.headers["Idempotency-Key"] for request in flaky.requests}) == 1
    assert len(flaky.requests) == 4


@pytest.mark.asyncio
async def test_endless_5xx_ends_as_unknown(db, monkeypatch) -> None:
    flaky = FlakyTMS(monkeypatch, *(httpx.Response(502) for _ in range(20)))
    result = await reattempt(db, flaky.client)
    assert result.status is OperationStatus.UNKNOWN and not result.confirmed
    assert len(flaky.requests) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_auth_errors_fail_fast(db, monkeypatch, status) -> None:
    flaky = FlakyTMS(monkeypatch, httpx.Response(status))
    result = await reattempt(db, flaky.client)
    assert (result.status, result.error) == (OperationStatus.FAILED, "tms_authentication_error")
    assert len(flaky.requests) == 1 and flaky.backoffs == []


# --- Duplicates --------------------------------------------------------------


@pytest.mark.asyncio
async def test_duplicate_ndr_event_is_stored_once(db) -> None:
    event = {"ndr_id": "N1", "awb": "A1", "reason_code": "WRONG_ADDRESS"}
    assert [await save_event(db, event) for _ in range(3)] == [True, False, False]
    assert len(db["ndr_events"].docs) == len(db["shipments"].docs) == 1
    assert [entry["stage"] for entry in db["shipment_timeline"].docs] == ["ndr_received"]


@pytest.mark.asyncio
async def test_duplicate_messages_and_turns_book_once(db, tms) -> None:
    when = datetime.fromisoformat("2026-12-22T14:00:00+05:30")
    for text in ("tomorrow evening", "tomorrow evening", "yes", "yes"):
        await chat.accept_customer_message(db, "A1", text, timestamp=when)
        await asyncio.gather(turn(db, tms), turn(db, tms))
    tms.schedule_reattempt.assert_awaited_once()
    assert [m["role"] for m in db["messages"].docs] == ["customer", "assistant"] * 4


# --- Restart -----------------------------------------------------------------


@pytest.fixture
def llm(monkeypatch):
    """Use the fake LLM in recovered turns, and no reminder queue."""
    calls = []

    async def counted(messages, schema=None):
        calls.append(messages)
        return await fake_llm(messages, schema)

    real = chat.run_agent_turn

    async def run(*args, **options):
        return await real(*args, **options, llm=counted, enqueue_reminder=AsyncMock())

    monkeypatch.setattr(chat, "run_agent_turn", run)
    return calls


@pytest.mark.asyncio
async def test_unanswered_message_is_answered_after_restart(db, tms, llm) -> None:
    await chat.accept_customer_message(db, "A1", "hello")
    assert await chat.recover_unanswered_conversations(db) == ["conv-A1"]  # only reported
    assert len(db["messages"].docs) == 1

    assert await chat.recover_unanswered_conversations(db, tms) == ["conv-A1"]
    assert [m["role"] for m in db["messages"].docs] == ["customer", "assistant"]
    assert await chat.recover_unanswered_conversations(db, tms) == []
    assert chat.turn_status(db["conversations"].docs[0]) == "idle"


@pytest.mark.asyncio
async def test_recovery_leaves_other_conversations_alone(db, tms, llm) -> None:
    for awb in ("OUT", "HUMAN", "ANSWERED", "OLD"):
        await chat.accept_customer_message(db, awb, "hello")
    await chat.ensure_conversation(db, "EVAL", "eval-1", isolated=True)
    await chat.accept_customer_message(db, "EVAL", "hello", conversation_id="eval-1")
    conversations = {c["awb"]: c for c in db["conversations"].docs}
    conversations["OUT"]["opted_out"] = conversations["HUMAN"]["human_takeover"] = True
    now = datetime.now(timezone.utc)
    db["messages"].docs.append(
        {"_id": "z", "conversation_id": "conv-ANSWERED", "role": "operator", "content": "hi", "created_at": now}
    )
    next(m for m in db["messages"].docs if m["awb"] == "OLD")["created_at"] = now - timedelta(days=2)

    assert await chat.recover_unanswered_conversations(db, tms) == []
    assert llm == []


@pytest.mark.asyncio
async def test_stop_during_takeover_survives_a_restart(db, tms, llm) -> None:
    await chat.accept_customer_message(db, "A1", "STOP")
    db["conversations"].docs[0]["human_takeover"] = True
    assert await chat.recover_unanswered_conversations(db, tms) == ["conv-A1"]
    assert db["conversations"].docs[0]["opted_out"] and llm == []
    assert [m["role"] for m in db["messages"].docs] == ["customer", "assistant"]  # only the confirmation


@pytest.mark.asyncio
@pytest.mark.parametrize("connected", [True, False])
async def test_startup_runs_recovery_only_with_a_database(db, tms, monkeypatch, connected) -> None:
    started = asyncio.Event()

    async def slow_recovery(*_):
        started.set()
        await asyncio.sleep(60)  # must not delay startup or shutdown

    monkeypatch.setattr(main, "get_tms_client", lambda: tms)
    monkeypatch.setattr(main, "recover_unanswered_conversations", slow_recovery)
    monkeypatch.setattr(mongo_manager, "connect", AsyncMock(return_value=connected))
    monkeypatch.setattr(mongo_manager, "disconnect", AsyncMock())
    monkeypatch.setattr(mongo_manager, "_database", db)
    async with asyncio.timeout(5):
        async with main.lifespan(main.app):
            await asyncio.sleep(0.05)
            assert started.is_set() is connected
    mongo_manager.disconnect.assert_awaited_once()
    tms.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_recovery_is_only_logged(tms, monkeypatch, caplog) -> None:
    monkeypatch.setattr(main, "get_tms_client", lambda: tms)
    monkeypatch.setattr(main, "reconcile_unknown_operations", AsyncMock(side_effect=ServerSelectionTimeoutError("x")))
    await main.recover_after_restart()
    assert "startup recovery failed: ServerSelectionTimeoutError" in caplog.text


# --- LLM and MongoDB failures ------------------------------------------------


@pytest.mark.asyncio
async def test_llm_timeout_gives_a_safe_reply_and_no_tms_write(db, tms) -> None:
    await chat.accept_customer_message(db, "A1", "kal bhejo", language=Language.HINGLISH)
    result = await turn(db, tms, llm=AsyncMock(side_effect=TimeoutError))
    assert result["messages"][-1]["content"] == FALLBACK_REPLIES[Language.HINGLISH]
    assert result["last_error"] == "llm_extract:TimeoutError"
    tms.schedule_reattempt.assert_not_awaited()


class DownDatabase:
    def __getitem__(self, name):
        raise ServerSelectionTimeoutError("mongodb://user:secret@host is down")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/api/chat/A1/message", {"content": "hi"}),
        ("POST", "/api/chat/A1/start", None),
        ("GET", "/api/chat/A1/history", None),
        ("GET", "/api/shipments", None),
        ("GET", "/api/shipments/A1", None),
        ("POST", "/api/shipments/A1/takeover", {"active": True}),
        ("POST", "/api/shipments/A1/reply", {"content": "hi"}),
        ("GET", "/api/metrics", None),
        ("GET", "/api/brands/B1/config", None),
        ("PUT", "/api/brands/B1/config", {"tone": "calm"}),
        ("POST", "/api/ops/sync-ndr", None),
        ("GET", "/api/conversations/C1", None),
        ("POST", "/api/eval/conversations", {"awb": "A1", "tms_api_key": "k"}),
    ],
)
async def test_mongodb_outage_returns_503(tms, method, path, body) -> None:
    from app.core.config import get_settings

    tms.fetch_ndr_events.return_value = {"events": [{"ndr_id": "N1", "awb": "A1"}], "next_page": None}
    main.app.dependency_overrides[get_tms_client] = lambda: tms
    main.app.dependency_overrides[get_settings] = lambda: Settings(enable_eval_hooks=True, app_env="test")
    try:
        with patch.object(mongo_manager, "_database", DownDatabase()):
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                response = await client.request(method, path, json=body)
    finally:
        main.app.dependency_overrides.clear()
    assert response.status_code == 503 and response.json()["error"] == "database_unavailable"
    assert "secret" not in response.text
