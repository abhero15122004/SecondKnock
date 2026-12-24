"""Keeps keys in a developer's .env from changing test results or reaching live services."""

import os

import pytest

for name in ("APP_API_KEY", "OPENAI_API_KEY", "TMS_API_KEY"):
    os.environ[name] = ""
os.environ["APP_ENV"] = "test"
os.environ["ENABLE_AUTO_POLL"] = "false"


@pytest.fixture(autouse=True)
def fresh_rate_limiters():
    """Limiters are shared per API key in the whole process, so a paused one would slow later tests."""
    from app.integrations.tms.rate_limiter import _limiter_for_id  # after the variables above are set

    _limiter_for_id.cache_clear()
