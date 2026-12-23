"""Shared FastAPI dependencies."""

from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, Header, Query
from pymongo.asynchronous.database import AsyncDatabase

from app.core.exceptions import AppError, DatabaseUnavailableError, ResourceNotFoundError
from app.database.mongodb import mongo_manager


def forbidden(message: str) -> AppError:
    return AppError(message, status_code=403, error_code="forbidden")


@dataclass(frozen=True)
class TenantScope:
    """The brand and/or tenant a request is limited to. Empty means unrestricted.

    The caller states its own scope, so this filters data but does not authenticate anyone.
    """

    brand_id: str | None = None
    tenant_id: str | None = None

    @property
    def query(self) -> dict[str, str]:
        """MongoDB filter for documents that carry brand_id and tenant_id."""
        fields = {"brand_id": self.brand_id, "tenant_id": self.tenant_id}
        return {name: value for name, value in fields.items() if value}

    def includes(self, document: dict[str, Any] | None) -> bool:
        """Return True when there is no scope or the document belongs to it."""
        return all((document or {}).get(name) == value for name, value in self.query.items())


def get_tenant_scope(
    brand_header: Annotated[str | None, Header(alias="X-Brand-Id")] = None,
    tenant_header: Annotated[str | None, Header(alias="X-Tenant-Id")] = None,
    brand_query: Annotated[str | None, Query(alias="brand_id", description="Same as X-Brand-Id")] = None,
    tenant_query: Annotated[str | None, Query(alias="tenant_id", description="Same as X-Tenant-Id")] = None,
) -> TenantScope:
    for header, query in ((brand_header, brand_query), (tenant_header, tenant_query)):
        if header and query and header != query:
            raise forbidden("The requested brand or tenant does not match your scope.")
    return TenantScope(brand_header or brand_query or None, tenant_header or tenant_query or None)


def get_db() -> AsyncDatabase:
    if mongo_manager.database is None:
        raise DatabaseUnavailableError("MongoDB is not initialized.")
    return mongo_manager.database


Scope = Annotated[TenantScope, Depends(get_tenant_scope)]
Database = Annotated[AsyncDatabase, Depends(get_db)]


async def get_scoped_shipment(database: AsyncDatabase, awb: str, scope: TenantScope) -> dict[str, Any]:
    """Return the shipment, or 404 when it is missing or belongs to another brand."""
    shipment = await database["shipments"].find_one({"awb": awb})
    if shipment is None or not scope.includes(shipment):
        raise ResourceNotFoundError("Shipment", awb)
    return shipment
