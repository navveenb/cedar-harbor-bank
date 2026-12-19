"""Settings read from environment variables. No secrets live in code."""

from __future__ import annotations

import os
import socket
from dataclasses import dataclass, field

MIN_API_KEY_LENGTH = 16


class ConfigError(RuntimeError):
    """Raised when a required setting is missing or invalid."""


@dataclass(frozen=True)
class Settings:
    database_url: str
    api_key: str
    # Optional streaming replica. Only reads that tolerate staleness go there (ADR 0102).
    replica_database_url: str | None = None
    # Optional shared cache (V3). Only data that may be a little stale goes there (ADR 0015).
    redis_url: str | None = None
    # Backpressure (V4): above this many waiting payment events, new payments get 503.
    queue_max_depth: int = 1_000
    # V5: shared secret the rail gateway signs its webhooks with (HMAC-SHA256).
    rail_webhook_secret: str | None = None
    # V6 (Parts 19 to 23): AI, all SIMULATED. Providers to treat as down, and faults
    # to switch on (comma-separated names; see app/ai/models.py and each use case).
    ai_providers_down: str = ""
    ai_faults: str = ""
    fraud_payments_mode: str = "shadow"          # off or shadow (app/ai/fraud.py)
    fraud_feature_max_age_s: int = 26 * 3600     # older batch features: rules decide alone
    kyc_ai_mode: str = "assist"                  # off, shadow or assist (app/ai/kyc.py)
    client_id: str = "demo-client"
    db_pool_size: int = 10
    log_level: str = "INFO"
    # Shown in logs and the X-Served-By header, so you can watch the load balancer.
    instance_name: str = field(default_factory=socket.gethostname)

    @classmethod
    def from_env(cls) -> "Settings":
        """Build settings from CHB_* environment variables."""
        return cls(
            database_url=_required("CHB_DATABASE_URL"),
            api_key=_api_key(),
            replica_database_url=os.environ.get("CHB_REPLICA_DATABASE_URL", "").strip() or None,
            redis_url=os.environ.get("CHB_REDIS_URL", "").strip() or None,
            queue_max_depth=int(os.environ.get("CHB_QUEUE_MAX_DEPTH", "1000")),
            rail_webhook_secret=os.environ.get("CHB_RAIL_WEBHOOK_SECRET") or None,
            ai_providers_down=os.environ.get("CHB_AI_PROVIDERS_DOWN", ""),
            ai_faults=os.environ.get("CHB_AI_FAULTS", ""),
            fraud_payments_mode=_choice("CHB_FRAUD_PAYMENTS_MODE", "shadow", ("off", "shadow")),
            fraud_feature_max_age_s=int(os.environ.get("CHB_FRAUD_FEATURE_MAX_AGE_S", "93600")),
            kyc_ai_mode=_choice("CHB_KYC_AI_MODE", "assist", ("off", "shadow", "assist")),
            client_id=os.environ.get("CHB_CLIENT_ID", "demo-client"),
            db_pool_size=int(os.environ.get("CHB_DB_POOL_SIZE", "10")),
            log_level=os.environ.get("CHB_LOG_LEVEL", "INFO").upper(),
            instance_name=os.environ.get("CHB_INSTANCE_NAME") or socket.gethostname(),
        )


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"environment variable {name} is required")
    return value


def _choice(name: str, default: str, allowed: tuple[str, ...]) -> str:
    value = os.environ.get(name, default).strip().lower()
    if value not in allowed:
        raise ConfigError(f"{name} must be one of {', '.join(allowed)}")
    return value


def _api_key() -> str:
    key = _required("CHB_API_KEY")
    if len(key) < MIN_API_KEY_LENGTH:
        raise ConfigError(f"CHB_API_KEY must be at least {MIN_API_KEY_LENGTH} characters")
    return key
