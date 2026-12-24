"""Tests for the TMS rate limiter, retries and typed operations (mock transport, no live calls)."""

import asyncio
import hashlib
import json
import logging
from email.utils import format_datetime
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.core.config import Settings
from app.integrations.tms.client import (
    TMSAuthenticationError,
    TMSClient,
    TMSConfigurationError,
    TMSNetworkError,
    TMSNotFoundError,
    TMSRateLimitError,
    TMSServerError,
    TMSTimeoutError,
    TMSValidationError,
    get_available_slots,
)
from app.integrations.tms.rate_limiter import RateLimiter, api_key_id, get_shared_rate_limiter, parse_retry_after
from app.integrations.tms.retry import MAX_DELAY_SECONDS, backoff_delay


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeTMS:
    """Replays queued responses, or raises queued exceptions, and records requests."""

    def __init__(self, *replies, **options) -> None:
        self.replies, self.requests, self.time = list(replies), [], FakeTime()
        limiter = RateLimiter(clock=lambda: self.time.now, sleep=self.time.sleep)
        self.client = TMSClient(
            "http://tms.test", "default-key", auth_header_name="Authorization", auth_scheme="Bearer",
            transport=httpx.MockTransport(self._handle), rate_limiter=limiter, retry_base_delay=0, **options,
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.replies.pop(0) if self.replies else httpx.Response(200, json={"ok": True})
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.mark.asyncio
async def test_limiter_never_exceeds_rate_in_any_window() -> None:
    time = FakeTime()
    limiter = RateLimiter(clock=lambda: time.now, sleep=time.sleep)
    sent = []
    for i in range(100):
        await limiter.acquire()
        sent.append(time.now)
        time.now += 0.7 if i % 3 else 0
    assert all(later >= earlier + 60 for earlier, later in zip(sent, sent[28:]))


@pytest.mark.parametrize(("configured", "effective"), [(28, 28), (30, 29), (100, 29), (5, 5), (0, 1)])
def test_limiter_stays_below_thirty(configured: int, effective: int) -> None:
    assert RateLimiter(configured).requests_per_minute == effective


@pytest.mark.asyncio
async def test_pause_applies_to_all_callers_and_is_not_shortened() -> None:
    time = FakeTime()
    limiter = RateLimiter(clock=lambda: time.now, sleep=time.sleep)
    limiter.notify_rate_limited(20)
    limiter.notify_rate_limited(5)
    await limiter.acquire()
    assert time.now == 20


def test_parse_retry_after() -> None:
    assert parse_retry_after("7") == 7
    assert parse_retry_after(None) is None
    assert parse_retry_after("soon") is None
    http_date = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=30), usegmt=True)
    assert 25 < parse_retry_after(http_date) <= 30


def test_backoff_is_bounded() -> None:
    assert all(0 <= backoff_delay(n) <= min(MAX_DELAY_SECONDS, 0.5 * 2**n) for n in range(12))


@pytest.mark.asyncio
async def test_429_waits_for_retry_after_then_succeeds() -> None:
    tms = FakeTMS(httpx.Response(429, headers={"Retry-After": "12"}))
    assert await tms.client.get_shipment("A1") == {"ok": True}
    assert len(tms.requests) == 2 and tms.time.now == 12


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (lambda: httpx.Response(503), TMSServerError),
        (lambda: httpx.Response(429), TMSRateLimitError),
        (lambda: httpx.ReadTimeout("slow"), TMSTimeoutError),
        (lambda: httpx.ConnectError("down"), TMSNetworkError),
    ],
)
async def test_transient_errors_stop_after_max_retries(failure, error) -> None:
    tms = FakeTMS(*(failure() for _ in range(9)), max_retries=2)
    with pytest.raises(error):
        await tms.client.get_shipment("A1")
    assert len(tms.requests) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "error"),
    [
        (400, TMSValidationError), (401, TMSAuthenticationError), (403, TMSAuthenticationError),
        (404, TMSNotFoundError), (422, TMSValidationError),
    ],
)
async def test_permanent_errors_fail_fast(status: int, error) -> None:
    tms = FakeTMS(httpx.Response(status))
    with pytest.raises(error):
        await tms.client.get_shipment("A1")
    assert len(tms.requests) == 1


@pytest.mark.asyncio
async def test_retried_write_reuses_idempotency_key() -> None:
    tms = FakeTMS(httpx.Response(500))
    await tms.client.opt_out("A1", idempotency_key="k1")
    assert [r.headers["Idempotency-Key"] for r in tms.requests] == ["k1", "k1"]


@pytest.mark.asyncio
async def test_write_without_idempotency_key_is_not_repeated() -> None:
    tms = FakeTMS(httpx.Response(500))
    with pytest.raises(TMSServerError):
        await tms.client.request("POST", "/v1/webhooks", json_body={"url": "http://x.test"})
    assert len(tms.requests) == 1
    with pytest.raises(ValueError):
        await tms.client.opt_out("A1", idempotency_key=" ")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("call", "method", "path", "body"),
    [
        (lambda c: c.get_shipment("A1"), "GET", "/v1/shipments/A1", None),
        (lambda c: c.check_pincode("560001"), "GET", "/v1/pincodes/560001", None),
        (lambda c: c.schedule_reattempt("A1", "2026-12-23", "evening", idempotency_key="k"),
         "POST", "/v1/shipments/A1/reattempt", {"date": "2026-12-23", "slot": "evening", "note": ""}),
        (lambda c: c.update_address("A1", "12 MG Road", "Temple", "Pune", "411001", idempotency_key="k"),
         "POST", "/v1/shipments/A1/address",
         {"line1": "12 MG Road", "landmark": "Temple", "city": "Pune", "pincode": "411001"}),
        (lambda c: c.switch_to_prepaid("A1", idempotency_key="k"),
         "POST", "/v1/shipments/A1/payment-mode", {"mode": "prepaid"}),
        (lambda c: c.mark_rto("A1", "refused", idempotency_key="k"),
         "POST", "/v1/shipments/A1/rto", {"reason": "refused"}),
        (lambda c: c.opt_out("A1", idempotency_key="k"), "POST", "/v1/shipments/A1/opt-out", {}),
    ],
)
async def test_operations_match_documented_endpoints(call, method, path, body) -> None:
    tms = FakeTMS()
    await call(tms.client)
    request = tms.requests[0]
    assert (request.method, request.url.path) == (method, path)
    assert (json.loads(request.content) if request.content else None) == body
    assert request.headers.get("Idempotency-Key") == ("k" if method == "POST" else None)


@pytest.mark.asyncio
async def test_ndr_filters_and_path_encoding() -> None:
    tms = FakeTMS()
    await tms.client.fetch_ndr_events()
    await tms.client.fetch_ndr_events(awb="A1")
    await tms.client.get_shipment("A1/rto?x")
    assert [r.url.raw_path for r in tms.requests] == [
        b"/v1/ndr?status=open&page=1&per_page=50", b"/v1/ndr?awb=A1", b"/v1/shipments/A1%2Frto%3Fx",
    ]
    with pytest.raises(ValueError):
        await tms.client.get_shipment(" ")


@pytest.mark.asyncio
async def test_fetch_all_follows_next_page_until_null() -> None:
    tms = FakeTMS(
        httpx.Response(200, json={"rows": [{"awb": "A1"}], "next_page": 2}),
        httpx.Response(200, json={"rows": [{"awb": "A2"}], "next_page": None}),
    )
    assert await tms.client.fetch_all_open_ndr_events() == [{"awb": "A1"}, {"awb": "A2"}]
    assert [r.url.params["page"] for r in tms.requests] == ["1", "2"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [{"rows": []}, {"next_page": None}, {"a": [], "b": [], "next_page": None},
     {"rows": [], "next_page": 1}, {"rows": [], "next_page": "2"}, []],
)
async def test_fetch_all_rejects_unknown_page_shape(body) -> None:
    with pytest.raises(TMSValidationError):
        await FakeTMS(httpx.Response(200, json=body)).client.fetch_all_open_ndr_events()


@pytest.mark.asyncio
async def test_api_key_override_is_per_request_and_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    tms = FakeTMS()
    await tms.client.get_shipment("A1", api_key="secret-override")
    await tms.client.get_shipment("A1")
    assert [r.headers["Authorization"] for r in tms.requests] == [
        "Bearer secret-override", "Bearer default-key",
    ]
    assert "secret-override" not in caplog.text and "secret-override" not in str(vars(tms.client))
    for bad in ("", "secret\nkey"):
        with pytest.raises(TMSConfigurationError) as caught:
            await tms.client.get_shipment("A1", api_key=bad)
        assert "secret" not in str(caught.value)


def test_clients_from_settings_share_one_limiter() -> None:
    settings = Settings(tms_base_url="http://tms.test")
    assert TMSClient.from_settings(settings).rate_limiter is TMSClient.from_settings(settings).rate_limiter


# --- One limiter per API key -------------------------------------------------


@pytest.fixture
def keyed():
    """A client without its own limiter, and the authorization header of each request."""
    sent, replies = [], []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers["Authorization"])
        return replies.pop(0) if replies else httpx.Response(200, json={"ok": True})

    client = TMSClient(
        "http://tms.test", "default-key", auth_header_name="Authorization", auth_scheme="Bearer",
        transport=httpx.MockTransport(handle), rate_limit_per_minute=2, max_retries=0,
    )
    return client, sent, replies


def test_each_api_key_has_its_own_limiter(keyed) -> None:
    first, second = get_shared_rate_limiter("key-one"), get_shared_rate_limiter("key-two")
    assert first is not second
    assert get_shared_rate_limiter(" key-one ") is first  # sent to the TMS as the same key
    assert get_shared_rate_limiter("") is get_shared_rate_limiter()


def test_only_a_hash_of_the_key_is_kept(monkeypatch) -> None:
    seen = []
    monkeypatch.setattr(
        "app.integrations.tms.rate_limiter._limiter_for_id", lambda *args: seen.append(args) or RateLimiter()
    )
    get_shared_rate_limiter("secret-key", 5)
    assert seen == [(hashlib.sha256(b"secret-key").hexdigest()[:12], 5)] == [(api_key_id("secret-key"), 5)]


@pytest.mark.asyncio
async def test_a_used_up_key_does_not_block_another(keyed) -> None:
    client, sent, _ = keyed
    async with client:
        for _ in range(2):
            await client.get_shipment("A1", api_key="grader-1")
        with pytest.raises(TimeoutError):  # its third request has to wait
            async with asyncio.timeout(0.05):
                await client.get_shipment("A1", api_key="grader-1")
        async with asyncio.timeout(5):
            await client.get_shipment("A1", api_key="grader-2")
            await client.get_shipment("A1")  # the configured key is separate too
    assert sent == ["Bearer grader-1"] * 2 + ["Bearer grader-2", "Bearer default-key"]


@pytest.mark.asyncio
async def test_a_429_pauses_only_its_own_key(keyed) -> None:
    client, _, replies = keyed
    replies.append(httpx.Response(429, headers={"Retry-After": "60"}))
    async with client:
        with pytest.raises(TMSRateLimitError):
            await client.get_shipment("A1", api_key="grader-1")
        async with asyncio.timeout(5):
            await client.get_shipment("A1", api_key="grader-2")
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await client.get_shipment("A1", api_key="grader-1")


@pytest.mark.asyncio
async def test_clients_with_the_same_key_share_its_limit(keyed) -> None:
    client, _, _ = keyed
    other = TMSClient("http://tms.test", "grader-1", rate_limit_per_minute=2)
    async with client:
        for _ in range(2):
            await client.get_shipment("A1", api_key="grader-1")
    assert other.rate_limiter._reserve() > 0 and client.rate_limiter._reserve() == 0


def test_slots() -> None:
    assert get_available_slots() == ["morning", "afternoon", "evening"]


@pytest.mark.asyncio
async def test_invalid_slot_is_rejected_before_sending() -> None:
    tms = FakeTMS()
    with pytest.raises(ValueError):
        await tms.client.schedule_reattempt("A1", "2026-12-23", "night", idempotency_key="k")
    assert tms.requests == []
