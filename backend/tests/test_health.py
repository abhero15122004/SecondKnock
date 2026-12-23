"""Tests for FastAPI startup, health, MongoDB lifecycle, shipments, and conversations."""

from collections import defaultdict
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.core.config import Settings
from app.core.logging import mask_address, mask_message, mask_phone, sanitize_log_context
from app.database.indexes import ensure_indexes
from app.database.mongodb import Collections, MongoDBManager, mongo_manager
from app.main import app, create_app


class _FakeCursor:
    def __init__(self, docs):
        self._docs = list(docs)
        self._skip = 0
        self._limit = len(self._docs)

    def sort(self, *args, **kwargs):
        return self

    def skip(self, n: int):
        self._skip = n
        return self

    def limit(self, n: int):
        self._limit = n
        return self

    async def to_list(self, length: int | None):
        return self._docs[self._skip : self._skip + min(self._limit, length or self._limit)]


def test_app_creation_and_routes_registered() -> None:
    created = create_app()
    paths = set(created.openapi()["paths"].keys())
    assert "/health" in paths
    assert "/api/shipments" in paths
    assert "/api/shipments/{awb}" in paths
    assert "/api/conversations/{conversation_id}" in paths


@pytest.mark.asyncio
async def test_health_reports_ok_when_mongo_and_redis_healthy() -> None:
    mock_ping = AsyncMock(
        return_value={"connected": True, "status": "ok", "database": "dellivery_ndr_rescue"}
    )
    mock_redis = AsyncMock(return_value={"configured": True, "connected": True, "status": "ok"})
    with (
        patch("app.api.routes.health.mongo_manager.ping", mock_ping),
        patch("app.api.routes.health.check_redis_health", mock_redis),
    ):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["application"]["status"] == "ok"
    assert body["database"]["connected"] is True
    assert body["redis"]["connected"] is True


@pytest.mark.asyncio
async def test_health_reports_degraded_when_db_unavailable() -> None:
    mock_ping = AsyncMock(
        return_value={
            "connected": False,
            "status": "unreachable",
            "database": "dellivery_ndr_rescue",
            "error": "ServerSelectionTimeoutError",
        }
    )
    mock_redis = AsyncMock(return_value={"configured": True, "connected": True, "status": "ok"})
    with (
        patch("app.api.routes.health.mongo_manager.ping", mock_ping),
        patch("app.api.routes.health.check_redis_health", mock_redis),
    ):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/health")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "degraded"
    assert body["application"]["status"] == "ok"
    assert body["database"]["connected"] is False


@pytest.mark.asyncio
async def test_mongodb_manager_connect_and_ensure_indexes() -> None:
    fake_collection = MagicMock()
    fake_collection.create_index = AsyncMock(return_value="idx_name")
    fake_db = MagicMock()
    fake_db.command = AsyncMock(return_value={"ok": 1})
    fake_db.__getitem__.return_value = fake_collection

    fake_client = MagicMock()
    fake_client.__getitem__.return_value = fake_db
    fake_client.close = AsyncMock()

    manager = MongoDBManager()
    settings = Settings(mongodb_uri="mongodb://localhost:27017", mongodb_database="test_db")

    with patch("app.database.mongodb.AsyncMongoClient", return_value=fake_client):
        connected = await manager.connect(settings)
        ping_res = await manager.ping()
        await manager.disconnect()

    assert connected is True
    assert ping_res["connected"] is True
    assert fake_collection.create_index.await_count > 0

    count = await ensure_indexes(fake_db)
    assert count >= 10


@pytest.mark.asyncio
async def test_shipments_list_pagination_and_lookup() -> None:
    docs = [
        {"_id": "1", "awb": "AWB001", "status": "pending", "brand_id": "B1"},
        {"_id": "2", "awb": "AWB002", "status": "pending", "brand_id": "B1"},
        {"_id": "3", "awb": "AWB003", "status": "resolved", "brand_id": "B2"},
    ]

    mock_collection = MagicMock()
    mock_collection.count_documents = AsyncMock(return_value=3)
    mock_collection.find = MagicMock(return_value=_FakeCursor(docs))
    mock_collection.find_one = AsyncMock(
        side_effect=lambda q: next((d for d in docs if d["awb"] == q.get("awb")), None)
    )

    empty = MagicMock()
    empty.find = MagicMock(side_effect=lambda *args: _FakeCursor([]))
    empty.find_one = AsyncMock(return_value=None)
    fake_db = defaultdict(lambda: empty, {Collections.SHIPMENTS: mock_collection})

    with patch.object(mongo_manager, "_database", fake_db):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            list_resp = await client.get("/api/shipments?limit=1&skip=1&status=pending")
            found_resp = await client.get("/api/shipments/AWB002")
            missing_resp = await client.get("/api/shipments/AWB999")

    assert list_resp.status_code == 200
    list_body = list_resp.json()
    assert list_body["total"] == 3
    assert list_body["limit"] == 1
    assert list_body["skip"] == 1
    assert len(list_body["items"]) == 1
    assert list_body["items"][0]["awb"] == "AWB002"

    assert found_resp.status_code == 200
    assert found_resp.json()["data"]["awb"] == "AWB002"

    assert missing_resp.status_code == 404
    assert missing_resp.json()["error"] == "not_found"


@pytest.mark.asyncio
async def test_conversation_lookup_found_and_404() -> None:
    conv_doc = {"_id": "c1", "conversation_id": "CONV001", "language": "en", "status": "open"}
    msg_docs = [
        {"_id": "m1", "conversation_id": "CONV001", "role": "customer", "content": "Hello"}
    ]

    conv_coll = MagicMock()
    conv_coll.find_one = AsyncMock(
        side_effect=lambda q: conv_doc if q.get("conversation_id") == "CONV001" else None
    )
    msg_coll = MagicMock()
    msg_coll.find = MagicMock(return_value=_FakeCursor(msg_docs))

    fake_db = {Collections.CONVERSATIONS: conv_coll, Collections.MESSAGES: msg_coll}

    with patch.object(mongo_manager, "_database", fake_db):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            found_resp = await client.get("/api/conversations/CONV001")
            missing_resp = await client.get("/api/conversations/CONV999")

    assert found_resp.status_code == 200
    body = found_resp.json()
    assert body["conversation"]["conversation_id"] == "CONV001"
    assert len(body["messages"]) == 1

    assert missing_resp.status_code == 404
    assert missing_resp.json()["error"] == "not_found"


def test_pii_masking_utilities() -> None:
    assert mask_phone("9167021521") == "********21"
    assert mask_address("108, Civil Lines, 400013") == "[REDACTED_ADDRESS pincode=400013]"
    assert "[REDACTED_MESSAGE" in mask_message("Call me at 9167021521")
    sanitized = sanitize_log_context({"api_key": "secret", "phone": "9167021521", "awb": "AWB1"})
    assert sanitized["api_key"] == "[REDACTED_SECRET]"
    assert sanitized["phone"] == "********21"
    assert sanitized["awb"] == "AWB1"
