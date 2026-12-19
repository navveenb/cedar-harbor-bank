"""Simultaneous withdrawals cannot overdraw an account (row locking, ADR 0101)."""

from __future__ import annotations

import threading
import time
from contextlib import ExitStack

import pytest

from app import ledger, transfers
from app.schemas import TransferRequest
from tests.conftest import available, transfer_body


def _open_connections_ahead(db, count: int) -> None:
    """Connect before the race starts, so connection setup does not space the threads out."""
    with ExitStack() as stack:
        for _ in range(count):
            stack.enter_context(db.primary.connection())


def _run_concurrently(db, requests: list[TransferRequest], key_prefix: str = "key") -> list[int]:
    """Send all requests at the same moment; return their HTTP-style status codes."""
    _open_connections_ahead(db, len(requests))
    barrier, statuses = threading.Barrier(len(requests)), []

    def worker(index: int, request: TransferRequest):
        barrier.wait()
        result = transfers.create_transfer(db, "demo-client", f"{key_prefix}-{index}", request)
        statuses.append(result.status_code)

    threads = [threading.Thread(target=worker, args=pair) for pair in enumerate(requests)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return statuses


@pytest.fixture
def wide_race_window(monkeypatch):
    """Pause between the funds check and the commit, as a slow server might.

    Without this pause the race window is so small that a missing lock can go
    unnoticed in a test. With it, removing FOR UPDATE makes this test fail.
    """
    original = ledger._require_available_funds

    def slow_check(*args, **kwargs):
        original(*args, **kwargs)
        time.sleep(0.05)

    monkeypatch.setattr(ledger, "_require_available_funds", slow_check)


@pytest.mark.parametrize("attempt", range(5))
def test_two_simultaneous_withdrawals_cannot_overdraw(db, make_account, wide_race_window, attempt):
    account, shop_a, shop_b = make_account(10_000), make_account(), make_account()
    statuses = _run_concurrently(db, [
        TransferRequest(**transfer_body(account, shop_a, 7_000)),
        TransferRequest(**transfer_body(account, shop_b, 7_000)),
    ], key_prefix=f"attempt-{attempt}")
    assert sorted(statuses) == [201, 422]
    assert available(db, account) == 3_000


def test_many_simultaneous_withdrawals_stop_at_zero(db, make_account):
    account, shop = make_account(10_000), make_account()
    request = TransferRequest(**transfer_body(account, shop, 1_000))
    statuses = _run_concurrently(db, [request] * 25)
    assert statuses.count(201) == 10
    assert statuses.count(422) == 15
    assert available(db, account) == 0


def test_opposite_transfers_do_not_deadlock(db, make_account):
    """A->B and B->A at the same time: ordered locking prevents a deadlock."""
    a, b = make_account(50_000), make_account(50_000)
    requests = [TransferRequest(**transfer_body(a, b, 100)),
                TransferRequest(**transfer_body(b, a, 100))] * 10
    assert _run_concurrently(db, requests) == [201] * 20
    assert available(db, a) + available(db, b) == 100_000
