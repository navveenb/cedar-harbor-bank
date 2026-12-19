"""V8 (Part 32): releases, and Part 32's failure segment "a deployment corrupts transaction records".

The layers that catch a bad release, each tested on its own:
the database refuses edits; the business checks see what got past; the
history fingerprint shows rewritten history; the canary rule rolls back; a
correction is a reversal and a re-post, never an edit.
"""

from __future__ import annotations

import psycopg
import pytest

from app import business_checks, corrections, ledger
from app.db import apply_schema
from scripts import canary
from tests.conftest import available, transfer_body

RELEASE_DEMO = "scripts/release_demo"


def _sql(name: str) -> str:
    from scripts.quality.complexity import ROOT
    return (ROOT / RELEASE_DEMO / name).read_text()


def _checks(db) -> dict[str, int]:
    with db.primary.connection() as conn:
        return {c.name: c.count for c in business_checks.run_all(conn)}


def test_every_answer_names_its_release(client_for):
    client = client_for(release="8.1")
    assert client.get("/health").json()["release"] == "8.1"
    assert client.get("/health").headers["X-Release"] == "8.1"


def test_a_release_whose_history_fails_answers_500(client_for, make_account):
    client = client_for(release_faults="history_errors")
    account = make_account(1_000)
    assert client.get(f"/v1/accounts/{account}/transactions").status_code == 500
    assert client.get(f"/v1/accounts/{account}/balance").status_code == 200


def test_a_release_that_moves_double_is_green_on_http_and_red_in_the_business_check(
        client_for, db, make_account):
    client = client_for(release_faults="transfer_double_amount")
    alice, bob = make_account(100_000), make_account()
    answer = client.post("/v1/transfers", json=transfer_body(alice, bob, 1_500),
                         headers={"Idempotency-Key": "bad-release"})
    assert answer.status_code == 201 and answer.json()["amount_cents"] == 1_500
    assert available(db, alice) == 97_000  # the ledger moved $30.00
    assert _checks(db)["confirmed_amount_mismatch"] == 1
    assert _checks(db)["unbalanced_ledger"] == 0  # balanced, and still wrong


def test_a_correction_is_a_reversal_and_a_re_post_never_an_edit(client_for, db, make_account):
    client = client_for(release_faults="transfer_double_amount")
    alice, bob = make_account(100_000), make_account()
    transfer_id = client.post("/v1/transfers", json=transfer_body(alice, bob, 1_500),
                              headers={"Idempotency-Key": "fix-me"}).json()["transfer_id"]
    with db.primary.connection() as conn:
        history = business_checks.ledger_digest(conn)
        fixed, for_a_person = corrections.correct_amount_mismatches(conn, "release rolled back")
        assert business_checks.ledger_digest(conn, history.up_to_entry_id) == history
        kinds = [r["kind"] for r in conn.execute(
            "SELECT kind FROM ledger_transactions WHERE id >= %s ORDER BY id", (transfer_id,))]
    assert [(f.transfer_id, f.confirmed_cents, f.moved_cents) for f in fixed] == [(transfer_id, 1_500, 3_000)]
    assert for_a_person == [] and kinds == ["transfer", "reversal", "transfer"]
    assert (available(db, alice), available(db, bob)) == (98_500, 1_500)
    assert _checks(db)["confirmed_amount_mismatch"] == 0


def test_a_correction_the_receiver_cannot_cover_goes_to_a_person(client_for, db, make_account):
    client = client_for(release_faults="transfer_double_amount")
    alice, bob, carol = make_account(100_000), make_account(), make_account()
    client.post("/v1/transfers", json=transfer_body(alice, bob, 1_500), headers={"Idempotency-Key": "x"})
    with db.primary.connection() as conn, conn.transaction():
        ledger.transfer(conn, bob, carol, 3_000, "Bob spent it")
    with db.primary.connection() as conn:
        fixed, for_a_person = corrections.correct_amount_mismatches(conn, "release rolled back")
    assert fixed == [] and len(for_a_person) == 1 and "insufficient" in for_a_person[0]
    assert _checks(db)["confirmed_amount_mismatch"] == 1  # still open, with a person


def test_the_database_refuses_the_plain_update(db, make_account):
    make_account(10_000)
    with db.primary.connection() as conn:
        with pytest.raises(psycopg.errors.RestrictViolation):
            conn.execute(_sql("0804_fix_amounts_without_disable.sql").replace("acc_0%", "acc_test%"))


def test_the_forced_migration_rewrites_history_and_the_checks_see_it(db, make_account):
    """The failure segment: someone switches the trigger off. What still catches it?"""
    alice = make_account(50_000)
    with db.primary.connection() as conn:
        before = business_checks.ledger_digest(conn)
        conn.execute(_sql("0804_fix_amounts.sql").replace("acc_0%", "acc_test%"))
        after = business_checks.ledger_digest(conn, before.up_to_entry_id)
        unbalanced = business_checks.unbalanced_ledger(conn)
    assert after.sha256 != before.sha256 and after.entries == before.entries
    assert unbalanced.count == 1
    assert available(db, alice) == 5_000_000


def test_ledger_digest_ignores_new_entries_and_sees_old_ones(db, make_account):
    alice, bob = make_account(10_000), make_account()
    with db.primary.connection() as conn:
        before = business_checks.ledger_digest(conn)
        with conn.transaction():
            ledger.transfer(conn, alice, bob, 100)
        assert business_checks.ledger_digest(conn, before.up_to_entry_id) == before
        assert business_checks.ledger_digest(conn).entries == before.entries + 2


def test_a_v7_database_upgrades_to_the_interest_kind(clean_db):
    """The V8 schema change on an existing database: the old CHECK is replaced NOT VALID,
    then validated, once (expand and contract, ADR 0018)."""
    with psycopg.connect(clean_db, autocommit=True) as conn:
        conn.execute("ALTER TABLE ledger_transactions DROP CONSTRAINT ledger_transactions_kind_check")
        conn.execute("ALTER TABLE ledger_transactions ADD CONSTRAINT ledger_transactions_kind_check"
                     " CHECK (kind IN ('deposit', 'transfer', 'hold', 'hold_capture', 'hold_release',"
                     " 'reversal'))")
    apply_schema(clean_db)
    apply_schema(clean_db)  # runs once: the second time changes nothing
    with psycopg.connect(clean_db, autocommit=True) as conn:
        definition = conn.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint"
                                  " WHERE conname = 'ledger_transactions_kind_check'").fetchone()[0]
        validated = conn.execute("SELECT convalidated FROM pg_constraint"
                                 " WHERE conname = 'ledger_transactions_kind_check'").fetchone()[0]
    assert "interest" in definition and validated


# ---------------------------------------------------------------- the canary rule


def _observed(requests: int, errors: int, latency_ms: float) -> canary.Observed:
    return canary.Observed(requests, errors, [latency_ms] * requests)


@pytest.mark.parametrize("canary_obs, checks_after, unchanged, promote", [
    (_observed(100, 0, 40), {"unbalanced_ledger": 0}, True, True),
    (_observed(100, 30, 40), {"unbalanced_ledger": 0}, True, False),       # errors
    (_observed(100, 0, 900), {"unbalanced_ledger": 0}, True, False),       # slow
    (_observed(100, 0, 40), {"confirmed_amount_mismatch": 3}, True, False),  # money wrong, HTTP green
    (_observed(100, 0, 40), {"unbalanced_ledger": 0}, False, False),       # history rewritten
])
def test_the_canary_rule(canary_obs, checks_after, unchanged, promote):
    observed = {"stable": _observed(400, 0, 40), "canary": canary_obs}
    verdict = canary.judge("8.x", observed, {"unbalanced_ledger": 0}, checks_after, unchanged)
    assert verdict.promote is promote
