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
    # V7 (Part 26): more than one region. "east=URL,west=URL" plus the witness
    # file that holds the writer's lease (app/fencing.py). With both set, the
    # app writes wherever the witness says and stamps every write with a token.
    region_database_urls: str = ""
    witness_path: str | None = None
    lease_ttl_s: float = 10.0
    # V7 (Part 31): observability. Spans go to this file (JSON lines) when set.
    traces_path: str | None = None
    ops_stuck_after_s: float = 900.0          # a payment pending longer is "stuck"
    ops_duplicate_window_s: float = 600.0     # same payment twice within this: flagged
    # V8 (Part 32): the release this instance runs (X-Release header, /health), and
    # SIMULATED bugs a bad release can carry, for the canary and failure demos only:
    # "history_errors" (history answers 500), "transfer_double_amount" (a transfer
    # moves twice the amount it confirms). Never set in normal runs.
    release: str = "v8"
    release_faults: str = ""
    client_id: str = "demo-client"
    db_pool_size: int = 10
    log_level: str = "INFO"
    # Shown in logs and the X-Served-By header, so you can watch the load balancer.
    instance_name: str = field(default_factory=socket.gethostname)

    def faults(self) -> frozenset[str]:
        """V8: the simulated release bugs switched on (CHB_RELEASE_FAULTS)."""
        return frozenset(part.strip() for part in self.release_faults.split(",") if part.strip())

    def region_urls(self) -> dict[str, str]:
        """{"east": url, "west": url} from CHB_REGION_DATABASE_URLS; empty for one region."""
        pairs = [part.split("=", 1) for part in self.region_database_urls.split(",") if "=" in part]
        return {name.strip(): url.strip() for name, url in pairs}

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
            region_database_urls=os.environ.get("CHB_REGION_DATABASE_URLS", ""),
            witness_path=os.environ.get("CHB_WITNESS_PATH") or None,
            lease_ttl_s=float(os.environ.get("CHB_LEASE_TTL_S", "10")),
            traces_path=os.environ.get("CHB_TRACES_PATH") or None,
            ops_stuck_after_s=float(os.environ.get("CHB_OPS_STUCK_AFTER_S", "900")),
            ops_duplicate_window_s=float(os.environ.get("CHB_OPS_DUPLICATE_WINDOW_S", "600")),
            release=os.environ.get("CHB_RELEASE", "v8"),
            release_faults=os.environ.get("CHB_RELEASE_FAULTS", ""),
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
