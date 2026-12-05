"""Real PostgreSQL concurrency tests verifying pessimistic FOR UPDATE locking."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.exceptions import InsufficientInventoryError
from app.models import (
    ListingType,
    Property,
    Reservation,
    ReservationItem,
    ReservationStatus,
)
from app.schemas import ReservationCreate, ReservationItemCreate
from app.services.reservation_service import (
    create_reservation,
    restore_reservation,
    soft_delete_reservation,
)


def test_concurrent_last_unit_reservation_prevents_overselling(
    session_factory: sessionmaker[Session],
) -> None:
    """Two concurrent customers requesting the last unit yield 1 success and 1 conflict."""
    with session_factory() as setup_db:
        with setup_db.begin():
            prop = Property(
                sku="PROP-CONC-001",
                title="Single Unit Resale",
                listing_type=ListingType.RESALE,
                unit_price=Decimal("250000.00"),
                total_quantity=1,
                available_quantity=1,
                reserved_quantity=0,
                committed_quantity=0,
            )
            setup_db.add(prop)
            setup_db.flush()
            property_id = prop.id

    start_barrier = threading.Barrier(2, timeout=10.0)

    def attempt_reservation(customer_id: str) -> Reservation:
        session = session_factory()
        try:
            payload = ReservationCreate(
                customer_id=customer_id,
                items=[ReservationItemCreate(property_id=property_id, quantity=1)],
            )
            start_barrier.wait()
            return create_reservation(session, payload)
        finally:
            session.close()

    successes: list[Reservation] = []
    failures: list[InsufficientInventoryError] = []

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(attempt_reservation, "customer-concurrent-1"),
            executor.submit(attempt_reservation, "customer-concurrent-2"),
        ]
        for future in futures:
            try:
                successes.append(future.result())
            except InsufficientInventoryError as exc:
                failures.append(exc)

    assert len(successes) == 1
    assert len(failures) == 1

    with session_factory() as verify_db:
        with verify_db.begin():
            refreshed_prop = verify_db.scalar(
                select(Property).where(Property.id == property_id)
            )
            assert refreshed_prop is not None
            assert refreshed_prop.available_quantity == 0
            assert refreshed_prop.reserved_quantity == 1
            assert refreshed_prop.committed_quantity == 0
            assert (
                refreshed_prop.available_quantity
                + refreshed_prop.reserved_quantity
                + refreshed_prop.committed_quantity
                == refreshed_prop.total_quantity
            )

            reservations_for_property = list(
                verify_db.scalars(
                    select(Reservation)
                    .join(ReservationItem, ReservationItem.reservation_id == Reservation.id)
                    .where(ReservationItem.property_id == property_id)
                ).all()
            )
            assert len(reservations_for_property) == 1
            assert reservations_for_property[0].status == ReservationStatus.PENDING
            assert reservations_for_property[0].id == successes[0].id


def test_concurrent_restore_and_create_on_last_unit_prevents_overselling(
    session_factory: sessionmaker[Session],
) -> None:
    """Racing restore_reservation against create_reservation allows only one winner."""
    with session_factory() as setup_db:
        with setup_db.begin():
            prop = Property(
                sku="PROP-CONC-RST-001",
                title="Single Unit Restore Race",
                listing_type=ListingType.RESALE,
                unit_price=Decimal("275000.00"),
                total_quantity=1,
                available_quantity=1,
                reserved_quantity=0,
                committed_quantity=0,
            )
            setup_db.add(prop)
            setup_db.flush()
            property_id = prop.id

    with session_factory() as prep_db:
        deleted_res = create_reservation(
            prep_db,
            ReservationCreate(
                customer_id="customer-restore-1",
                items=[ReservationItemCreate(property_id=property_id, quantity=1)],
            ),
        )
        soft_delete_reservation(prep_db, deleted_res.id, deleted_by="admin-prep")
        restorable_id = deleted_res.id

    start_barrier = threading.Barrier(2, timeout=10.0)

    def attempt_restore() -> Reservation:
        session = session_factory()
        try:
            start_barrier.wait()
            return restore_reservation(session, restorable_id, actor_id="admin-race")
        finally:
            session.close()

    def attempt_create() -> Reservation:
        session = session_factory()
        try:
            payload = ReservationCreate(
                customer_id="customer-race-2",
                items=[ReservationItemCreate(property_id=property_id, quantity=1)],
            )
            start_barrier.wait()
            return create_reservation(session, payload)
        finally:
            session.close()

    successes: list[Reservation] = []
    failures: list[InsufficientInventoryError] = []

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(attempt_restore),
            executor.submit(attempt_create),
        ]
        for future in futures:
            try:
                successes.append(future.result())
            except InsufficientInventoryError as exc:
                failures.append(exc)

    assert len(successes) == 1
    assert len(failures) == 1

    with session_factory() as verify_db:
        with verify_db.begin():
            refreshed_prop = verify_db.scalar(
                select(Property).where(Property.id == property_id)
            )
            assert refreshed_prop is not None
            assert refreshed_prop.available_quantity == 0
            assert refreshed_prop.reserved_quantity == 1
            assert refreshed_prop.committed_quantity == 0
            assert (
                refreshed_prop.available_quantity
                + refreshed_prop.reserved_quantity
                + refreshed_prop.committed_quantity
                == refreshed_prop.total_quantity
            )

            active_reservations = list(
                verify_db.scalars(
                    select(Reservation)
                    .join(ReservationItem, ReservationItem.reservation_id == Reservation.id)
                    .where(
                        ReservationItem.property_id == property_id,
                        Reservation.deleted_at.is_(None),
                        Reservation.status == ReservationStatus.PENDING,
                    )
                ).all()
            )
            assert len(active_reservations) == 1
            assert active_reservations[0].id == successes[0].id

