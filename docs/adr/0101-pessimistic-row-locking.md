# ADR 0101: Pessimistic row locking for balance checks

Status: accepted · Checkpoint V1 · Course parts 7 and 11

Repo-only ADR (file 0004 at tags v1 to v5). The course teaches locking in Parts 7 and 11
without an ADR of its own, so this record has no course number.

## 1. What problem are we solving?
Two withdrawals of $70 arrive at the same moment from an account holding $100. Each checks
the balance, sees $100, and both succeed: the account ends at -$40.

## 2. What constraints do we have?
- The check ("enough money?") and the write must behave as one step.
- Hot accounts (a payroll account, a popular merchant) will see many concurrent requests.
- The design must be easy to explain and test.

## 3. What alternatives exist?
- Pessimistic locking: `SELECT ... FOR UPDATE` on the account rows, then check, then write.
- SERIALIZABLE isolation: let PostgreSQL detect conflicts and retry failed transactions.
- Optimistic locking: a version column on the account, retry on mismatch.
- A single writer per account (a queue per account).

## 4. Why did we choose this approach?
- The account row is locked at the start of every ledger write, so the second request waits,
  then sees the first one's entries (READ COMMITTED takes a fresh snapshot per statement).
- Accounts are locked in id order, so A-to-B and B-to-A transfers cannot deadlock.
- No retry loop is needed, which keeps the code short and the behaviour predictable.
- SERIALIZABLE would also be correct, but every caller would need retry logic for
  serialization failures, and the cause of a retry is harder to teach and to observe.

## 5. What are we giving up?
- Throughput on hot accounts: requests on the same account run one after another.
- Lock waits add latency under contention.

## 6. What would make us reconsider?
- A few very hot accounts becoming a bottleneck (Part 15: hot partitions; split the account
  into sub-accounts or batch its postings).
- Moving to a database without row locks, or to a design with a single writer per account.

The test `tests/test_concurrency.py` fails if `FOR UPDATE` is removed from
`app/accounts.py`. Try it.
