"""The course's recurring scenario: a customer sends $500, then retries.

"The account is debited, but the app crashes before showing a confirmation.
The customer tries again. What happens?" With an idempotency key and one
database transaction, the answer is: the customer is debited exactly once.
"""

from __future__ import annotations

import threading

from app import idempotency, transfers
from app.schemas import TransferRequest
from tests.conftest import available, transfer_body

FIVE_HUNDRED_DOLLARS = 50_000


def _send(client, sender: str, receiver: str, key: str):
    return client.post("/transfers", json=transfer_body(sender, receiver, FIVE_HUNDRED_DOLLARS),
                       headers={"Idempotency-Key": key})


def _debit_count(client, account_id: str) -> int:
    entries = client.get(f"/accounts/{account_id}/transactions").json()["entries"]
    return sum(1 for e in entries if e["kind"] == "transfer" and e["amount_cents"] < 0)


def test_lost_confirmation_then_retry_debits_once(client, db, make_account):
    """The server committed, but the customer never saw the answer, so they retry."""
    sender, receiver = make_account(100_000), make_account()
    _send(client, sender, receiver, "phone-retry-1")  # response lost: app crashed / timed out

    retry = _send(client, sender, receiver, "phone-retry-1")

    assert retry.status_code == 201
    assert retry.headers["Idempotent-Replayed"] == "true"
    assert available(db, sender) == 100_000 - FIVE_HUNDRED_DOLLARS
    assert _debit_count(client, sender) == 1


def test_crash_before_commit_leaves_nothing_then_retry_succeeds(client, db, make_account,
                                                               monkeypatch):
    """The server dies mid-transfer: the ledger entries and key roll back together."""
    sender, receiver = make_account(100_000), make_account()

    def crash(*_args, **_kwargs):
        raise RuntimeError("simulated crash before commit")

    with monkeypatch.context() as patch:
        patch.setattr(idempotency, "remember", crash)
        assert _send(client, sender, receiver, "crash-1").status_code == 500
    assert available(db, sender) == 100_000  # nothing half-done

    retry = _send(client, sender, receiver, "crash-1")
    assert retry.status_code == 201
    assert "Idempotent-Replayed" not in retry.headers  # it really ran this time
    assert available(db, sender) == 100_000 - FIVE_HUNDRED_DOLLARS


def test_simultaneous_retries_with_same_key_execute_once(db, make_account):
    """Two copies of the request race (double tap, or retry while the first is slow)."""
    sender, receiver = make_account(100_000), make_account()
    request = TransferRequest(**transfer_body(sender, receiver, FIVE_HUNDRED_DOLLARS))
    barrier, results = threading.Barrier(8), []

    def worker():
        barrier.wait()
        results.append(transfers.create_transfer(db, "demo-client", "double-tap", request))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len({r.body["transfer_id"] for r in results}) == 1
    assert sum(not r.replayed for r in results) == 1
    assert available(db, sender) == 100_000 - FIVE_HUNDRED_DOLLARS
