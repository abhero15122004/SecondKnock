"""Reusable asynchronous HTTPX-based TMS client foundation.

IMPORTANT (Day 1 Scope):
- Do NOT invent TMS endpoint paths, request/response schemas, or auth headers.
- `auth_header_name` and `auth_scheme` are explicitly configurable rather than
  hardcoded because the sandbox documentation URL was unreachable during Day 1
  discovery (DNS resolution failed for `d1koyi9gmfyw6w.cloudfront.net`).
- Actual delivery operations (NDR polling, pincode validation, reschedule,
  address update, prepaid link, RTO, opt-out) remain unimplemented until the
  contract is verified in `docs/tms_api_discovery.md`.
"""

import logging
from typing import Any, Dict, Optional

import httpx

from app.core.config import Settings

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


class TMSClient:
    """Reusable asynchronous HTTPX client foundation for Dellivery's TMS."""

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
        rate_limit_per_minute: int = 30,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.auth_header_name = auth_header_name.strip()
        self.auth_scheme = auth_scheme.strip()
        self.timeout_seconds = timeout_seconds
        self.connect_timeout_seconds = connect_timeout_seconds
        self.max_retries = max_retries
        self.rate_limit_per_minute = rate_limit_per_minute
        self._transport = transport
        self._client: Optional[httpx.AsyncClient] = None

    @classmethod
    def from_settings(cls, settings: Settings) -> "TMSClient":
        """Construct a TMSClient from centralized application settings."""
        return cls(
            base_url=settings.tms_base_url,
            api_key=settings.tms_api_key,
            auth_header_name=settings.tms_auth_header_name,
            auth_scheme=settings.tms_auth_scheme,
            timeout_seconds=settings.tms_timeout_seconds,
            max_retries=settings.tms_max_retries,
            rate_limit_per_minute=settings.tms_rate_limit_per_minute,
        )

    @property
    def is_configured(self) -> bool:
        """Return True when a TMS base URL is configured."""
        return bool(self.base_url)

    def _build_default_headers(self) -> Dict[str, str]:
        """Build default HTTP headers without guessing unverified auth schemes."""
        headers: Dict[str, str] = {"Accept": "application/json"}
        if self.api_key and self.auth_header_name:
            value = f"{self.auth_scheme} {self.api_key}".strip() if self.auth_scheme else self.api_key
            headers[self.auth_header_name] = value
        return headers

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
    ) -> Any:
        """Execute a low-level HTTP request with centralized error mapping and safe logging.

        Callers must pass only verified paths from `docs/tms_api_discovery.md`.
        """
        client = await self.get_client()
        req_headers = dict(headers or {})
        if idempotency_key:
            req_headers["Idempotency-Key"] = idempotency_key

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

        return self._parse_response(response)
