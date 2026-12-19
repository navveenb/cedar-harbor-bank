# ADR 0001: Relational database for the ledger at launch

The chosen design: PostgreSQL with a double-entry, append-only ledger.

Status: accepted · Checkpoint V1 · Course parts 11 and 12

Course ADR-001 (file 0002 at tags v1 to v5). Section 4 also builds the "entries are immutable,
corrected by reversals" half of course ADR-011 (see ADR 0011).

## 1. What problem are we solving?
We need a system of record for money that never loses or invents a cent, and that
can explain every balance from its history.

## 2. What constraints do we have?
- Transfers touch several rows and must be atomic and isolated.
- Auditors and regulators expect a complete, unchangeable history.
- Amounts must be exact: integer cents, never floating point.

## 3. What alternatives exist?
- Relational database (PostgreSQL) with a double-entry ledger.
- A document or key-value NoSQL store holding a balance per account.
- Distributed SQL (for example CockroachDB, Spanner, YugabyteDB).
- A purpose-built ledger database.

## 4. Why did we choose this approach?
- PostgreSQL gives ACID transactions, row locks, constraints and triggers, and is well understood.
- Double entry: every transaction has entries that sum to zero, so money is only ever moved,
  never created. A deferred trigger enforces this at commit, even if app code has a bug.
- Append-only: triggers reject UPDATE, DELETE and TRUNCATE on ledger tables. Mistakes are
  fixed by a reversal, a new transaction that points at the original.
- Two layers: `pending` (holds, such as card authorisations) and `posted` (money that moved).
  Available balance = posted + open hold debits.
- Balances are computed from entries, so there is no second copy that can drift.

## 5. What are we giving up?
- Horizontal write scaling: one primary takes all writes (Part 14 scales reads, not writes).
- Computing balances by summing entries gets slower as history grows; V3 (Part 15) adds
  snapshots and indexes.
- More rows per transfer than a single "balance" column.

## 6. What would make us reconsider?
- Write volume beyond one well-tuned primary, even after partitioning.
- Multi-region active-active requirements (Part 26), where distributed SQL may fit better.
- Balance queries too slow even with snapshots.
