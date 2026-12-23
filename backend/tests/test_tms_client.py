"""Unit tests for the HTTPX TMS client foundation using mocked transports."""

import logging
from types import SimpleNamespace

import httpx
import pytest

from app.integrations.tms import retry
from app.integrations.tms.client import (
    TMSAuthenticationError,
    TMSClient,
    TMSConfigurationError,
    TMSNotFoundError,
    TMSRateLimitError,
    TMSServerError,
    TMSTimeoutError,
    TMSValidationError,
)
from app.integrations.tms.rate_limiter import RateLimiter


@pytest.mark.asyncio
async def test_tms_client_successful_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("X-Test-Auth") == "Token abc"
        assert request.headers.get("Idempotency-Key") == "idem-1"
        return httpx.Response(200, json={"ok": True, "items": []})

    transport = httpx.MockTransport(handler)
    async with TMSClient(
        base_url="https://tms.example.invalid",
        api_key="abc",
        auth_header_name="X-Test-Auth",
        auth_scheme="Token",
        transport=transport,
    ) as client:
        data = await client.request("GET", "/mock/path", idempotency_key="idem-1")

    assert data == {"ok": True, "items": []}


@pytest.mark.asyncio
async def test_tms_client_timeout_raises_typed_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    transport = httpx.MockTransport(handler)
    async with TMSClient(
        base_url="https://tms.example.invalid",
        transport=transport,
    ) as client:
        with pytest.raises(TMSTimeoutError) as exc_info:
            await client.request("GET", "/mock/timeout")

    assert exc_info.value.retryable is True
    assert exc_info.value.status_code == 504


@pytest.mark.asyncio
async def test_tms_client_authentication_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "unauthorized"})

    transport = httpx.MockTransport(handler)
    async with TMSClient(
        base_url="https://tms.example.invalid",
        transport=transport,
    ) as client:
        with pytest.raises(TMSAuthenticationError) as exc_info:
            await client.request("GET", "/mock/auth")

    assert exc_info.value.status_code == 401
    assert exc_info.value.retryable is False


@pytest.mark.asyncio
async def test_tms_client_rate_limit_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "60"}, json={"detail": "rate limited"})

    transport = httpx.MockTransport(handler)
    async with TMSClient(
        base_url="https://tms.example.invalid",
        max_retries=0,  # otherwise each retry really waits for Retry-After
        transport=transport,
    ) as client:
        with pytest.raises(TMSRateLimitError) as exc_info:
            await client.request("GET", "/mock/rate-limit")

    assert exc_info.value.status_code == 429
    assert exc_info.value.retryable is True
    assert exc_info.value.details.get("retry_after") == "60"


@pytest.mark.asyncio
async def test_tms_client_server_error_and_unconfigured_guard() -> None:
    unconfigured = TMSClient(base_url="")
    with pytest.raises(TMSConfigurationError):
        await unconfigured.get_client()

    transport = httpx.MockTransport(lambda req: httpx.Response(503, json={"detail": "down"}))
    async with TMSClient(
        base_url="https://tms.example.invalid",
        transport=transport,
    ) as client:
        with pytest.raises(TMSServerError) as exc_info:
            await client.request("GET", "/mock/server-error")

    assert exc_info.value.status_code == 503
    assert exc_info.value.retryable is True


class _Recorder:
    """Client on a mock transport with fake time: records requests, pauses and backoff delays."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *replies, **options) -> None:
        self.replies, self.requests = list(replies), []
        self.now, self.pauses, self.backoffs = 0.0, [], []

        async def pause(seconds: float) -> None:
            self.pauses.append(seconds)
            self.now += seconds

        async def backoff(seconds: float) -> None:
            self.backoffs.append(seconds)

        monkeypatch.setattr(retry, "asyncio", SimpleNamespace(sleep=backoff))
        monkeypatch.setattr(retry.random, "uniform", lambda low, high: high)  # no jitter
        self.client = TMSClient(
            base_url="https://tms.example.invalid",
            api_key="default-key",
            auth_header_name="Authorization",
            auth_scheme="Bearer",
            transport=httpx.MockTransport(self._handle),
            rate_limiter=RateLimiter(clock=lambda: self.now, sleep=pause),
            **options,
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.replies.pop(0) if self.replies else httpx.Response(200, json={"ok": True})
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.mark.asyncio
async def test_fetch_all_open_ndr_events_reads_every_page(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = [([{"awb": "A1"}, {"awb": "A2"}], 2), ([{"awb": "A3"}], 3), ([{"awb": "A4"}], None)]
    tms = _Recorder(
        monkeypatch, *(httpx.Response(200, json={"events": e, "next_page": n}) for e, n in pages)
    )
    events = await tms.client.fetch_all_open_ndr_events()

    assert [event["awb"] for event in events] == ["A1", "A2", "A3", "A4"]
    assert [dict(r.url.params) for r in tms.requests] == [
        {"status": "open", "page": str(page), "per_page": "50"} for page in (1, 2, 3)
    ]


@pytest.mark.asyncio
async def test_429_pauses_limiter_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    tms = _Recorder(monkeypatch, httpx.Response(429, headers={"Retry-After": "17"}))
    assert await tms.client.get_shipment("A1") == {"ok": True}
    assert len(tms.requests) == 2
    assert tms.pauses == [17]


@pytest.mark.asyncio
async def test_429_retries_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    limited = [httpx.Response(429, headers={"Retry-After": "5"}) for _ in range(9)]
    tms = _Recorder(monkeypatch, *limited, max_retries=2)
    with pytest.raises(TMSRateLimitError):
        await tms.client.get_shipment("A1")
    assert len(tms.requests) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (lambda: httpx.Response(500), TMSServerError),
        (lambda: httpx.Response(503), TMSServerError),
        (lambda: httpx.ReadTimeout("slow"), TMSTimeoutError),
    ],
)
async def test_transient_failures_back_off(monkeypatch: pytest.MonkeyPatch, failure, error) -> None:
    recovers = _Recorder(monkeypatch, failure(), failure())
    assert await recovers.client.get_shipment("A1") == {"ok": True}
    assert recovers.backoffs == [0.5, 1.0]

    exhausted = _Recorder(monkeypatch, *(failure() for _ in range(9)), max_retries=3)
    with pytest.raises(error):
        await exhausted.client.get_shipment("A1")
    assert len(exhausted.requests) == 4
    assert exhausted.backoffs == [0.5, 1.0, 2.0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "error"),
    [
        (400, TMSValidationError),
        (401, TMSAuthenticationError),
        (403, TMSAuthenticationError),
        (404, TMSNotFoundError),
        (422, TMSValidationError),
    ],
)
async def test_permanent_failures_use_one_attempt(monkeypatch: pytest.MonkeyPatch, status, error) -> None:
    tms = _Recorder(monkeypatch, httpx.Response(status))
    with pytest.raises(error) as exc_info:
        await tms.client.get_shipment("A1")
    assert exc_info.value.status_code == status
    assert len(tms.requests) == 1 and tms.backoffs == []


@pytest.mark.asyncio
async def test_api_key_override_is_sent_and_never_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    # One retry and one failure, so the warning and error paths are covered too.
    tms = _Recorder(monkeypatch, httpx.ConnectError("down"), httpx.Response(401))
    with pytest.raises(TMSAuthenticationError) as exc_info:
        await tms.client.get_shipment("A1", api_key="override-secret")
    await tms.client.get_shipment("A1")

    assert [r.headers["Authorization"] for r in tms.requests] == [
        "Bearer override-secret", "Bearer override-secret", "Bearer default-key",
    ]
    assert "TMS request" in caplog.text
    assert "override-secret" not in caplog.text + str(exc_info.value)
    assert "default-key" not in caplog.text
