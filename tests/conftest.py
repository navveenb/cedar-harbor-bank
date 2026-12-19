"""Shared fixtures. Tests need a throwaway PostgreSQL: see scripts/run_tests.sh."""

from __future__ import annotations

import dataclasses
import itertools
import os
import shutil
import socket
import subprocess
import tempfile
import time
from contextlib import ExitStack

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from app import accounts, ledger
from app.config import Settings
from app.redis_client import RedisClient, RedisError
from app.db import Database, apply_schema
from app.main import create_app

API_KEY = "test-api-key-not-a-secret"
GATEWAY_KEY = "test-gateway-key-not-a-secret"
WEBHOOK_SECRET = "test-webhook-secret-not-a-secret"


@pytest.fixture(scope="session")
def database_url() -> str:
    url = os.environ.get("CHB_TEST_DATABASE_URL")
    if not url:
        pytest.fail("CHB_TEST_DATABASE_URL is not set; run: bash scripts/run_tests.sh")
    return url


@pytest.fixture(scope="session")
def replica_url() -> str:
    """A streaming replica of the test database; tests that need it skip without it."""
    url = os.environ.get("CHB_TEST_REPLICA_URL")
    if not url:
        pytest.skip("no streaming replica: set CHB_TEST_REPLICA_URL (scripts/run_tests.sh does)")
    return url


@pytest.fixture(scope="session")
def redis_server():
    """A throwaway redis-server for the whole test session, stopped by its own pid."""
    binary = shutil.which("redis-server")
    if binary is None:
        pytest.skip("redis-server is not installed")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    workdir = tempfile.mkdtemp(prefix="chb-redis-test-")
    process = subprocess.Popen(
        [binary, "--port", str(port), "--bind", "127.0.0.1", "--dir", workdir,
         "--save", "", "--appendonly", "no"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    url = f"redis://127.0.0.1:{port}/0"
    client = RedisClient(url, timeout_s=0.5)
    deadline = time.monotonic() + 10
    while True:
        try:
            client.ping()
            break
        except RedisError:
            if time.monotonic() > deadline:
                process.kill()
                raise
            time.sleep(0.05)
    client.close()
    yield url
    process.terminate()
    process.wait(timeout=10)
    shutil.rmtree(workdir, ignore_errors=True)


@pytest.fixture
def redis_url(redis_server: str) -> str:
    """The test Redis, emptied before each test."""
    client = RedisClient(redis_server, timeout_s=0.5)
    client.execute("FLUSHALL")
    client.close()
    return redis_server


@pytest.fixture
def clean_db(database_url: str) -> str:
    """A fresh schema for every test (DROP SCHEMA is allowed; row deletes are not)."""
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
        conn.execute("CREATE SCHEMA public")
    apply_schema(database_url)
    with psycopg.connect(database_url, autocommit=True, row_factory=dict_row) as conn:
        with conn.transaction():
            accounts.ensure_internal_accounts(conn)
    return database_url


@pytest.fixture
def db(clean_db: str):
    database = Database(clean_db, pool_size=40)
    yield database
    database.close()


@pytest.fixture
def settings(clean_db: str) -> Settings:
    return Settings(database_url=clean_db, api_key=API_KEY, log_level="WARNING")


@pytest.fixture
def client(settings: Settings):
    with TestClient(create_app(settings), headers={"X-API-Key": API_KEY}) as test_client:
        yield test_client


@pytest.fixture
def client_for(settings: Settings):
    """Factory: client_for(replica_database_url=...) gives a client with changed settings."""
    with ExitStack() as stack:
        def _make(**changes) -> TestClient:
            app = create_app(dataclasses.replace(settings, **changes))
            return stack.enter_context(TestClient(app, headers={"X-API-Key": API_KEY}))
        yield _make


@pytest.fixture
def make_account(db: Database):
    """Factory: make_account(cents) creates a synthetic customer account with that balance."""
    numbers = itertools.count(1)

    def _make(opening_cents: int = 0) -> str:
        number = next(numbers)
        customer_id, account_id = f"cus_test{number}", f"acc_test{number}"
        with db.primary.connection() as conn, conn.transaction():
            accounts.create_customer(conn, customer_id, f"Test Customer {number}",
                                     f"{customer_id}@example.invalid")
            accounts.open_account(conn, account_id, "Test checking", customer_id)
            if opening_cents:
                ledger.deposit(conn, account_id, opening_cents)
        return account_id

    return _make


@pytest.fixture
def gateway_for(clean_db: str):
    """Factory: gateway_for(deliver) gives a TestClient for the rail gateway service.

    ``deliver(body, headers)`` receives each outcome webhook. The gateway's own
    schema is dropped first, like the bank's public schema in clean_db.
    """
    from services.rail_gateway.app import GatewaySettings, create_gateway_app

    with psycopg.connect(clean_db, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS rail_gateway CASCADE")
    with ExitStack() as stack:
        def _make(deliver) -> TestClient:
            settings = GatewaySettings(clean_db, GATEWAY_KEY, WEBHOOK_SECRET)
            app = create_gateway_app(settings, deliver=deliver)
            return stack.enter_context(TestClient(app, headers={"X-Service-Key": GATEWAY_KEY}))
        yield _make


def available(db: Database, account_id: str) -> int:
    with db.primary.connection() as conn:
        return ledger.balance(conn, account_id).available_cents


def transfer_body(from_id: str, to_id: str, cents: int, description: str = "") -> dict:
    return {"from_account_id": from_id, "to_account_id": to_id,
            "amount_cents": cents, "description": description}


def wait_for_replica(primary_url: str, replica_url: str, timeout_s: float = 10.0) -> None:
    """Block until the replica has replayed everything the primary has written so far."""
    with psycopg.connect(primary_url, autocommit=True) as primary:
        target = primary.execute("SELECT pg_current_wal_lsn()::text").fetchone()[0]
    deadline = time.monotonic() + timeout_s
    with psycopg.connect(replica_url, autocommit=True) as replica:
        while not replica.execute(
            "SELECT pg_last_wal_replay_lsn() >= %s::pg_lsn", (target,)
        ).fetchone()[0]:
            if time.monotonic() > deadline:
                raise TimeoutError("replica did not catch up in time")
            time.sleep(0.02)
