"""PostgreSQL integration tests for 7-year retention, triggers, and soft-delete/restore."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.exceptions import (
    InsufficientInventoryError,
    PropertyNotFoundError,
    ReservationNotFoundError,
    RetentionPolicyError,
)
from app.models import (
    AuditAction,
    AuditEntityType,
    AuditLog,
    Property,
    Reservation,
    ReservationItem,
    ReservationStatus,
    utc_now,
)
from app.schemas import (
    ListingType,
    PropertyCreate,
    ReservationCreate,
    ReservationItemCreate,
)
from app.services.property_service import (
    create_property,
    get_property_by_id,
    list_properties,
    restore_property,
    soft_delete_property,
)
from app.services.reservation_service import (
    cancel_reservation,
    confirm_reservation,
    create_reservation,
    get_reservation_by_id,
    restore_reservation,
    soft_delete_reservation,
)


def _add_seven_years(dt: datetime) -> datetime:
    """Compute the exact 7-calendar-year retention boundary for a UTC timestamp."""
    try:
        return dt.replace(year=dt.year + 7)
    except ValueError:
        return dt.replace(year=dt.year + 7, day=28)


def test_soft_deleted_property_remains_physically_present_in_db(
    db_session: Session,
) -> None:
    """Soft-deleting hides a property from normal reads while retaining the DB row."""
    prop_id = create_property(
        db_session,
        PropertyCreate(
            sku="PROP-RET-001",
            title="Retention Waterfront Villa",
            listing_type=ListingType.RESALE,
            unit_price=Decimal("750000.00"),
            total_quantity=2,
        ),
        actor_id="admin-ret",
    ).id

    deleted = soft_delete_property(
        db_session,
        prop_id,
        deleted_by="compliance-officer",
        reason="Archived listing",
    )
    assert deleted.deleted_at is not None
    assert deleted.deleted_by == "compliance-officer"

    # Normal lookups exclude soft-deleted rows.
    with pytest.raises(PropertyNotFoundError):
        get_property_by_id(db_session, prop_id)
    assert all(p.id != prop_id for p in list_properties(db_session))

    # Row remains physically present in PostgreSQL and readable with include_deleted=True.
    retained = get_property_by_id(db_session, prop_id, include_deleted=True)
    assert retained.id == prop_id
    assert retained.deleted_at is not None

    with db_session.begin():
        total_rows = db_session.scalar(
            select(func.count()).select_from(Property).where(Property.id == prop_id)
        )
        assert total_rows == 1


def test_retention_timestamps_enforce_minimum_seven_calendar_years(
    db_session: Session,
) -> None:
    """Property, Reservation, ReservationItem, and AuditLog store >= 7-year retention_until."""
    prop = create_property(
        db_session,
        PropertyCreate(
            sku="PROP-RET-002",
            title="Seven Year Compliance Unit",
            listing_type=ListingType.RENTAL,
            unit_price=Decimal("4000.00"),
            total_quantity=3,
        ),
        actor_id="admin-ret",
    )
    prop_id = prop.id
    expected_prop_retention = _add_seven_years(prop.created_at)
    assert prop.retention_until >= expected_prop_retention
    assert prop.retention_until - expected_prop_retention < timedelta(seconds=5)

    reservation = create_reservation(
        db_session,
        ReservationCreate(
            customer_id="cust-ret-2",
            items=[ReservationItemCreate(property_id=prop_id, quantity=1)],
        ),
    )
    res_id = reservation.id
    res_retention_until = reservation.retention_until
    expected_res_retention = _add_seven_years(reservation.created_at)
    assert reservation.retention_until >= expected_res_retention
    assert reservation.retention_until - expected_res_retention < timedelta(seconds=5)

    item = reservation.items[0]
    expected_item_retention = _add_seven_years(item.created_at)
    assert item.retention_until >= expected_item_retention
    assert item.retention_until - expected_item_retention < timedelta(seconds=5)

    # Cancel reservation so property can be soft-deleted, then verify soft-delete
    # extends a shorter retention_until back up to at least 7 years from deletion.
    cancel_reservation(db_session, res_id)
    with db_session.begin():
        row = db_session.scalar(select(Property).where(Property.id == prop_id))
        assert row is not None
        row.retention_until = row.created_at + timedelta(days=365)

    deleted = soft_delete_property(db_session, prop_id, deleted_by="admin-ret")
    assert deleted.deleted_at is not None
    expected_delete_retention = _add_seven_years(deleted.deleted_at)
    assert deleted.retention_until >= expected_delete_retention
    assert deleted.retention_until - expected_delete_retention < timedelta(seconds=5)

    with db_session.begin():
        prop_audits = list(
            db_session.scalars(
                select(AuditLog).where(
                    AuditLog.entity_type == AuditEntityType.PROPERTY,
                    AuditLog.entity_id == prop_id,
                )
            ).all()
        )
        assert len(prop_audits) == 2
        for entry in prop_audits:
            expected_audit_retention = _add_seven_years(entry.created_at)
            assert entry.retention_until >= expected_audit_retention
            assert entry.retention_until - expected_audit_retention < timedelta(seconds=5)

        res_audits = list(
            db_session.scalars(
                select(AuditLog).where(
                    AuditLog.entity_type == AuditEntityType.RESERVATION,
                    AuditLog.entity_id == res_id,
                )
            ).all()
        )
        assert {entry.action for entry in res_audits} == {
            AuditAction.CREATED,
            AuditAction.CANCELLED,
        }
        for entry in res_audits:
            # Reservation audit logs inherit the reservation's 7-year retention_until.
            assert entry.retention_until == res_retention_until
            if entry.action == AuditAction.CREATED:
                expected_audit_retention = _add_seven_years(entry.created_at)
                assert entry.retention_until >= expected_audit_retention
                assert entry.retention_until - expected_audit_retention < timedelta(seconds=5)


def test_foreign_key_on_delete_restrict_blocks_deleting_referenced_records(
    db_session: Session,
) -> None:
    """ON DELETE RESTRICT blocks deleting referenced rows even after retention_until expires."""
    prop_id = create_property(
        db_session,
        PropertyCreate(
            sku="PROP-RET-003",
            title="FK Protected Property",
            listing_type=ListingType.RESALE,
            unit_price=Decimal("510000.00"),
            total_quantity=1,
        ),
    ).id
    res_id = create_reservation(
        db_session,
        ReservationCreate(
            customer_id="cust-ret-3",
            items=[ReservationItemCreate(property_id=prop_id, quantity=1)],
        ),
    ).id

    # Backdate retention_until so the 7-year retention trigger allows the DELETE
    # attempt through to PostgreSQL's ON DELETE RESTRICT foreign-key check.
    expired_retention = utc_now() - timedelta(days=1)
    with db_session.begin():
        db_session.execute(
            update(Property)
            .where(Property.id == prop_id)
            .values(retention_until=expired_retention)
        )
        db_session.execute(
            update(Reservation)
            .where(Reservation.id == res_id)
            .values(retention_until=expired_retention)
        )

    with pytest.raises(IntegrityError):
        with db_session.begin():
            db_session.execute(delete(Property).where(Property.id == prop_id))

    with pytest.raises(IntegrityError):
        with db_session.begin():
            db_session.execute(delete(Reservation).where(Reservation.id == res_id))

    with db_session.begin():
        assert db_session.scalar(select(Property).where(Property.id == prop_id)) is not None
        assert db_session.scalar(select(Reservation).where(Reservation.id == res_id)) is not None
        assert (
            db_session.scalar(
                select(func.count())
                .select_from(ReservationItem)
                .where(ReservationItem.reservation_id == res_id)
            )
            == 1
        )


def test_restore_property_preserves_inventory_and_full_audit_history(
    db_session: Session,
) -> None:
    """Restoring a soft-deleted property preserves inventory, retention_until, and all audit logs."""
    prop_id = create_property(
        db_session,
        PropertyCreate(
            sku="PROP-RET-004",
            title="Restorable Commercial Unit",
            listing_type=ListingType.RESALE,
            unit_price=Decimal("890000.00"),
            total_quantity=2,
        ),
        actor_id="admin-1",
    ).id

    res_id = create_reservation(
        db_session,
        ReservationCreate(
            customer_id="cust-ret-4",
            items=[ReservationItemCreate(property_id=prop_id, quantity=1)],
        ),
    ).id
    confirm_reservation(db_session, res_id, actor_id="agent-1")
    cancel_reservation(db_session, res_id, reason="Buyer withdrew", actor_id="agent-1")

    deleted = soft_delete_property(
        db_session,
        prop_id,
        deleted_by="admin-2",
        reason="Temporary audit hold",
    )
    retained_until = deleted.retention_until

    restored = restore_property(
        db_session,
        prop_id,
        actor_id="admin-3",
        reason="Audit hold cleared",
    )

    assert restored.deleted_at is None
    assert restored.deleted_by is None
    assert restored.retention_until == retained_until
    assert restored.total_quantity == 2
    assert restored.available_quantity == 2
    assert restored.reserved_quantity == 0
    assert restored.committed_quantity == 0

    with db_session.begin():
        prop_logs = list(
            db_session.scalars(
                select(AuditLog)
                .where(
                    AuditLog.entity_type == AuditEntityType.PROPERTY,
                    AuditLog.entity_id == prop_id,
                )
                .order_by(AuditLog.created_at.asc())
            ).all()
        )
        assert [log.action for log in prop_logs] == [
            AuditAction.CREATED,
            AuditAction.SOFT_DELETED,
            AuditAction.RESTORED,
        ]
        assert prop_logs[1].reason == "Temporary audit hold"
        assert prop_logs[2].reason == "Audit hold cleared"

        res_logs = list(
            db_session.scalars(
                select(AuditLog)
                .where(
                    AuditLog.entity_type == AuditEntityType.RESERVATION,
                    AuditLog.entity_id == res_id,
                )
                .order_by(AuditLog.created_at.asc())
            ).all()
        )
        assert [log.action for log in res_logs] == [
            AuditAction.CREATED,
            AuditAction.CONFIRMED,
            AuditAction.CANCELLED,
        ]


def test_database_trigger_blocks_physical_delete_during_seven_year_retention(
    db_session: Session,
) -> None:
    """enforce_retention_policy() blocks physical DELETE on retained rows even without FKs."""
    unreferenced_prop_id = create_property(
        db_session,
        PropertyCreate(
            sku="PROP-RET-TRIG-1",
            title="Unreferenced Retained Property",
            listing_type=ListingType.RESALE,
            unit_price=Decimal("250000.00"),
            total_quantity=1,
        ),
    ).id
    soft_delete_property(db_session, unreferenced_prop_id, deleted_by="admin-trig")

    linked_prop_id = create_property(
        db_session,
        PropertyCreate(
            sku="PROP-RET-TRIG-2",
            title="Linked Retained Property",
            listing_type=ListingType.RESALE,
            unit_price=Decimal("350000.00"),
            total_quantity=1,
        ),
    ).id
    reservation = create_reservation(
        db_session,
        ReservationCreate(
            customer_id="cust-trig",
            items=[ReservationItemCreate(property_id=linked_prop_id, quantity=1)],
        ),
    )
    res_id = reservation.id
    item_id = reservation.items[0].id

    # Unreferenced property has no FK children, so only the BEFORE DELETE trigger blocks it.
    with pytest.raises(DBAPIError, match="7-year retention policy"):
        with db_session.begin():
            db_session.execute(delete(Property).where(Property.id == unreferenced_prop_id))

    with pytest.raises(DBAPIError, match="7-year retention policy"):
        with db_session.begin():
            db_session.execute(delete(ReservationItem).where(ReservationItem.id == item_id))

    with pytest.raises(DBAPIError, match="7-year retention policy"):
        with db_session.begin():
            db_session.execute(delete(Reservation).where(Reservation.id == res_id))

    with db_session.begin():
        assert (
            db_session.scalar(select(Property).where(Property.id == unreferenced_prop_id))
            is not None
        )
        assert db_session.scalar(select(Reservation).where(Reservation.id == res_id)) is not None
        assert (
            db_session.scalar(select(ReservationItem).where(ReservationItem.id == item_id))
            is not None
        )


def test_audit_logs_permanently_immutable_against_update_and_delete(
    db_session: Session,
) -> None:
    """prevent_audit_log_mutation() blocks both UPDATE and DELETE on audit_logs."""
    prop_id = create_property(
        db_session,
        PropertyCreate(
            sku="PROP-RET-AUDIT",
            title="Audit Immutability Property",
            listing_type=ListingType.RESALE,
            unit_price=Decimal("120000.00"),
            total_quantity=1,
        ),
    ).id

    with db_session.begin():
        audit_id = db_session.scalar(
            select(AuditLog.id).where(
                AuditLog.entity_type == AuditEntityType.PROPERTY,
                AuditLog.entity_id == prop_id,
            )
        )
        assert audit_id is not None

    with pytest.raises(DBAPIError, match="permanently append-only"):
        with db_session.begin():
            db_session.execute(
                update(AuditLog)
                .where(AuditLog.id == audit_id)
                .values(
                    reason="Tampered",
                    retention_until=utc_now() - timedelta(days=365),
                )
            )

    with pytest.raises(DBAPIError, match="permanently append-only"):
        with db_session.begin():
            db_session.execute(delete(AuditLog).where(AuditLog.id == audit_id))

    with db_session.begin():
        persisted = db_session.scalar(select(AuditLog).where(AuditLog.id == audit_id))
        assert persisted is not None
        assert persisted.reason is None


def test_soft_delete_pending_and_confirmed_reservations_releases_stock(
    db_session: Session,
) -> None:
    """Soft-deleting active reservations releases stock and blocks legally closed deals."""
    prop_id = create_property(
        db_session,
        PropertyCreate(
            sku="PROP-RET-SD-RES",
            title="Reservation Soft Delete Building",
            listing_type=ListingType.RENTAL,
            unit_price=Decimal("3500.00"),
            total_quantity=3,
        ),
    ).id

    pending_id = create_reservation(
        db_session,
        ReservationCreate(
            customer_id="cust-sd-1",
            items=[ReservationItemCreate(property_id=prop_id, quantity=1)],
        ),
    ).id
    confirmed_id = create_reservation(
        db_session,
        ReservationCreate(
            customer_id="cust-sd-2",
            items=[ReservationItemCreate(property_id=prop_id, quantity=1)],
        ),
    ).id
    confirm_reservation(db_session, confirmed_id, actor_id="agent-1")

    closed_id = create_reservation(
        db_session,
        ReservationCreate(
            customer_id="cust-sd-3",
            items=[ReservationItemCreate(property_id=prop_id, quantity=1)],
        ),
    ).id
    confirm_reservation(db_session, closed_id, actor_id="agent-1")
    with db_session.begin():
        closed_row = db_session.scalar(select(Reservation).where(Reservation.id == closed_id))
        assert closed_row is not None
        closed_row.legal_closed_at = utc_now()

    # Soft-deleting PENDING releases reserved -> available.
    deleted_pending = soft_delete_reservation(
        db_session,
        pending_id,
        deleted_by="admin-sd",
        reason="Duplicate hold",
    )
    assert deleted_pending.status == ReservationStatus.CANCELLED
    assert deleted_pending.deleted_at is not None
    assert deleted_pending.deleted_by == "admin-sd"

    # Soft-deleting pre-closing CONFIRMED releases committed -> available.
    deleted_confirmed = soft_delete_reservation(
        db_session,
        confirmed_id,
        deleted_by="admin-sd",
        reason="Pre-closing withdrawal",
    )
    assert deleted_confirmed.status == ReservationStatus.CANCELLED
    assert deleted_confirmed.deleted_at is not None

    # Legally closed CONFIRMED reservation cannot be soft-deleted.
    with pytest.raises(RetentionPolicyError):
        soft_delete_reservation(db_session, closed_id, deleted_by="admin-sd")

    prop = get_property_by_id(db_session, prop_id)
    assert prop.available_quantity == 2
    assert prop.reserved_quantity == 0
    assert prop.committed_quantity == 1

    with pytest.raises(ReservationNotFoundError):
        get_reservation_by_id(db_session, pending_id)

    retained = get_reservation_by_id(db_session, pending_id, include_deleted=True)
    assert retained.deleted_at is not None
    assert len(retained.items) == 1
    assert retained.items[0].deleted_at is not None


def test_restore_reservation_checks_inventory_and_creates_fresh_pending_hold(
    db_session: Session,
) -> None:
    """Restoring a deleted reservation checks available stock and issues a fresh PENDING hold."""
    prop_id = create_property(
        db_session,
        PropertyCreate(
            sku="PROP-RET-RST-RES",
            title="Restorable Single Unit",
            listing_type=ListingType.RESALE,
            unit_price=Decimal("425000.00"),
            total_quantity=1,
        ),
    ).id

    res_1_id = create_reservation(
        db_session,
        ReservationCreate(
            customer_id="cust-rst-1",
            items=[ReservationItemCreate(property_id=prop_id, quantity=1)],
        ),
    ).id
    deleted = soft_delete_reservation(
        db_session,
        res_1_id,
        deleted_by="admin-1",
        reason="Accidental delete",
    )
    old_expires_at = deleted.expires_at

    # Another customer claims the last unit while res_1 is deleted.
    res_2_id = create_reservation(
        db_session,
        ReservationCreate(
            customer_id="cust-rst-2",
            items=[ReservationItemCreate(property_id=prop_id, quantity=1)],
        ),
    ).id

    with pytest.raises(InsufficientInventoryError):
        restore_reservation(db_session, res_1_id, actor_id="admin-2")

    still_deleted = get_reservation_by_id(db_session, res_1_id, include_deleted=True)
    assert still_deleted.deleted_at is not None
    assert get_property_by_id(db_session, prop_id).available_quantity == 0

    # Once res_2 cancels, res_1 can be restored as a fresh PENDING hold.
    cancel_reservation(db_session, res_2_id)
    restored = restore_reservation(
        db_session,
        res_1_id,
        ttl_seconds=1200,
        actor_id="admin-2",
        reason="Recovered mistaken deletion",
    )

    assert restored.status == ReservationStatus.PENDING
    assert restored.deleted_at is None
    assert restored.deleted_by is None
    assert restored.cancelled_at is None
    assert restored.expires_at > old_expires_at
    assert len(restored.items) == 1
    assert restored.items[0].deleted_at is None

    prop = get_property_by_id(db_session, prop_id)
    assert prop.available_quantity == 0
    assert prop.reserved_quantity == 1
    assert prop.committed_quantity == 0

    with pytest.raises(RetentionPolicyError):
        restore_reservation(db_session, res_1_id, actor_id="admin-2")

    with db_session.begin():
        logs = list(
            db_session.scalars(
                select(AuditLog)
                .where(
                    AuditLog.entity_type == AuditEntityType.RESERVATION,
                    AuditLog.entity_id == res_1_id,
                )
                .order_by(AuditLog.created_at.asc())
            ).all()
        )
        assert [log.action for log in logs] == [
            AuditAction.CREATED,
            AuditAction.SOFT_DELETED,
            AuditAction.RESTORED,
        ]
        assert logs[2].reason == "Recovered mistaken deletion"

