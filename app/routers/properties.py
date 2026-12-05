"""FastAPI router for property listing CRUD, soft deletion, and restoration."""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import get_db
from app.exceptions import (
    InsufficientInventoryError,
    InventoryEngineError,
    PropertyNotFoundError,
    ReservationConflictError,
    RetentionPolicyError,
)
from app.schemas import ListingType, PropertyCreate, PropertyResponse
from app.services import property_service

router = APIRouter(prefix="/properties", tags=["Properties"])

TitleStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
ActorIdStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
ReasonStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


class PropertyUpdateRequest(BaseModel):
    """Partial update payload for an existing property listing."""

    model_config = ConfigDict(extra="forbid")

    title: TitleStr | None = None
    listing_type: ListingType | None = None
    unit_price: Decimal | None = Field(
        default=None,
        ge=Decimal("0"),
        max_digits=14,
        decimal_places=2,
    )
    total_quantity: int | None = Field(default=None, ge=0)
    is_active: bool | None = None
    actor_id: ActorIdStr | None = None
    reason: ReasonStr | None = None


class PropertyActionRequest(BaseModel):
    """Optional actor and reason metadata for soft-delete or restore requests."""

    model_config = ConfigDict(extra="forbid")

    actor_id: ActorIdStr | None = None
    reason: ReasonStr | None = None


def _raise_http_error(exc: Exception) -> HTTPException:
    """Translate domain and database exceptions into safe HTTPException responses."""
    if isinstance(exc, PropertyNotFoundError):
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": exc.error_code, "message": exc.message},
        )
    if isinstance(
        exc,
        (InsufficientInventoryError, ReservationConflictError, RetentionPolicyError),
    ):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.error_code, "message": exc.message},
        )
    if isinstance(exc, InventoryEngineError):
        return HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": exc.error_code, "message": exc.message},
        )
    if isinstance(exc, ValueError):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "VALIDATION_ERROR", "message": str(exc)},
        )
    if isinstance(exc, SQLAlchemyError):
        orig = getattr(exc, "orig", None)
        sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
        if sqlstate == "55P03":
            return HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": "LOCK_TIMEOUT",
                    "message": "Property is temporarily busy. Please retry.",
                },
            )
        return HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "code": "DATABASE_ERROR",
                "message": "An internal database error occurred.",
            },
        )
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail={"code": "INTERNAL_ERROR", "message": "An unexpected error occurred."},
    )


@router.post(
    "/",
    response_model=PropertyResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new property listing",
)
def create_property_endpoint(
    payload: PropertyCreate,
    db: Session = Depends(get_db),
    x_actor_id: str | None = Header(default=None, alias="X-Actor-Id"),
) -> PropertyResponse:
    """Create a property listing with initialized inventory counters."""
    try:
        prop = property_service.create_property(db, payload, actor_id=x_actor_id)
        return PropertyResponse.model_validate(prop)
    except (InventoryEngineError, ValueError, SQLAlchemyError) as exc:
        raise _raise_http_error(exc) from exc


@router.get(
    "/",
    response_model=list[PropertyResponse],
    status_code=status.HTTP_200_OK,
    summary="List properties",
)
def list_properties_endpoint(
    listing_type: ListingType | None = None,
    is_active: bool | None = None,
    include_deleted: bool = False,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
) -> list[PropertyResponse]:
    """List properties with optional filters and pagination."""
    try:
        props = property_service.list_properties(
            db,
            listing_type=listing_type,
            is_active=is_active,
            include_deleted=include_deleted,
            limit=limit,
            offset=offset,
        )
        return [PropertyResponse.model_validate(prop) for prop in props]
    except (InventoryEngineError, ValueError, SQLAlchemyError) as exc:
        raise _raise_http_error(exc) from exc


@router.get(
    "/{property_id}",
    response_model=PropertyResponse,
    status_code=status.HTTP_200_OK,
    summary="Get property by ID",
)
def get_property_endpoint(
    property_id: UUID,
    include_deleted: bool = False,
    db: Session = Depends(get_db),
) -> PropertyResponse:
    """Retrieve a single property listing by UUID."""
    try:
        prop = property_service.get_property_by_id(
            db,
            property_id,
            include_deleted=include_deleted,
        )
        return PropertyResponse.model_validate(prop)
    except (InventoryEngineError, ValueError, SQLAlchemyError) as exc:
        raise _raise_http_error(exc) from exc


@router.patch(
    "/{property_id}",
    response_model=PropertyResponse,
    status_code=status.HTTP_200_OK,
    summary="Update a property listing",
)
def update_property_endpoint(
    property_id: UUID,
    payload: PropertyUpdateRequest,
    db: Session = Depends(get_db),
    x_actor_id: str | None = Header(default=None, alias="X-Actor-Id"),
) -> PropertyResponse:
    """Update mutable property fields and safely rebalance inventory."""
    actor = payload.actor_id or x_actor_id
    try:
        prop = property_service.update_property(
            db,
            property_id,
            title=payload.title,
            listing_type=payload.listing_type,
            unit_price=payload.unit_price,
            total_quantity=payload.total_quantity,
            is_active=payload.is_active,
            actor_id=actor,
            reason=payload.reason,
        )
        return PropertyResponse.model_validate(prop)
    except (InventoryEngineError, ValueError, SQLAlchemyError) as exc:
        raise _raise_http_error(exc) from exc


@router.delete(
    "/{property_id}",
    response_model=PropertyResponse,
    status_code=status.HTTP_200_OK,
    summary="Soft-delete a property listing",
)
def soft_delete_property_endpoint(
    property_id: UUID,
    payload: PropertyActionRequest | None = None,
    db: Session = Depends(get_db),
    x_actor_id: str | None = Header(default=None, alias="X-Actor-Id"),
) -> PropertyResponse:
    """Soft-delete a property while preserving 7-year retention rules."""
    deleted_by = (payload.actor_id if payload else None) or x_actor_id
    reason = payload.reason if payload else None
    try:
        prop = property_service.soft_delete_property(
            db,
            property_id,
            deleted_by=deleted_by,
            reason=reason,
        )
        return PropertyResponse.model_validate(prop)
    except (InventoryEngineError, ValueError, SQLAlchemyError) as exc:
        raise _raise_http_error(exc) from exc


@router.post(
    "/{property_id}/restore",
    response_model=PropertyResponse,
    status_code=status.HTTP_200_OK,
    summary="Restore a soft-deleted property listing",
)
def restore_property_endpoint(
    property_id: UUID,
    payload: PropertyActionRequest | None = None,
    db: Session = Depends(get_db),
    x_actor_id: str | None = Header(default=None, alias="X-Actor-Id"),
) -> PropertyResponse:
    """Restore a previously soft-deleted property listing."""
    actor_id = (payload.actor_id if payload else None) or x_actor_id
    reason = payload.reason if payload else None
    try:
        prop = property_service.restore_property(
            db,
            property_id,
            actor_id=actor_id,
            reason=reason,
        )
        return PropertyResponse.model_validate(prop)
    except (InventoryEngineError, ValueError, SQLAlchemyError) as exc:
        raise _raise_http_error(exc) from exc

