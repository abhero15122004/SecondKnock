"""Keeps keys in a developer's .env from changing test results or reaching live services."""

import os

for name in ("APP_API_KEY", "OPENAI_API_KEY", "TMS_API_KEY"):
    os.environ[name] = ""
os.environ["APP_ENV"] = "test"
