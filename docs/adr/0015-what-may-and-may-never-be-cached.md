# ADR 0015: What may and may never be cached

Status: accepted · Checkpoint V3 · Course part 15 (Stage 4, "make it fast")

## 1. What problem are we solving?
History reads are the most frequent request and they keep growing with the bank. Busy
accounts also make some queries slow. We want lower latency and less database load
without ever showing, or acting on, a wrong balance. The spec's failure segment for this
stage: *"A wrong balance appears."*

## 2. What constraints do we have?
- An available balance used to approve a payment must include every committed write
  (strong consistency, ADR 0102). A copy, however recent, can be wrong.
- Instances are stateless behind a load balancer (ADR 0014): whatever one instance
  invalidates, every other instance must see.
- The cache must never become a dependency: if it is slow or down, the bank still works.
- No new packages at this checkpoint (the course repo stays small and readable).

## 3. What alternatives exist?
- Buy a bigger database first (the wrong architecture: it hides slow queries for a while).
- Cache every read, balances included, with a short TTL (the wrong architecture: see the
  failure segment and `scripts/wrong_balance_demo.py`).
- Fix slow queries first, then cache only data that may be a little stale (chosen).
- In-process cache per instance, or one shared cache (Redis).
- A balance snapshot table, updated in the same transaction as the ledger entries.

## 4. Why did we choose this approach?
**Queries first.** `scripts/perf_lab.py` showed that statement queries on a busy account
read and discarded tens of thousands of rows. One index shaped like the query
(`ledger_entries_account_created` on account, time, id) and an `ORDER BY` that matches it
turned that into reading the 50 rows returned. See
[part-15-query-plans.md](../performance/part-15-query-plans.md).

**Then the cache, with the rules in code** (`app/cache.py`, `POLICY`):

| Data | Cached? | Why |
|---|---|---|
| Available balance | Never | Payments are approved from it |
| Posted balance | Never | Shown beside the available balance; customers act on it |
| Funds check inside a transfer | Never | Read under a row lock in the transfer's own transaction (ADR 0101) |
| Idempotency answer | Never | Stored in the same transaction as the ledger entries (ADR 0011) |
| Account data used when money moves | Never | Currency and limits are read under the row lock |
| Transaction history pages | Yes, 30 seconds | Display only, already allowed to lag (replica, ADR 0102) |

- A kind that is not listed, or is listed as never, raises `NeverCache` on any read or
  write. Adding one is a reviewed code change with its reason next to it.
- The balance use case (`reads.account_balance`) does not even receive the cache.
  `tests/test_cache_rules.py` proves that a balance read makes no cache call, that a
  transfer only invalidates, and that a cache full of fake balances changes nothing.
- **Shared Redis, not a dict per instance**: an invalidation through app2 must reach app1.
  `tests/test_history_cache.py` shows the in-process version serving a stale page.
- **Invalidation by version**: after a transfer commits, each account's history version is
  bumped (`INCR`); readers build keys with the current version, so old pages are never
  read again and expire on their own. Bumping after the commit, never before, stops a
  reader from caching the old page again in between.
- **Fail open**: Redis calls time out after 100 ms; after an error the app skips Redis for
  5 seconds and reads the database. `/health` says `degraded`, not down.
- **A small hand-written Redis client** (`app/redis_client.py`, about 130 lines) instead of
  the `redis` package: no new dependency, and learners can read the whole protocol. The
  `Cache` interface means swapping in the official client later touches one class.

## 5. What are we giving up?
- History can be stale by up to the replica lag plus 30 seconds (a reader can cache a page
  read from a lagging replica). If invalidation fails because Redis is down, the TTL is
  the only limit. The transfer answer, not the history list, confirms a payment.
- One more moving part to run, monitor and secure (Redis has no password here; a real
  bank would use TLS, authentication and a private network).
- Every new write path must invalidate history. Today only transfers do; seed data and
  ledger calls in tests rely on the TTL.
- The new index costs disk, memory and a little time on every insert (about 47 MB for
  1 million lab entries on our machine; illustrative).
- The hand-written client has no pipelining, no TLS, no cluster support.

## 6. What would make us reconsider?
- **Balance reads dominate primary load**, or balance queries slow down as accounts collect
  years of entries (the lab measures this): add a **balance snapshot** maintained by the
  ledger module in the same transaction as the entries, under the same row lock. That is
  exact, not a cache, and it is the next step before any balance ever leaves the primary.
- Cache hit ratio for history stays low (customers rarely reread the same page): remove the
  cache; it costs more than it saves.
- Partitioning ledger entries by month (shown in the lab, not applied to the live table):
  when archiving old months or statement queries over very large tables become the
  problem. It does not help per-account totals, and it changes keys and maintenance.
- We need TLS, authentication, Sentinel or Cluster: replace `app/redis_client.py` with the
  official client behind the same `Cache` interface.

**Exercise.** In `app/cache.py`, mark `available_balance` as cacheable and cache it in
`reads.account_balance`. Which tests fail, and which customer harm does each one describe?
