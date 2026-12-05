"""PostgreSQL integration tests for reservation lifecycle, idempotency, and state rules."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.exceptions import (
    IdempotencyConflictError,
    InsufficientInventoryError,
    InvalidReservationStateError,
    ReservationExpiredError,
)
from app.models import (
    AuditAction,
    AuditEntityType,
    AuditLog,
    Reservation,
    ReservationStatus,
    utc_now,
)
from app.schemas import (
    ListingType,
    PropertyCreate,
    ReservationCancelRequest,
    ReservationConfirmRequest,
    ReservationCreate,
    ReservationItemCreate,
)
from app.services.property_service import create_property, get_property_by_id
from app.services.reservation_service import (
    cancel_reservation,
    confirm_reservation,
    create_reservation,
    get_reservation_by_id,
)


def _create_sample_property(
    db: Session,
    *,
    sku: str,
    total_quantity: int,
    unit_price: Decimal = Decimal("185000.00"),
) -> UUID:
    prop = create_property(
        db,
        PropertyCreate(
            sku=sku,
            title=f"Property {sku}",
            listing_type=ListingType.RESALE,
            unit_price=unit_price,
            total_quantity=total_quantity,
        ),
        actor_id="test-admin",
    )
    # Return a plain UUID so later rollbacks cannot expire the reference and trigger autobegin.
    return prop.id


def _assert_balance(
    db: Session,
    property_id: UUID,
    *,
    available: int,
    reserved: int,
    committed: int,
) -> None:
    prop = get_property_by_id(db, property_id)
    assert prop.available_quantity == available
    assert prop.reserved_quantity == reserved
    assert prop.committed_quantity == committed
    assert (
        prop.available_quantity + prop.reserved_quantity + prop.committed_quantity
        == prop.total_quantity
    )


def test_create_reservation_success_updates_inventory_and_snapshot(
    db_session: Session,
) -> None:
    """Creating a reservation moves available -> reserved and snapshots unit price."""
    prop_id = _create_sample_property(
        db_session,
        sku="PROP-RES-001",
        total_quantity=5,
        unit_price=Decimal("185000.00"),
    )

    reservation = create_reservation(
        db_session,
        ReservationCreate(
            customer_id="customer-1",
            items=[ReservationItemCreate(property_id=prop_id, quantity=2)],
            ttl_seconds=600,
        ),
    )
    reservation_id = reservation.id

    assert reservation.status == ReservationStatus.PENDING
    assert reservation.expires_at > reservation.created_at
    assert len(reservation.items) == 1
    assert reservation.items[0].property_id == prop_id
    assert reservation.items[0].quantity == 2
    assert reservation.items[0].unit_price_snapshot == Decimal("185000.00")

    _assert_balance(db_session, prop_id, available=3, reserved=2, committed=0)

    fetched = get_reservation_by_id(db_session, reservation_id)
    assert fetched.id == reservation_id
    assert len(fetched.items) == 1

    with db_session.begin():
        logs = list(
            db_session.scalars(
                select(AuditLog).where(
                    AuditLog.entity_type == AuditEntityType.RESERVATION,
                    AuditLog.entity_id == reservation_id,
                    AuditLog.action == AuditAction.CREATED,
                )
            ).all()
        )
        assert len(logs) == 1


def test_create_reservation_insufficient_inventory_rolls_back_atomically(
    db_session: Session,
) -> None:
    """A multi-item reservation fails atomically when any property lacks stock."""
    prop_a_id = _create_sample_property(db_session, sku="PROP-RES-002A", total_quantity=2)
    prop_b_id = _create_sample_property(db_session, sku="PROP-RES-002B", total_quantity=1)

    with pytest.raises(InsufficientInventoryError):
        create_reservation(
            db_session,
            ReservationCreate(
                customer_id="customer-2",
                items=[
                    ReservationItemCreate(property_id=prop_a_id, quantity=2),
                    ReservationItemCreate(property_id=prop_b_id, quantity=2),
                ],
            ),
        )

    _assert_balance(db_session, prop_a_id, available=2, reserved=0, committed=0)
    _assert_balance(db_session, prop_b_id, available=1, reserved=0, committed=0)

    with db_session.begin():
        reservations = list(db_session.scalars(select(Reservation)).all())
        assert reservations == []


def test_confirm_pending_reservation_commits_inventory_and_is_idempotent(
    db_session: Session,
) -> None:
    """Confirming a PENDING hold moves reserved -> committed and repeats safely."""
    prop_id = _create_sample_property(db_session, sku="PROP-RES-003", total_quantity=3)
    reservation_id = create_reservation(
        db_session,
        ReservationCreate(
            customer_id="customer-3",
            items=[ReservationItemCreate(property_id=prop_id, quantity=2)],
        ),
    ).id
    _assert_balance(db_session, prop_id, available=1, reserved=2, committed=0)

    confirmed = confirm_reservation(
        db_session,
        reservation_id,
        payload=ReservationConfirmRequest(actor_id="agent-1", note="Deposit cleared"),
    )
    assert confirmed.status == ReservationStatus.CONFIRMED
    assert confirmed.confirmed_at is not None
    _assert_balance(db_session, prop_id, available=1, reserved=0, committed=2)

    # Repeated confirmation must not double-commit inventory.
    confirmed_again = confirm_reservation(db_session, reservation_id)
    assert confirmed_again.status == ReservationStatus.CONFIRMED
    _assert_balance(db_session, prop_id, available=1, reserved=0, committed=2)

    with db_session.begin():
        confirm_logs = list(
            db_session.scalars(
                select(AuditLog).where(
                    AuditLog.entity_type == AuditEntityType.RESERVATION,
                    AuditLog.entity_id == reservation_id,
                    AuditLog.action == AuditAction.CONFIRMED,
                )
            ).all()
        )
        assert len(confirm_logs) == 1
        assert confirm_logs[0].reason == "Deposit cleared"


def test_cancel_pending_reservation_releases_reserved_inventory(
    db_session: Session,
) -> None:
    """Cancelling a PENDING hold returns reserved -> available and repeats safely."""
    prop_id = _create_sample_property(db_session, sku="PROP-RES-004", total_quantity=4)
    reservation_id = create_reservation(
        db_session,
        ReservationCreate(
            customer_id="customer-4",
            items=[ReservationItemCreate(property_id=prop_id, quantity=3)],
        ),
    ).id
    _assert_balance(db_session, prop_id, available=1, reserved=3, committed=0)

    cancelled = cancel_reservation(db_session, reservation_id)
    assert cancelled.status == ReservationStatus.CANCELLED
    assert cancelled.cancelled_at is not None
    _assert_balance(db_session, prop_id, available=4, reserved=0, committed=0)

    # Repeated cancellation must be idempotent without over-crediting available stock.
    cancelled_again = cancel_reservation(db_session, reservation_id)
    assert cancelled_again.status == ReservationStatus.CANCELLED
    _assert_balance(db_session, prop_id, available=4, reserved=0, committed=0)


def test_cancel_confirmed_reservation_requires_reason_and_pre_closing(
    db_session: Session,
) -> None:
    """CONFIRMED cancellation requires a non-empty reason and legal_closed_at is None."""
    prop_id = _create_sample_property(db_session, sku="PROP-RES-005", total_quantity=2)
    open_confirmed_id = create_reservation(
        db_session,
        ReservationCreate(
            customer_id="customer-5a",
            items=[ReservationItemCreate(property_id=prop_id, quantity=1)],
        ),
    ).id
    confirm_reservation(db_session, open_confirmed_id)

    closed_confirmed_id = create_reservation(
        db_session,
        ReservationCreate(
            customer_id="customer-5b",
            items=[ReservationItemCreate(property_id=prop_id, quantity=1)],
        ),
    ).id
    confirm_reservation(db_session, closed_confirmed_id)
    _assert_balance(db_session, prop_id, available=0, reserved=0, committed=2)

    # Missing reason on CONFIRMED reservation must fail.
    with pytest.raises(InvalidReservationStateError):
        cancel_reservation(db_session, open_confirmed_id)
    _assert_balance(db_session, prop_id, available=0, reserved=0, committed=2)

    # Pre-closing CONFIRMED cancellation with reason releases committed -> available.
    cancelled = cancel_reservation(
        db_session,
        open_confirmed_id,
        payload=ReservationCancelRequest(reason="Buyer financing fell through"),
    )
    assert cancelled.status == ReservationStatus.CANCELLED
    _assert_balance(db_session, prop_id, available=1, reserved=0, committed=1)

    # Post-closing CONFIRMED cancellation must be rejected even with a reason.
    with db_session.begin():
        row = db_session.scalar(
            select(Reservation).where(Reservation.id == closed_confirmed_id)
        )
        assert row is not None
        row.legal_closed_at = utc_now()

    with pytest.raises(InvalidReservationStateError):
        cancel_reservation(
            db_session,
            closed_confirmed_id,
            reason="Late cancellation attempt",
        )
    _assert_balance(db_session, prop_id, available=1, reserved=0, committed=1)


def test_invalid_state_transitions_and_expired_hold_rejections(
    db_session: Session,
) -> None:
    """Reject confirming cancelled/expired holds, cancelling expired, and acting past expiry."""
    prop_id = _create_sample_property(db_session, sku="PROP-RES-006", total_quantity=3)

    # 1. Confirming a CANCELLED reservation fails.
    cancelled_res_id = create_reservation(
        db_session,
        ReservationCreate(
            customer_id="customer-6a",
            items=[ReservationItemCreate(property_id=prop_id, quantity=1)],
        ),
    ).id
    cancel_reservation(db_session, cancelled_res_id)
    with pytest.raises(InvalidReservationStateError):
        confirm_reservation(db_session, cancelled_res_id)

    # 2. Confirming or cancelling an EXPIRED reservation fails.
    expired_status_res_id = create_reservation(
        db_session,
        ReservationCreate(
            customer_id="customer-6b",
            items=[ReservationItemCreate(property_id=prop_id, quantity=1)],
        ),
    ).id
    with db_session.begin():
        row = db_session.scalar(
            select(Reservation).where(Reservation.id == expired_status_res_id)
        )
        assert row is not None
        row.status = ReservationStatus.EXPIRED
        row.expired_at = utc_now()
        prop_row = get_property_by_id(db_session, prop_id)
        prop_row.reserved_quantity -= 1
        prop_row.available_quantity += 1

    with pytest.raises(InvalidReservationStateError):
        confirm_reservation(db_session, expired_status_res_id)
    with pytest.raises(InvalidReservationStateError):
        cancel_reservation(db_session, expired_status_res_id)

    # 3. Confirming or cancelling a PENDING hold past expires_at raises ReservationExpiredError.
    past_due_pending_id = create_reservation(
        db_session,
        ReservationCreate(
            customer_id="customer-6c",
            items=[ReservationItemCreate(property_id=prop_id, quantity=1)],
        ),
    ).id
    with db_session.begin():
        pending_row = db_session.scalar(
            select(Reservation).where(Reservation.id == past_due_pending_id)
        )
        assert pending_row is not None
        pending_row.expires_at = utc_now() - timedelta(minutes=1)

    with pytest.raises(ReservationExpiredError):
        confirm_reservation(db_session, past_due_pending_id)
    with pytest.raises(ReservationExpiredError):
        cancel_reservation(db_session, past_due_pending_id)

    # Stock remains reserved until expiration worker releases it; status stays PENDING.
    still_pending = get_reservation_by_id(db_session, past_due_pending_id)
    assert still_pending.status == ReservationStatus.PENDING
    _assert_balance(db_session, prop_id, available=2, reserved=1, committed=0)


def test_idempotency_key_returns_existing_and_rejects_mismatch(
    db_session: Session,
) -> None:
    """Repeating an identical request with Idempotency-Key deduplicates; mismatch raises 409."""
    prop_id = _create_sample_property(db_session, sku="PROP-RES-007", total_quantity=2)
    payload = ReservationCreate(
        customer_id="customer-7",
        items=[ReservationItemCreate(property_id=prop_id, quantity=1)],
        ttl_seconds=900,
    )

    first_id = create_reservation(db_session, payload, idempotency_key="idem-key-007").id
    second_id = create_reservation(db_session, payload, idempotency_key="idem-key-007").id

    assert second_id == first_id
    _assert_balance(db_session, prop_id, available=1, reserved=1, committed=0)

    mismatched_payload = ReservationCreate(
        customer_id="customer-7",
        items=[ReservationItemCreate(property_id=prop_id, quantity=2)],
        ttl_seconds=900,
    )
    with pytest.raises(IdempotencyConflictError):
        create_reservation(db_session, mismatched_payload, idempotency_key="idem-key-007")

    _assert_balance(db_session, prop_id, available=1, reserved=1, committed=0)
