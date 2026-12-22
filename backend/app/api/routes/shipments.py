"""Basic shipment read endpoints backed by MongoDB (no fabricated records)."""

from typing import Any, Dict, Optional

from fastapi import APIRouter, Query
from pymongo import DESCENDING
from pymongo.errors import PyMongoError

from app.core.exceptions import DatabaseUnavailableError, ResourceNotFoundError
from app.database.indexes import serialize_mongo_doc
from app.database.mongodb import Collections, mongo_manager

router = APIRouter(prefix="/shipments", tags=["Shipments"])


@router.get("", summary="List shipments with pagination and optional filters")
async def list_shipments(
    status: Optional[str] = Query(default=None, description="Filter by shipment status"),
    brand_id: Optional[str] = Query(default=None, description="Filter by brand ID"),
    awb: Optional[str] = Query(default=None, description="Filter by exact AWB"),
    limit: int = Query(default=20, ge=1, le=100, description="Page size"),
    skip: int = Query(default=0, ge=0, description="Number of records to skip"),
) -> Dict[str, Any]:
    """Return paginated shipments from MongoDB, or an empty result when none exist."""
    db = mongo_manager.database
    if db is None:
        return {
            "items": [],
            "total": 0,
            "limit": limit,
            "skip": skip,
            "database_connected": False,
        }

    query: Dict[str, Any] = {}
    if status:
        query["status"] = status
    if brand_id:
        query["brand_id"] = brand_id
    if awb:
        query["awb"] = awb

    try:
        collection = db[Collections.SHIPMENTS]
        total = await collection.count_documents(query)
        cursor = (
            collection.find(query)
            .sort("created_at", DESCENDING)
            .skip(skip)
            .limit(limit)
        )
        raw_items = await cursor.to_list(length=limit)
    except PyMongoError as exc:
        raise DatabaseUnavailableError(f"Failed to query shipments: {type(exc).__name__}") from exc

    return {
        "items": [serialize_mongo_doc(doc) for doc in raw_items],
        "total": total,
        "limit": limit,
        "skip": skip,
        "database_connected": True,
    }


@router.get("/{awb}", summary="Get shipment by AWB")
async def get_shipment(awb: str) -> Dict[str, Any]:
    """Return a single shipment matching `awb`, or 404 if not found."""
    db = mongo_manager.database
    if db is None:
        raise DatabaseUnavailableError("MongoDB is not initialized.")

    try:
        doc = await db[Collections.SHIPMENTS].find_one({"awb": awb})
    except PyMongoError as exc:
        raise DatabaseUnavailableError(f"Failed to fetch shipment: {type(exc).__name__}") from exc

    if doc is None:
        raise ResourceNotFoundError("Shipment", awb)

    return {"data": serialize_mongo_doc(doc)}
