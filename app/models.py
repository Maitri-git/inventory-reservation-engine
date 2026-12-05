"""SQLAlchemy 2.0 ORM models for the Inventory Reservation Engine.

Defines the four core database tables from design.md:
- Property (`properties`): sellable/rentable listings and live inventory buckets.
- Reservation (`reservations`): customer holds and lifecycle state.
- ReservationItem (`reservation_items`): per-property line items in a reservation.
- AuditLog (`audit_logs`): permanently append-only compliance history.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc)


def seven_years_from_now(base: datetime | None = None) -> datetime:
    """Return a UTC timestamp seven calendar years from `base` (handles leap days)."""
    anchor = base if base is not None else utc_now()
    if anchor.tzinfo is None:
        anchor = anchor.replace(tzinfo=timezone.utc)
    else:
        anchor = anchor.astimezone(timezone.utc)

    try:
        return anchor.replace(year=anchor.year + 7)
    except ValueError:
        # Handle Feb 29 -> Feb 28 seven years later.
        return anchor.replace(year=anchor.year + 7, day=28)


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


class AuditEntityType(StrEnum):
    """Entity types tracked in the audit log."""

    PROPERTY = "PROPERTY"
    RESERVATION = "RESERVATION"


class AuditAction(StrEnum):
    """Audited lifecycle and retention actions."""

    CREATED = "CREATED"
    UPDATED = "UPDATED"
    CONFIRMED = "CONFIRMED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"
    SOFT_DELETED = "SOFT_DELETED"
    RESTORED = "RESTORED"


class ActorType(StrEnum):
    """Source category for an audited action."""

    USER = "USER"
    ADMIN = "ADMIN"
    SYSTEM = "SYSTEM"


class Base(DeclarativeBase):
    """Shared declarative base for all ORM models."""


class Property(Base):
    """Sellable or rentable real estate listing with atomic inventory counters."""

    __tablename__ = "properties"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    sku: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    listing_type: Mapped[ListingType] = mapped_column(
        Enum(
            ListingType,
            native_enum=False,
            length=16,
            create_constraint=True,
            name="ck_properties_listing_type",
        ),
        nullable=False,
    )
    unit_price: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)

    # Inventory buckets constrained by: available + reserved + committed = total.
    total_quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    available_quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    reserved_quantity: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    committed_quantity: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )

    # Audit, soft-deletion, and 7-year retention metadata.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
        server_default=func.now(),
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    deleted_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    retention_until: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=seven_years_from_now,
        server_default=text("NOW() + INTERVAL '7 years'"),
    )

    reservation_items: Mapped[list[ReservationItem]] = relationship(
        back_populates="property",
        passive_deletes=True,
    )

    __table_args__ = (
        CheckConstraint("unit_price >= 0", name="ck_properties_unit_price_non_negative"),
        CheckConstraint("total_quantity >= 0", name="ck_properties_total_quantity_non_negative"),
        CheckConstraint(
            "available_quantity >= 0",
            name="ck_properties_available_quantity_non_negative",
        ),
        CheckConstraint(
            "reserved_quantity >= 0",
            name="ck_properties_reserved_quantity_non_negative",
        ),
        CheckConstraint(
            "committed_quantity >= 0",
            name="ck_properties_committed_quantity_non_negative",
        ),
        CheckConstraint(
            "available_quantity + reserved_quantity + committed_quantity = total_quantity",
            name="ck_properties_inventory_balance",
        ),
    )


class Reservation(Base):
    """Customer hold or confirmed booking across one or more properties."""

    __tablename__ = "reservations"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    customer_id: Mapped[str] = mapped_column(String(128), nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(
        String(128),
        unique=True,
        nullable=True,
    )
    request_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[ReservationStatus] = mapped_column(
        Enum(
            ReservationStatus,
            native_enum=False,
            length=16,
            create_constraint=True,
            name="ck_reservations_status",
        ),
        nullable=False,
        default=ReservationStatus.PENDING,
        server_default=text("'PENDING'"),
    )

    # Lifecycle timestamps.
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    cancelled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    expired_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    legal_closed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    # Audit, soft-deletion, and 7-year retention metadata.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
        server_default=func.now(),
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    deleted_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    retention_until: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=seven_years_from_now,
        server_default=text("NOW() + INTERVAL '7 years'"),
    )

    items: Mapped[list[ReservationItem]] = relationship(
        back_populates="reservation",
        passive_deletes=True,
    )

    __table_args__ = (
        Index(
            "idx_reservations_pending_expires",
            "expires_at",
            postgresql_where=text("status = 'PENDING' AND deleted_at IS NULL"),
        ),
        Index(
            "idx_reservations_customer_active",
            "customer_id",
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )


class ReservationItem(Base):
    """Line item linking a reservation to a specific property and reserved quantity."""

    __tablename__ = "reservation_items"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    reservation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("reservations.id", ondelete="RESTRICT"),
        nullable=False,
    )
    property_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("properties.id", ondelete="RESTRICT"),
        nullable=False,
    )
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    unit_price_snapshot: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.now(),
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    retention_until: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=seven_years_from_now,
        server_default=text("NOW() + INTERVAL '7 years'"),
    )

    reservation: Mapped[Reservation] = relationship(back_populates="items")
    property: Mapped[Property] = relationship(back_populates="reservation_items")

    __table_args__ = (
        UniqueConstraint(
            "reservation_id",
            "property_id",
            name="uq_reservation_items_reservation_property",
        ),
        CheckConstraint("quantity > 0", name="ck_reservation_items_quantity_positive"),
        CheckConstraint(
            "unit_price_snapshot >= 0",
            name="ck_reservation_items_unit_price_non_negative",
        ),
        Index("idx_reservation_items_property_id", "property_id"),
    )


class AuditLog(Base):
    """Permanently append-only compliance record of all domain mutations."""

    __tablename__ = "audit_logs"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    entity_type: Mapped[AuditEntityType] = mapped_column(
        Enum(
            AuditEntityType,
            native_enum=False,
            length=32,
            create_constraint=True,
            name="ck_audit_logs_entity_type",
        ),
        nullable=False,
    )
    entity_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    action: Mapped[AuditAction] = mapped_column(
        Enum(
            AuditAction,
            native_enum=False,
            length=48,
            create_constraint=True,
            name="ck_audit_logs_action",
        ),
        nullable=False,
    )
    actor_type: Mapped[ActorType] = mapped_column(
        Enum(
            ActorType,
            native_enum=False,
            length=16,
            create_constraint=True,
            name="ck_audit_logs_actor_type",
        ),
        nullable=False,
    )
    actor_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    previous_state: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    new_state: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.now(),
    )
    retention_until: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=seven_years_from_now,
        server_default=text("NOW() + INTERVAL '7 years'"),
    )

    __table_args__ = (
        Index("idx_audit_entity", "entity_type", "entity_id", "created_at"),
    )

