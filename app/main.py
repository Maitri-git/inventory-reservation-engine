"""FastAPI application entrypoint, lifespan worker management, and health check."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from app.config import settings
from app.routers import properties, reservations
from app.worker import run_expiration_worker


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Start the background expiration worker on startup and stop it cleanly on shutdown."""
    stop_event = asyncio.Event()
    worker_task = asyncio.create_task(
        run_expiration_worker(
            stop_event,
            poll_interval_seconds=settings.POLL_INTERVAL_SECONDS,
        )
    )
    try:
        yield
    finally:
        stop_event.set()
        try:
            await worker_task
        except asyncio.CancelledError:
            pass


app = FastAPI(
    title="Inventory Reservation Engine",
    version="0.1.0",
    description="Transactional real estate inventory reservation and hold management API.",
    lifespan=lifespan,
)

app.include_router(properties.router)
app.include_router(reservations.router)


@app.exception_handler(Exception)
async def unhandled_exception_handler(_request: Request, _exc: Exception) -> JSONResponse:
    """Return a generic error response without exposing internal details or credentials."""
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "detail": {
                "code": "INTERNAL_ERROR",
                "message": "An unexpected error occurred.",
            }
        },
    )


@app.get("/health", status_code=status.HTTP_200_OK, tags=["Health"])
def health_check() -> dict[str, str]:
    """Basic liveness endpoint."""
    return {"status": "healthy"}

