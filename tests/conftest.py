"""Pytest configuration and isolated PostgreSQL test database fixtures."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest
from dotenv import dotenv_values
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from app.database import Base
from app.models import AuditLog, Property, Reservation, ReservationItem

# Ensure all four ORM models are registered on Base.metadata.
_REGISTERED_MODELS = (Property, Reservation, ReservationItem, AuditLog)

EXPECTED_TEST_DB_NAME = "inventory_reservation_test_db"
PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_TEST_PATH = PROJECT_ROOT / ".env.test"
TRIGGERS_MIGRATION_PATH = PROJECT_ROOT / "migrations" / "001_retention_and_audit_triggers.sql"


def _load_validated_test_database_url() -> str:
    """Load DATABASE_URL strictly from project-root `.env.test` and verify target DB.

    Never falls back to `.env` or environment variables, and never includes the URL
    or credentials in error messages.
    """
    if not ENV_TEST_PATH.is_file():
        raise RuntimeError(
            "Refusing to run tests: project-root `.env.test` file was not found."
        )

    env_values = dotenv_values(ENV_TEST_PATH)
    raw_url = env_values.get("DATABASE_URL")
    if not raw_url or not str(raw_url).strip():
        raise RuntimeError(
            "Refusing to run tests: `DATABASE_URL` is missing or empty in `.env.test`."
        )

    url_str = str(raw_url).strip()
    try:
        parsed = make_url(url_str)
    except Exception as exc:
        raise RuntimeError(
            "Refusing to run tests: `DATABASE_URL` in `.env.test` could not be parsed."
        ) from exc

    if not parsed.drivername.startswith("postgresql"):
        raise RuntimeError(
            "Refusing to run tests: `.env.test` `DATABASE_URL` must use PostgreSQL."
        )

    if parsed.database != EXPECTED_TEST_DB_NAME:
        raise RuntimeError(
            f"Refusing to run tests: `.env.test` must target `{EXPECTED_TEST_DB_NAME}`, "
            "not another database."
        )

    allowed_hosts = {"localhost", "127.0.0.1", "::1"}
    normalized_host = (parsed.host or "").strip().lower().strip("[]")
    if normalized_host not in allowed_hosts:
        raise RuntimeError(
            "Refusing to run tests: `.env.test` `DATABASE_URL` must target a local "
            "PostgreSQL host (localhost, 127.0.0.1, or ::1)."
        )

    return url_str


_TEST_DATABASE_URL = _load_validated_test_database_url()

# Separate SQLAlchemy test engine; never uses app.database.engine or `.env`.
test_engine = create_engine(
    _TEST_DATABASE_URL,
    pool_pre_ping=True,
    echo=False,
    connect_args={"options": "-c lock_timeout=3000"},
)

TestSessionLocal = sessionmaker(
    bind=test_engine,
    autoflush=False,
    expire_on_commit=False,
    class_=Session,
)


@pytest.fixture(scope="session", autouse=True)
def setup_test_database() -> Generator[None, None, None]:
    """Create all model tables before tests begin and drop them after the session."""
    tables_created = False
    try:
        Base.metadata.drop_all(bind=test_engine)
        Base.metadata.create_all(bind=test_engine)
        triggers_sql = TRIGGERS_MIGRATION_PATH.read_text(encoding="utf-8")
        with test_engine.begin() as conn:
            with conn.connection.cursor() as cur:
                cur.execute(triggers_sql)
        tables_created = True
        yield
    finally:
        if tables_created:
            Base.metadata.drop_all(bind=test_engine)
        test_engine.dispose()


@pytest.fixture(autouse=True)
def cleanup_test_tables(setup_test_database: None) -> Generator[None, None, None]:
    """Truncate test tables after each test so committed writes stay isolated."""
    yield
    table_names = ", ".join(table.name for table in reversed(Base.metadata.sorted_tables))
    if table_names:
        with test_engine.begin() as conn:
            conn.execute(text(f"TRUNCATE TABLE {table_names} RESTART IDENTITY CASCADE"))


@pytest.fixture
def db_session(cleanup_test_tables: None) -> Generator[Session, None, None]:
    """Yield a fresh SQLAlchemy test Session and always roll back and close it."""
    session = TestSessionLocal()
    try:
        yield session
    finally:
        session.rollback()
        session.close()


@pytest.fixture
def session_factory(cleanup_test_tables: None) -> sessionmaker[Session]:
    """Expose TestSessionLocal for multi-session concurrency tests."""
    return TestSessionLocal

