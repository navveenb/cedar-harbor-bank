"""Business-level checks: is the money right? (V7, Part 31)

Part 31's key idea: **a successful API response can still be a failed
banking transaction.** HTTP metrics say 202 Accepted, 100% green; the
payment then fails at the rail, or sits in "pending" for an hour, or the
customer pressed send twice with two different keys. Only checks on the
bank's own records see that.

Each check is one SQL query on the primary, read-only, cheap enough to run
every minute. Results carry counts and record ids (never names or emails).

| Check                     | Bad when            | Why it matters                                  |
|---------------------------|---------------------|-------------------------------------------------|
| unbalanced_ledger         | any                 | money created or destroyed (the trigger should make it impossible: verify anyway) |
| unreconciled_entries      | any                 | the ledger and the payment records disagree     |
| payments_stuck            | any                 | the customer was told "accepted" and nothing has happened |
| duplicate_attempts        | any                 | the same payment sent twice under two keys      |
| accepted_but_failed       | any                 | the API said yes; the bank did not complete it  |

The daily reconciliation against the payment networks' own statements
(Part 3, "complete by 6 AM Eastern") is a batch job and is not simulated.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import psycopg


@dataclass
class CheckResult:
    name: str
    count: int
    description: str
    action: str
    examples: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.count == 0

    def to_dict(self) -> dict:
        return {"name": self.name, "count": self.count, "ok": self.ok,
                "description": self.description, "action": self.action,
                "examples": self.examples[:10]}


def unbalanced_ledger(conn: psycopg.Connection) -> CheckResult:
    rows = conn.execute(
        "SELECT transaction_id, layer FROM ledger_entries GROUP BY transaction_id, layer"
        " HAVING SUM(amount_cents) <> 0 ORDER BY transaction_id LIMIT 50").fetchall()
    return CheckResult("unbalanced_ledger", len(rows),
                       "ledger transactions whose entries do not sum to zero",
                       "stop money movement; page the ledger owner",
                       [f"txn {r['transaction_id']} ({r['layer']})" for r in rows])


def unreconciled_entries(conn: psycopg.Connection) -> CheckResult:
    """Payments whose status and ledger hold disagree."""
    rows = conn.execute(
        """
        SELECT p.id, p.status, r.kind AS resolution
          FROM payments p
          LEFT JOIN ledger_transactions r ON r.related_transaction_id = p.hold_transaction_id
         WHERE (p.status = 'settled' AND r.kind IS DISTINCT FROM 'hold_capture')
            OR (p.status = 'failed'  AND r.kind IS DISTINCT FROM 'hold_release')
            OR (p.status IN ('pending', 'sent') AND r.kind IS NOT NULL)
         ORDER BY p.id LIMIT 50
        """).fetchall()
    return CheckResult("unreconciled_entries", len(rows),
                       "payments whose status and ledger hold disagree",
                       "freeze the payments; reconcile by hand before any retry",
                       [f"pay_{r['id']} {r['status']} / {r['resolution'] or 'hold open'}"
                        for r in rows])


def payments_stuck(conn: psycopg.Connection, older_than_s: float) -> CheckResult:
    rows = conn.execute(
        "SELECT id, status, EXTRACT(EPOCH FROM now() - created_at)::int AS age_s FROM payments"
        " WHERE status IN ('pending', 'sent') AND created_at < now() - make_interval(secs => %s)"
        " ORDER BY id LIMIT 50", (older_than_s,)).fetchall()
    return CheckResult("payments_stuck", len(rows),
                       f"payments still pending or sent after {older_than_s:g} s",
                       "check the worker, the queue and the rail; reconcile with the rail",
                       [f"pay_{r['id']} {r['status']} {r['age_s']} s" for r in rows])


def duplicate_attempts(conn: psycopg.Connection, window_s: float) -> CheckResult:
    """Same account, payee and amount, close together, under different idempotency keys.

    The same key twice is a safe replay and never shows here. Two keys means
    two payments: maybe the customer really meant it, maybe the app lost its key.
    """
    rows = conn.execute(
        """
        SELECT a.id AS first_id, b.id AS second_id
          FROM payments a
          JOIN payments b ON b.from_account_id = a.from_account_id
                         AND b.beneficiary_id = a.beneficiary_id
                         AND b.amount_cents = a.amount_cents
                         AND b.id > a.id
                         AND b.created_at - a.created_at < make_interval(secs => %s)
         WHERE a.created_at > now() - interval '1 day'
         ORDER BY a.id LIMIT 50
        """, (window_s,)).fetchall()
    return CheckResult("duplicate_attempts", len(rows),
                       f"same account, payee and amount within {window_s:g} s, different keys",
                       "hold the second payment for the customer to confirm",
                       [f"pay_{r['first_id']} and pay_{r['second_id']}" for r in rows])


def accepted_but_failed(conn: psycopg.Connection, stuck_after_s: float) -> CheckResult:
    """The API answered 2xx; the banking transaction did not complete.

    Read from the idempotency table, which keeps every answer we gave, joined
    to what happened next: the payment failed, its event was dead-lettered,
    it is stuck, or a transfer we confirmed has no ledger transaction.
    """
    rows = conn.execute(
        """
        SELECT 'pay_' || p.id AS ref,
               CASE WHEN p.status = 'failed' THEN 'failed: ' || COALESCE(p.failure_reason, '')
                    WHEN d.id IS NOT NULL THEN 'dead-lettered'
                    ELSE 'stuck ' || p.status END AS what
          FROM idempotency_keys k
          JOIN payments p ON p.id = (k.response_body ->> 'payment_id')::bigint
          LEFT JOIN dead_letters d ON d.replayed_at IS NULL
                                  AND (d.payload ->> 'payment_id')::bigint = p.id
         WHERE k.status_code BETWEEN 200 AND 299
           AND (p.status = 'failed' OR d.id IS NOT NULL
                OR (p.status IN ('pending', 'sent')
                    AND p.created_at < now() - make_interval(secs => %(stuck)s)))
        UNION ALL
        SELECT 'transfer ' || (k.response_body ->> 'transfer_id'), 'confirmed, not in the ledger'
          FROM idempotency_keys k
         WHERE k.status_code = 201 AND k.response_body ? 'transfer_id'
           AND NOT EXISTS (SELECT 1 FROM ledger_transactions t
                            WHERE t.id = (k.response_body ->> 'transfer_id')::bigint)
         ORDER BY 1 LIMIT 50
        """, {"stuck": stuck_after_s}).fetchall()
    return CheckResult("accepted_but_failed", len(rows),
                       "requests we answered 2xx whose banking transaction did not complete",
                       "tell each customer; release or reverse; find out why",
                       [f"{r['ref']}: {r['what']}" for r in rows])


def run_all(conn: psycopg.Connection, stuck_after_s: float = 900,
            duplicate_window_s: float = 600) -> list[CheckResult]:
    with conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        return [unbalanced_ledger(conn), unreconciled_entries(conn),
                payments_stuck(conn, stuck_after_s), duplicate_attempts(conn, duplicate_window_s),
                accepted_but_failed(conn, stuck_after_s)]
