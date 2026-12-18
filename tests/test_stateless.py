"""Stateless app (ADR 0006): any instance can answer any request, including retries.

Starts two real uvicorn processes on the same database. Covers the spec's
failure segment for Part 14: "A server dies after processing a payment".
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import httpx

from tests.conftest import API_KEY, available, transfer_body

REPO_ROOT = Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def app_instance(name: str, database_url: str):
    """Run one app instance in its own process; yield its base URL and process."""
    port = _free_port()
    env = os.environ | {"CHB_DATABASE_URL": database_url, "CHB_API_KEY": API_KEY,
                        "CHB_INSTANCE_NAME": name, "CHB_LOG_LEVEL": "WARNING"}
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:create_app", "--factory",
         "--host", "127.0.0.1", "--port", str(port), "--no-access-log"],
        cwd=REPO_ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        _wait_until_healthy(base_url)
        yield base_url, process
    finally:
        process.kill()
        process.wait(timeout=10)


def _wait_until_healthy(base_url: str, timeout_s: float = 20.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"{base_url}/health", timeout=1).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise TimeoutError(f"{base_url} did not become healthy")


def _send_500(base_url: str, sender: str, receiver: str) -> httpx.Response:
    return httpx.post(f"{base_url}/transfers", json=transfer_body(sender, receiver, 50_000),
                      headers={"X-API-Key": API_KEY, "Idempotency-Key": "server-died-1"})


def test_retry_on_another_instance_after_a_server_dies(db, clean_db, make_account):
    sender, receiver = make_account(100_000), make_account()
    with app_instance("app-a", clean_db) as (url_a, process_a), \
         app_instance("app-b", clean_db) as (url_b, _):
        first = _send_500(url_a, sender, receiver)
        process_a.kill()  # app-a dies; pretend the customer never saw its answer

        retry = _send_500(url_b, sender, receiver)

    assert first.headers["X-Served-By"] == "app-a"
    assert retry.headers["X-Served-By"] == "app-b"
    assert retry.headers["Idempotent-Replayed"] == "true"
    assert retry.json()["transfer_id"] == first.json()["transfer_id"]
    assert available(db, sender) == 50_000  # debited exactly once
