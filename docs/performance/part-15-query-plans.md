# Part 15: query plans before and after (V3)

Produced by `python3 -m scripts.perf_lab` on December 19, 2026, on a 4-core cloud
machine with PostgreSQL 16 and the default settings of `scripts/dev_postgres.sh`.
**Illustrative:** your milliseconds will differ. Compare before and after on your machine,
and look at the shape of each plan and the rows it reads and throws away.

The lab builds a synthetic copy of the ledger in its own schema (`perf_lab`): one busy
account with 100,000 entries over 2026, plus 400,000 other transactions. It runs the app's
own history SQL (`app/ledger.py`, `history_query`) and balance SQL (`BALANCE_SQL`) against
that copy, so the plans are the plans the app would get. It never touches the real ledger.

## What to look for

| Query | Before (V2 indexes) | After (V3 index) |
|---|---|---|
| First page of history | Reads all 100,000 of the account's entries, sorts, keeps 50 | Reads the 50 rows it returns |
| February statement | Reads 100,000, discards 92,328 by filter, sorts, keeps 50 | Jumps to February, reads 50 |
| Buffers (8 KB pages touched) | 11,036 | about 210 |
| Time on our machine | 26 to 35 ms | under 0.1 ms |

The "before" row runs the **V3 query** with only the V2 index. V2 itself ordered history by
id and its first page was fast with its own index; V2 had no statement periods. The lab's
point is that a query and its index are designed together:

- **Section 1b, the half-fix.** Keep `ORDER BY id`, add an index on `created_at`. The planner
  ignores the new index, walks the primary key from the newest row and discards 838,802 rows
  before it finds 50 from February. It assumes February rows are spread evenly along the
  ids; they are not, because ids grow with time. Matching the `ORDER BY` to the index fixes
  it.
- **The cost.** The index takes about 47 MB for 1 million entries here and is updated on
  every insert. V3 drops V2's `(account_id, id DESC)` index because the new one covers its
  uses; an index nothing needs still costs every write.

## Partitioning by month

The same rows in a table partitioned by `created_at`, one partition per month plus a
default partition:

- A February statement scans **1 of 13** partitions (partition pruning).
- The balance query sums every entry of the account and scans **13 of 13**. It was slower
  than on the unpartitioned table in our run.

So partitioning helps work bounded by time: statements, archiving or detaching old months,
vacuuming smaller tables. It does not help per-account totals, it forces `created_at` into
every unique key, and someone must create next month's partition before it arrives. V3
therefore shows it in the lab and does **not** partition the live `ledger_entries` table
(ADR 0015, "What would make us reconsider?"). The balance query growing with history is
fixed by a balance snapshot written in the same transaction, a later step, never by a cache.

## Full output

```
Building the lab: 100,000 busy-account entries, 400,000 other transactions (synthetic)...

=== 1. Index lab: history of the busy account ===

BEFORE, first page (V2 indexes only)
-> Limit  rows=50 loops=1
  -> Nested Loop  rows=50 loops=1
    -> Gather Merge  rows=50 loops=1
      -> Sort  rows=690 loops=3
        -> Bitmap Heap Scan on ledger_entries  rows=33333 loops=3
          -> Bitmap Index Scan on ledger_entries_account_history  rows=100000 loops=1
    -> Index Scan on ledger_transactions_pkey  rows=1 loops=50
   time 35.12 ms | buffers 11036 | rows read then discarded 0

AFTER, first page (+ ledger_entries_account_created)
-> Limit  rows=50 loops=1
  -> Nested Loop  rows=50 loops=1
    -> Index Scan on ledger_entries_account_created  rows=50 loops=1
    -> Index Scan on ledger_transactions_pkey  rows=1 loops=50
   time 0.07 ms | buffers 209 | rows read then discarded 0

BEFORE, February statement (V2 indexes only)
-> Limit  rows=50 loops=1
  -> Nested Loop  rows=50 loops=1
    -> Gather Merge  rows=50 loops=1
      -> Sort  rows=691 loops=3
        -> Bitmap Heap Scan on ledger_entries  rows=2557 loops=3  removed by filter=30776
          -> Bitmap Index Scan on ledger_entries_account_history  rows=100000 loops=1
    -> Index Scan on ledger_transactions_pkey  rows=1 loops=50
   time 26.09 ms | buffers 11036 | rows read then discarded 92328

AFTER, February statement (+ ledger_entries_account_created)
-> Limit  rows=50 loops=1
  -> Nested Loop  rows=50 loops=1
    -> Index Scan on ledger_entries_account_created  rows=50 loops=1
    -> Index Scan on ledger_transactions_pkey  rows=1 loops=50
   time 0.07 ms | buffers 210 | rows read then discarded 0

Cost of the fix: the index takes 47.4 MB, and every new entry now updates it.

=== 1b. The half-fix: an index on created_at, query still ordered by id ===

February statement, ORDER BY id DESC
-> Limit  rows=50 loops=1
  -> Nested Loop  rows=50 loops=1
    -> Index Scan on ledger_entries_pkey  rows=50 loops=1  removed by filter=838802
    -> Index Scan on ledger_transactions_pkey  rows=1 loops=50
   time 62.83 ms | buffers 22084 | rows read then discarded 838802
The planner expects February rows to be spread evenly along the ids, so it walks
the primary key from the newest id and discards every newer row. The index
helps only when the query's ORDER BY matches it.

=== 2. Partition lab: the same rows, one partition per month ===

Statement for February: 1 of 13 partitions scanned
-> Limit  rows=50 loops=1
  -> Nested Loop  rows=50 loops=1
    -> Index Scan on ledger_entries_2026_02_account_id_created_at_id_idx  rows=50 loops=1
    -> Memoize  rows=1 loops=50
      -> Index Scan on ledger_transactions_pkey  rows=1 loops=50
   time 0.13 ms | buffers 209 | rows read then discarded 0

Balance (sums every entry): 13 of 13 partitions scanned
-> Aggregate  rows=1 loops=1
  -> Hash Join  rows=100000 loops=1
    -> Seq Scan on ledger_transactions  rows=500000 loops=1
    -> Hash  rows=100000 loops=1
      -> Append  rows=100000 loops=1
        -> Bitmap Heap Scan on ledger_entries_2026_01  rows=8493 loops=1
          -> Bitmap Index Scan on ledger_entries_2026_01_account_id_created_at_id_idx  rows=8493 loops=1
        -> Bitmap Heap Scan on ledger_entries_2026_02  rows=7671 loops=1
          -> Bitmap Index Scan on ledger_entries_2026_02_account_id_created_at_id_idx  rows=7671 loops=1
        -> Bitmap Heap Scan on ledger_entries_2026_03  rows=8493 loops=1
          -> Bitmap Index Scan on ledger_entries_2026_03_account_id_created_at_id_idx  rows=8493 loops=1
        -> Bitmap Heap Scan on ledger_entries_2026_04  rows=8219 loops=1
          -> Bitmap Index Scan on ledger_entries_2026_04_account_id_created_at_id_idx  rows=8219 loops=1
        -> Bitmap Heap Scan on ledger_entries_2026_05  rows=8493 loops=1
          -> Bitmap Index Scan on ledger_entries_2026_05_account_id_created_at_id_idx  rows=8493 loops=1
        -> Bitmap Heap Scan on ledger_entries_2026_06  rows=8220 loops=1
          -> Bitmap Index Scan on ledger_entries_2026_06_account_id_created_at_id_idx  rows=8220 loops=1
        -> Bitmap Heap Scan on ledger_entries_2026_07  rows=8493 loops=1
          -> Bitmap Index Scan on ledger_entries_2026_07_account_id_created_at_id_idx  rows=8493 loops=1
        -> Bitmap Heap Scan on ledger_entries_2026_08  rows=8493 loops=1
          -> Bitmap Index Scan on ledger_entries_2026_08_account_id_created_at_id_idx  rows=8493 loops=1
        -> Bitmap Heap Scan on ledger_entries_2026_09  rows=8219 loops=1
          -> Bitmap Index Scan on ledger_entries_2026_09_account_id_created_at_id_idx  rows=8219 loops=1
        -> Bitmap Heap Scan on ledger_entries_2026_10  rows=8493 loops=1
          -> Bitmap Index Scan on ledger_entries_2026_10_account_id_created_at_id_idx  rows=8493 loops=1
        -> Bitmap Heap Scan on ledger_entries_2026_11  rows=8220 loops=1
          -> Bitmap Index Scan on ledger_entries_2026_11_account_id_created_at_id_idx  rows=8220 loops=1
        -> Bitmap Heap Scan on ledger_entries_2026_12  rows=8493 loops=1
          -> Bitmap Index Scan on ledger_entries_2026_12_account_id_created_at_id_idx  rows=8493 loops=1
        -> Seq Scan on ledger_entries_default  rows=0 loops=1
  -> Seq Scan on ledger_transactions  rows=0 loops=0
   time 429.70 ms | buffers 15589 | rows read then discarded 0
   (the same balance on the unpartitioned table: 274.12 ms)

Partitions help queries bounded by time (statements, archiving old months),
not per-account totals. See docs/performance/part-15-query-plans.md.

Lab schemas dropped.
```

Note: if you run the lab while the dev replica is stopped, the primary may recycle WAL the
replica still needs and the replica can no longer catch up. `bash scripts/dev_postgres.sh
destroy` resets both. In production, replication slots or `wal_keep_size` prevent this.
