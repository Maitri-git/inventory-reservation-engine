"""PostgreSQL integration tests for property management, soft deletion, and restoration."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.exceptions import (
    InsufficientInventoryError,
    PropertyNotFoundError,
    ReservationConflictError,
    RetentionPolicyError,
)
from app.models import (
    AuditAction,
    AuditEntityType,
    AuditLog,
    Property,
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
    update_property,
)
from app.services.reservation_service import (
    cancel_reservation,
    confirm_reservation,
    create_reservation,
)


def _add_seven_years(dt: datetime) -> datetime:
    """Compute the exact 7-calendar-year retention boundary for a timestamp."""
    try:
        return dt.replace(year=dt.year + 7)
    except ValueError:
        return dt.replace(year=dt.year + 7, day=28)


def test_create_property_initializes_inventory_and_rejects_duplicate_sku(
    db_session: Session,
) -> None:
    """Creating a property initializes stock counters, retention_until, and CREATED audit log."""
    payload = PropertyCreate(
        sku="PROP-TEST-001",
        title="Oceanfront Condo",
        listing_type=ListingType.RESALE,
        unit_price=Decimal("450000.00"),
        total_quantity=4,
        is_active=True,
    )
    prop = create_property(db_session, payload, actor_id="admin-1")
    prop_id = prop.id

    assert prop.sku == "PROP-TEST-001"
    assert prop.total_quantity == 4
    assert prop.available_quantity == 4
    assert prop.reserved_quantity == 0
    assert prop.committed_quantity == 0
    assert (
        prop.available_quantity + prop.reserved_quantity + prop.committed_quantity
        == prop.total_quantity
    )
    assert prop.deleted_at is None
    expected_retention = _add_seven_years(prop.created_at)
    assert prop.retention_until >= expected_retention
    assert prop.retention_until - expected_retention < timedelta(seconds=5)

    with pytest.raises(ReservationConflictError):
        create_property(db_session, payload, actor_id="admin-1")

    with db_session.begin():
        logs = list(
            db_session.scalars(
                select(AuditLog).where(
                    AuditLog.entity_type == AuditEntityType.PROPERTY,
                    AuditLog.entity_id == prop_id,
                    AuditLog.action == AuditAction.CREATED,
                )
            ).all()
        )
        assert len(logs) == 1
        assert logs[0].actor_id == "admin-1"
        assert logs[0].previous_state is None
        assert logs[0].new_state["sku"] == "PROP-TEST-001"


def test_get_and_list_properties_with_filters_and_pagination(
    db_session: Session,
) -> None:
    """Retrieve single properties and list with listing_type, is_active, and pagination."""
    p1_id = create_property(
        db_session,
        PropertyCreate(
            sku="PROP-LIST-001",
            title="Resale Villa",
            listing_type=ListingType.RESALE,
            unit_price=Decimal("600000.00"),
            total_quantity=1,
            is_active=True,
        ),
    ).id
    p2_id = create_property(
        db_session,
        PropertyCreate(
            sku="PROP-LIST-002",
            title="Active Rental Loft",
            listing_type=ListingType.RENTAL,
            unit_price=Decimal("3200.00"),
            total_quantity=5,
            is_active=True,
        ),
    ).id
    p3_id = create_property(
        db_session,
        PropertyCreate(
            sku="PROP-LIST-003",
            title="Paused Rental Studio",
            listing_type=ListingType.RENTAL,
            unit_price=Decimal("2100.00"),
            total_quantity=2,
            is_active=False,
        ),
    ).id

    fetched = get_property_by_id(db_session, p1_id)
    assert fetched.sku == "PROP-LIST-001"

    with pytest.raises(PropertyNotFoundError):
        get_property_by_id(db_session, uuid.uuid4())

    all_props = list_properties(db_session)
    assert {p.id for p in all_props} == {p1_id, p2_id, p3_id}

    rentals = list_properties(db_session, listing_type=ListingType.RENTAL)
    assert {p.id for p in rentals} == {p2_id, p3_id}

    active_rentals = list_properties(
        db_session,
        listing_type=ListingType.RENTAL,
        is_active=True,
    )
    assert [p.id for p in active_rentals] == [p2_id]

    page_one = list_properties(db_session, limit=2, offset=0)
    page_two = list_properties(db_session, limit=2, offset=2)
    assert len(page_one) == 2
    assert len(page_two) == 1
    assert {p.id for p in page_one + page_two} == {p1_id, p2_id, p3_id}


def test_update_property_rebalances_inventory_and_logs_audit(
    db_session: Session,
) -> None:
    """Updating total_quantity rebalances available stock while respecting allocated units."""
    prop_id = create_property(
        db_session,
        PropertyCreate(
            sku="PROP-UPD-001",
            title="Garden Townhouse",
            listing_type=ListingType.RESALE,
            unit_price=Decimal("200000.00"),
            total_quantity=5,
        ),
    ).id

    create_reservation(
        db_session,
        ReservationCreate(
            customer_id="customer-upd",
            items=[ReservationItemCreate(property_id=prop_id, quantity=2)],
        ),
    )

    updated = update_property(
        db_session,
        prop_id,
        title="Renovated Garden Townhouse",
        unit_price=Decimal("225000.00"),
        total_quantity=7,
        is_active=False,
        actor_id="admin-2",
        reason="Added 2 units after phase release",
    )

    assert updated.title == "Renovated Garden Townhouse"
    assert updated.unit_price == Decimal("225000.00")
    assert updated.total_quantity == 7
    assert updated.available_quantity == 5
    assert updated.reserved_quantity == 2
    assert updated.committed_quantity == 0
    assert updated.is_active is False
    assert (
        updated.available_quantity + updated.reserved_quantity + updated.committed_quantity
        == updated.total_quantity
    )

    # Cannot reduce total_quantity below currently reserved + committed (2).
    with pytest.raises(InsufficientInventoryError):
        update_property(db_session, prop_id, total_quantity=1, actor_id="admin-2")

    still_valid = get_property_by_id(db_session, prop_id)
    assert still_valid.total_quantity == 7
    assert still_valid.available_quantity == 5

    with db_session.begin():
        update_logs = list(
            db_session.scalars(
                select(AuditLog).where(
                    AuditLog.entity_type == AuditEntityType.PROPERTY,
                    AuditLog.entity_id == prop_id,
                    AuditLog.action == AuditAction.UPDATED,
                )
            ).all()
        )
        assert len(update_logs) == 1
        assert update_logs[0].actor_id == "admin-2"
        assert update_logs[0].reason == "Added 2 units after phase release"
        assert update_logs[0].previous_state is not None
        assert update_logs[0].previous_state["total_quantity"] == 5
        assert update_logs[0].new_state["total_quantity"] == 7


def test_soft_delete_and_restore_property_preserves_db_row_and_audits(
    db_session: Session,
) -> None:
    """Soft-deleting hides the property without physical DELETE and restore brings it back."""
    prop_id = create_property(
        db_session,
        PropertyCreate(
            sku="PROP-DEL-001",
            title="Penthouse Suite",
            listing_type=ListingType.RESALE,
            unit_price=Decimal("950000.00"),
            total_quantity=2,
        ),
    ).id

    deleted = soft_delete_property(
        db_session,
        prop_id,
        deleted_by="admin-del",
        reason="Temporarily withdrawn",
    )
    assert deleted.deleted_at is not None
    assert deleted.deleted_by == "admin-del"
    expected_retention = _add_seven_years(deleted.deleted_at)
    assert deleted.retention_until >= expected_retention
    assert deleted.retention_until - expected_retention < timedelta(seconds=5)

    # Normal lookups hide soft-deleted properties.
    with pytest.raises(PropertyNotFoundError):
        get_property_by_id(db_session, prop_id)
    assert all(p.id != prop_id for p in list_properties(db_session))

    # Row remains physically persisted in PostgreSQL.
    hidden = get_property_by_id(db_session, prop_id, include_deleted=True)
    assert hidden.id == prop_id
    assert hidden.deleted_at is not None

    with db_session.begin():
        raw_row = db_session.scalar(select(Property).where(Property.id == prop_id))
        assert raw_row is not None

    restored = restore_property(
        db_session,
        prop_id,
        actor_id="admin-res",
        reason="Relisted by owner",
    )
    assert restored.deleted_at is None
    assert restored.deleted_by is None
    assert get_property_by_id(db_session, prop_id).sku == "PROP-DEL-001"

    with db_session.begin():
        logs = list(
            db_session.scalars(
                select(AuditLog)
                .where(
                    AuditLog.entity_type == AuditEntityType.PROPERTY,
                    AuditLog.entity_id == prop_id,
                )
                .order_by(AuditLog.created_at.asc())
            ).all()
        )
        actions = [log.action for log in logs]
        assert actions == [
            AuditAction.CREATED,
            AuditAction.SOFT_DELETED,
            AuditAction.RESTORED,
        ]
        assert logs[1].reason == "Temporarily withdrawn"
        assert logs[2].reason == "Relisted by owner"


def test_soft_delete_blocked_with_active_stock_and_invalid_operations_rejected(
    db_session: Session,
) -> None:
    """Reject deleting properties with reserved/committed stock and invalid state ops."""
    prop_id = create_property(
        db_session,
        PropertyCreate(
            sku="PROP-GUARD-001",
            title="Guarded Listing",
            listing_type=ListingType.RESALE,
            unit_price=Decimal("310000.00"),
            total_quantity=2,
        ),
    ).id

    # Cannot restore a property that is not soft-deleted.
    with pytest.raises(RetentionPolicyError):
        restore_property(db_session, prop_id, actor_id="admin-1")

    res_id = create_reservation(
        db_session,
        ReservationCreate(
            customer_id="customer-guard",
            items=[ReservationItemCreate(property_id=prop_id, quantity=1)],
        ),
    ).id

    # Blocked while reserved_quantity > 0.
    with pytest.raises(RetentionPolicyError):
        soft_delete_property(db_session, prop_id, deleted_by="admin-1")

    # Blocked while committed_quantity > 0.
    confirm_reservation(db_session, res_id)
    with pytest.raises(RetentionPolicyError):
        soft_delete_property(db_session, prop_id, deleted_by="admin-1")

    # Once released via cancellation, soft deletion succeeds.
    cancel_reservation(db_session, res_id, reason="Client withdrew offer")
    deleted = soft_delete_property(db_session, prop_id, deleted_by="admin-1")
    assert deleted.deleted_at is not None

    # Cannot soft-delete or update an already soft-deleted property.
    with pytest.raises(PropertyNotFoundError):
        soft_delete_property(db_session, prop_id, deleted_by="admin-1")
    with pytest.raises(PropertyNotFoundError):
        update_property(db_session, prop_id, title="Should Fail")

    # Invalid negative price / blank title rejected on active property.
    active_id = create_property(
        db_session,
        PropertyCreate(
            sku="PROP-GUARD-002",
            title="Valid Listing",
            listing_type=ListingType.RENTAL,
            unit_price=Decimal("1500.00"),
            total_quantity=1,
        ),
    ).id
    with pytest.raises(ValueError):
        update_property(db_session, active_id, title="   ")
    with pytest.raises(ValueError):
        update_property(db_session, active_id, unit_price=Decimal("-10.00"))

