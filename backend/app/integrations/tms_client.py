"""Compatibility re-export for `app.integrations.tms.client`."""

from app.integrations.tms.client import (
    TMSAuthenticationError,
    TMSClient,
    TMSClientError,
    TMSConfigurationError,
    TMSNetworkError,
    TMSNotImplementedError,
    TMSRateLimitError,
    TMSServerError,
    TMSTimeoutError,
    TMSValidationError,
)

__all__ = [
    "TMSClient",
    "TMSClientError",
    "TMSConfigurationError",
    "TMSAuthenticationError",
    "TMSRateLimitError",
    "TMSValidationError",
    "TMSServerError",
    "TMSNetworkError",
    "TMSTimeoutError",
    "TMSNotImplementedError",
]
