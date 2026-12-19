"""What may and may never be cached (ADR 0015).

The spec's Part 15 failure segment: "A wrong balance appears". These tests pin
the rule that prevents it: balances and every money decision are read from
the ledger on the primary, never from a cache, even when a cache is running.
"""

from __future__ import annotations

import pytest

from app.cache import POLICY, TRANSACTION_HISTORY, Cache, MemoryCache, NeverCache, policy_for
from tests.conftest import available, transfer_body

NEVER = ["available_balance", "posted_balance", "funds_check", "idempotency_answer",
         "account_for_money_movement"]


@pytest.mark.parametrize("kind", NEVER)
def test_money_data_can_never_be_cached(kind):
    store = MemoryCache()
    assert POLICY[kind].cacheable is False and POLICY[kind].why
    with pytest.raises(NeverCache, match="must never be cached"):
        store.put(kind, ("acc_x",), {"available_cents": 60_000})
    with pytest.raises(NeverCache):
        store.get(kind, ("acc_x",))
    with pytest.raises(NeverCache):
        store.invalidate(kind, "acc_x")


def test_data_without_a_policy_cannot_be_cached():
    with pytest.raises(NeverCache, match="has no caching policy"):
        MemoryCache().put("customer_profile", ("cus_1",), {"name": "x"})


def test_history_is_cacheable_for_a_short_time_only():
    policy = policy_for(TRANSACTION_HISTORY)
    assert policy.cacheable and 0 < policy.ttl_s <= 60


class SpyCache(MemoryCache):
    """A working cache that records every call the app makes to it."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, str]] = []

    def get(self, kind, key):
        self.calls.append(("get", kind))
        return super().get(kind, key)

    def put(self, kind, key, value):
        self.calls.append(("put", kind))
        super().put(kind, key, value)

    def version(self, kind, scope):
        self.calls.append(("version", kind))
        return super().version(kind, scope)

    def invalidate(self, kind, scope):
        self.calls.append(("invalidate", kind))
        super().invalidate(kind, scope)


def test_balance_and_transfers_never_read_the_cache(client, make_account):
    """With a cache running, the balance endpoint makes no cache call at all,
    and a transfer only invalidates history after it commits."""
    spy = SpyCache()
    client.app.state.cache = spy
    sender, receiver = make_account(60_000), make_account()

    assert client.get(f"/accounts/{sender}/balance").json()["available_cents"] == 60_000
    assert spy.calls == []

    response = client.post("/transfers", json=transfer_body(sender, receiver, 50_000),
                           headers={"Idempotency-Key": "rent"})
    assert response.status_code == 201
    assert spy.calls == [("invalidate", TRANSACTION_HISTORY)] * 2


def test_a_poisoned_cache_cannot_change_a_money_decision(client, db, make_account):
    """Even if every cache read returned a rich balance, the funds check would not see it."""
    class PoisonedCache(Cache):
        name = "poisoned"

        def _get(self, key):
            return '{"available_cents": 100000000}'

        def _set(self, key, value, ttl_s):
            pass

        def _incr(self, key):
            pass

    client.app.state.cache = PoisonedCache()
    sender, receiver = make_account(60_000), make_account()
    first = client.post("/transfers", json=transfer_body(sender, receiver, 50_000),
                        headers={"Idempotency-Key": "pay-1"})
    second = client.post("/transfers", json=transfer_body(sender, receiver, 50_000),
                         headers={"Idempotency-Key": "pay-2"})
    assert (first.status_code, second.status_code) == (201, 422)
    assert second.json()["error"]["code"] == "insufficient_funds"
    assert client.get(f"/accounts/{sender}/balance").json()["available_cents"] == 10_000
    assert available(db, sender) == 10_000


def test_the_balance_read_does_not_take_a_cache():
    """A design rule a reviewer can see: the balance use case has no cache parameter."""
    import inspect

    from app import reads
    assert "cache" not in inspect.signature(reads.account_balance).parameters
    assert "cache" in inspect.signature(reads.account_history).parameters


def test_wrong_balance_demo_shows_the_failure_and_the_guard(clean_db, capsys, monkeypatch):
    from scripts import wrong_balance_demo

    monkeypatch.setenv("CHB_DATABASE_URL", clean_db)
    wrong_balance_demo.main()
    out = capsys.readouterr().out
    assert "cached copy says $600.00" in out and "ledger says $100.00" in out
    assert "insufficient_funds" in out
    assert "must never be cached" in out

