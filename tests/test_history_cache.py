"""History pages in a shared Redis cache (V3, ADR 0015), and statement periods."""

from __future__ import annotations

from datetime import date, timedelta

from app.cache import MemoryCache
from tests.conftest import transfer_body

UNREACHABLE_REDIS = "redis://127.0.0.1:1/0"


def _history(client, account_id, **params):
    return client.get(f"/accounts/{account_id}/transactions", params=params)


def test_second_read_is_a_cache_hit(client_for, redis_url, make_account):
    client = client_for(redis_url=redis_url)
    account_id = make_account(1_000)
    first, second = _history(client, account_id), _history(client, account_id)
    assert (first.headers["X-Cache"], first.headers["X-Read-Source"]) == ("miss", "primary")
    assert (second.headers["X-Cache"], second.headers["X-Read-Source"]) == ("hit", "cache")
    assert first.json() == second.json()


def test_without_a_cache_the_header_says_off(client, make_account):
    assert _history(client, make_account(1_000)).headers["X-Cache"] == "off"


def test_a_transfer_invalidates_both_accounts_history(client_for, redis_url, make_account):
    client = client_for(redis_url=redis_url)
    sender, receiver = make_account(10_000), make_account()
    _history(client, sender), _history(client, receiver)  # both now cached
    client.post("/transfers", json=transfer_body(sender, receiver, 2_500),
                headers={"Idempotency-Key": "inv-1"})
    for account_id, amount in ((sender, -2_500), (receiver, 2_500)):
        page = _history(client, account_id)
        assert page.headers["X-Cache"] == "miss"
        assert page.json()["entries"][0]["amount_cents"] == amount


def test_shared_cache_keeps_two_instances_consistent(client_for, redis_url, make_account):
    """app1 caches a page; a transfer through app2 invalidates it for app1 too."""
    app1, app2 = client_for(redis_url=redis_url), client_for(redis_url=redis_url)
    sender, receiver = make_account(10_000), make_account()
    _history(app1, sender)
    app2.post("/transfers", json=transfer_body(sender, receiver, 700),
              headers={"Idempotency-Key": "shared-1"})
    assert _history(app1, sender).json()["entries"][0]["amount_cents"] == -700


def test_in_process_caches_go_stale_behind_a_load_balancer(client_for, make_account):
    """Why V3 uses Redis, not a dict per instance: app2's invalidation never reaches app1."""
    app1, app2 = client_for(), client_for()
    app1.app.state.cache, app2.app.state.cache = MemoryCache(), MemoryCache()
    sender, receiver = make_account(10_000), make_account()
    _history(app1, sender)
    app2.post("/transfers", json=transfer_body(sender, receiver, 700),
              headers={"Idempotency-Key": "stale-1"})
    stale = _history(app1, sender)
    assert stale.headers["X-Cache"] == "hit"
    assert [e["amount_cents"] for e in stale.json()["entries"]] == [10_000]  # the transfer is missing


def test_cached_pages_expire():
    now = [1_000.0]
    store = MemoryCache(clock=lambda: now[0])
    store.put("transaction_history", ("acc_x", "v0"), {"entries": []})
    assert store.get("transaction_history", ("acc_x", "v0")) == {"entries": []}
    now[0] += 31  # the history TTL is 30 seconds
    assert store.get("transaction_history", ("acc_x", "v0")) is None


def test_redis_down_means_slower_not_broken(client_for, make_account):
    """The cache fails open: reads go to the database and health says degraded."""
    client = client_for(redis_url=UNREACHABLE_REDIS)
    sender, receiver = make_account(10_000), make_account()
    history = _history(client, sender)
    assert (history.status_code, history.headers["X-Cache"]) == (200, "miss")
    transfer = client.post("/transfers", json=transfer_body(sender, receiver, 100),
                           headers={"Idempotency-Key": "down-1"})
    assert transfer.status_code == 201
    assert client.get(f"/accounts/{sender}/balance").json()["available_cents"] == 9_900
    health = client.get("/health")
    assert health.status_code == 200
    assert (health.json()["status"], health.json()["cache"]) == ("degraded", "unreachable")


def test_health_reports_the_cache(client_for, redis_url):
    body = client_for(redis_url=redis_url).get("/health").json()
    assert (body["status"], body["cache"]) == ("ok", "ok")


def test_statement_period_filters_by_utc_day(client, make_account):
    account_id = make_account(1_000)
    today = date.today()  # entries are stamped by the database clock (UTC in tests)
    in_period = _history(client, account_id, from_date=str(today - timedelta(days=1)),
                         to_date=str(today + timedelta(days=1)))
    assert len(in_period.json()["entries"]) == 1
    later = _history(client, account_id, from_date=str(today + timedelta(days=2)))
    earlier = _history(client, account_id, to_date=str(today - timedelta(days=2)))
    assert later.json()["entries"] == [] and earlier.json()["entries"] == []


def test_statement_period_must_be_in_order(client, make_account):
    response = _history(client, make_account(), from_date="2026-03-01", to_date="2026-02-01")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_period"


def test_cache_keys_include_the_period(client_for, redis_url, make_account):
    client = client_for(redis_url=redis_url)
    account_id = make_account(1_000)
    _history(client, account_id)
    filtered = _history(client, account_id, from_date="2030-01-01")
    assert filtered.headers["X-Cache"] == "miss" and filtered.json()["entries"] == []
