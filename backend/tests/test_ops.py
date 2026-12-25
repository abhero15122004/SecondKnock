"""Tests for tenant scoping, NDR sync, shipment views, takeover, metrics and brand settings."""

import copy
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.api.routes.chat import get_tms_client
from app.core.config import Settings, get_settings
from app.database.mongodb import mongo_manager
from app.integrations.tms.client import TMSClient, TMSTimeoutError
from app.main import app
from app.services.chat import accept_customer_message, get_history, turn_status
from app.services.operations import save_event, sync_ndr_events
from tests.test_agent_runner import Chat

T0 = datetime(2026, 12, 20, 6, 0, tzinfo=timezone.utc)
MISSING = object()


def _get(doc, path):
    for part in path.split("."):
        if not isinstance(doc, dict) or part not in doc:
            return MISSING
        doc = doc[part]
    return doc


class QueryCollection:
    """In-memory collection with the query operators the API uses. Unknown operators fail."""

    def __init__(self) -> None:
        self.docs: list[dict] = []

    def _matches(self, doc, query) -> bool:
        for field, expected in query.items():
            if field in ("$or", "$and"):
                if not {"$or": any, "$and": all}[field](self._matches(doc, clause) for clause in expected):
                    return False
                continue
            value = _get(doc, field)
            value = None if value is MISSING else value
            if not isinstance(expected, dict):
                if value != expected:
                    return False
                continue
            for operator, operand in expected.items():
                if operator == "$options":
                    continue
                checks = {
                    "$in": lambda: value in operand,
                    "$ne": lambda: value != operand,
                    "$gte": lambda: value is not None and value >= operand,
                    "$lt": lambda: value is not None and value < operand,
                    "$regex": lambda: re.search(operand, value or "", re.I) is not None,
                }
                if not checks[operator]():
                    return False
        return True

    def _find(self, query):
        return [doc for doc in self.docs if self._matches(doc, query)]

    @staticmethod
    def _set(doc, path, value):
        *parents, leaf = path.split(".")
        for parent in parents:
            doc = doc.setdefault(parent, {})
        doc[leaf] = value

    async def find_one(self, query, sort=None):
        docs = self._find(query)
        if sort:
            docs.sort(key=lambda doc: doc[sort[0][0]], reverse=sort[0][1] < 0)
        return copy.deepcopy(docs[0]) if docs else None

    async def count_documents(self, query):
        return len(self._find(query))

    async def insert_one(self, doc):
        self.docs.append({"_id": f"id{len(self.docs)}", **copy.deepcopy(doc)})

    async def update_one(self, query, update, upsert=False):
        docs = self._find(query)[:1]
        upserted = None
        if not docs and upsert:
            overlap = {p.split(".")[0] for p in update.get("$set", {})} & {p.split(".")[0] for p in update["$setOnInsert"]}
            assert not overlap, f"MongoDB rejects conflicting paths: {overlap}"
            upserted = f"id{len(self.docs)}"
            docs = [{"_id": upserted, **query}]
            self.docs += docs
            for path, value in update["$setOnInsert"].items():
                self._set(docs[0], path, value)
        for doc in docs:
            for path, value in update.get("$set", {}).items():
                self._set(doc, path, value)
            for path, value in update.get("$push", {}).items():
                _get(doc, path).append(value)
            for path, value in update.get("$inc", {}).items():
                self._set(doc, path, _get(doc, path) + value)
        return SimpleNamespace(matched_count=len(docs), upserted_id=upserted)

    def find(self, query, projection=None):
        docs = copy.deepcopy(self._find(query))
        cursor = SimpleNamespace(start=0, count=None)

        def sort(keys, direction=None):
            for field, direction in reversed([(keys, direction)] if isinstance(keys, str) else keys):
                docs.sort(key=lambda doc: doc.get(field), reverse=direction < 0)
            return cursor

        def skip(n):
            cursor.start = n
            return cursor

        def limit(n):
            cursor.count = n
            return cursor

        async def to_list(length=None):
            return docs[cursor.start:][: cursor.count][:length]

        cursor.sort, cursor.skip, cursor.limit, cursor.to_list = sort, skip, limit, to_list
        return cursor


def shipment(awb, brand="B1", days=0, **extra):
    return {"_id": awb, "awb": awb, "brand_id": brand, "brand_name": f"Brand {brand}", "status": "pending",
            "reason_code": "CUSTOMER_UNAVAILABLE", "created_at": T0 + timedelta(days=days), **extra}


@pytest.fixture
def db():
    return defaultdict(QueryCollection)


@pytest.fixture
def tms():
    return AsyncMock(spec=TMSClient)


@pytest.fixture
def api(db, tms):
    settings = Settings(cost_per_agent_reply_inr=0.5, cost_per_voice_call_inr=3)
    app.dependency_overrides[get_tms_client] = lambda: tms
    app.dependency_overrides[get_settings] = lambda: settings
    with patch.object(mongo_manager, "_database", db):
        yield httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    app.dependency_overrides.clear()


B1, B2 = {"X-Brand-Id": "B1"}, {"X-Brand-Id": "B2"}


# --- Scoping -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_other_brands_are_hidden_everywhere(api, db) -> None:
    db["shipments"].docs += [shipment("A1"), shipment("A2", "B2")]
    db["conversations"].docs.append(
        {"_id": "x", "conversation_id": "C2", "awb": "A2", "brand_id": "default", "created_at": T0}
    )
    page = (await api.get("/api/shipments", headers=B1)).json()
    assert [item["awb"] for item in page["items"]] == ["A1"] and page["total"] == 1

    for path in ("/api/shipments/A2", "/api/conversations/C2", "/api/chat/A2/history"):
        assert (await api.get(path, headers=B1)).status_code == 404, path
        assert (await api.get(path, params={"brand_id": "B1"})).status_code == 404, path
        assert (await api.get(path, headers=B2)).status_code == 200, path
        assert (await api.get(path)).status_code == 200, path
    assert (await api.post("/api/shipments/A2/takeover", json={"active": True}, headers=B1)).status_code == 404
    assert (await api.post("/api/chat/A2/message", json={"content": "hi"}, headers=B1)).status_code == 404
    assert db["messages"].docs == []
    assert (await api.get("/api/metrics", headers=B1)).json()["total_ndrs"] == 1


@pytest.mark.asyncio
async def test_conflicting_scope_is_forbidden(api, db) -> None:
    db["shipments"].docs += [shipment("A1"), shipment("A2", "B2")]
    assert (await api.get("/api/shipments?brand_id=B2", headers=B1)).status_code == 403
    assert (await api.get("/api/shipments?brand=B2", headers=B1)).status_code == 403
    assert (await api.get("/api/brands/B2/config", headers=B1)).status_code == 403
    assert (await api.put("/api/brands/B2/config", headers=B1, json={"tone": "x"})).status_code == 403
    assert (await api.get("/api/shipments?brand=Brand B1", headers=B1)).json()["total"] == 1


@pytest.mark.asyncio
async def test_tenant_scope(api, db) -> None:
    db["shipments"].docs += [shipment("A1", tenant_id="T1"), shipment("A2", tenant_id="T2"), shipment("A3")]
    page = (await api.get("/api/shipments", headers={"X-Tenant-Id": "T1"})).json()
    assert [item["awb"] for item in page["items"]] == ["A1"]
    assert (await api.get("/api/shipments/A3", headers={"X-Tenant-Id": "T1"})).status_code == 404


# --- Sync --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_imports_unseen_reasons_once(api, db, tms) -> None:
    event = {"ndr_id": "N1", "awb": "A1", "brand_id": "B1", "reason_code": "DRONE_LOST", "customer_name": "Ravi",
             "phone": "9876543210", "courier_remark": "called 9876543210", "language": "ta", "attempt_no": 1}
    none_closed = {"events": [], "next_page": None}
    tms.fetch_ndr_events.side_effect = [
        none_closed,
        {"events": [event], "next_page": 2},
        {"events": [{"awb": "A2", "reason_code": "X"}, {"reason_code": "no awb"}], "next_page": None},
        none_closed,
        {"events": [event, {"awb": "A2", "reason_code": "X"}], "next_page": None},
    ]
    first = (await api.post("/api/ops/sync-ndr")).json()
    assert first == {"fetched": 3, "created": 2, "updated": 0, "invalid": 1, "out_of_scope": 0, "next_page": None,
                     "tms_open": None, "tms_closed": None, "missing": None}
    second = (await api.post("/api/ops/sync-ndr")).json()
    assert (second["created"], second["updated"]) == (0, 2)

    assert len(db["ndr_events"].docs) == len(db["shipments"].docs) == 2
    saved = db["shipments"].docs[0]
    assert (saved["reason_code"], saved["preferred_language"], saved["status"]) == ("DRONE_LOST", "ta", "pending")
    assert [entry["stage"] for entry in db["shipment_timeline"].docs] == ["ndr_received"] * 2
    assert not any(pii in str(dict(db)) + str([c.docs for c in db.values()]) for pii in ("9876543210", "Ravi"))


NESTED_EVENT = {
    "ndr_id": "N1",
    "awb": "A1",
    "brand": "Acme Shoes",
    "reason_code": "CUSTOMER_UNAVAILABLE",
    "courier_remark": "called 9876543210",
    "customer": {"name": "Ravi Kumar", "phone": "+91 98765 43210", "preferred_language": "ta"},
    "address": {"line1": "12 lotus villa", "landmark": "Old Temple", "city": "Chennai", "pincode": 600001},
}


@pytest.mark.asyncio
async def test_sync_reads_nested_tms_events_without_private_data(api, db, tms) -> None:
    tms.fetch_ndr_events.return_value = {"events": [NESTED_EVENT], "next_page": None}
    assert (await api.post("/api/ops/sync-ndr")).json()["created"] == 1

    saved = db["shipments"].docs[0]
    assert {name: saved[name] for name in ("brand_id", "brand_name", "preferred_language", "city", "pincode")} == {
        "brand_id": "acme-shoes", "brand_name": "Acme Shoes", "preferred_language": "ta",
        "city": "Chennai", "pincode": "600001",
    }
    event = db["ndr_events"].docs[0]
    assert (event["brand_id"], event["brand_name"]) == ("acme-shoes", "Acme Shoes")
    assert (await api.get("/api/metrics")).json()["languages"] == [{"name": "ta", "value": 1}]

    stored = str([collection.docs for collection in db.values()])
    for private in ("Ravi", "98765", "43210", "lotus", "Temple"):
        assert private not in stored


@pytest.mark.asyncio
async def test_nested_brand_works_with_scope(api, db, tms) -> None:
    tms.fetch_ndr_events.return_value = {"events": [NESTED_EVENT], "next_page": None}
    other = (await api.post("/api/ops/sync-ndr", headers=B1)).json()
    assert other["out_of_scope"] == 1 and db["shipments"].docs == []
    own = (await api.post("/api/ops/sync-ndr", headers={"X-Brand-Id": "acme-shoes"})).json()
    assert own["created"] == 1


@pytest.mark.asyncio
async def test_nested_values_win_and_flat_ones_fill_gaps(api, db, tms) -> None:
    event = {"ndr_id": "N1", "awb": "A1", "brand": "Acme", "brand_id": "B1", "brand_name": "Acme India",
             "customer": {"preferred_language": "hi"}, "preferred_language": "en",
             "address": None, "city": "Pune", "pincode": "411001"}
    tms.fetch_ndr_events.return_value = {"events": [event], "next_page": None}
    await api.post("/api/ops/sync-ndr")
    saved = db["shipments"].docs[0]
    assert (saved["brand_id"], saved["brand_name"], saved["preferred_language"]) == ("B1", "Acme India", "hi")
    assert (saved["city"], saved["pincode"]) == ("Pune", "411001")


@pytest.mark.asyncio
async def test_sync_stops_at_max_pages_and_respects_scope(api, db, tms) -> None:
    tms.fetch_ndr_events.side_effect = lambda **q: {
        "events": [{"ndr_id": f"N{q['page']}", "awb": f"A{q['page']}", "brand_id": "B2"}], "next_page": q["page"] + 1,
    }
    result = (await api.post("/api/ops/sync-ndr?max_pages=2&page=3", headers=B1)).json()
    assert (result["fetched"], result["out_of_scope"], result["next_page"]) == (2, 2, 5)
    assert db["shipments"].docs == []


@pytest.mark.asyncio
@pytest.mark.parametrize("through_api", [True, False])
async def test_sync_fetches_all_pages_by_default(api, db, tms, through_api) -> None:
    last = 40
    tms.fetch_ndr_events.side_effect = lambda **q: {
        "events": [{"ndr_id": f"N{q['page']}", "awb": f"A{q['page']}"}],
        "next_page": q["page"] + 1 if q["page"] < last else None,
    }
    if through_api:
        result = (await api.post("/api/ops/sync-ndr?status=open")).json()
    else:
        result = await sync_ndr_events(db, tms, scope={}, max_pages=None)
    assert (result["fetched"], result["created"], result["next_page"]) == (last, last, None)
    assert [call.kwargs["page"] for call in tms.fetch_ndr_events.await_args_list] == list(range(1, last + 1))
    assert len(db["shipments"].docs) == last


class PagedTMS:
    """Lists NDRs like the real TMS: a fixed page size, a total, and new records at the end."""

    def __init__(self, tms, count: int, size: int = 50) -> None:
        self.size, self.pages = size, []
        self.open = [self.ndr(i) for i in range(count)]
        self.closed: list[dict] = []
        self.on_read = None
        tms.fetch_ndr_events.side_effect = self.fetch

    @staticmethod
    def ndr(number) -> dict:
        return {"ndr_id": f"N{number}", "awb": f"A{number}", "reason_code": "X"}

    def close(self, index: int) -> None:
        self.closed.append(self.open.pop(index))

    def fetch(self, *, status, page, per_page) -> dict:
        self.pages.append((status, page))
        if self.on_read:
            self.on_read(status, page)
        items, start = getattr(self, status), (page - 1) * self.size
        more = start + self.size < len(items)
        return {"data": items[start : start + self.size], "page": page, "per_page": self.size,
                "total": len(items), "next_page": page + 1 if more else None}


async def _sync(api) -> dict:
    return (await api.post("/api/ops/sync-ndr")).json()


@pytest.mark.asyncio
async def test_full_sync_loads_open_and_closed_then_reads_only_what_is_new(api, db, tms) -> None:
    remote = PagedTMS(tms, 2000)
    for _ in range(4):
        remote.close(100)
    first = await _sync(api)
    assert (first["tms_open"], first["tms_closed"], first["missing"], first["created"]) == (1996, 4, 0, 2000)
    assert (await api.get("/api/metrics")).json()["total_ndrs"] == len(db["shipments"].docs) == 2000
    assert sum(s["status"] == "resolved" for s in db["shipments"].docs) == 4
    assert len(remote.pages) == 41

    remote.pages.clear()
    remote.open.append(remote.ndr("NEW"))
    remote.close(0)
    second = await _sync(api)
    assert (second["created"], second["missing"], second["tms_open"], second["tms_closed"]) == (1, 0, 1996, 5)
    assert remote.pages == [("closed", 1), ("open", 1), ("open", 40)]
    assert len(db["shipments"].docs) == 2001


@pytest.mark.asyncio
async def test_sync_reads_on_until_nothing_is_missing(api, db, tms) -> None:
    remote = PagedTMS(tms, 40, size=10)
    await _sync(api)
    remote.open.insert(15, remote.ndr("MIDDLE"))
    assert (await _sync(api))["missing"] == 0
    assert "AMIDDLE" in {s["awb"] for s in db["shipments"].docs}


@pytest.mark.asyncio
@pytest.mark.parametrize("index", [3, 12, 45])
async def test_ndr_closed_during_a_sync_skips_nothing(api, db, tms, index) -> None:
    remote = PagedTMS(tms, 60, size=10)
    remote.on_read = lambda status, page: remote.close(index) if (status, page) == ("open", 4) else None
    result = await _sync(api)
    assert len(db["shipments"].docs) == 60 and result["missing"] == 0


@pytest.mark.asyncio
async def test_sync_after_the_tms_was_reset(api, db, tms) -> None:
    PagedTMS(tms, 30, size=10)
    await _sync(api)
    replaced = PagedTMS(tms, 0, size=10)
    replaced.open = [replaced.ndr(f"R{i}") for i in range(30)]
    result = await _sync(api)
    assert (result["created"], result["missing"]) == (30, 0)
    replaced.pages.clear()
    assert (await _sync(api))["missing"] == 0 and len(replaced.pages) == 3


@pytest.mark.asyncio
async def test_closed_ndr_does_not_reopen_or_overwrite_a_shipment(api, db, tms) -> None:
    db["shipments"].docs += [shipment("A0", status="resolved"), shipment("A1", status="escalated")]
    remote = PagedTMS(tms, 2)
    remote.close(0), remote.close(0)
    await _sync(api)
    assert [s["status"] for s in db["shipments"].docs] == ["resolved", "escalated"]


@pytest.mark.asyncio
async def test_new_failure_reopens_resolved_shipment_only(api, db, tms) -> None:
    db["shipments"].docs += [shipment("A1", status="resolved"), shipment("A2", status="escalated")]
    tms.fetch_ndr_events.return_value = {
        "events": [{"ndr_id": "N1", "awb": "A1"}, {"ndr_id": "N2", "awb": "A2"}], "next_page": None
    }
    await api.post("/api/ops/sync-ndr?status=open")
    assert [s["status"] for s in db["shipments"].docs] == ["pending", "escalated"]


@pytest.mark.asyncio
async def test_sync_reports_tms_failure(api, tms) -> None:
    tms.fetch_ndr_events.side_effect = TMSTimeoutError("slow")
    assert (await api.post("/api/ops/sync-ndr")).status_code == 504


# --- Shipments ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_filters_and_pages(api, db) -> None:
    db["shipments"].docs += [
        shipment("DL001", days=0, preferred_language="hi"),
        shipment("DL002", days=1, status="resolved"),
        shipment("XX003", "B2", days=2, reason_code=None, metadata={"reason_code": "NEW"}),
    ]
    db["conversations"].docs.append(
        {"conversation_id": "C1", "awb": "DL001", "status": "open", "opted_out": True, "created_at": T0}
    )

    async def awbs(**params):
        return [item["awb"] for item in (await api.get("/api/shipments", params=params)).json()["items"]]

    assert await awbs() == ["XX003", "DL002", "DL001"]
    assert await awbs(awb="dl0") == ["DL002", "DL001"]
    assert await awbs(awb=".*") == []
    assert await awbs(brand="B2") == await awbs(brand="Brand B2") == await awbs(ndr_reason="NEW") == ["XX003"]
    assert await awbs(language="hi") == ["DL001"]
    assert await awbs(status="resolved") == ["DL002"]
    assert await awbs(date_from="2026-12-21", date_to="2026-12-21") == ["DL002"]
    assert await awbs(limit=1, skip=1) == ["DL002"]
    items = (await api.get("/api/shipments")).json()["items"]
    assert items[0]["conversation"] is None and items[2]["conversation"]["turn_status"] == "opted_out"


@pytest.mark.asyncio
async def test_needs_human_filter(api, db) -> None:
    db["shipments"].docs += [
        shipment("TAKEN", days=0), shipment("SILENT", days=1, status="escalated"), shipment("CHAT", "B2", days=2),
        shipment("FINE", days=3, status="resolved"), shipment("NEW", days=4),
    ]
    for awb, extra in (("TAKEN", {"human_takeover": True}), ("CHAT", {"status": "escalated"}), ("FINE", {})):
        db["conversations"].docs.append(
            {"conversation_id": f"C-{awb}", "awb": awb, "status": "open", "human_takeover": False, "created_at": T0} | extra
        )

    async def listed(headers=None, **params):
        body = (await api.get("/api/shipments", params=params, headers=headers)).json()
        return [item["awb"] for item in body["items"]], body["total"]

    assert await listed(needs_human=True) == (["CHAT", "SILENT", "TAKEN"], 3)
    assert await listed(needs_human=True, limit=1) == (["CHAT"], 3)
    assert await listed(needs_human=True, status="escalated") == (["SILENT"], 1)
    assert await listed(headers=B1, needs_human=True) == (["SILENT", "TAKEN"], 2)
    assert (await listed(needs_human=False))[1] == 5
    # The flag on each row follows the same rule as the filter.
    items = (await api.get("/api/shipments")).json()["items"]
    assert {item["awb"] for item in items if item["needs_human"]} == {"CHAT", "SILENT", "TAKEN"}


@pytest.mark.asyncio
async def test_day_filter_uses_ist(api, db) -> None:
    late = datetime(2026, 12, 20, 19, 0, tzinfo=timezone.utc)  # 00:30 IST on the 21st
    db["shipments"].docs.append(shipment("A1", created_at=late))
    assert (await api.get("/api/shipments?date_from=2026-12-21")).json()["total"] == 1
    assert (await api.get("/api/shipments?date_to=2026-12-20")).json()["total"] == 0


@pytest.mark.asyncio
async def test_shipment_detail(api, db) -> None:
    chat = Chat()
    chat.db = db
    db["conversations"].docs.append({"conversation_id": "C1", "awb": "A1", "status": "open", "created_at": T0})
    db["shipments"].docs.append(shipment("A1"))
    chat.tms.schedule_reattempt.side_effect = TMSTimeoutError("lost")
    chat.tms.get_shipment.return_value = {
        "reattempt": {"date": "2026-12-23", "slot": "evening"}, "phone": "9876543210"
    }
    await chat.confirm()

    body = (await api.get("/api/shipments/A1")).json()
    assert body["data"]["awb"] == "A1" and body["data"]["status"] == "resolved"
    # Compared as a set of roles: on Windows, messages this fast can share a timestamp.
    assert sorted(m["role"] for m in body["messages"]) == ["agent", "agent", "customer", "customer"]
    assert body["extracted"]["intent"] == "reschedule" and body["extracted"]["outcome"]["success"]
    assert [entry["stage"] for entry in body["timeline"]] == [
        "contacted", "extracted", "extracted", "op_attempted", "verified", "closed",
    ]
    operation = body["tms_operations"][0]
    assert (operation["status"], operation["reconciled"]) == ("SUCCEEDED", True)
    assert "9876543210" not in str(body)
    assert (await api.get("/api/shipments/NOPE")).status_code == 404


@pytest.mark.asyncio
async def test_unknown_operation_is_visible(api, db) -> None:
    db["shipments"].docs.append(shipment("A1"))
    db["tms_operations"].docs.append({"awb": "A1", "operation_type": "rto", "status": "UNKNOWN", "created_at": T0})
    operation = (await api.get("/api/shipments/A1")).json()["tms_operations"][0]
    assert (operation["operation_type"], operation["status"]) == ("rto", "UNKNOWN")


@pytest.mark.asyncio
async def test_takeover_and_release(api, db) -> None:
    db["shipments"].docs.append(shipment("A1"))
    chat = Chat()
    chat.db = db
    db["conversations"].docs.append(
        {"conversation_id": "C1", "awb": "A1", "status": "escalated", "human_takeover": False, "created_at": T0}
    )
    db["reminders"].docs.append({"_id": "C1:1", "status": "scheduled", "metadata": {}})

    paused = (await api.post("/api/shipments/A1/takeover", json={"active": True})).json()
    assert paused == {"awb": "A1", "human_takeover": True, "turn_status": "human_takeover"}
    assert db["reminders"].docs[0]["status"] == "cancelled"
    assert db["shipments"].docs[0]["status"] == "escalated"

    released = (await api.post("/api/shipments/A1/takeover", json={"active": False})).json()
    assert released["human_takeover"] is False and released["turn_status"] == "idle"
    assert db["conversations"].docs[0]["status"] == "open"
    assert (await chat.say("hello"))["messages"][-1]["role"] == "assistant"

    assert (await api.post("/api/shipments/NOPE/takeover", json={"active": True})).status_code == 404
    assert (await api.post("/api/shipments/A1/takeover", json={})).status_code == 422


@pytest.mark.asyncio
async def test_operator_reply(api, db) -> None:
    db["shipments"].docs += [shipment("A1"), shipment("A2")]
    db["conversations"].docs.append({"conversation_id": "C1", "awb": "A1", "status": "open", "created_at": T0})
    db["reminders"].docs.append({"_id": "C1:1", "status": "scheduled", "metadata": {}})

    response = await api.post("/api/shipments/A1/reply", json={"content": " Asha here "}, headers=B1)
    assert response.status_code == 201
    history = (await api.get("/api/chat/A1/history")).json()
    assert [(m["message_id"], m["role"], m["content"]) for m in history["messages"]] == [
        (response.json()["message_id"], "human_operator", "Asha here")
    ]
    assert history["turn_status"] == "human_takeover"  # replying pauses the agent
    assert db["reminders"].docs[0]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_operator_reply_is_refused(api, db) -> None:
    db["shipments"].docs += [shipment("A1"), shipment("A2")]
    db["conversations"].docs.append(
        {"conversation_id": "C1", "awb": "A1", "status": "opted_out", "opted_out": True, "created_at": T0}
    )

    async def status(awb, content="hi", headers=None):
        return (await api.post(f"/api/shipments/{awb}/reply", json={"content": content}, headers=headers)).status_code

    assert await status("A1") == 409  # opted out
    assert await status("A1", headers=B2) == 404  # another brand
    assert await status("A2") == 404  # no conversation yet
    assert await status("NOPE") == 404
    assert await status("A1", content="  ") == 422
    assert db["messages"].docs == []


# --- Metrics -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_metrics_from_records(api, db) -> None:
    db["shipments"].docs += [
        shipment("A1"), shipment("A2", preferred_language="ta"), shipment("A3", reason_code="WRONG_ADDRESS"),
        shipment("A4", "B2"),
    ]
    db["ndr_events"].docs += [{"awb": "A1", "brand_id": "B1", "reason_code": "CUSTOMER_UNAVAILABLE"}] * 2
    for n, status in ((1, "resolved"), (2, "resolved"), (3, "open")):
        db["conversations"].docs.append({"conversation_id": f"C{n}", "awb": f"A{n}", "status": status,
                                         "language": "hi" if n == 1 else None, "created_at": T0})
    db["conversations"].docs[2]["human_takeover"] = True

    def stage(awb, name, minutes, **metadata):
        db["shipment_timeline"].docs.append(
            {"awb": awb, "stage": name, "created_at": T0 + timedelta(minutes=minutes), "metadata": metadata}
        )

    stage("A1", "ndr_received", 0)
    stage("A1", "contacted", 5)
    stage("A1", "closed", 30, status="resolved")
    stage("A2", "contacted", 5)
    stage("A2", "closed", 60, status="resolved")  # no ndr_received: starts with the conversation
    stage("A3", "closed", 1, status="opted_out")
    for awb, action, minute, status in (
        ("A1", "reattempt", 10, "SUCCEEDED"), ("A2", "reattempt", 10, "SUCCEEDED"),
        ("A2", "rto", 20, "SUCCEEDED"), ("A3", "reattempt", 10, "UNKNOWN"),
    ):
        db["tms_operations"].docs.append({"awb": awb, "operation_type": action, "status": status,
                                          "completed_at": T0 + timedelta(minutes=minute)})
    db["agent_states"].docs.append(
        {"conversation_id": "C3", "state_snapshot": {"outcome": {"action": "reattempt", "success": False}}}
    )
    db["messages"].docs += [{"awb": "A1", "role": "assistant"}] * 3 + [{"awb": "A1", "role": "customer"}]
    db["reminders"].docs.append({"awb": "A2", "voice_status": "called"})

    body = (await api.get("/api/metrics", headers=B1)).json()
    assert {name: body[name] for name in body if not isinstance(body[name], list)} == {
        "total_ndrs": 3, "contacted_count": 2, "resolved_count": 2, "rescued_count": 1, "rescued_pct": 33.3,
        "avg_resolution_minutes": 45.0, "median_resolution_minutes": 45.0, "escalations": 1,
        "estimated_cost_inr": 4.5, "cost_per_rescue_inr": 4.5,
    }
    assert body["ndr_reasons"] == [
        {"name": "CUSTOMER_UNAVAILABLE", "value": 2}, {"name": "WRONG_ADDRESS", "value": 1},
    ]
    assert {o["name"]: o["value"] for o in body["outcomes"]} == {"reattempt": 1, "rto": 1, "unconfirmed": 1}
    assert {o["name"]: o["value"] for o in body["languages"]} == {"hi": 1, "ta": 1, "unknown": 1}
    assert (await api.get("/api/metrics")).json()["total_ndrs"] == 4


@pytest.mark.asyncio
async def test_metrics_without_data(api) -> None:
    body = (await api.get("/api/metrics")).json()
    assert body["total_ndrs"] == 0 and body["rescued_pct"] == 0 and body["avg_resolution_minutes"] is None
    assert body["median_resolution_minutes"] is None and body["cost_per_rescue_inr"] == 0


@pytest.mark.asyncio
async def test_median_time_and_cost_per_rescue(api, db) -> None:
    for awb, minutes in (("A1", 10), ("A2", 20), ("A3", 600), ("A4", None)):
        db["shipments"].docs.append(shipment(awb))
        db["conversations"].docs.append(
            {"conversation_id": awb, "awb": awb, "status": "resolved" if minutes else "open", "created_at": T0}
        )
        db["messages"].docs += [{"awb": awb, "role": "assistant"}] * 2
        if minutes:
            db["shipment_timeline"].docs.append({"awb": awb, "stage": "closed", "metadata": {"status": "resolved"},
                                                 "created_at": T0 + timedelta(minutes=minutes)})
    assert (await api.get("/api/metrics")).json()["cost_per_rescue_inr"] == 0  # cost, but nothing rescued
    for awb, action in (("A1", "reattempt"), ("A2", "prepaid"), ("A3", "rto")):
        db["tms_operations"].docs.append(
            {"awb": awb, "operation_type": action, "status": "SUCCEEDED", "completed_at": T0}
        )
    body = (await api.get("/api/metrics")).json()
    assert (body["median_resolution_minutes"], body["avg_resolution_minutes"]) == (20, 210)  # one slow case
    # All replies count, also those of customers who were not rescued.
    assert (body["estimated_cost_inr"], body["rescued_count"], body["cost_per_rescue_inr"]) == (4.0, 2, 2.0)


# --- Brand settings and health -----------------------------------------------


@pytest.mark.asyncio
async def test_brand_config_read_and_partial_update(api, db) -> None:
    db["shipments"].docs.append(shipment("A1"))
    before = (await api.get("/api/brands/B1/config")).json()
    assert len(before["languages"]) == 4 and "rto" in before["allowed_actions"]
    after = (await api.put("/api/brands/B1/config", headers=B1, json={"allowed_actions": ["reattempt"]})).json()
    assert after["allowed_actions"] == ["reattempt"] and after["tone"] == before["tone"]
    await api.put("/api/brands/B1/config", json={"tone": "playful", "languages": ["en", "ta"]})
    assert (await api.get("/api/brands/B1/config")).json() == {
        "brand_id": "B1", "name": before["name"], "tone": "playful",
        "allowed_actions": ["reattempt"], "languages": ["en", "ta"],
    }
    assert len(db["brands"].docs) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body", [{}, {"allowed_actions": ["refund"]}, {"languages": []}, {"tone": " "}, {"name": "x"}]
)
async def test_invalid_brand_config(api, db, body) -> None:
    db["shipments"].docs.append(shipment("A1"))
    assert (await api.put("/api/brands/B1/config", json=body)).status_code == 422


@pytest.mark.asyncio
async def test_unknown_or_foreign_tenant_brand_is_not_found(api, db) -> None:
    db["brands"].docs.append({"brand_id": "B1", "tenant_id": "T1"})
    assert (await api.get("/api/brands/NOPE/config")).status_code == 404
    assert (await api.get("/api/brands/B1/config", headers={"X-Tenant-Id": "T2"})).status_code == 404
    assert (await api.get("/api/brands/B1/config", headers={"X-Tenant-Id": "T1"})).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "key", "expected"),
    [("http://t", "k", "configured"), ("http://t", "", "not_configured"), ("", "k", "not_configured")],
)
async def test_health_reports_tms_configuration(api, url, key, expected) -> None:
    app.dependency_overrides[get_settings] = lambda: Settings(tms_base_url=url, tms_api_key=key, redis_url="")
    with patch("app.api.routes.health.mongo_manager.ping", AsyncMock(return_value={"connected": True})):
        integrations = (await api.get("/health")).json()["integrations"]
    assert integrations == {"tms_configured": expected == "configured", "tms_status": expected}


@pytest.mark.asyncio
async def test_operator_status_survives_customer_message(api, db) -> None:
    db["shipments"].docs.append(shipment("A1"))
    await api.post("/api/shipments/A1/takeover", json={"active": True})
    await accept_customer_message(db, "A1", "hello")
    assert turn_status(db["conversations"].docs[0]) == "human_takeover"


@pytest.mark.asyncio
async def test_needs_human_lists_a_booked_chat_with_a_new_phone_number(api, db) -> None:
    db["shipments"].docs += [shipment("BOOKED", status="resolved"), shipment("DONE", status="resolved")]
    db["conversations"].docs += [
        {"conversation_id": awb, "awb": awb, "status": "resolved", "needs_human": awb == "BOOKED", "created_at": T0}
        for awb in ("BOOKED", "DONE")
    ]
    page = (await api.get("/api/shipments", params={"needs_human": True})).json()
    assert [(item["awb"], item["needs_human"]) for item in page["items"]] == [("BOOKED", True)]


def _failed(ndr_id: str, **extra) -> dict:
    return {"ndr_id": ndr_id, "awb": "N1", "brand": "Acme", "reason_code": "CUSTOMER_UNAVAILABLE", **extra}


async def _seed_chat(db, **extra) -> None:
    now = datetime.now(timezone.utc) - timedelta(hours=1)
    db["conversations"].docs.append({"conversation_id": "conv-N1", "awb": "N1", "status": "resolved", "created_at": now, **extra})
    db["messages"].docs.append({"_id": "m1", "conversation_id": "conv-N1", "awb": "N1", "role": "customer", "content": "yes", "created_at": now})


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["resolved", "in_progress"])
async def test_second_failure_gets_an_empty_chat(db, status) -> None:
    await save_event(db, _failed("E1"))
    db["shipments"].docs[0]["status"] = status
    await _seed_chat(db, status="resolved" if status == "resolved" else "open", contact_change=True)
    for _ in range(2):  # saving it again changes nothing
        await save_event(db, _failed("E2"))
    old, new = db["conversations"].docs
    assert old["status"] == ("resolved" if status == "resolved" else "closed")
    assert new["status"] == "open" and new["ndr_event_id"] == "E2" and new["needs_human"]
    assert db["shipments"].docs[0]["status"] == "pending"
    assert (await get_history(db, "N1"))["messages"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("chat", [
    {"status": "opted_out", "opted_out": True}, {"status": "escalated", "human_takeover": True},
    {"status": "open", "turn_status": "processing"},
])
async def test_second_failure_leaves_stopped_and_busy_chats_alone(db, chat) -> None:
    await save_event(db, _failed("E1"))
    await _seed_chat(db, **chat)
    await save_event(db, _failed("E2"))
    assert len(db["conversations"].docs) == 1


@pytest.mark.asyncio
async def test_first_sync_of_a_chat_that_already_started_keeps_it(db) -> None:
    await _seed_chat(db, status="open")
    await save_event(db, _failed("E1"))
    assert len(db["conversations"].docs) == 1


@pytest.mark.asyncio
async def test_ndr_closed_in_the_tms_resolves_a_waiting_shipment(db) -> None:
    await save_event(db, _failed("E1"))
    await save_event(db, _failed("E1"), closed=True)
    assert db["shipments"].docs[0]["status"] == "resolved"
    await save_event(db, _failed("E2"))
    await save_event(db, _failed("E1"), closed=True)  # the older one stays in the closed list
    assert db["shipments"].docs[0]["status"] == "pending"


@pytest.mark.asyncio
async def test_list_with_chats_puts_the_latest_first(api, db) -> None:
    now = datetime.now(timezone.utc)
    for days, awb in enumerate(("C1", "C2", "C3", "C4")):
        db["shipments"].docs.append(shipment(awb, days=days))
    for hours, awb in ((1, "C1"), (3, "C4"), (2, "C2")):
        db["conversations"].docs.append({"conversation_id": awb, "awb": awb, "created_at": now, "updated_at": now - timedelta(hours=hours)})
    page = (await api.get("/api/shipments?has_chat=true&limit=2")).json()
    assert [item["awb"] for item in page["items"]] == ["C1", "C2"] and page["total"] == 3
    page = (await api.get("/api/shipments?has_chat=true&limit=2&skip=2")).json()
    assert [item["awb"] for item in page["items"]] == ["C4"]


@pytest.mark.asyncio
async def test_same_slot_after_a_second_failure_reaches_the_tms() -> None:
    chat = Chat()
    await chat.confirm(intent="reschedule", day_offset=1, slot="evening")
    assert len(chat.db["tms_operations"].docs) == 1
    chat.db["conversations"].docs[0]["ndr_event_id"] = "E2"
    await chat.confirm(intent="reschedule", day_offset=1, slot="evening")
    assert [op["status"] for op in chat.db["tms_operations"].docs] == ["SUCCEEDED"] * 2
    assert chat.tms.schedule_reattempt.await_count == 2
