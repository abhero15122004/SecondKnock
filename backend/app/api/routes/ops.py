"""Operations desk: NDR sync, metrics and brand settings."""

from datetime import datetime, timezone
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from pymongo.errors import PyMongoError

from app.agent.schemas import ActionType, BrandConfig, Language
from app.api.dependencies import Database, Scope, TenantScope, forbidden
from app.api.routes.chat import get_tms_client
from app.core.config import Settings, get_settings
from app.core.exceptions import DatabaseUnavailableError, ResourceNotFoundError
from app.integrations.tms.client import TMSClient
from app.services.chat import load_brand_config
from app.services.operations import compute_metrics, sync_all_ndrs, sync_ndr_events

router = APIRouter(tags=["Operations"])


class BrandConfigUpdate(BaseModel):
    """Only the fields sent are changed."""

    model_config = ConfigDict(extra="forbid")

    tone: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)] | None = None
    allowed_actions: list[ActionType] | None = None
    languages: list[Language] | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _has_changes(self) -> "BrandConfigUpdate":
        if not self.changes():
            raise ValueError("Send at least one of tone, allowed_actions or languages.")
        return self

    def changes(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_none=True)


@router.post("/ops/sync-ndr", summary="Import NDR events from the TMS")
async def sync_ndr(
    scope: Scope,
    database: Database,
    tms_client: Annotated[TMSClient, Depends(get_tms_client)],
    status: Literal["open", "closed"] | None = None,
    page: Annotated[int | None, Query(ge=1)] = None,
    per_page: Annotated[int, Query(ge=1, le=100)] = 50,
    max_pages: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> dict[str, Any]:
    """Import what is new, open and closed. `tms_open` and `tms_closed` are the TMS counts.

    With a brand or tenant scope, or with `status`, `page` or `max_pages`, it reads the pages of one
    status from `page` on instead. If `next_page` is not null, call again with `page` set to it.
    """
    try:
        if not scope.query and status is page is max_pages is None:
            return await sync_all_ndrs(database, tms_client)
        return await sync_ndr_events(
            database, tms_client, scope=scope.query,
            status=status or "open", page=page or 1, per_page=per_page, max_pages=max_pages,
        )
    except PyMongoError as exc:
        raise DatabaseUnavailableError(f"Failed to save NDR events: {type(exc).__name__}") from exc


@router.get("/metrics", summary="Dashboard metrics")
async def metrics(
    scope: Scope, database: Database, settings: Annotated[Settings, Depends(get_settings)]
) -> dict[str, Any]:
    try:
        return await compute_metrics(database, settings, scope.query)
    except PyMongoError as exc:
        raise DatabaseUnavailableError(f"Failed to compute metrics: {type(exc).__name__}") from exc


async def _check_brand(database: Database, brand_id: str, scope: TenantScope) -> None:
    """403 for another brand; 404 for an unknown brand or one of another tenant."""
    if scope.brand_id and scope.brand_id != brand_id:
        raise forbidden("This brand is outside your scope.")
    owner = {"brand_id": brand_id}
    known = await database["brands"].find_one(owner) or await database["shipments"].find_one(owner)
    if not known or (scope.tenant_id and known.get("tenant_id") != scope.tenant_id):
        raise ResourceNotFoundError("Brand", brand_id)


@router.get("/brands/{brand_id}/config", summary="Get a brand's agent settings")
async def read_brand_config(brand_id: str, scope: Scope, database: Database) -> BrandConfig:
    """Return the settings in use. Fields the brand has not set show their defaults."""
    try:
        await _check_brand(database, brand_id, scope)
        return await load_brand_config(database, brand_id)
    except PyMongoError as exc:
        raise DatabaseUnavailableError(f"Failed to fetch brand: {type(exc).__name__}") from exc


@router.put("/brands/{brand_id}/config", summary="Update a brand's agent settings")
async def update_brand_config(
    brand_id: str, update: BrandConfigUpdate, scope: Scope, database: Database
) -> BrandConfig:
    now = datetime.now(timezone.utc)
    defaults: dict[str, Any] = {"active": True, "created_at": now}
    if scope.tenant_id:
        defaults["tenant_id"] = scope.tenant_id
    try:
        await _check_brand(database, brand_id, scope)
        await database["brands"].update_one(
            {"brand_id": brand_id},
            {"$set": {**update.changes(), "updated_at": now}, "$setOnInsert": defaults},
            upsert=True,
        )
        return await load_brand_config(database, brand_id)
    except PyMongoError as exc:
        raise DatabaseUnavailableError(f"Failed to update brand: {type(exc).__name__}") from exc
