"""Pydantic v2 request and response schemas for the Inventory Reservation Engine."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

# Reusable constrained string types that trim surrounding whitespace and reject blank strings.
SkuStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
TitleStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
ActorIdStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
ReasonStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


class ListingType(StrEnum):
    """Real estate listing category."""

    RENTAL = "RENTAL"
    RESALE = "RESALE"


class ReservationStatus(StrEnum):
    """Lifecycle states for a reservation hold."""

    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"


# ---------------------------------------------------------------------------
# Property Schemas
# ---------------------------------------------------------------------------


class PropertyCreate(BaseModel):
    """Payload for creating a new property listing and its initial stock."""
    model_config = ConfigDict(extra="forbid")
    sku: SkuStr
    title: TitleStr
    listing_type: ListingType
    unit_price: Decimal = Field(..., ge=Decimal("0"), max_digits=14, decimal_places=2)
    total_quantity: int = Field(..., gt=0)
    is_active: bool = True


class PropertyResponse(BaseModel):
    """Serialized representation of a property listing and its inventory buckets."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    sku: str
    title: str
    listing_type: ListingType
    unit_price: Decimal
    total_quantity: int
    available_quantity: int
    reserved_quantity: int
    committed_quantity: int
    is_active: bool
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None = None
    deleted_by: str | None = None
    retention_until: datetime


# ---------------------------------------------------------------------------
# Reservation & Reservation Item Schemas
# ---------------------------------------------------------------------------


class ReservationItemCreate(BaseModel):
    """Line item specifying a property and positive unit quantity to reserve."""
    model_config = ConfigDict(extra="forbid")
    property_id: UUID
    quantity: int = Field(..., gt=0)


class ReservationItemResponse(BaseModel):
    """Serialized line item belonging to a reservation."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    property_id: UUID
    quantity: int
    unit_price_snapshot: Decimal
    created_at: datetime


class ReservationCreate(BaseModel):
    """Payload for creating a new reservation hold across one or more properties."""
    model_config = ConfigDict(extra="forbid")
    customer_id: ActorIdStr
    items: list[ReservationItemCreate] = Field(..., min_length=1)
    ttl_seconds: int | None = Field(default=None, gt=0)

    @field_validator("items")
    @classmethod
    def validate_unique_properties(
        cls,
        items: list[ReservationItemCreate],
    ) -> list[ReservationItemCreate]:
        """Reject duplicate property_id entries within a single reservation request."""
        seen_ids: set[UUID] = set()
        for item in items:
            if item.property_id in seen_ids:
                raise ValueError(
                    f"Duplicate property_id '{item.property_id}' in reservation items."
                )
            seen_ids.add(item.property_id)
        return items


class ReservationResponse(BaseModel):
    """Serialized representation of a reservation and its reserved items."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    customer_id: str
    idempotency_key: str | None = None
    status: ReservationStatus
    expires_at: datetime
    confirmed_at: datetime | None = None
    cancelled_at: datetime | None = None
    expired_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None = None
    deleted_by: str | None = None
    retention_until: datetime
    items: list[ReservationItemResponse]


# ---------------------------------------------------------------------------
# Reservation Action Schemas (Confirm / Cancel)
# ---------------------------------------------------------------------------


class ReservationConfirmRequest(BaseModel):
    """Optional metadata supplied when confirming a pending reservation."""
    model_config = ConfigDict(extra="forbid")
    actor_id: ActorIdStr | None = None
    note: ReasonStr | None = None


class ReservationCancelRequest(BaseModel):
    """Payload for cancelling a pending or confirmed reservation."""
    model_config = ConfigDict(extra="forbid")
    reason: ReasonStr | None = None
    actor_id: ActorIdStr | None = None

