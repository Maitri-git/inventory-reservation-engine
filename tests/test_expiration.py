"""PostgreSQL integration tests for the background reservation expiration worker."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.models import (
    ActorType,
    AuditAction,
    AuditEntityType,
    AuditLog,
    ListingType,
    Property,
    Reservation,
    ReservationItem,
    ReservationStatus,
    utc_now,
)
from app.worker import expire_stale_reservations


def test_expire_stale_reservation_releases_inventory_exactly_once(
    db_session: Session,
) -> None:
    """An expired PENDING hold releases stock once and writes a single EXPIRED audit log."""
    with db_session.begin():
        prop = Property(
            sku="PROP-EXP-001",
            title="Expiring Hold Unit",
            listing_type=ListingType.RESALE,
            unit_price=Decimal("300000.00"),
            total_quantity=1,
            available_quantity=0,
            reserved_quantity=1,
            committed_quantity=0,
        )
        db_session.add(prop)
        db_session.flush()

        reservation = Reservation(
            customer_id="customer-exp-1",
            status=ReservationStatus.PENDING,
            expires_at=utc_now() - timedelta(minutes=5),
        )
        db_session.add(reservation)
        db_session.flush()

        item = ReservationItem(
            reservation_id=reservation.id,
            property_id=prop.id,
            quantity=1,
            unit_price_snapshot=prop.unit_price,
        )
        db_session.add(item)

        property_id = prop.id
        reservation_id = reservation.id

    assert not db_session.in_transaction()

    first_expired = expire_stale_reservations(db_session)
    assert first_expired == 1

    # Calling the worker a second time must be a no-op (exact-once release).
    second_expired = expire_stale_reservations(db_session)
    assert second_expired == 0

    with db_session.begin():
        refreshed_reservation = db_session.scalar(
            select(Reservation).where(Reservation.id == reservation_id)
        )
        assert refreshed_reservation is not None
        assert refreshed_reservation.status == ReservationStatus.EXPIRED
        assert refreshed_reservation.expired_at is not None

        refreshed_prop = db_session.scalar(
            select(Property).where(Property.id == property_id)
        )
        assert refreshed_prop is not None
        assert refreshed_prop.available_quantity == 1
        assert refreshed_prop.reserved_quantity == 0
        assert refreshed_prop.committed_quantity == 0
        assert (
            refreshed_prop.available_quantity
            + refreshed_prop.reserved_quantity
            + refreshed_prop.committed_quantity
            == refreshed_prop.total_quantity
        )

        expired_logs = list(
            db_session.scalars(
                select(AuditLog).where(
                    AuditLog.entity_type == AuditEntityType.RESERVATION,
                    AuditLog.entity_id == reservation_id,
                    AuditLog.action == AuditAction.EXPIRED,
                )
            ).all()
        )
        assert len(expired_logs) == 1
        assert expired_logs[0].actor_type == ActorType.SYSTEM
        assert expired_logs[0].actor_id == "expiration_worker"
        assert expired_logs[0].previous_state is not None
        assert expired_logs[0].previous_state["status"] == "PENDING"
        assert expired_logs[0].new_state["status"] == "EXPIRED"


def test_expire_stale_reservations_ignores_unexpired_and_confirmed(
    db_session: Session,
) -> None:
    """Future PENDING holds and CONFIRMED bookings are untouched by the worker."""
    now = utc_now()
    with db_session.begin():
        prop = Property(
            sku="PROP-EXP-002",
            title="Multi-Unit Active Building",
            listing_type=ListingType.RENTAL,
            unit_price=Decimal("2500.00"),
            total_quantity=3,
            available_quantity=1,
            reserved_quantity=1,
            committed_quantity=1,
        )
        db_session.add(prop)
        db_session.flush()

        future_pending = Reservation(
            customer_id="customer-future",
            status=ReservationStatus.PENDING,
            expires_at=now + timedelta(minutes=15),
        )
        confirmed_booking = Reservation(
            customer_id="customer-confirmed",
            status=ReservationStatus.CONFIRMED,
            expires_at=now - timedelta(minutes=10),
            confirmed_at=now - timedelta(minutes=12),
        )
        db_session.add_all([future_pending, confirmed_booking])
        db_session.flush()

        db_session.add_all(
            [
                ReservationItem(
                    reservation_id=future_pending.id,
                    property_id=prop.id,
                    quantity=1,
                    unit_price_snapshot=prop.unit_price,
                ),
                ReservationItem(
                    reservation_id=confirmed_booking.id,
                    property_id=prop.id,
                    quantity=1,
                    unit_price_snapshot=prop.unit_price,
                ),
            ]
        )

        property_id = prop.id
        pending_id = future_pending.id
        confirmed_id = confirmed_booking.id

    assert expire_stale_reservations(db_session) == 0

    with db_session.begin():
        refreshed_prop = db_session.scalar(
            select(Property).where(Property.id == property_id)
        )
        assert refreshed_prop is not None
        assert refreshed_prop.available_quantity == 1
        assert refreshed_prop.reserved_quantity == 1
        assert refreshed_prop.committed_quantity == 1

        pending_row = db_session.scalar(
            select(Reservation).where(Reservation.id == pending_id)
        )
        confirmed_row = db_session.scalar(
            select(Reservation).where(Reservation.id == confirmed_id)
        )
        assert pending_row is not None and pending_row.status == ReservationStatus.PENDING
        assert confirmed_row is not None and confirmed_row.status == ReservationStatus.CONFIRMED


def test_expire_stale_reservations_skips_locked_rows(
    session_factory: sessionmaker[Session],
) -> None:
    """SKIP LOCKED skips a reservation currently locked by another transaction."""
    with session_factory() as setup_db:
        with setup_db.begin():
            prop = Property(
                sku="PROP-EXP-003",
                title="Locked Hold Property",
                listing_type=ListingType.RESALE,
                unit_price=Decimal("400000.00"),
                total_quantity=1,
                available_quantity=0,
                reserved_quantity=1,
                committed_quantity=0,
            )
            setup_db.add(prop)
            setup_db.flush()

            reservation = Reservation(
                customer_id="customer-locked",
                status=ReservationStatus.PENDING,
                expires_at=utc_now() - timedelta(minutes=2),
            )
            setup_db.add(reservation)
            setup_db.flush()

            setup_db.add(
                ReservationItem(
                    reservation_id=reservation.id,
                    property_id=prop.id,
                    quantity=1,
                    unit_price_snapshot=prop.unit_price,
                )
            )
            reservation_id = reservation.id

    with session_factory() as locker_db, session_factory() as worker_db:
        with locker_db.begin():
            locked = locker_db.scalar(
                select(Reservation)
                .where(Reservation.id == reservation_id)
                .with_for_update()
            )
            assert locked is not None

            # While locker_db holds the row lock, worker_db skips it without blocking.
            assert expire_stale_reservations(worker_db) == 0

        # Once locker_db finishes without changing status, the worker expires it.
        assert expire_stale_reservations(worker_db) == 1
        assert expire_stale_reservations(worker_db) == 0
