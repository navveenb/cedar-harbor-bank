# ADR 0018: How we change the running bank (migration approach)

Status: accepted · Checkpoint V8 · Course parts 18 (the decision) and 32 (the failure segment)

Course ADR-018. Part 18 decided the approach; V8 adds what makes it enforceable in this
repo: a migration safety gate, the history fingerprint, named restore points, the
correction module and a canary. The failure segment for Part 32, *"A deployment corrupts
transaction records"*, runs in `scripts/bad_deploy_demo.py`.

## 1. What problem are we solving?
The bank must keep changing (schema, code, data) while it runs, without a maintenance
window, and without ever losing, doubling or rewriting a committed ledger entry.

## 2. What constraints do we have?
- No maintenance window (instant payments run around the clock).
- Zero lost or doubled entries; entries are never updated or deleted (ADR 0011).
- Tables measured in terabytes at national scale: a migration that rewrites or locks a
  large table is an outage.
- A way back until we decide to give it up.

## 3. What alternatives exist?
Big-bang cutover in a window; stop, copy, start; dual writes from the application; or
small reversible steps: expand and contract, canary releases, and verification by the
ledger's own invariants (chosen in Part 18).

## 4. Why did we choose this approach?
Small reversible steps, each one checked. In this repo:

- **Expand and contract, read by a gate.** `scripts/quality/migration_safety.py` refuses,
  whatever the annotation, any SQL that updates, deletes or truncates ledger rows,
  switches triggers off, or drops a protective trigger. It asks for a person's reviewed
  annotation on steps that lock or destroy (`ADD CONSTRAINT` without `NOT VALID`,
  `SET NOT NULL`, `CREATE INDEX` without `CONCURRENTLY` on a large table, `DROP COLUMN`).
  V8's own schema change follows it: the new ledger kind `interest` replaces the old CHECK
  with `NOT VALID`, then `VALIDATE` (app/schema.sql).
- **The database is the last line.** Ledger rows are immutable by trigger (V1). The
  failure segment's plain `UPDATE` is refused even with the gate bypassed.
- **A named restore point before every migration**, and WAL archiving, so point-in-time
  restore can stop exactly before the bad step. Measured in the simulator: a restore to the
  named point on a fresh server took about 0.3 s (tiny database; production is hours for
  terabytes, which is why it is the last resort).
- **Replay after a restore uses idempotency keys.** Requests accepted after the restore
  point are replayed from the request log with their own keys, so each happens once.
- **Code bugs are corrected forward, never by editing.** Roll the release back, then
  reverse each wrong transaction and re-post the confirmed amount (`app/corrections.py`).
  A reversal the receiver cannot cover goes to a person.
- **Detect what got past.** The business check `confirmed_amount_mismatch` compares what
  we confirmed with what the ledger moved; `ledger_digest` fingerprints entries 1..N
  before a release and checks them after. A canary compares both, and error rate and
  latency, before a release reaches everyone (`scripts/canary.py`).

## 5. What are we giving up?
Weeks of running old and new side by side for big changes; more tooling and rehearsals; a
restore that loses everything after its point unless the request log is kept; storage
for archived WAL. Corrections leave three transactions in the history instead of one
"clean" edit, which is the point.

## 6. What would make us reconsider?
A migration that cannot be done in small steps (a new ledger database: revisit ADR-012 and
use replicate, verify, switch); restore times that no longer fit the recovery targets
(per-partition restores, or a delayed replica); a defect class the migration gate misses.
