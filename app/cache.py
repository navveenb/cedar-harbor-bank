"""Caching, with the bank's rules written down as code (ADR 0015).

The rule that matters most: **available balances, and anything a money
decision reads, are never served from a cache.** A cached balance is a copy
that was true when it was stored. Approving a payment from a copy lets money
leave that is no longer there (the Part 15 failure segment: "A wrong balance
appears").

Every kind of data the app might cache is listed in POLICY. A kind that is not
listed, or is listed as never cacheable, cannot be read from or written to the
cache: the call raises NeverCache. Adding a kind is a code change that a
reviewer sees, with its reason next to it.

Storage sits behind one small interface, so it can change without touching
the use cases:

* NoCache     - caching switched off (the default; V2 behaviour).
* MemoryCache - a dict in this process. Fine for one instance and for tests,
                wrong behind a load balancer: an invalidation on app1 never
                reaches app2's dict (ADR 0014 says no state in process memory).
* RedisCache  - one shared Redis for every instance, through the tiny client
                in app/redis_client.py.

The cache is an optimisation, never a dependency: if Redis is slow or down,
reads go to the database as before ("fail open").
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass

from app.redis_client import RedisClient, RedisError

logger = logging.getLogger("cedar_harbor")

TRANSACTION_HISTORY = "transaction_history"


@dataclass(frozen=True)
class CachePolicy:
    cacheable: bool
    ttl_s: int
    why: str


POLICY: dict[str, CachePolicy] = {
    # Never cached: money decisions read these, or they must commit with the ledger.
    "available_balance": CachePolicy(False, 0, "payments are approved from it; it must include every committed write"),
    "posted_balance": CachePolicy(False, 0, "shown beside the available balance; customers act on it"),
    "funds_check": CachePolicy(False, 0, "read under a row lock inside the transfer's own transaction (ADR 0101)"),
    "idempotency_answer": CachePolicy(False, 0, "stored in the same transaction as the ledger entries (ADR 0011)"),
    "account_for_money_movement": CachePolicy(False, 0, "currency and limits are read under a row lock when money moves"),
    # Cacheable: display data that is already allowed to lag (ADR 0102).
    TRANSACTION_HISTORY: CachePolicy(True, 30, "display only; already read from a replica that may lag; "
                                                "the TTL caps how stale a page can be"),
}


class NeverCache(RuntimeError):
    """Code tried to cache data that the bank's caching rules forbid."""


def policy_for(kind: str) -> CachePolicy:
    policy = POLICY.get(kind)
    if policy is None:
        raise NeverCache(f"'{kind}' has no caching policy; add one to app/cache.py POLICY first")
    if not policy.cacheable:
        raise NeverCache(f"'{kind}' must never be cached: {policy.why}")
    return policy


class Cache:
    """The rules live here; subclasses only store and fetch strings."""

    name = "base"

    def get(self, kind: str, key: tuple) -> dict | None:
        policy_for(kind)
        raw = self._get(_key(kind, key))
        return None if raw is None else json.loads(raw)

    def put(self, kind: str, key: tuple, value: dict) -> None:
        self._set(_key(kind, key), json.dumps(value), policy_for(kind).ttl_s)

    def version(self, kind: str, scope: str) -> int:
        """Current version of everything cached for one scope (an account)."""
        policy_for(kind)
        return int(self._get(_version_key(kind, scope)) or 0)

    def invalidate(self, kind: str, scope: str) -> None:
        """Make every cached item of this scope unreachable by bumping its version.

        Old entries are not deleted one by one (we would have to know every
        page and filter combination); readers simply stop asking for them and
        their TTL removes them.
        """
        policy_for(kind)
        self._incr(_version_key(kind, scope))

    def ping(self) -> str:
        return "ok"

    def close(self) -> None:
        pass

    # Storage primitives for subclasses.
    def _get(self, key: str) -> str | None:
        raise NotImplementedError

    def _set(self, key: str, value: str, ttl_s: int) -> None:
        raise NotImplementedError

    def _incr(self, key: str) -> None:
        raise NotImplementedError


class NoCache(Cache):
    name = "none"

    def _get(self, key: str) -> str | None:
        return None

    def _set(self, key: str, value: str, ttl_s: int) -> None:
        pass

    def _incr(self, key: str) -> None:
        pass

    def ping(self) -> str:
        return "not_configured"


class MemoryCache(Cache):
    """In-process cache. Shown for comparison; do not use behind a load balancer."""

    name = "memory"

    def __init__(self, clock=time.monotonic) -> None:
        self._items: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()
        self._clock = clock

    def _get(self, key: str) -> str | None:
        with self._lock:
            return self._get_unlocked(key)

    def _set(self, key: str, value: str, ttl_s: int) -> None:
        with self._lock:
            self._items[key] = (value, self._clock() + ttl_s)

    def _incr(self, key: str) -> None:
        with self._lock:
            current = int(self._get_unlocked(key) or 0)
            self._items[key] = (str(current + 1), self._clock() + VERSION_TTL_S)

    def _get_unlocked(self, key: str) -> str | None:
        value, expires_at = self._items.get(key, (None, 0.0))
        return value if self._clock() < expires_at else None


# A version key outlives every page it versions (page TTLs are seconds), so an
# expired version can never bring an old page back. It still expires, so idle
# accounts do not keep keys forever.
VERSION_TTL_S = 24 * 3600


class RedisCache(Cache):
    """Shared cache for all app instances. Fails open when Redis misbehaves."""

    name = "redis"

    def __init__(self, url: str, timeout_s: float = 0.1, pause_after_error_s: float = 5.0) -> None:
        self._client = RedisClient(url, timeout_s=timeout_s)
        self._pause_after_error_s = pause_after_error_s
        self._paused_until = 0.0

    def ping(self) -> str:
        try:
            return "ok" if self._client.ping() else "unreachable"
        except RedisError:
            return "unreachable"

    def close(self) -> None:
        self._client.close()

    def _get(self, key: str) -> str | None:
        return self._safely(self._client.get, key)

    def _set(self, key: str, value: str, ttl_s: int) -> None:
        self._safely(self._client.set, key, value, ttl_s)

    def _incr(self, key: str) -> None:
        if self._safely(self._client.incr, key) is not None:
            self._safely(self._client.expire, key, VERSION_TTL_S)

    def _safely(self, operation, *args):
        """Run a Redis call; on any failure, log, skip Redis for a few seconds, return None.

        The pause stops every request from waiting for the same timeout while
        Redis is down: a tiny circuit breaker (V5 has a full one).
        """
        if time.monotonic() < self._paused_until:
            return None
        try:
            return operation(*args)
        except RedisError as exc:
            self._paused_until = time.monotonic() + self._pause_after_error_s
            logger.warning("cache unavailable; using the database",
                           extra={"fields": {"error": str(exc)}})
            return None


def build_cache(redis_url: str | None) -> Cache:
    return RedisCache(redis_url) if redis_url else NoCache()


def _key(kind: str, key: tuple) -> str:
    return ":".join([kind, *("" if part is None else str(part) for part in key)])


def _version_key(kind: str, scope: str) -> str:
    return f"{kind}:{scope}:version"
