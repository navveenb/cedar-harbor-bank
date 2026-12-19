# ADR 0026: Deployment: single region or multi-region

Status: accepted · Checkpoint V7 · Course part 26 (Stage 12, "resilience and multi-region")

Course ADR-026. Numbers marked "simulator" were measured with
`python3 -m scripts.failover_demo` on one machine; every other number is illustrative.

## 1. What problem are we solving?
At 50 million customers a whole cloud region can fail: power, network, a bad change to a
shared control plane. Inside one region we already survive a lost server (Part 14) and a
lost zone (managed by the platform, not simulated). A lost region would stop every
customer from moving money until it comes back, and could lose the last committed
payments. Part 3 set the targets for move money: **back within 30 minutes, zero loss of
committed ledger entries.** The spec's failure segment: *"Two regions accept conflicting
writes."*

## 2. What constraints do we have?
- **RPO 0 for the ledger**: a payment we confirmed must exist after any failover.
- **RTO 30 minutes** for move money; balances read-only sooner is better.
- **One truth per account.** Two regions must never both say yes to money from the same
  account (the $500 retry, now between regions).
- Move money P99 under 2 s (Part 3); the ledger's share of the latency budget is small
  (about 50 ms in Part 6's illustration).
- Distance costs time: a round trip between two US regions is roughly 10 ms for
  neighbouring regions and 60 to 70 ms coast to coast (illustrative; check before quoting).
- Examiners look at resilience through the FFIEC Business Continuity Management booklet
  (regulatory companion v0.3); nothing here claims compliance.
- PostgreSQL stays the ledger database (ADR 0001); no new packages in the course repo.

## 3. What alternatives exist?
| Option | RPO on region loss | RTO | Cost on every write | Risk |
|---|---|---|---|---|
| A. One region, several zones, backups to a second region | minutes (last backup or WAL shipped) | hours: rebuild elsewhere | none | a regional outage is a full outage |
| B. Active-passive, **asynchronous** replication to a second region | seconds of acknowledged payments lost | minutes | none | lost payments must be found and reconciled by hand |
| C. Active-passive, **synchronous** replication to a second region (chosen) | 0 | minutes (a person decides, a script runs) | one cross-region round trip per commit | writes stall when the regions cannot talk |
| D. Active-active, both regions write the same accounts, merge later | conflicts, not loss | seconds | none | conflicting writes: two regions accept the same $500 |
| E. Distributed SQL (Spanner, CockroachDB, YugabyteDB): consensus per range | 0 | seconds, automatic | a quorum round trip per write | new database and skills; revisit of ADR-012 |

## 4. Why did we choose this approach?
**One writer region at a time, synchronous replication of the ledger to a standby in a
second region, failover decided by a person and executed by a script.**

- **Option D is ruled out by the failure segment.** Balances are not mergeable: if East and
  West both approve $500 from a $600 account, no merge rule can undo the overdraft.
  `scripts/failover_demo.py` scene 3 shows it: both regions say yes, $1,000 leaves a $600
  account. Active-active is fine for data that merges (a customer's display name, notes),
  never for money.
- **Synchronous over asynchronous, because Part 3 says zero loss.** Measured in the
  simulator (link 15 ms each way, illustrative): with asynchronous replication a 0.5 s
  partition followed by the loss of East lost **200 to 250 acknowledged transfers (0.52 s of
  writes)**; with synchronous replication it lost **none**. The price: transfer P99 went from
  **about 4 ms to 36 to 38 ms**, one round trip more per commit. That fits inside the 2 s
  target, though it uses most of the ledger's slice of the latency budget.
- **CAP in practice.** During a partition between the regions the ledger chooses
  consistency over availability: East waits for West and does not confirm the payment
  (scene 2: writers stuck, none acknowledged, none lost). The customer sees "try again";
  the retry carries the same idempotency key, so it executes exactly once wherever it lands
  (scene 5). In normal times the trade is latency for consistency (PACELC).
- **Leader election with a lease, and fencing checked by the database** (`app/fencing.py`):
  - A witness holds a lease: one region, one epoch, a time it runs out. Only the holder
    writes; it renews while it can reach the witness.
  - Failover: revoke the lease, fence the old primary if it can be reached (fence row, plus
    read-only by default, then stop it), **wait until the old lease has run out**, promote the
    standby, give it the next epoch, grant it the lease. Apps follow the witness.
  - Every write carries the epoch and the lease's end; a trigger on every table refuses a
    wrong epoch, an expired lease or a fenced database. A paused process that wakes up
    with an old token, or an old primary that comes back, is refused by the database itself.
  - Scene 4: East's last write was accepted 0.7 to 0.8 s **before** West got the lease. No overlap.
- **The witness must survive a region loss.** Here it is a file on one machine (a single
  point of failure, labelled as such). In production: a consensus store with three or five
  voters in three locations (etcd or Consul with Raft, ZooKeeper with ZAB), so a majority
  survives losing any one region; Patroni runs this pattern for PostgreSQL. A managed
  database with cross-region failover is a reasonable buy (ADR-009 thinking).
- **A person declares the regional disaster; a script does the rest.** Failing over a bank
  on a false alarm is costly (in-flight payments, partners to inform), so the decision is
  human. Every step after it is the same each time, timed and logged (`scripts/failover.py`).
  Failover between zones inside a region stays automatic (platform, not simulated).
- **Synchronous to one standby stalls writes when that standby is down.** In production we
  would name two standbys and wait for any one (`synchronous_standby_names = 'ANY 1 (west_a,
  west_b)'`): RPO 0 survives one standby failing. The simulator has one standby.

Recovery targets and the measured simulator numbers: `docs/resilience/recovery-targets.md`.

## 5. What are we giving up?
- **Latency on every write**: one cross-region round trip per commit (simulator: P50
  about 2 ms to about 35 ms).
- **Availability during a partition between regions**: writes wait (CAP). With one sync
  standby, losing West stops East's writes too; two standbys fix that at more cost.
- **Cost**: a second region's database servers and capacity sit mostly idle (roughly double
  the ledger's infrastructure), plus drills, runbooks and people trained to run them.
- **Time to recover is minutes, not seconds**: detection, a person's decision, the lease
  wait, promotion, repointing, checks. The simulator does it in about 3 s; the 30-minute
  target is mostly people and verification.
- **History reads**: in this checkpoint's multi-region mode the app reads from the writer
  (`app/main.py`); a production setup keeps read replicas in both regions.
- **Asynchronous parts still lose data on region loss**: the rail gateway's own data, the
  AI call log and anything not in the synchronous path need their own targets.

## 6. What would make us reconsider?
- Move money P99 approaching 2 s because of cross-region commits, or a third region:
  measure, and look at option E.
- A business need for writes in both regions at once (customers abroad, a regulator's
  locality rule): option E, not D.
- Drills that miss 30 minutes, or show the human decision is the slow part: automate more
  of the decision (with a stricter witness quorum).
- If the regions must sit far apart (coast to coast), the synchronous round trip may be too
  slow: consider synchronous to a nearby region plus asynchronous to a far one.

**Exercise.** In `scripts/failover.py`, remove the "wait out the old lease" step and run
`bash scripts/run_tests.sh tests/test_failover.py -k fencing`. What stops the failover, and
where? Then also pass `wait_out_old_lease=False` in `_grant` and run it again: which
assertion fails, and what would Alice's account look like in each region?
