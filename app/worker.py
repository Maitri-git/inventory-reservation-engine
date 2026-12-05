"""Background expiration worker for releasing stale PENDING reservation holds."""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal
from app.exceptions import InsufficientInventoryError, PropertyNotFoundError
from app.models import (
    ActorType,
    AuditAction,
    AuditEntityType,
    AuditLog,
    Property,
    Reservation,
    ReservationItem,
    ReservationStatus,
    utc_now,
)

logger = logging.getLogger(__name__)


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


def expire_stale_reservations(db: Session) -> int:
    """Expire due PENDING reservations one per transaction using FOR UPDATE SKIP LOCKED.

    Returns the number of reservations successfully transitioned to EXPIRED.
    """
    if db.in_transaction():
        raise RuntimeError(
            "Database session already has an active transaction. "
            "Pass an idle Session to expire_stale_reservations()."
        )

    expired_count = 0
    failed_ids: set[UUID] = set()

    while True:
        claimed_id: UUID | None = None
        try:
            with db.begin():
                stmt = select(Reservation).where(
                    Reservation.status == ReservationStatus.PENDING,
                    Reservation.deleted_at.is_(None),
                    Reservation.expires_at <= func.now(),
                )
                if failed_ids:
                    stmt = stmt.where(Reservation.id.notin_(failed_ids))

                stmt = (
                    stmt.order_by(Reservation.expires_at.asc(), Reservation.id.asc())
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
                reservation = db.scalar(stmt)
                if reservation is None:
                    break

                claimed_id = reservation.id

                items = list(
                    db.scalars(
                        select(ReservationItem)
                        .where(
                            ReservationItem.reservation_id == reservation.id,
                            ReservationItem.deleted_at.is_(None),
                        )
                        .order_by(ReservationItem.property_id.asc())
                    ).all()
                )

                previous_state = _reservation_snapshot(reservation, items)
                now = db.scalar(select(func.now())) or utc_now()

                if items:
                    sorted_property_ids = sorted({item.property_id for item in items})
                    locked_props = list(
                        db.scalars(
                            select(Property)
                            .where(Property.id.in_(sorted_property_ids))
                            .order_by(Property.id.asc())
                            .with_for_update()
                        ).all()
                    )
                    props_by_id = {prop.id: prop for prop in locked_props}

                    for item in items:
                        prop = props_by_id.get(item.property_id)
                        if prop is None:
                            raise PropertyNotFoundError(
                                f"Property '{item.property_id}' not found during expiration."
                            )
                        if prop.reserved_quantity < item.quantity:
                            raise InsufficientInventoryError(
                                f"Property '{prop.sku}' has insufficient reserved_quantity "
                                f"({prop.reserved_quantity} < {item.quantity}) during expiration."
                            )
                        prop.reserved_quantity -= item.quantity
                        prop.available_quantity += item.quantity
                        prop.updated_at = now
                        _assert_inventory_invariant(prop)

                reservation.status = ReservationStatus.EXPIRED
                reservation.expired_at = now
                reservation.updated_at = now
                db.flush()

                db.add(
                    AuditLog(
                        entity_type=AuditEntityType.RESERVATION,
                        entity_id=reservation.id,
                        action=AuditAction.EXPIRED,
                        actor_type=ActorType.SYSTEM,
                        actor_id="expiration_worker",
                        previous_state=previous_state,
                        new_state=_reservation_snapshot(reservation, items),
                        created_at=now,
                        retention_until=reservation.retention_until,
                    )
                )

            expired_count += 1
        except Exception as exc:
            # Transaction has been rolled back by `with db.begin()`.
            # Avoid logging raw SQLAlchemyError text so DB details are never exposed.
            if claimed_id is None:
                logger.error(
                    "Expiration worker failed while querying pending reservations (%s).",
                    type(exc).__name__,
                )
                break

            failed_ids.add(claimed_id)

            if isinstance(exc, SQLAlchemyError):
                logger.error(
                    "Failed to expire reservation %s due to database error (%s).",
                    claimed_id,
                    type(exc).__name__,
                )
            else:
                logger.error(
                    "Failed to expire reservation %s (%s): %s",
                    claimed_id,
                    type(exc).__name__,
                    exc,
                )

    return expired_count


def run_expiration_cycle() -> int:
    """Open a fresh SessionLocal, expire stale reservations, and close cleanly."""
    db = SessionLocal()
    try:
        return expire_stale_reservations(db)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def run_expiration_loop(
    stop_event: threading.Event,
    *,
    poll_interval_seconds: int | None = None,
) -> None:
    """Synchronous polling loop that runs until stop_event is set."""
    interval = (
        poll_interval_seconds
        if poll_interval_seconds is not None
        else settings.POLL_INTERVAL_SECONDS
    )
    if interval <= 0:
        raise ValueError("poll_interval_seconds must be positive.")

    while not stop_event.is_set():
        try:
            expired = run_expiration_cycle()
            if expired > 0:
                logger.info("Expired %d stale reservation(s).", expired)
        except Exception as exc:
            logger.error(
                "Expiration polling cycle failed (%s).",
                type(exc).__name__,
            )

        # Wakes up immediately when stop_event.set() is called during shutdown.
        stop_event.wait(timeout=interval)


async def run_expiration_worker(
    stop_event: asyncio.Event,
    *,
    poll_interval_seconds: int | None = None,
) -> None:
    """Asyncio polling loop for FastAPI lifespan using asyncio.to_thread."""
    interval = (
        poll_interval_seconds
        if poll_interval_seconds is not None
        else settings.POLL_INTERVAL_SECONDS
    )
    if interval <= 0:
        raise ValueError("poll_interval_seconds must be positive.")

    while not stop_event.is_set():
        try:
            expired = await asyncio.to_thread(run_expiration_cycle)
            if expired > 0:
                logger.info("Expired %d stale reservation(s).", expired)
        except Exception as exc:
            logger.error(
                "Async expiration worker cycle failed (%s).",
                type(exc).__name__,
            )

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except TimeoutError:
            pass

