"""Asynchronous HTTPX client for the Dellivery TMS.

Every path comes from `docs/tms_api_discovery.md`. Response bodies are returned
as plain dicts because their exact shapes are not verified yet (section 3).
"""

import logging
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import httpx

from app.core.config import Settings
from app.integrations.tms.rate_limiter import (
    DEFAULT_REQUESTS_PER_MINUTE,
    RateLimiter,
    get_shared_rate_limiter,
    parse_retry_after,
)
from app.integrations.tms.retry import BASE_DELAY_SECONDS, retry_async

logger = logging.getLogger(__name__)


class TMSClientError(Exception):
    """Base structured exception for Dellivery TMS client failures."""

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        error_code: str = "tms_error",
        retryable: bool = False,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.error_code = error_code
        self.retryable = retryable
        self.details = details or {}


class TMSConfigurationError(TMSClientError):
    """Raised when required TMS configuration (e.g. base URL) is missing."""

    def __init__(self, message: str) -> None:
        super().__init__(message, error_code="tms_configuration_error", retryable=False)


class TMSAuthenticationError(TMSClientError):
    """Raised on HTTP 401/403 authentication or authorization failures."""

    def __init__(self, message: str, *, status_code: int = 401) -> None:
        super().__init__(
            message,
            status_code=status_code,
            error_code="tms_authentication_error",
            retryable=False,
        )


class TMSRateLimitError(TMSClientError):
    """Raised on HTTP 429 rate-limit responses."""

    def __init__(
        self,
        message: str,
        *,
        retry_after: Optional[str] = None,
    ) -> None:
        super().__init__(
            message,
            status_code=429,
            error_code="tms_rate_limit_error",
            retryable=True,
            details={"retry_after": retry_after} if retry_after else {},
        )


class TMSValidationError(TMSClientError):
    """Raised on HTTP 400/422 validation errors from the TMS."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 422,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            error_code="tms_validation_error",
            retryable=False,
            details=details,
        )


class TMSNotFoundError(TMSClientError):
    """Raised on HTTP 404 when the shipment, pincode or path does not exist."""

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            status_code=404,
            error_code="tms_not_found_error",
            retryable=False,
        )


class TMSServerError(TMSClientError):
    """Raised on HTTP 5xx server failures from the TMS."""

    def __init__(self, message: str, *, status_code: int = 500) -> None:
        super().__init__(
            message,
            status_code=status_code,
            error_code="tms_server_error",
            retryable=True,
        )


class TMSNetworkError(TMSClientError):
    """Raised on transport/network failures while contacting the TMS."""

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            status_code=502,
            error_code="tms_network_error",
            retryable=True,
        )


class TMSTimeoutError(TMSNetworkError):
    """Raised when a TMS request exceeds configured connection or read timeouts."""

    def __init__(self, message: str) -> None:
        TMSClientError.__init__(
            self,
            message,
            status_code=504,
            error_code="tms_timeout_error",
            retryable=True,
        )


class TMSNotImplementedError(TMSClientError):
    """Raised when an unverified TMS domain operation is invoked."""

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            status_code=501,
            error_code="tms_not_implemented",
            retryable=False,
        )


RETRYABLE_ERRORS = (TMSRateLimitError, TMSServerError, TMSNetworkError)  # includes TMSTimeoutError
DELIVERY_SLOTS = ("morning", "afternoon", "evening")


def get_available_slots() -> List[str]:
    """Return the slots the TMS accepts. There is no slot-lookup endpoint."""
    return list(DELIVERY_SLOTS)


def _segment(value: str) -> str:
    """Encode one path segment so a value can never change the endpoint."""
    value = value.strip()
    if value in ("", ".", ".."):
        raise ValueError("TMS path value is empty or invalid.")
    return quote(value, safe="")


class TMSClient:
    """Rate-limited, retrying HTTPX client for Dellivery's TMS."""

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        *,
        auth_header_name: str = "",
        auth_scheme: str = "",
        timeout_seconds: float = 15.0,
        connect_timeout_seconds: float = 5.0,
        max_retries: int = 3,
        rate_limit_per_minute: int = DEFAULT_REQUESTS_PER_MINUTE,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        rate_limiter: Optional[RateLimiter] = None,
        retry_base_delay: float = BASE_DELAY_SECONDS,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.auth_header_name = auth_header_name.strip()
        self.auth_scheme = auth_scheme.strip()
        self.timeout_seconds = timeout_seconds
        self.connect_timeout_seconds = connect_timeout_seconds
        self.max_retries = max_retries
        self.rate_limit_per_minute = rate_limit_per_minute
        self._rate_limiter = rate_limiter
        self.retry_base_delay = retry_base_delay
        self._transport = transport
        self._client: Optional[httpx.AsyncClient] = None

    @classmethod
    def from_settings(cls, settings: Settings) -> "TMSClient":
        """Construct a TMSClient from the application settings."""
        return cls(
            base_url=settings.tms_base_url,
            api_key=settings.tms_api_key,
            auth_header_name=settings.tms_auth_header_name,
            auth_scheme=settings.tms_auth_scheme,
            timeout_seconds=settings.tms_timeout_seconds,
            max_retries=settings.tms_max_retries,
            rate_limit_per_minute=settings.tms_rate_limit_per_minute,
        )

    def _limiter_for(self, api_key: str) -> RateLimiter:
        """Return the key's own limiter, shared by all clients. A limiter passed in covers every key."""
        return self._rate_limiter or get_shared_rate_limiter(api_key, self.rate_limit_per_minute)

    @property
    def rate_limiter(self) -> RateLimiter:
        """The limiter of the configured key."""
        return self._limiter_for(self.api_key)

    @property
    def is_configured(self) -> bool:
        """Return True when a TMS base URL is configured."""
        return bool(self.base_url)

    def _build_default_headers(self) -> Dict[str, str]:
        """Build default HTTP headers without guessing unverified auth schemes."""
        return {"Accept": "application/json", **self._auth_headers(self.api_key)}

    def _auth_headers(self, api_key: str) -> Dict[str, str]:
        api_key = api_key.strip()
        if not api_key or not self.auth_header_name:
            return {}
        # Checked here because HTTP library errors would quote the key.
        if not (api_key.isascii() and api_key.isprintable()):
            raise TMSConfigurationError("TMS API key contains invalid characters.")
        return {self.auth_header_name: f"{self.auth_scheme} {api_key}".strip()}

    async def get_client(self) -> httpx.AsyncClient:
        """Return or lazily initialize the reusable AsyncClient instance."""
        if not self.base_url:
            raise TMSConfigurationError(
                "TMS_BASE_URL is not configured. Set it after verifying the "
                "Dellivery TMS sandbox documentation."
            )

        if self._client is None or self._client.is_closed:
            timeout = httpx.Timeout(
                timeout=self.timeout_seconds,
                connect=self.connect_timeout_seconds,
            )
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                timeout=timeout,
                headers=self._build_default_headers(),
                transport=self._transport,
            )
        return self._client

    async def close(self) -> None:
        """Close the underlying HTTPX AsyncClient."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            logger.info("Closed TMS HTTPX client")
        self._client = None

    async def __aenter__(self) -> "TMSClient":
        await self.get_client()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    def _parse_response(self, response: httpx.Response) -> Any:
        """Parse JSON response or raise typed TMSClientError on HTTP errors."""
        status = response.status_code

        if 200 <= status < 300:
            if not response.content:
                return {}
            try:
                return response.json()
            except ValueError as exc:
                raise TMSValidationError(
                    "TMS returned non-JSON payload on success response.",
                    status_code=status,
                ) from exc

        if status in (401, 403):
            raise TMSAuthenticationError(
                f"TMS authentication failed with status {status}.",
                status_code=status,
            )

        if status == 429:
            retry_after = response.headers.get("Retry-After")
            raise TMSRateLimitError(
                "TMS rate limit exceeded (HTTP 429).",
                retry_after=retry_after,
            )

        if status == 404:
            raise TMSNotFoundError("TMS resource not found (HTTP 404).")

        if status in (400, 422):
            raise TMSValidationError(
                f"TMS rejected request with status {status}.",
                status_code=status,
            )

        if status >= 500:
            raise TMSServerError(
                f"TMS server error (HTTP {status}).",
                status_code=status,
            )

        raise TMSClientError(
            f"Unexpected TMS HTTP status {status}.",
            status_code=status,
            retryable=False,
        )

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        idempotency_key: Optional[str] = None,
        api_key: Optional[str] = None,
    ) -> Any:
        """Execute a rate-limited request, retrying 429, 5xx, timeout and network errors.

        Callers must pass only verified paths from `docs/tms_api_discovery.md`.
        `api_key` replaces the configured key for this request only; it is never stored or logged.
        """
        req_headers = dict(headers or {})
        if api_key is not None:
            if not api_key.strip():
                raise TMSConfigurationError("TMS API key override is empty.")
            req_headers.update(self._auth_headers(api_key))
        if idempotency_key:
            req_headers["Idempotency-Key"] = idempotency_key

        # Without an idempotency key, a write that failed midway might run twice if repeated.
        repeatable = method.upper() == "GET" or bool(idempotency_key)
        limiter = self._limiter_for(self.api_key if api_key is None else api_key)
        return await retry_async(
            lambda: self._send(method, path, params, json_body, req_headers, limiter),
            retry_on=RETRYABLE_ERRORS if repeatable else (TMSRateLimitError,),
            max_retries=self.max_retries,
            base_delay=self.retry_base_delay,
        )

    async def _send(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]],
        json_body: Optional[Dict[str, Any]],
        req_headers: Dict[str, str],
        limiter: RateLimiter,
    ) -> Any:
        """Make one attempt. Each attempt, retries included, uses a rate-limit slot."""
        client = await self.get_client()
        await limiter.acquire()

        logger.info("TMS request: %s %s", method.upper(), path)
        try:
            response = await client.request(
                method=method.upper(),
                url=path,
                params=params,
                json=json_body,
                headers=req_headers,
            )
        except httpx.TimeoutException as exc:
            logger.warning("TMS request timed out: %s %s", method.upper(), path)
            raise TMSTimeoutError(f"TMS request timed out on {method.upper()} {path}.") from exc
        except httpx.RequestError as exc:
            logger.warning("TMS network error on %s %s: %s", method.upper(), path, type(exc).__name__)
            raise TMSNetworkError(f"TMS network failure on {method.upper()} {path}.") from exc

        if response.status_code == 429:
            retry_after = parse_retry_after(response.headers.get("Retry-After"))
            if retry_after is not None:
                limiter.notify_rate_limited(retry_after)
        return self._parse_response(response)

    # --- Reads ---------------------------------------------------------------

    async def fetch_ndr_events(
        self,
        status: str = "open",
        page: int = 1,
        per_page: int = 50,
        awb: Optional[str] = None,
        *,
        api_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Return one page of NDR events. With `awb`, the other filters are not sent."""
        params: Dict[str, Any] = (
            {"awb": awb} if awb else {"status": status, "page": page, "per_page": per_page}
        )
        return await self.request("GET", "/v1/ndr", params=params, api_key=api_key)

    async def fetch_all_open_ndr_events(
        self, *, per_page: int = 50, api_key: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Return every open NDR event.

        A list, not a generator: acting on events while paging could close some and shift pages.
        """
        events: List[Dict[str, Any]] = []
        page: Optional[int] = 1
        while page is not None:
            body = await self.fetch_ndr_events(page=page, per_page=per_page, api_key=api_key)
            items, next_page = self.read_page(body)
            if next_page is not None and next_page <= page:
                raise TMSValidationError("TMS pagination did not advance.", status_code=200)
            events.extend(items)
            page = next_page
        return events

    @staticmethod
    def read_page(body: Any) -> tuple[List[Dict[str, Any]], Optional[int]]:
        """Return (events, next_page), raising on an unknown shape instead of dropping events.

        The docs verify `next_page` but not the name of the list field, so it is
        taken to be the only list in the body.
        """
        lists = [v for v in body.values() if isinstance(v, list)] if isinstance(body, dict) else []
        if len(lists) != 1 or "next_page" not in body:
            raise TMSValidationError("Unexpected TMS NDR page shape.", status_code=200)
        next_page = body["next_page"]
        if next_page is not None and type(next_page) is not int:
            raise TMSValidationError("Unexpected TMS next_page value.", status_code=200)
        return lists[0], next_page

    async def get_shipment(self, awb: str, *, api_key: Optional[str] = None) -> Dict[str, Any]:
        """Return the shipment with its status and timeline."""
        return await self.request("GET", f"/v1/shipments/{_segment(awb)}", api_key=api_key)

    async def check_pincode(self, pincode: str, *, api_key: Optional[str] = None) -> Dict[str, Any]:
        """Return serviceability for a pincode."""
        return await self.request("GET", f"/v1/pincodes/{_segment(pincode)}", api_key=api_key)

    # --- Writes --------------------------------------------------------------

    async def _write(
        self,
        awb: str,
        operation: str,
        body: Dict[str, Any],
        idempotency_key: str,
        api_key: Optional[str],
    ) -> Dict[str, Any]:
        if not idempotency_key or not idempotency_key.strip():
            raise ValueError("TMS writes need an idempotency_key.")
        return await self.request(
            "POST",
            f"/v1/shipments/{_segment(awb)}/{operation}",
            json_body=body,
            idempotency_key=idempotency_key,
            api_key=api_key,
        )

    async def schedule_reattempt(
        self,
        awb: str,
        date: str,
        slot: str,
        note: str = "",
        *,
        idempotency_key: str,
        api_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Schedule a reattempt. `date` is YYYY-MM-DD, today to +3 days IST, not a Sunday."""
        if slot not in DELIVERY_SLOTS:
            raise ValueError(f"slot must be one of {', '.join(DELIVERY_SLOTS)}.")
        body = {"date": date, "slot": slot, "note": note}
        return await self._write(awb, "reattempt", body, idempotency_key, api_key)

    async def update_address(
        self,
        awb: str,
        line1: str,
        landmark: str,
        city: str,
        pincode: str,
        *,
        idempotency_key: str,
        api_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Update the delivery address. Call `check_pincode` first."""
        body = {"line1": line1, "landmark": landmark, "city": city, "pincode": pincode}
        return await self._write(awb, "address", body, idempotency_key, api_key)

    async def switch_to_prepaid(
        self, awb: str, *, idempotency_key: str, api_key: Optional[str] = None
    ) -> Dict[str, Any]:
        """Switch a COD shipment to prepaid."""
        return await self._write(awb, "payment-mode", {"mode": "prepaid"}, idempotency_key, api_key)

    async def mark_rto(
        self, awb: str, reason: str, *, idempotency_key: str, api_key: Optional[str] = None
    ) -> Dict[str, Any]:
        """Return the shipment to its origin."""
        return await self._write(awb, "rto", {"reason": reason}, idempotency_key, api_key)

    async def opt_out(
        self, awb: str, *, idempotency_key: str, api_key: Optional[str] = None
    ) -> Dict[str, Any]:
        """Record that the customer asked not to be messaged."""
        return await self._write(awb, "opt-out", {}, idempotency_key, api_key)
