"""Shared API key check for the /api routes."""

import secrets
from typing import Annotated

from fastapi import Depends
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import Settings, get_settings
from app.core.exceptions import AppError

LOCAL_ENVIRONMENTS = frozenset({"development", "dev", "local", "test"})

# auto_error is off so both header styles are optional and errors use the app's own format.
_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
_bearer = HTTPBearer(auto_error=False)


def _unauthorized(message: str) -> AppError:
    return AppError(message, status_code=401, error_code="unauthorized")


def require_app_api_key(
    settings: Annotated[Settings, Depends(get_settings)],
    header_key: Annotated[str | None, Depends(_api_key_header)],
    bearer: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> None:
    """Require the app key in `X-API-Key` or `Authorization: Bearer`.

    Without a configured key, requests pass only in local environments, so a
    deployment that forgot the key is closed instead of open.
    """
    expected = settings.app_api_key.strip().encode()
    if not expected:
        if settings.app_env.strip().lower() in LOCAL_ENVIRONMENTS:
            return
        raise _unauthorized("APP_API_KEY is not configured on the server.")
    for given in (header_key, bearer.credentials if bearer else None):
        if given and secrets.compare_digest(given.encode(), expected):
            return
    raise _unauthorized("A valid API key is required.")
