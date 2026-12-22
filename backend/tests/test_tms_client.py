"""Unit tests for the HTTPX TMS client foundation using mocked transports."""

import httpx
import pytest

from app.integrations.tms.client import (
    TMSAuthenticationError,
    TMSClient,
    TMSConfigurationError,
    TMSRateLimitError,
    TMSServerError,
    TMSTimeoutError,
)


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
