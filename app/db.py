"""Database access: a tiny connection pool, read routing and schema setup.

The pool is deliberately small and readable. A production system would use a
battle-tested pool (for example psycopg_pool or PgBouncer) instead.

Read routing (ADR 0102): every read states the consistency it needs.

* STRONG   - balances and anything used for a money decision: primary only.
* EVENTUAL - display data such as transaction history: the replica if one is
             configured and reachable, otherwise the primary.

Writes always use the primary.
"""

from __future__ import annotations

import enum
import logging
import queue
import threading
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row

from app.circuit_breaker import CircuitBreaker, CircuitOpen

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
PRIMARY, REPLICA = "primary", "replica"

logger = logging.getLogger("cedar_harbor")


class Consistency(enum.Enum):
    STRONG = "strong"      # must reflect every committed write: primary only
    EVENTUAL = "eventual"  # may lag by a few seconds: replica allowed


def choose_source(consistency: Consistency, has_replica: bool) -> str:
    """The routing rule, kept pure so it is easy to read and to test."""
    if consistency is Consistency.EVENTUAL and has_replica:
        return REPLICA
    return PRIMARY


@dataclass(frozen=True)
class ReadConnection:
    conn: psycopg.Connection
    source: str  # PRIMARY or REPLICA, reported in the X-Read-Source header


class PoolTimeout(RuntimeError):
    """No connection became free in time."""


class ConnectionPool:
    """A fixed-size pool of autocommit connections.

    Callers open explicit transactions with ``conn.transaction()``.
    """

    def __init__(self, conninfo: str, size: int, timeout_s: float = 5.0) -> None:
        self._conninfo = conninfo
        self._timeout_s = timeout_s
        self._slots = threading.BoundedSemaphore(size)
        self._idle: queue.LifoQueue[psycopg.Connection] = queue.LifoQueue()

    @contextmanager
    def connection(self) -> Iterator[psycopg.Connection]:
        """Borrow a connection; it is returned (or discarded if broken) afterwards."""
        if not self._slots.acquire(timeout=self._timeout_s):
            raise PoolTimeout("no database connection available")
        conn = None
        try:
            conn = self._checkout()
            yield conn
        finally:
            if conn is not None:
                self._checkin(conn)
            self._slots.release()

    def close(self) -> None:
        while True:
            try:
                self._idle.get_nowait().close()
            except queue.Empty:
                return

    def _checkout(self) -> psycopg.Connection:
        try:
            conn = self._idle.get_nowait()
        except queue.Empty:
            return self._connect()
        if conn.closed or conn.broken:
            return self._connect()
        return conn

    def _checkin(self, conn: psycopg.Connection) -> None:
        healthy = not (conn.closed or conn.broken)
        if healthy and conn.info.transaction_status == TransactionStatus.IDLE:
            self._idle.put(conn)
        else:
            conn.close()

    def _connect(self) -> psycopg.Connection:
        return psycopg.connect(
            self._conninfo, autocommit=True, row_factory=dict_row, connect_timeout=5
        )


class Database:
    """Entry point for all database access in the app.

    ``primary`` is used directly for writes. Reads go through ``read()``.
    """

    def __init__(self, primary_url: str | None, pool_size: int, replica_url: str | None = None,
                 router=None) -> None:
        if router is not None:
            # V7 (Part 26): more than one region. The primary is wherever the
            # witness says the writer is, and every write carries a fencing token.
            from app.fencing import FencedPool  # local import: fencing builds on this module
            self.primary: ConnectionPool = FencedPool(router, pool_size)
        else:
            self.primary = ConnectionPool(primary_url, pool_size)
        self.replica = ConnectionPool(replica_url, pool_size) if replica_url else None
        # V7: a replica that hangs would make every history read wait for the
        # connect timeout before falling back. After 3 failures in a row, stop
        # trying for 10 s and read from the primary at once (ADR 0102).
        self.replica_breaker = CircuitBreaker("replica", failure_threshold=3, reset_after_s=10.0)

    def close(self) -> None:
        self.primary.close()
        if self.replica:
            self.replica.close()

    @contextmanager
    def read(self, consistency: Consistency) -> Iterator[ReadConnection]:
        """Borrow a connection that satisfies the requested consistency."""
        with ExitStack() as stack:
            yield self._open_for_read(consistency, stack)

    def ping(self) -> dict[str, str]:
        """Reachability of each database: 'ok', 'unreachable' or 'not_configured'."""
        status = {PRIMARY: _ping(self.primary)}
        status[REPLICA] = _ping(self.replica) if self.replica else "not_configured"
        return status

    def _open_for_read(self, consistency: Consistency, stack: ExitStack) -> ReadConnection:
        if choose_source(consistency, self.replica is not None) == REPLICA:
            try:
                self.replica_breaker.before_call()
                conn = stack.enter_context(self.replica.connection())
                self.replica_breaker.record_success()
                return ReadConnection(conn, REPLICA)
            except CircuitOpen:
                pass  # the replica failed recently: do not wait for it again yet
            except (psycopg.OperationalError, PoolTimeout) as exc:
                self.replica_breaker.record_failure()
                # Falling back is safe: the primary is never staler than the replica.
                logger.warning("replica unavailable; reading from primary",
                               extra={"fields": {"error": type(exc).__name__}})
        return ReadConnection(stack.enter_context(self.primary.connection()), PRIMARY)


def _ping(pool: ConnectionPool) -> str:
    try:
        with pool.connection() as conn:
            conn.execute("SELECT 1")
        return "ok"
    except Exception:  # noqa: BLE001 - refused, timed out, or (V7) no writer region right now
        return "unreachable"


def apply_schema(conninfo: str) -> None:
    """Create or update tables, indexes and triggers (idempotent)."""
    with psycopg.connect(conninfo, autocommit=True) as conn:
        conn.execute(SCHEMA_PATH.read_text())
