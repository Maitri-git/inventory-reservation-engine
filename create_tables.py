"""Temporary script to initialize database tables from SQLAlchemy models."""

import sys

from sqlalchemy.exc import SQLAlchemyError

from app.database import Base, engine
from app.models import AuditLog, Property, Reservation, ReservationItem

# Keep model imports explicitly referenced so linters do not treat them as unused.
_REGISTERED_MODELS = (Property, Reservation, ReservationItem, AuditLog)


def main() -> None:
    """Create all registered tables in PostgreSQL."""
    try:
        Base.metadata.create_all(bind=engine)
        table_names = ", ".join(Base.metadata.tables.keys())
        print(f"Success: Database tables created or verified ({table_names}).")
    except SQLAlchemyError as exc:
        # Print only the error type and guidance so credentials are never exposed.
        print(
            f"Error: Could not create database tables ({type(exc).__name__}). "
            "Verify PostgreSQL is running and your .env configuration is valid.",
            file=sys.stderr,
        )
        sys.exit(1)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()

