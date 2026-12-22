"""Reusable MongoDB connection lifecycle and collection registry.

Uses PyMongo's native AsyncMongoClient (pymongo >= 4.11).
Credentials must always come from environment variables (MONGODB_URI).
"""

import logging
from typing import Dict, Final, Optional

from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import PyMongoError

from app.core.config import Settings
from app.database.indexes import ensure_indexes

logger = logging.getLogger(__name__)


class Collections:
    """Canonical MongoDB collection names for Dellivery NDR Rescue."""

    BRANDS: Final[str] = "brands"
    SHIPMENTS: Final[str] = "shipments"
    NDR_EVENTS: Final[str] = "ndr_events"
    CONVERSATIONS: Final[str] = "conversations"
    MESSAGES: Final[str] = "messages"
    AGENT_STATES: Final[str] = "agent_states"
    OUTCOMES: Final[str] = "outcomes"
    TMS_OPERATIONS: Final[str] = "tms_operations"
    REMINDERS: Final[str] = "reminders"
    AUDIT_LOGS: Final[str] = "audit_logs"
    EVAL_RESULTS: Final[str] = "eval_results"

    ALL: Final[tuple[str, ...]] = (
        BRANDS,
        SHIPMENTS,
        NDR_EVENTS,
        CONVERSATIONS,
        MESSAGES,
        AGENT_STATES,
        OUTCOMES,
        TMS_OPERATIONS,
        REMINDERS,
        AUDIT_LOGS,
        EVAL_RESULTS,
    )


class MongoDBManager:
    """Manages a single shared AsyncMongoClient across the FastAPI lifespan."""

    def __init__(self) -> None:
        self._client: Optional[AsyncMongoClient] = None
        self._database: Optional[AsyncDatabase] = None
        self._db_name: Optional[str] = None
        self._last_error: Optional[str] = None

    @property
    def client(self) -> Optional[AsyncMongoClient]:
        return self._client

    @property
    def database(self) -> Optional[AsyncDatabase]:
        return self._database

    async def connect(self, settings: Settings) -> bool:
        """Initialize the MongoDB client and verify connectivity.

        Returns True if a ping succeeds, False otherwise. Connection failures are
        logged explicitly without exposing credentials and do not crash startup
        so GET /health can report degraded dependency status.
        """
        self._db_name = settings.mongodb_database
        self._client = AsyncMongoClient(
            settings.mongodb_uri,
            serverSelectionTimeoutMS=settings.mongodb_server_selection_timeout_ms,
        )
        self._database = self._client[settings.mongodb_database]

        try:
            await self._database.command("ping")
            self._last_error = None
            logger.info("Connected to MongoDB database '%s'", settings.mongodb_database)
            await ensure_indexes(self._database)
            return True
        except PyMongoError as exc:
            self._last_error = type(exc).__name__
            logger.warning(
                "MongoDB unavailable during startup (database='%s', error=%s)",
                settings.mongodb_database,
                self._last_error,
            )
            return False

    async def disconnect(self) -> None:
        """Close the MongoDB client if initialized."""
        if self._client is not None:
            await self._client.close()
            logger.info("Disconnected from MongoDB")
        self._client = None
        self._database = None

    async def ping(self) -> Dict[str, object]:
        """Check live database connectivity for health reporting."""
        if self._database is None:
            return {
                "connected": False,
                "status": "disconnected",
                "database": self._db_name,
                "error": self._last_error or "MongoDB client not initialized",
            }

        try:
            await self._database.command("ping")
            self._last_error = None
            return {
                "connected": True,
                "status": "ok",
                "database": self._db_name,
            }
        except PyMongoError as exc:
            self._last_error = type(exc).__name__
            logger.warning("MongoDB health ping failed (%s)", self._last_error)
            return {
                "connected": False,
                "status": "unreachable",
                "database": self._db_name,
                "error": self._last_error,
            }


mongo_manager = MongoDBManager()


def get_database() -> AsyncDatabase:
    """FastAPI dependency helper returning the active MongoDB database handle."""
    if mongo_manager.database is None:
        raise RuntimeError("MongoDB database handle is not initialized.")
    return mongo_manager.database
