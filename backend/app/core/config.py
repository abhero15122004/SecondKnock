"""Centralized environment-based application configuration."""

from functools import lru_cache
from typing import List

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables and optional .env file."""

    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application
    app_name: str = "Dellivery NDR Rescue"
    app_env: str = "development"
    debug: bool = Field(
        default=True,
        validation_alias=AliasChoices("DEBUG", "APP_DEBUG"),
    )
    api_prefix: str = "/api"
    backend_host: str = Field(
        default="0.0.0.0",
        validation_alias=AliasChoices("BACKEND_HOST", "APP_HOST"),
    )
    backend_port: int = Field(
        default=8000,
        validation_alias=AliasChoices("BACKEND_PORT", "APP_PORT"),
    )
    log_level: str = "INFO"

    # Shared key for /api routes; may be empty only in local environments
    app_api_key: str = ""
    # Opens /api/eval/* without the app key, for automated grading only
    enable_eval_hooks: bool = False

    # CORS (comma-separated string parsed via property)
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    # MongoDB (never hardcode credentials)
    mongodb_uri: str = "mongodb://localhost:27017"
    mongodb_database: str = Field(
        default="dellivery_ndr_rescue",
        validation_alias=AliasChoices("MONGODB_DATABASE", "MONGODB_DB_NAME"),
    )
    mongodb_server_selection_timeout_ms: int = Field(default=3000, ge=500, le=60000)

    # Redis & Celery
    redis_url: str = "redis://localhost:6379/0"
    celery_broker_url: str = "redis://localhost:6379/0"
    celery_result_backend: str = "redis://localhost:6379/1"

    # Dellivery TMS Sandbox (verified Bearer auth; key provisioned externally)
    tms_base_url: str = ""
    tms_api_key: str = ""
    tms_auth_header_name: str = "Authorization"
    tms_auth_scheme: str = "Bearer"
    tms_timeout_seconds: float = Field(default=15.0, gt=0.0, le=120.0)
    tms_max_retries: int = Field(default=3, ge=0, le=10)
    tms_rate_limit_per_minute: int = Field(default=28, ge=1)

    # Polls the TMS for new NDRs in the API process and writes to those customers first
    enable_auto_poll: bool = False
    auto_poll_interval_seconds: float = Field(default=300.0, ge=60)

    # Assumed unit costs for the dashboard estimate; replace with real rates
    cost_per_agent_reply_inr: float = Field(default=0.5, ge=0)
    cost_per_voice_call_inr: float = Field(default=3.0, ge=0)

    # AI / LLM provider (not invoked in Day 1 setup)
    openai_api_key: str = ""
    openai_model: str = ""

    @property
    def app_debug(self) -> bool:
        return self.debug

    @property
    def mongodb_db_name(self) -> str:
        return self.mongodb_database

    @property
    def cors_origins_list(self) -> List[str]:
        """Parse comma-separated CORS origins into a clean list."""
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()
