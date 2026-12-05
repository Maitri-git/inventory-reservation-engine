"""Service layer for transactional reservation creation, confirmation, and cancellation."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.config import settings
from app.exceptions import (
    IdempotencyConflictError,
    InsufficientInventoryError,
    InvalidReservationStateError,
    PropertyNotFoundError,
    ReservationExpiredError,
    ReservationNotFoundError,
    RetentionPolicyError,
)
from app.models import (
    ActorType,
    AuditAction,
    AuditEntityType,
    AuditLog,
    Property,
    Reservation,
    ReservationItem,
    ReservationStatus,
    seven_years_from_now,
    utc_now,
)
from app.schemas import (
    ReservationCancelRequest,
    ReservationConfirmRequest,
    ReservationCreate,
)


@contextmanager
def _write_transaction(db: Session) -> Iterator[None]:
    """Begin and commit/roll back an independent transaction for write operations.

    Matches property_service.py: raises RuntimeError if `db` already has an active
    transaction so writes are never silently left uncommitted in an outer block.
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


def _clean_optional_str(value: str | None) -> str | None:
    """Strip whitespace from an optional string and convert blank strings to None."""
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned if cleaned else None


def _compute_request_hash(payload: ReservationCreate, effective_ttl: int) -> str:
    """Compute a deterministic SHA-256 digest of a reservation creation request."""
    canonical = {
        "customer_id": payload.customer_id.strip(),
        "ttl_seconds": effective_ttl,
        "items": [
            {"property_id": str(item.property_id), "quantity": item.quantity}
            for item in sorted(payload.items, key=lambda x: x.property_id)
        ],
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _is_duplicate_idempotency_key_error(exc: IntegrityError) -> bool:
    """Return True only when IntegrityError is a unique violation on idempotency_key."""
    orig = exc.orig
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    if sqlstate != "23505":
        return False

    diag = getattr(orig, "diag", None)
    constraint_name = (getattr(diag, "constraint_name", None) or "").lower()
    detail = str(orig).lower()
    return (
        constraint_name == "reservations_idempotency_key_key"
        or "idempotency_key" in constraint_name
        or "reservations_idempotency_key_key" in detail
        or "key (idempotency_key)=" in detail
    )


def _assert_inventory_invariant(prop: Property) -> None:
    """Verify non-negative buckets and available + reserved + committed = total."""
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


def _lock_properties_sorted(db: Session, property_ids: Iterable[UUID]) -> dict[UUID, Property]:
    """Acquire PostgreSQL FOR UPDATE row locks on properties in sorted UUID order."""
    sorted_ids = sorted(set(property_ids))
    if not sorted_ids:
        return {}

    stmt = (
        select(Property)
        .where(Property.id.in_(sorted_ids))
        .order_by(Property.id.asc())
        .with_for_update()
    )
    locked = list(db.scalars(stmt).all())
    return {prop.id: prop for prop in locked}


def _load_active_items(db: Session, reservation_id: UUID) -> list[ReservationItem]:
    """Fetch active line items for a reservation ordered consistently by property_id."""
    stmt = (
        select(ReservationItem)
        .where(
            ReservationItem.reservation_id == reservation_id,
            ReservationItem.deleted_at.is_(None),
        )
        .order_by(ReservationItem.property_id.asc())
    )
    return list(db.scalars(stmt).all())


def _load_all_items(db: Session, reservation_id: UUID) -> list[ReservationItem]:
    """Fetch all line items (including soft-deleted) ordered by property_id."""
    stmt = (
        select(ReservationItem)
        .where(ReservationItem.reservation_id == reservation_id)
        .order_by(ReservationItem.property_id.asc())
    )
    return list(db.scalars(stmt).all())


def _reservation_snapshot(
    reservation: Reservation,
    items: list[ReservationItem],
) -> dict[str, Any]:
    """Serialize key Reservation and line-item fields into a JSONB-safe audit snapshot."""
    status_val = (
        reservation.status.value
        if hasattr(reservation.status, "value")
        else str(reservation.status)
    )
    return {
        "id": str(reservation.id),
        "customer_id": reservation.customer_id,
        "idempotency_key": reservation.idempotency_key,
        "status": status_val,
        "expires_at": reservation.expires_at.isoformat(),
        "confirmed_at": reservation.confirmed_at.isoformat() if reservation.confirmed_at else None,
        "cancelled_at": reservation.cancelled_at.isoformat() if reservation.cancelled_at else None,
        "expired_at": reservation.expired_at.isoformat() if reservation.expired_at else None,
        "legal_closed_at": (
            reservation.legal_closed_at.isoformat() if reservation.legal_closed_at else None
        ),
        "deleted_at": reservation.deleted_at.isoformat() if reservation.deleted_at else None,
        "items": [
            {
                "property_id": str(item.property_id),
                "quantity": item.quantity,
                "unit_price_snapshot": str(item.unit_price_snapshot),
            }
            for item in items
        ],
    }


def _db_utc_now(db: Session) -> datetime:
    """Read the database server's current timestamp normalized to UTC."""
    db_now = db.scalar(select(func.now()))
    if db_now is None:
        return utc_now()
    if db_now.tzinfo is None:
        return db_now.replace(tzinfo=timezone.utc)
    return db_now.astimezone(timezone.utc)


def create_reservation(
    db: Session,
    payload: ReservationCreate,
    *,
    idempotency_key: str | None = None,
    actor_id: str | None = None,
    actor_type: ActorType = ActorType.USER,
) -> Reservation:
    """Create a PENDING reservation hold atomically with sorted FOR UPDATE locks."""
    if not payload.items:
        raise ValueError("Reservation must contain at least one item.")

    seen_property_ids: set[UUID] = set()
    for item in payload.items:
        if item.quantity <= 0:
            raise ValueError("Requested item quantity must be positive.")
        if item.property_id in seen_property_ids:
            raise ValueError(f"Duplicate property_id '{item.property_id}' in reservation items.")
        seen_property_ids.add(item.property_id)

    customer_id = _clean_optional_str(payload.customer_id)
    if customer_id is None:
        raise ValueError("customer_id must not be empty.")

    effective_ttl = (
        payload.ttl_seconds
        if payload.ttl_seconds is not None
        else settings.RESERVATION_TTL_SECONDS
    )
    if effective_ttl <= 0:
        raise ValueError("ttl_seconds must be positive.")

    cleaned_key = _clean_optional_str(idempotency_key)
    if cleaned_key is not None and len(cleaned_key) > 128:
        raise ValueError("idempotency_key must not exceed 128 characters.")

    actor = _clean_optional_str(actor_id) or customer_id
    request_hash = _compute_request_hash(payload, effective_ttl)

    try:
        with _write_transaction(db):
            if cleaned_key is not None:
                existing = db.scalar(
                    select(Reservation)
                    .options(selectinload(Reservation.items))
                    .where(Reservation.idempotency_key == cleaned_key)
                )
                if existing is not None:
                    if existing.request_hash != request_hash:
                        raise IdempotencyConflictError(
                            "Idempotency key has already been used with a different request payload."
                        )
                    return existing

            props_by_id = _lock_properties_sorted(
                db, (item.property_id for item in payload.items)
            )

            sorted_items = sorted(payload.items, key=lambda x: x.property_id)
            for item in sorted_items:
                prop = props_by_id.get(item.property_id)
                if prop is None or prop.deleted_at is not None:
                    raise PropertyNotFoundError(f"Property '{item.property_id}' not found.")
                if not prop.is_active:
                    raise InvalidReservationStateError(
                        f"Property '{prop.sku}' is inactive and cannot be reserved.",
                        details={"property_id": str(prop.id), "sku": prop.sku},
                    )
                if prop.available_quantity < item.quantity:
                    raise InsufficientInventoryError(
                        f"Property '{prop.sku}' has {prop.available_quantity} unit(s) available, "
                        f"requested {item.quantity}.",
                        details={
                            "property_id": str(prop.id),
                            "sku": prop.sku,
                            "available_quantity": prop.available_quantity,
                            "requested_quantity": item.quantity,
                        },
                    )

            now = _db_utc_now(db)
            expires_at = now + timedelta(seconds=effective_ttl)
            retention_until = seven_years_from_now(now)

            reservation = Reservation(
                customer_id=customer_id,
                idempotency_key=cleaned_key,
                request_hash=request_hash,
                status=ReservationStatus.PENDING,
                expires_at=expires_at,
                created_at=now,
                updated_at=now,
                retention_until=retention_until,
            )
            db.add(reservation)
            db.flush()

            created_items: list[ReservationItem] = []
            for item in sorted_items:
                prop = props_by_id[item.property_id]
                prop.available_quantity -= item.quantity
                prop.reserved_quantity += item.quantity
                prop.updated_at = now
                _assert_inventory_invariant(prop)

                res_item = ReservationItem(
                    reservation_id=reservation.id,
                    property_id=prop.id,
                    quantity=item.quantity,
                    unit_price_snapshot=prop.unit_price,
                    created_at=now,
                    retention_until=retention_until,
                )
                db.add(res_item)
                created_items.append(res_item)

            db.flush()
            db.refresh(reservation, attribute_names=["items"])

            db.add(
                AuditLog(
                    entity_type=AuditEntityType.RESERVATION,
                    entity_id=reservation.id,
                    action=AuditAction.CREATED,
                    actor_type=actor_type,
                    actor_id=actor,
                    previous_state=None,
                    new_state=_reservation_snapshot(reservation, created_items),
                    created_at=now,
                    retention_until=retention_until,
                )
            )
    except IntegrityError as exc:
        if cleaned_key is not None and _is_duplicate_idempotency_key_error(exc):
            with _write_transaction(db):
                winner = db.scalar(
                    select(Reservation)
                    .options(selectinload(Reservation.items))
                    .where(Reservation.idempotency_key == cleaned_key)
                )
            if winner is not None:
                if winner.request_hash != request_hash:
                    raise IdempotencyConflictError(
                        "Idempotency key has already been used with a different request payload."
                    ) from exc
                return winner
        raise

    return reservation


def get_reservation_by_id(
    db: Session,
    reservation_id: UUID,
    *,
    include_deleted: bool = False,
) -> Reservation:
    """Fetch a reservation by UUID, excluding soft-deleted rows and items by default."""
    with _read_transaction(db):
        items_option = (
            selectinload(Reservation.items)
            if include_deleted
            else selectinload(Reservation.items.and_(ReservationItem.deleted_at.is_(None)))
        )
        stmt = select(Reservation).options(items_option).where(Reservation.id == reservation_id)
        if not include_deleted:
            stmt = stmt.where(Reservation.deleted_at.is_(None))
        reservation = db.scalar(stmt)

    if reservation is None:
        raise ReservationNotFoundError(f"Reservation '{reservation_id}' not found.")
    return reservation


def confirm_reservation(
    db: Session,
    reservation_id: UUID,
    *,
    payload: ReservationConfirmRequest | None = None,
    actor_id: str | None = None,
    actor_type: ActorType = ActorType.USER,
) -> Reservation:
    """Confirm an unexpired PENDING reservation, moving reserved stock to committed."""
    effective_actor = (
        _clean_optional_str(actor_id)
        or (_clean_optional_str(payload.actor_id) if payload else None)
        or "system"
    )
    note = _clean_optional_str(payload.note) if payload else None

    with _write_transaction(db):
        reservation = db.scalar(
            select(Reservation)
            .where(Reservation.id == reservation_id)
            .with_for_update()
        )
        if reservation is None or reservation.deleted_at is not None:
            raise ReservationNotFoundError(f"Reservation '{reservation_id}' not found.")

        if reservation.status == ReservationStatus.CONFIRMED:
            db.refresh(reservation, attribute_names=["items"])
            return reservation

        if reservation.status != ReservationStatus.PENDING:
            raise InvalidReservationStateError(
                f"Cannot confirm reservation in '{reservation.status}' status.",
                details={
                    "reservation_id": str(reservation.id),
                    "status": str(reservation.status),
                },
            )

        db_now = _db_utc_now(db)
        if reservation.expires_at <= db_now:
            raise ReservationExpiredError(
                "Cannot confirm reservation because its hold has expired.",
                details={
                    "reservation_id": str(reservation.id),
                    "expires_at": reservation.expires_at.isoformat(),
                },
            )

        items = _load_active_items(db, reservation.id)
        if not items:
            raise InvalidReservationStateError(
                "Cannot confirm a reservation with no active line items."
            )

        props_by_id = _lock_properties_sorted(db, (item.property_id for item in items))
        previous_state = _reservation_snapshot(reservation, items)
        now = _db_utc_now(db)

        for item in items:
            prop = props_by_id.get(item.property_id)
            if prop is None or prop.deleted_at is not None:
                raise PropertyNotFoundError(f"Property '{item.property_id}' not found.")
            if prop.reserved_quantity < item.quantity:
                raise InsufficientInventoryError(
                    f"Property '{prop.sku}' does not have enough reserved units to confirm.",
                    details={
                        "property_id": str(prop.id),
                        "reserved_quantity": prop.reserved_quantity,
                        "required_quantity": item.quantity,
                    },
                )
            prop.reserved_quantity -= item.quantity
            prop.committed_quantity += item.quantity
            prop.updated_at = now
            _assert_inventory_invariant(prop)

        reservation.status = ReservationStatus.CONFIRMED
        reservation.confirmed_at = now
        reservation.updated_at = now

        db.flush()
        db.refresh(reservation, attribute_names=["items"])

        db.add(
            AuditLog(
                entity_type=AuditEntityType.RESERVATION,
                entity_id=reservation.id,
                action=AuditAction.CONFIRMED,
                actor_type=actor_type,
                actor_id=effective_actor,
                previous_state=previous_state,
                new_state=_reservation_snapshot(reservation, items),
                reason=note,
                created_at=now,
                retention_until=reservation.retention_until,
            )
        )

    return reservation


def cancel_reservation(
    db: Session,
    reservation_id: UUID,
    *,
    payload: ReservationCancelRequest | None = None,
    reason: str | None = None,
    actor_id: str | None = None,
    actor_type: ActorType = ActorType.USER,
) -> Reservation:
    """Cancel a PENDING or CONFIRMED reservation and release stock back to available."""
    effective_reason = _clean_optional_str(reason) or (
        _clean_optional_str(payload.reason) if payload else None
    )
    effective_actor = (
        _clean_optional_str(actor_id)
        or (_clean_optional_str(payload.actor_id) if payload else None)
        or "system"
    )

    with _write_transaction(db):
        reservation = db.scalar(
            select(Reservation)
            .where(Reservation.id == reservation_id)
            .with_for_update()
        )
        if reservation is None or reservation.deleted_at is not None:
            raise ReservationNotFoundError(f"Reservation '{reservation_id}' not found.")

        if reservation.status == ReservationStatus.CANCELLED:
            db.refresh(reservation, attribute_names=["items"])
            return reservation

        if reservation.status == ReservationStatus.EXPIRED:
            raise InvalidReservationStateError(
                "Cannot cancel an expired reservation because its inventory was already released.",
                details={
                    "reservation_id": str(reservation.id),
                    "status": str(reservation.status),
                },
            )

        if reservation.status not in (
            ReservationStatus.PENDING,
            ReservationStatus.CONFIRMED,
        ):
            raise InvalidReservationStateError(
                f"Cannot cancel reservation in '{reservation.status}' status.",
                details={
                    "reservation_id": str(reservation.id),
                    "status": str(reservation.status),
                },
            )

        if reservation.status == ReservationStatus.PENDING:
            db_now = _db_utc_now(db)
            if reservation.expires_at <= db_now:
                raise ReservationExpiredError(
                    "Cannot cancel reservation because its hold has expired.",
                    details={
                        "reservation_id": str(reservation.id),
                        "expires_at": reservation.expires_at.isoformat(),
                    },
                )

        if reservation.status == ReservationStatus.CONFIRMED:
            if reservation.legal_closed_at is not None:
                raise InvalidReservationStateError(
                    "Cannot cancel a CONFIRMED reservation after legal closing.",
                    details={
                        "reservation_id": str(reservation.id),
                        "legal_closed_at": reservation.legal_closed_at.isoformat(),
                    },
                )
            if effective_reason is None:
                raise InvalidReservationStateError(
                    "Cancelling a CONFIRMED reservation requires a non-empty cancellation reason."
                )

        items = _load_active_items(db, reservation.id)
        if not items:
            raise InvalidReservationStateError(
                "Cannot cancel a reservation with no active line items."
            )

        props_by_id = _lock_properties_sorted(db, (item.property_id for item in items))
        previous_state = _reservation_snapshot(reservation, items)
        now = _db_utc_now(db)

        for item in items:
            prop = props_by_id.get(item.property_id)
            if prop is None:
                raise PropertyNotFoundError(f"Property '{item.property_id}' not found.")

            if reservation.status == ReservationStatus.PENDING:
                if prop.reserved_quantity < item.quantity:
                    raise InsufficientInventoryError(
                        f"Property '{prop.sku}' has inconsistent reserved stock for cancellation."
                    )
                prop.reserved_quantity -= item.quantity
            else:
                if prop.committed_quantity < item.quantity:
                    raise InsufficientInventoryError(
                        f"Property '{prop.sku}' has inconsistent committed stock for cancellation."
                    )
                prop.committed_quantity -= item.quantity

            prop.available_quantity += item.quantity
            prop.updated_at = now
            _assert_inventory_invariant(prop)

        reservation.status = ReservationStatus.CANCELLED
        reservation.cancelled_at = now
        reservation.updated_at = now

        db.flush()
        db.refresh(reservation, attribute_names=["items"])

        db.add(
            AuditLog(
                entity_type=AuditEntityType.RESERVATION,
                entity_id=reservation.id,
                action=AuditAction.CANCELLED,
                actor_type=actor_type,
                actor_id=effective_actor,
                previous_state=previous_state,
                new_state=_reservation_snapshot(reservation, items),
                reason=effective_reason,
                created_at=now,
                retention_until=reservation.retention_until,
            )
        )

    return reservation


def soft_delete_reservation(
    db: Session,
    reservation_id: UUID,
    *,
    deleted_by: str | None = None,
    reason: str | None = None,
    actor_type: ActorType = ActorType.ADMIN,
) -> Reservation:
    """Soft-delete a reservation, releasing active held/committed inventory first."""
    actor = _clean_optional_str(deleted_by) or "system"
    cleaned_reason = _clean_optional_str(reason)

    with _write_transaction(db):
        reservation = db.scalar(
            select(Reservation)
            .where(Reservation.id == reservation_id)
            .with_for_update()
        )
        if reservation is None or reservation.deleted_at is not None:
            raise ReservationNotFoundError(f"Reservation '{reservation_id}' not found.")

        if (
            reservation.status == ReservationStatus.CONFIRMED
            and reservation.legal_closed_at is not None
        ):
            raise RetentionPolicyError(
                "Cannot soft-delete a CONFIRMED reservation after legal closing.",
                details={
                    "reservation_id": str(reservation.id),
                    "legal_closed_at": reservation.legal_closed_at.isoformat(),
                },
            )

        items = _load_active_items(db, reservation.id)
        previous_state = _reservation_snapshot(reservation, items)
        now = _db_utc_now(db)
        min_retention = seven_years_from_now(now)

        if reservation.status in (ReservationStatus.PENDING, ReservationStatus.CONFIRMED) and items:
            props_by_id = _lock_properties_sorted(db, (item.property_id for item in items))
            for item in items:
                prop = props_by_id.get(item.property_id)
                if prop is None:
                    raise PropertyNotFoundError(f"Property '{item.property_id}' not found.")

                if reservation.status == ReservationStatus.PENDING:
                    if prop.reserved_quantity < item.quantity:
                        raise InsufficientInventoryError(
                            f"Property '{prop.sku}' has inconsistent reserved stock for deletion."
                        )
                    prop.reserved_quantity -= item.quantity
                else:
                    if prop.committed_quantity < item.quantity:
                        raise InsufficientInventoryError(
                            f"Property '{prop.sku}' has inconsistent committed stock for deletion."
                        )
                    prop.committed_quantity -= item.quantity

                prop.available_quantity += item.quantity
                prop.updated_at = now
                _assert_inventory_invariant(prop)

            reservation.status = ReservationStatus.CANCELLED
            reservation.cancelled_at = now

        reservation.deleted_at = now
        reservation.deleted_by = actor
        reservation.updated_at = now
        reservation.retention_until = (
            max(reservation.retention_until, min_retention)
            if reservation.retention_until
            else min_retention
        )

        for item in items:
            item.deleted_at = now
            item.retention_until = (
                max(item.retention_until, min_retention)
                if item.retention_until
                else min_retention
            )

        db.flush()
        db.refresh(reservation, attribute_names=["items"])

        db.add(
            AuditLog(
                entity_type=AuditEntityType.RESERVATION,
                entity_id=reservation.id,
                action=AuditAction.SOFT_DELETED,
                actor_type=actor_type,
                actor_id=actor,
                previous_state=previous_state,
                new_state=_reservation_snapshot(reservation, items),
                reason=cleaned_reason,
                created_at=now,
                retention_until=reservation.retention_until,
            )
        )

    return reservation


def restore_reservation(
    db: Session,
    reservation_id: UUID,
    *,
    ttl_seconds: int | None = None,
    actor_id: str | None = None,
    reason: str | None = None,
    actor_type: ActorType = ActorType.ADMIN,
) -> Reservation:
    """Restore a soft-deleted reservation as a fresh PENDING hold after checking stock."""
    effective_ttl = (
        ttl_seconds if ttl_seconds is not None else settings.RESERVATION_TTL_SECONDS
    )
    if effective_ttl <= 0:
        raise ValueError("ttl_seconds must be positive.")

    actor = _clean_optional_str(actor_id) or "system"
    cleaned_reason = _clean_optional_str(reason)

    with _write_transaction(db):
        reservation = db.scalar(
            select(Reservation)
            .where(Reservation.id == reservation_id)
            .with_for_update()
        )
        if reservation is None:
            raise ReservationNotFoundError(f"Reservation '{reservation_id}' not found.")

        if reservation.deleted_at is None:
            raise RetentionPolicyError(
                f"Reservation '{reservation_id}' is not soft-deleted and cannot be restored."
            )

        items = _load_all_items(db, reservation.id)
        if not items:
            raise InvalidReservationStateError(
                "Cannot restore a reservation with no line items."
            )

        previous_state = _reservation_snapshot(reservation, items)
        props_by_id = _lock_properties_sorted(db, (item.property_id for item in items))

        for item in items:
            prop = props_by_id.get(item.property_id)
            if prop is None or prop.deleted_at is not None:
                raise PropertyNotFoundError(f"Property '{item.property_id}' not found.")
            if not prop.is_active:
                raise InvalidReservationStateError(
                    f"Property '{prop.sku}' is inactive and cannot be restored.",
                    details={"property_id": str(prop.id), "sku": prop.sku},
                )
            if prop.available_quantity < item.quantity:
                raise InsufficientInventoryError(
                    f"Property '{prop.sku}' has {prop.available_quantity} unit(s) available, "
                    f"requested {item.quantity}.",
                    details={
                        "property_id": str(prop.id),
                        "sku": prop.sku,
                        "available_quantity": prop.available_quantity,
                        "requested_quantity": item.quantity,
                    },
                )

        now = _db_utc_now(db)
        for item in items:
            prop = props_by_id[item.property_id]
            prop.available_quantity -= item.quantity
            prop.reserved_quantity += item.quantity
            prop.updated_at = now
            _assert_inventory_invariant(prop)
            item.deleted_at = None

        reservation.status = ReservationStatus.PENDING
        reservation.expires_at = now + timedelta(seconds=effective_ttl)
        reservation.confirmed_at = None
        reservation.cancelled_at = None
        reservation.expired_at = None
        reservation.deleted_at = None
        reservation.deleted_by = None
        reservation.updated_at = now

        db.flush()
        db.refresh(reservation, attribute_names=["items"])

        db.add(
            AuditLog(
                entity_type=AuditEntityType.RESERVATION,
                entity_id=reservation.id,
                action=AuditAction.RESTORED,
                actor_type=actor_type,
                actor_id=actor,
                previous_state=previous_state,
                new_state=_reservation_snapshot(reservation, items),
                reason=cleaned_reason,
                created_at=now,
                retention_until=reservation.retention_until,
            )
        )

    return reservation

