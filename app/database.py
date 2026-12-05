"""SQLAlchemy 2.0 engine, session factory, and FastAPI database dependency."""

from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.models import Base

# Create the synchronous PostgreSQL engine.
# - pool_pre_ping checks connections before reuse so dropped DB sockets recover cleanly.
# - connect_args sets PostgreSQL's lock_timeout so stalled FOR UPDATE waits fail fast.
# - echo is kept False so SQL statements and parameters are not printed to stdout.
engine = create_engine(
    settings.DATABASE_URL.get_secret_value(),
    pool_pre_ping=True,
    echo=False,
    connect_args={"options": f"-c lock_timeout={settings.LOCK_TIMEOUT_MS}"},
)

# Session factory used to create a fresh SQLAlchemy Session per request or worker cycle.
# - autoflush=False gives services explicit control over when SQL flushes occur.
# - expire_on_commit=False keeps returned ORM fields readable after commit without extra queries.
SessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    expire_on_commit=False,
    class_=Session,
)


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency that provides a database session and guarantees cleanup."""
    db = SessionLocal()
    try:
        yield db
    except Exception:
        # Roll back any uncommitted transaction state if an error bubbles out.
        db.rollback()
        raise
    finally:
        # Always close the session so the underlying connection returns to the pool.
        db.close()


__all__ = ["Base", "SessionLocal", "engine", "get_db"]

