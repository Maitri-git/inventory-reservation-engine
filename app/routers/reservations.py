"""FastAPI router for creating, inspecting, confirming, cancelling, deleting, and restoring reservations."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import get_db
from app.exceptions import (
    IdempotencyConflictError,
    InsufficientInventoryError,
    InvalidReservationStateError,
    InventoryEngineError,
    PropertyNotFoundError,
    ReservationConflictError,
    ReservationExpiredError,
    ReservationNotFoundError,
    RetentionPolicyError,
)
from app.schemas import (
    ReservationCancelRequest,
    ReservationConfirmRequest,
    ReservationCreate,
    ReservationResponse,
)
from app.services import reservation_service

router = APIRouter(prefix="/reservations", tags=["Reservations"])

ActorIdStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
ReasonStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


class ReservationActionRequest(BaseModel):
    """Optional actor and reason metadata for soft-deleting a reservation."""

    model_config = ConfigDict(extra="forbid")

    actor_id: ActorIdStr | None = None
    reason: ReasonStr | None = None


class ReservationRestoreRequest(BaseModel):
    """Optional TTL, actor, and reason metadata for restoring a reservation."""

    model_config = ConfigDict(extra="forbid")

    ttl_seconds: int | None = Field(default=None, gt=0)
    actor_id: ActorIdStr | None = None
    reason: ReasonStr | None = None


def _raise_http_error(exc: Exception) -> HTTPException:
    """Translate domain and database exceptions into safe HTTPException responses."""
    if isinstance(exc, (PropertyNotFoundError, ReservationNotFoundError)):
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": exc.error_code, "message": exc.message},
        )
    # Check ReservationExpiredError before ReservationConflictError (its parent class).
    if isinstance(exc, ReservationExpiredError):
        return HTTPException(
            status_code=status.HTTP_410_GONE,
            detail={"code": exc.error_code, "message": exc.message},
        )
    if isinstance(
        exc,
        (
            InsufficientInventoryError,
            InvalidReservationStateError,
            IdempotencyConflictError,
            ReservationConflictError,
            RetentionPolicyError,
        ),
    ):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.error_code, "message": exc.message},
        )
    if isinstance(exc, InventoryEngineError):
        return HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": exc.error_code, "message": exc.message},
        )
    if isinstance(exc, ValueError):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "VALIDATION_ERROR", "message": str(exc)},
        )
    if isinstance(exc, SQLAlchemyError):
        orig = getattr(exc, "orig", None)
        sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
        if sqlstate == "55P03":
            return HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": "LOCK_TIMEOUT",
                    "message": "Resource is temporarily locked. Please retry.",
                },
            )
        return HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "code": "DATABASE_ERROR",
                "message": "An internal database error occurred.",
            },
        )
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail={"code": "INTERNAL_ERROR", "message": "An unexpected error occurred."},
    )


@router.post(
    "/",
    response_model=ReservationResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a reservation hold",
)
def create_reservation_endpoint(
    payload: ReservationCreate,
    db: Session = Depends(get_db),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    x_actor_id: str | None = Header(default=None, alias="X-Actor-Id"),
) -> ReservationResponse:
    """Create a pending reservation hold across one or more properties."""
    try:
        reservation = reservation_service.create_reservation(
            db,
            payload,
            idempotency_key=idempotency_key,
            actor_id=x_actor_id,
        )
        return ReservationResponse.model_validate(reservation)
    except (InventoryEngineError, ValueError, SQLAlchemyError) as exc:
        raise _raise_http_error(exc) from exc


@router.get(
    "/{reservation_id}",
    response_model=ReservationResponse,
    status_code=status.HTTP_200_OK,
    summary="Get reservation by ID",
)
def get_reservation_endpoint(
    reservation_id: UUID,
    include_deleted: bool = False,
    db: Session = Depends(get_db),
) -> ReservationResponse:
    """Retrieve a reservation by UUID along with its active line items."""
    try:
        reservation = reservation_service.get_reservation_by_id(
            db,
            reservation_id,
            include_deleted=include_deleted,
        )
        return ReservationResponse.model_validate(reservation)
    except (InventoryEngineError, ValueError, SQLAlchemyError) as exc:
        raise _raise_http_error(exc) from exc


@router.post(
    "/{reservation_id}/confirm",
    response_model=ReservationResponse,
    status_code=status.HTTP_200_OK,
    summary="Confirm a pending reservation",
)
def confirm_reservation_endpoint(
    reservation_id: UUID,
    payload: ReservationConfirmRequest | None = None,
    db: Session = Depends(get_db),
    x_actor_id: str | None = Header(default=None, alias="X-Actor-Id"),
) -> ReservationResponse:
    """Confirm an unexpired pending reservation and commit reserved stock."""
    actor_id = (payload.actor_id if payload else None) or x_actor_id
    try:
        reservation = reservation_service.confirm_reservation(
            db,
            reservation_id,
            payload=payload,
            actor_id=actor_id,
        )
        return ReservationResponse.model_validate(reservation)
    except (InventoryEngineError, ValueError, SQLAlchemyError) as exc:
        raise _raise_http_error(exc) from exc


@router.post(
    "/{reservation_id}/cancel",
    response_model=ReservationResponse,
    status_code=status.HTTP_200_OK,
    summary="Cancel a pending or confirmed reservation",
)
def cancel_reservation_endpoint(
    reservation_id: UUID,
    payload: ReservationCancelRequest | None = None,
    db: Session = Depends(get_db),
    x_actor_id: str | None = Header(default=None, alias="X-Actor-Id"),
) -> ReservationResponse:
    """Cancel a pending or pre-closing confirmed reservation and release stock."""
    actor_id = (payload.actor_id if payload else None) or x_actor_id
    try:
        reservation = reservation_service.cancel_reservation(
            db,
            reservation_id,
            payload=payload,
            actor_id=actor_id,
        )
        return ReservationResponse.model_validate(reservation)
    except (InventoryEngineError, ValueError, SQLAlchemyError) as exc:
        raise _raise_http_error(exc) from exc


@router.delete(
    "/{reservation_id}",
    response_model=ReservationResponse,
    status_code=status.HTTP_200_OK,
    summary="Soft-delete a reservation",
)
def soft_delete_reservation_endpoint(
    reservation_id: UUID,
    payload: ReservationActionRequest | None = None,
    db: Session = Depends(get_db),
    x_actor_id: str | None = Header(default=None, alias="X-Actor-Id"),
) -> ReservationResponse:
    """Soft-delete a reservation while releasing any held or committed stock."""
    deleted_by = (payload.actor_id if payload else None) or x_actor_id
    reason = payload.reason if payload else None
    try:
        reservation = reservation_service.soft_delete_reservation(
            db,
            reservation_id,
            deleted_by=deleted_by,
            reason=reason,
        )
        return ReservationResponse.model_validate(reservation)
    except (InventoryEngineError, ValueError, SQLAlchemyError) as exc:
        raise _raise_http_error(exc) from exc


@router.post(
    "/{reservation_id}/restore",
    response_model=ReservationResponse,
    status_code=status.HTTP_200_OK,
    summary="Restore a soft-deleted reservation",
)
def restore_reservation_endpoint(
    reservation_id: UUID,
    payload: ReservationRestoreRequest | None = None,
    db: Session = Depends(get_db),
    x_actor_id: str | None = Header(default=None, alias="X-Actor-Id"),
) -> ReservationResponse:
    """Restore a soft-deleted reservation as a fresh PENDING hold if stock is available."""
    actor_id = (payload.actor_id if payload else None) or x_actor_id
    reason = payload.reason if payload else None
    ttl_seconds = payload.ttl_seconds if payload else None
    try:
        reservation = reservation_service.restore_reservation(
            db,
            reservation_id,
            ttl_seconds=ttl_seconds,
            actor_id=actor_id,
            reason=reason,
        )
        return ReservationResponse.model_validate(reservation)
    except (InventoryEngineError, ValueError, SQLAlchemyError) as exc:
        raise _raise_http_error(exc) from exc
