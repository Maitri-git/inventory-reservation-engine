"""Service layer for property inventory management, soft deletion, and restoration."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.exceptions import (
    InsufficientInventoryError,
    PropertyNotFoundError,
    ReservationConflictError,
    RetentionPolicyError,
)
from app.models import (
    ActorType,
    AuditAction,
    AuditEntityType,
    AuditLog,
    ListingType as ModelListingType,
    Property,
    seven_years_from_now,
    utc_now,
)
from app.schemas import ListingType as SchemaListingType, PropertyCreate


@contextmanager
def _write_transaction(db: Session) -> Iterator[None]:
    """Begin and commit/roll back an independent transaction for write operations.

    Raises RuntimeError if the caller already has an open transaction on `db`,
    preventing writes from being silently left uncommitted in an outer block.
    """
    if db.in_transaction():
        raise RuntimeError(
            "Database session already has an active transaction. "
            "Commit or roll back before calling a write service operation."
        )
    with db.begin():
        yield


@contextmanager
def _read_transaction(db: Session) -> Iterator[None]:
    """Run read queries in a short transaction if none is active."""
    if db.in_transaction():
        yield
    else:
        with db.begin():
            yield


def _is_duplicate_sku_error(exc: IntegrityError) -> bool:
    """Return True only when IntegrityError is a PostgreSQL unique violation on sku."""
    orig = exc.orig
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    if sqlstate != "23505":
        return False

    diag = getattr(orig, "diag", None)
    constraint_name = (getattr(diag, "constraint_name", None) or "").lower()
    detail = str(orig).lower()
    return (
        constraint_name == "properties_sku_key"
        or "sku" in constraint_name
        or "properties_sku_key" in detail
        or "key (sku)=" in detail
    )


def _property_snapshot(prop: Property) -> dict[str, Any]:
    """Serialize key Property fields into a JSONB-safe audit snapshot."""
    listing_val = (
        prop.listing_type.value
        if hasattr(prop.listing_type, "value")
        else str(prop.listing_type)
    )
    return {
        "id": str(prop.id),
        "sku": prop.sku,
        "title": prop.title,
        "listing_type": listing_val,
        "unit_price": str(prop.unit_price),
        "total_quantity": prop.total_quantity,
        "available_quantity": prop.available_quantity,
        "reserved_quantity": prop.reserved_quantity,
        "committed_quantity": prop.committed_quantity,
        "is_active": prop.is_active,
        "deleted_at": prop.deleted_at.isoformat() if prop.deleted_at else None,
        "deleted_by": prop.deleted_by,
        "retention_until": prop.retention_until.isoformat() if prop.retention_until else None,
    }


def _assert_inventory_invariant(prop: Property) -> None:
    """Verify the inventory balance invariant before persisting changes."""
    if (
        prop.available_quantity < 0
        or prop.reserved_quantity < 0
        or prop.committed_quantity < 0
        or prop.total_quantity < 0
        or (prop.available_quantity + prop.reserved_quantity + prop.committed_quantity)
        != prop.total_quantity
    ):
        raise InsufficientInventoryError(
            "Inventory balance invariant violated for property.",
            details={
                "property_id": str(prop.id),
                "total_quantity": prop.total_quantity,
                "available_quantity": prop.available_quantity,
                "reserved_quantity": prop.reserved_quantity,
                "committed_quantity": prop.committed_quantity,
            },
        )


def create_property(
    db: Session,
    payload: PropertyCreate,
    *,
    actor_id: str | None = None,
    actor_type: ActorType = ActorType.ADMIN,
) -> Property:
    """Create a new property listing with initialized inventory counters."""
    if payload.total_quantity <= 0:
        raise ValueError("total_quantity must be greater than 0.")
    if payload.unit_price < Decimal("0"):
        raise ValueError("unit_price must be non-negative.")

    actor = actor_id.strip() if actor_id and actor_id.strip() else None

    try:
        with _write_transaction(db):
            existing = db.scalar(select(Property.id).where(Property.sku == payload.sku))
            if existing is not None:
                raise ReservationConflictError(
                    f"Property with SKU '{payload.sku}' already exists."
                )

            now = utc_now()
            prop = Property(
                sku=payload.sku,
                title=payload.title,
                listing_type=ModelListingType(payload.listing_type.value),
                unit_price=payload.unit_price,
                total_quantity=payload.total_quantity,
                available_quantity=payload.total_quantity,
                reserved_quantity=0,
                committed_quantity=0,
                is_active=payload.is_active,
                created_at=now,
                updated_at=now,
                retention_until=seven_years_from_now(now),
            )
            _assert_inventory_invariant(prop)

            db.add(prop)
            db.flush()

            db.add(
                AuditLog(
                    entity_type=AuditEntityType.PROPERTY,
                    entity_id=prop.id,
                    action=AuditAction.CREATED,
                    actor_type=actor_type,
                    actor_id=actor,
                    previous_state=None,
                    new_state=_property_snapshot(prop),
                    created_at=now,
                    retention_until=prop.retention_until,
                )
            )
    except IntegrityError as exc:
        if _is_duplicate_sku_error(exc):
            raise ReservationConflictError(
                f"Property with SKU '{payload.sku}' already exists."
            ) from exc
        raise

    return prop


def get_property_by_id(
    db: Session,
    property_id: UUID,
    *,
    include_deleted: bool = False,
) -> Property:
    """Fetch a single property by UUID, excluding soft-deleted rows by default."""
    with _read_transaction(db):
        stmt = select(Property).where(Property.id == property_id)
        if not include_deleted:
            stmt = stmt.where(Property.deleted_at.is_(None))
        prop = db.scalar(stmt)

    if prop is None:
        raise PropertyNotFoundError(f"Property '{property_id}' not found.")
    return prop


def list_properties(
    db: Session,
    *,
    listing_type: SchemaListingType | ModelListingType | None = None,
    is_active: bool | None = None,
    include_deleted: bool = False,
    limit: int = 100,
    offset: int = 0,
) -> list[Property]:
    """List properties with optional filters, excluding soft-deleted rows by default."""
    if limit < 1:
        raise ValueError("limit must be at least 1.")
    if offset < 0:
        raise ValueError("offset must be non-negative.")

    with _read_transaction(db):
        stmt = select(Property)
        if not include_deleted:
            stmt = stmt.where(Property.deleted_at.is_(None))
        if listing_type is not None:
            stmt = stmt.where(Property.listing_type == ModelListingType(listing_type.value))
        if is_active is not None:
            stmt = stmt.where(Property.is_active.is_(is_active))

        stmt = stmt.order_by(Property.created_at.desc(), Property.id.asc()).limit(limit).offset(offset)
        return list(db.scalars(stmt).all())


def update_property(
    db: Session,
    property_id: UUID,
    *,
    title: str | None = None,
    listing_type: SchemaListingType | ModelListingType | None = None,
    unit_price: Decimal | None = None,
    total_quantity: int | None = None,
    is_active: bool | None = None,
    actor_id: str | None = None,
    actor_type: ActorType = ActorType.ADMIN,
    reason: str | None = None,
) -> Property:
    """Update mutable property fields and rebalance inventory safely under row lock."""
    actor = actor_id.strip() if actor_id and actor_id.strip() else "system"

    with _write_transaction(db):
        prop = db.scalar(
            select(Property)
            .where(Property.id == property_id, Property.deleted_at.is_(None))
            .with_for_update()
        )
        if prop is None:
            raise PropertyNotFoundError(f"Property '{property_id}' not found.")

        previous_state = _property_snapshot(prop)

        if title is not None:
            cleaned_title = title.strip()
            if not cleaned_title:
                raise ValueError("Property title must not be empty.")
            prop.title = cleaned_title

        if listing_type is not None:
            prop.listing_type = ModelListingType(listing_type.value)

        if unit_price is not None:
            if unit_price < Decimal("0"):
                raise ValueError("unit_price must be non-negative.")
            prop.unit_price = unit_price

        if total_quantity is not None:
            if total_quantity < 0:
                raise ValueError("total_quantity must be non-negative.")
            allocated = prop.reserved_quantity + prop.committed_quantity
            if total_quantity < allocated:
                raise InsufficientInventoryError(
                    f"Cannot reduce total_quantity to {total_quantity}; "
                    f"{allocated} unit(s) are currently reserved or committed.",
                    details={
                        "property_id": str(prop.id),
                        "requested_total": total_quantity,
                        "allocated": allocated,
                    },
                )
            prop.total_quantity = total_quantity
            prop.available_quantity = total_quantity - allocated

        if is_active is not None:
            prop.is_active = is_active

        _assert_inventory_invariant(prop)
        now = utc_now()
        prop.updated_at = now
        db.flush()

        db.add(
            AuditLog(
                entity_type=AuditEntityType.PROPERTY,
                entity_id=prop.id,
                action=AuditAction.UPDATED,
                actor_type=actor_type,
                actor_id=actor,
                previous_state=previous_state,
                new_state=_property_snapshot(prop),
                reason=reason.strip() if reason and reason.strip() else None,
                created_at=now,
                retention_until=prop.retention_until,
            )
        )

    return prop


def soft_delete_property(
    db: Session,
    property_id: UUID,
    *,
    deleted_by: str | None = None,
    reason: str | None = None,
    actor_type: ActorType = ActorType.ADMIN,
) -> Property:
    """Soft-delete a property if no units are currently reserved or committed."""
    actor = deleted_by.strip() if deleted_by and deleted_by.strip() else "system"

    with _write_transaction(db):
        prop = db.scalar(
            select(Property)
            .where(Property.id == property_id, Property.deleted_at.is_(None))
            .with_for_update()
        )
        if prop is None:
            raise PropertyNotFoundError(f"Property '{property_id}' not found.")

        if prop.reserved_quantity > 0 or prop.committed_quantity > 0:
            raise RetentionPolicyError(
                "Cannot soft-delete property while units are reserved or committed.",
                details={
                    "property_id": str(prop.id),
                    "reserved_quantity": prop.reserved_quantity,
                    "committed_quantity": prop.committed_quantity,
                },
            )

        previous_state = _property_snapshot(prop)
        now = utc_now()
        min_retention = seven_years_from_now(now)

        prop.deleted_at = now
        prop.deleted_by = actor
        prop.updated_at = now
        prop.retention_until = (
            max(prop.retention_until, min_retention) if prop.retention_until else min_retention
        )

        db.flush()
        db.add(
            AuditLog(
                entity_type=AuditEntityType.PROPERTY,
                entity_id=prop.id,
                action=AuditAction.SOFT_DELETED,
                actor_type=actor_type,
                actor_id=actor,
                previous_state=previous_state,
                new_state=_property_snapshot(prop),
                reason=reason.strip() if reason and reason.strip() else None,
                created_at=now,
                retention_until=prop.retention_until,
            )
        )

    return prop


def restore_property(
    db: Session,
    property_id: UUID,
    *,
    actor_id: str | None = None,
    reason: str | None = None,
    actor_type: ActorType = ActorType.ADMIN,
) -> Property:
    """Restore a previously soft-deleted property."""
    actor = actor_id.strip() if actor_id and actor_id.strip() else "system"

    with _write_transaction(db):
        prop = db.scalar(
            select(Property)
            .where(Property.id == property_id)
            .with_for_update()
        )
        if prop is None:
            raise PropertyNotFoundError(f"Property '{property_id}' not found.")

        if prop.deleted_at is None:
            raise RetentionPolicyError(
                f"Property '{property_id}' is not soft-deleted and cannot be restored."
            )

        _assert_inventory_invariant(prop)
        previous_state = _property_snapshot(prop)
        now = utc_now()

        prop.deleted_at = None
        prop.deleted_by = None
        prop.updated_at = now

        db.flush()
        db.add(
            AuditLog(
                entity_type=AuditEntityType.PROPERTY,
                entity_id=prop.id,
                action=AuditAction.RESTORED,
                actor_type=actor_type,
                actor_id=actor,
                previous_state=previous_state,
                new_state=_property_snapshot(prop),
                reason=reason.strip() if reason and reason.strip() else None,
                created_at=now,
                retention_until=prop.retention_until,
            )
        )

    return prop

