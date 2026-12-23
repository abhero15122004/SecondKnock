"""Structured application logging and PII masking utilities.

Policy:
- Never log API keys or secrets.
- Never log full customer addresses.
- Never log customer phone numbers.
- Never log unmasked customer messages.
"""

import logging
import re
import sys
from typing import Any, Dict

LOG_FORMAT = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?91[-.\s]?|0)?[6-9]"
    r"(?:\d{9}|\d{4}[-.\s]\d{5}|\d{2}[-.\s]\d{3}[-.\s]\d{4}|\d{3}[-.\s]\d{3}[-.\s]\d{3})(?!\d)"
)
_PINCODE_RE = re.compile(r"(?<!\d)\d{6}(?!\d)")
_SENSITIVE_KEYS = frozenset(
    {
        "api_key",
        "authorization",
        "x-api-key",
        "tms_api_key",
        "openai_api_key",
        "phone",
        "mobile",
        "address",
        "line1",
        "line2",
        "landmark",
        "message",
        "content",
        "customer_turns",
    }
)


def mask_phone(phone: str | None) -> str:
    """Mask a phone number, keeping at most the last 2 digits."""
    if not phone:
        return ""
    digits = re.sub(r"\D", "", phone)
    if len(digits) <= 2:
        return "**"
    return "*" * (len(digits) - 2) + digits[-2:]


def mask_address(address: str | None) -> str:
    """Redact street address details while optionally preserving pincode."""
    if not address:
        return ""
    pincodes = _PINCODE_RE.findall(address)
    if pincodes:
        return f"[REDACTED_ADDRESS pincode={pincodes[-1]}]"
    return "[REDACTED_ADDRESS]"


def mask_message(text: str | None) -> str:
    """Redact customer message text before logging."""
    if not text:
        return ""
    redacted = _PHONE_RE.sub("[REDACTED_PHONE]", text)
    if len(redacted) > 0:
        return f"[REDACTED_MESSAGE len={len(text)}]"
    return ""


def sanitize_log_context(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Return a copy of a dict with known PII and secret fields masked."""
    sanitized: Dict[str, Any] = {}
    for key, value in payload.items():
        lowered = key.lower()
        if any(token in lowered for token in ("key", "secret", "token", "password", "auth")):
            sanitized[key] = "[REDACTED_SECRET]"
        elif "phone" in lowered or "mobile" in lowered:
            sanitized[key] = mask_phone(str(value)) if value is not None else None
        elif lowered in {"address", "line1", "line2", "landmark"}:
            sanitized[key] = mask_address(str(value)) if value is not None else None
        elif lowered in {"message", "content", "customer_turns"} or lowered in _SENSITIVE_KEYS:
            sanitized[key] = "[REDACTED]"
        elif isinstance(value, dict):
            sanitized[key] = sanitize_log_context(value)
        else:
            sanitized[key] = value
    return sanitized


def configure_logging(log_level: str = "INFO") -> None:
    """Configure root application logging with a consistent format."""
    numeric_level = getattr(logging, log_level.upper(), logging.INFO)

    root_logger = logging.getLogger()
    root_logger.setLevel(numeric_level)

    if not root_logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter(fmt=LOG_FORMAT, datefmt=DATE_FORMAT))
        root_logger.addHandler(handler)
    else:
        for handler in root_logger.handlers:
            handler.setFormatter(logging.Formatter(fmt=LOG_FORMAT, datefmt=DATE_FORMAT))
            handler.setLevel(numeric_level)

    if numeric_level > logging.DEBUG:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("pymongo").setLevel(logging.WARNING)
