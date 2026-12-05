"""Application configuration loaded securely from environment variables and .env."""

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Typed application settings loaded from `.env` and process environment."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Stored as SecretStr so credentials are masked in logs, tracebacks, and repr().
    DATABASE_URL: SecretStr

    # Default reservation hold duration (15 minutes) and expiration worker settings.
    RESERVATION_TTL_SECONDS: int = Field(default=900, gt=0)
    POLL_INTERVAL_SECONDS: int = Field(default=15, gt=0)
    LOCK_TIMEOUT_MS: int = Field(default=3000, gt=0)


@lru_cache
def get_settings() -> Settings:
    """Return a cached Settings instance so `.env` is only read once."""
    return Settings()


settings = get_settings()

