"""Database access: a tiny connection pool and schema setup.

The pool is deliberately small and readable. A production system would use a
battle-tested pool (for example psycopg_pool or PgBouncer) instead.
"""

from __future__ import annotations

import queue
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row

SCHEMA_PATH = Path(__file__).with_name("schema.sql")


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
    """Entry point for all database access in the app."""

    def __init__(self, primary_url: str, pool_size: int) -> None:
        self.primary = ConnectionPool(primary_url, pool_size)

    def close(self) -> None:
        self.primary.close()

    def ping(self) -> bool:
        """Return True if the primary answers a trivial query."""
        return _ping(self.primary)


def _ping(pool: ConnectionPool) -> bool:
    try:
        with pool.connection() as conn:
            conn.execute("SELECT 1")
        return True
    except (psycopg.Error, PoolTimeout):
        return False


def apply_schema(conninfo: str) -> None:
    """Create or update tables, indexes and triggers (idempotent)."""
    with psycopg.connect(conninfo, autocommit=True) as conn:
        conn.execute(SCHEMA_PATH.read_text())
