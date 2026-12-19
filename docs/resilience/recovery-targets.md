# Recovery targets, measured (V7, Part 26)

**RTO** (recovery time objective): how long customers may be unable to do something
after a failure. **RPO** (recovery point objective): how much committed data may be lost,
measured in time. Targets are set per capability, from what customers and the business can
bear, before any architecture is chosen. All targets are illustrative for the simulator.

## Targets

| Capability | RTO | RPO | Where the target comes from |
|---|---|---|---|
| Move money (ledger, payments, idempotency keys) | 30 min | 0 (no committed ledger entry lost) | Part 3, move money: "back within 30 minutes; zero loss of committed ledger entries" |
| Balances | 30 min (read-only sooner) | 0 (they are computed from the ledger) | follows the ledger |
| Transaction history | 30 min | 0 for entries; the view may lag 5 s | Part 3: "new history items visible within 5 seconds" |
| Card authorisations | 30 min | 0 for approvals (they are ledger holds) | follows the ledger; the card network's stand-in rules are not simulated |
| AI call log, fraud features, support cache | 4 h | 1 h | this repo's choice: rebuildable or not money |
| Traces, metrics, logs | best effort | best effort | this repo's choice; audit logs in a real bank need their own targets |

## How the design meets them (ADR 0026)

- **RPO 0**: synchronous replication of the primary to a standby in the second region.
  A commit is confirmed only after the standby has the WAL on disk
  (`synchronous_commit = on`, `synchronous_standby_names = 'west'`).
- **RTO 30 min**: a person declares the regional disaster; `scripts/failover.py` does the
  rest: revoke the lease, fence the old primary (or wait for its lease to run out), promote
  the standby, raise the epoch, grant the lease, apps follow the witness.
- **No conflicting writes**: leases, epochs and the database fence (`app/fencing.py`).

## Measured in the simulator

`python3 -m scripts.failover_demo`, on one machine. The link between the regions adds 15 ms
each way (illustrative). Leases last 2 s; health checks run every 0.25 s, three misses to
declare East lost. Scenario: four writers send $0.01 transfers; the link to West breaks;
East runs on for 0.5 s; East is lost (killed without a clean shutdown); we fail over.

| Replication | Transfer P50 / P99 | Acknowledged writes lost | RPO | RTO (East lost to first transfer in West) |
|---|---|---|---|---|
| Asynchronous | 2.4 ms / 4.4 ms | 214 | 0.52 s | 3.2 s |
| Synchronous | 35.2 ms / 38.1 ms | 0 (4 writers were waiting; none acknowledged) | 0 s | 2.7 s |

Numbers vary a little between runs (lost writes 200 to 260; RTO 2.6 to 3.3 s) and depend
entirely on the machine. The RTO breaks down as: detection 0.5 s (three missed checks),
waiting out the old lease up to 2.5 s (lease 2 s plus a 0.5 s safety margin, less the time
since the last renewal), promotion about 0.1 s, then the writers' next retry.

What the same steps take in production (illustrative):

| Step | Simulator | Production, roughly |
|---|---|---|
| Detect | 0.5 s | 1 to 3 minutes of failed checks from several places |
| Decide (a person declares the disaster) | 0 | 5 to 15 minutes |
| Revoke and wait out the lease | up to 2.5 s | 30 s lease plus margin |
| Fence the old primary | instant or "unreachable" | the same: the lease covers the unreachable case |
| Promote | 0.1 s | seconds to a minute |
| Repoint and verify | next request | minutes: connection pools, DNS or service discovery, smoke tests, partners told |

That is why the target is 30 minutes and not 3 seconds: most of it is people and checks.

## How the targets are proven

- Tests: `tests/test_failover.py` (RPO async > 0 and sync = 0, RTO under 10 s in the
  simulator, the failover steps in order, fencing, conflicting writes, the $500 retry, the
  command-line procedure, the HTTP app following the writer).
- In production: a failover drill on a schedule, timed against the 30 minutes, followed by
  a review of anything that was slow. A target nobody has tested is a guess.

## V8: point-in-time restore (Part 32)

`scripts/bad_deploy_demo.py` measures the last-resort recovery for corrupted records: a
base backup, archived WAL, and a named restore point taken just before a migration
(ADR 0018). On the build machine a restore of the demo's tiny database to the named point
took about 0.3 s, plus the replay of three later requests by their idempotency keys. A
national-scale ledger (terabytes, Part 4) restores in hours, which is why the bank
prevents the damage first (the migration safety gate, the immutability trigger, the
canary) and corrects code bugs by reversal instead. Restore drills, and their measured
time, are a manual item in `scripts/go_live_review.py`.
