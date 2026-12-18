"""Settings read from environment variables. No secrets live in code."""

from __future__ import annotations

import os
from dataclasses import dataclass

MIN_API_KEY_LENGTH = 16


class ConfigError(RuntimeError):
    """Raised when a required setting is missing or invalid."""


@dataclass(frozen=True)
class Settings:
    database_url: str
    api_key: str
    client_id: str = "demo-client"
    db_pool_size: int = 10
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> "Settings":
        """Build settings from CHB_* environment variables."""
        return cls(
            database_url=_required("CHB_DATABASE_URL"),
            api_key=_api_key(),
            client_id=os.environ.get("CHB_CLIENT_ID", "demo-client"),
            db_pool_size=int(os.environ.get("CHB_DB_POOL_SIZE", "10")),
            log_level=os.environ.get("CHB_LOG_LEVEL", "INFO").upper(),
        )


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"environment variable {name} is required")
    return value


def _api_key() -> str:
    key = _required("CHB_API_KEY")
    if len(key) < MIN_API_KEY_LENGTH:
        raise ConfigError(f"CHB_API_KEY must be at least {MIN_API_KEY_LENGTH} characters")
    return key
