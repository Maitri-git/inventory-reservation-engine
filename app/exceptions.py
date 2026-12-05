"""Domain exception hierarchy for the Inventory Reservation Engine.

Kept independent of FastAPI and SQLAlchemy so services can raise clear,
framework-agnostic business errors that HTTP handlers map to status codes.
"""

from __future__ import annotations

from typing import Any


class InventoryEngineError(Exception):
    """Base exception for all Inventory Reservation Engine domain errors."""

    error_code: str = "INVENTORY_ENGINE_ERROR"
    default_message: str = "An inventory reservation error occurred."

    def __init__(
        self,
        message: str | None = None,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.message: str = message if message is not None else self.default_message
        self.details: dict[str, Any] | None = details
        super().__init__(self.message)


class PropertyNotFoundError(InventoryEngineError):
    """Raised when a requested property does not exist or has been soft-deleted."""

    error_code = "PROPERTY_NOT_FOUND"
    default_message = "Property not found."


class ReservationNotFoundError(InventoryEngineError):
    """Raised when a requested reservation does not exist or has been soft-deleted."""

    error_code = "RESERVATION_NOT_FOUND"
    default_message = "Reservation not found."


class ReservationConflictError(InventoryEngineError):
    """Base conflict error for reservation state, lock, or availability conflicts."""

    error_code = "RESERVATION_CONFLICT"
    default_message = "Reservation request conflicts with current state."


class InsufficientInventoryError(ReservationConflictError):
    """Raised when available property units cannot satisfy the requested quantity."""

    error_code = "INSUFFICIENT_INVENTORY"
    default_message = "Insufficient available inventory for the requested property."


class ReservationExpiredError(ReservationConflictError):
    """Raised when acting on a reservation whose hold window has expired."""

    error_code = "RESERVATION_EXPIRED"
    default_message = "Reservation hold has expired."


class InvalidReservationStateError(ReservationConflictError):
    """Raised when a requested operation is invalid for the reservation's status."""

    error_code = "INVALID_RESERVATION_STATE"
    default_message = "Operation is not valid for the current reservation state."


class IdempotencyConflictError(ReservationConflictError):
    """Raised when an Idempotency-Key is reused with a different request payload."""

    error_code = "IDEMPOTENCY_CONFLICT"
    default_message = "Idempotency key has already been used with a different payload."


class RetentionPolicyError(InventoryEngineError):
    """Raised when an operation violates soft-delete or 7-year retention rules."""

    error_code = "RETENTION_POLICY_VIOLATION"
    default_message = "Operation violates retention or soft-delete policy."

