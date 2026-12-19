"""Performance lab for Part 15: fix slow queries before adding a cache or hardware.

    CHB_DATABASE_URL=... python3 -m scripts.perf_lab [--busy-entries 100000] [--keep]

It builds a synthetic copy of the ledger tables in its own schema (perf_lab),
so it never touches the bank's real ledger (only app/ledger.py writes that).
One busy account gets a year of entries; other accounts add noise. Then:

1. Index lab. Two history queries, using the app's own SQL from
   app/ledger.py: the first page, and a statement period ("entries in
   February, newest first"). We EXPLAIN them with the V2 indexes, add the V3
   index ledger_entries_account_created, and EXPLAIN them again.
   Then the tempting half-fix: an index on created_at while the query still
   orders by id. The planner ignores the index and walks the primary key.
2. Partition lab. The same rows in a table partitioned by month. A one-month
   statement scans one partition; the balance query, which sums all of an
   account's entries, still scans every partition.

The lab schemas are dropped at the end unless --keep is given. Timings depend
on your machine: compare before and after, not absolute numbers.
"""

from __future__ import annotations

import argparse
import os
from dataclasses import dataclass
from datetime import datetime, timezone

import psycopg
from psycopg.rows import dict_row

from app import ledger

BUSY_ACCOUNT = "acc_lab_busy"
YEAR_START = datetime(2026, 1, 1, tzinfo=timezone.utc)
YEAR_END = datetime(2027, 1, 1, tzinfo=timezone.utc)
FEBRUARY = (datetime(2026, 2, 1, tzinfo=timezone.utc), datetime(2026, 3, 1, tzinfo=timezone.utc))
V3_INDEX = "ledger_entries_account_created"


@dataclass(frozen=True)
class PlanSummary:
    execution_ms: float
    buffers: int            # shared blocks hit + read: the work the query did
    rows_removed: int       # rows read and then thrown away by a filter
    indexes: list[str]
    partitions: list[str]
    text: str


def build_lab(conn: psycopg.Connection, busy_entries: int, other_entries: int) -> None:
    """Synthetic ledger copy: plain tables with the V2 indexes only."""
    conn.execute("DROP SCHEMA IF EXISTS perf_lab CASCADE")
    conn.execute("CREATE SCHEMA perf_lab")
    conn.execute("""
        CREATE TABLE perf_lab.ledger_transactions (
            id BIGINT PRIMARY KEY, kind TEXT NOT NULL, description TEXT NOT NULL,
            related_transaction_id BIGINT, created_at TIMESTAMPTZ NOT NULL)""")
    conn.execute("""
        CREATE TABLE perf_lab.ledger_entries (
            id BIGINT NOT NULL, transaction_id BIGINT NOT NULL, account_id TEXT NOT NULL,
            layer TEXT NOT NULL, amount_cents BIGINT NOT NULL, created_at TIMESTAMPTZ NOT NULL)""")
    total = busy_entries + other_entries
    # Transaction i happens at an even step through the year. Every n-th one
    # involves the busy account; the rest are between 5,000 other accounts.
    # Each transaction has two balanced entries, like the real ledger.
    params = {"total": total, "every": max(1, total // busy_entries),
              "start": YEAR_START, "step_s": (YEAR_END - YEAR_START).total_seconds() / (total + 1)}
    conn.execute("""
        INSERT INTO perf_lab.ledger_transactions
        SELECT i, 'transfer', 'synthetic', NULL,
               %(start)s::timestamptz + make_interval(secs => i * %(step_s)s)
          FROM generate_series(1, %(total)s) AS i""", params)
    conn.execute("""
        INSERT INTO perf_lab.ledger_entries
        SELECT 2 * i - side, i,
               CASE WHEN side = 1 AND i %% %(every)s = 0 THEN 'acc_lab_busy'
                    ELSE 'acc_lab_' || ((i * 7 + side) %% 5000) END,
               'posted', CASE WHEN side = 1 THEN -(100 + i %% 900) ELSE 100 + i %% 900 END,
               %(start)s::timestamptz + make_interval(secs => i * %(step_s)s)
          FROM generate_series(1, %(total)s) AS i, (VALUES (0), (1)) AS s(side)""", params)
    conn.execute("ALTER TABLE perf_lab.ledger_entries ADD PRIMARY KEY (id)")
    conn.execute("CREATE INDEX ledger_entries_account_history"
                 " ON perf_lab.ledger_entries (account_id, id DESC)")
    conn.execute("ANALYZE perf_lab.ledger_transactions")
    conn.execute("ANALYZE perf_lab.ledger_entries")


def add_v3_index(conn: psycopg.Connection) -> int:
    """The V3 fix, exactly as in app/schema.sql. Returns its size in bytes (its cost)."""
    conn.execute(f"CREATE INDEX {V3_INDEX} ON perf_lab.ledger_entries"
                 " (account_id, created_at DESC, id DESC)")
    conn.execute("ANALYZE perf_lab.ledger_entries")
    return conn.execute(f"SELECT pg_relation_size('perf_lab.{V3_INDEX}') AS size").fetchone()["size"]


def build_partitioned_copy(conn: psycopg.Connection) -> int:
    """The same entries in a table partitioned by month. Returns the partition count."""
    conn.execute("DROP SCHEMA IF EXISTS perf_lab_part CASCADE")
    conn.execute("CREATE SCHEMA perf_lab_part")
    conn.execute("""
        CREATE TABLE perf_lab_part.ledger_entries (LIKE perf_lab.ledger_entries)
        PARTITION BY RANGE (created_at)""")
    months = [datetime(2026, m, 1, tzinfo=timezone.utc) for m in range(1, 13)] + [YEAR_END]
    for start, end in zip(months, months[1:]):
        conn.execute(f"""
            CREATE TABLE perf_lab_part.ledger_entries_{start:%Y_%m}
              PARTITION OF perf_lab_part.ledger_entries
              FOR VALUES FROM ('{start.isoformat()}') TO ('{end.isoformat()}')""")
    # Rows outside every month land here instead of failing the insert.
    conn.execute("CREATE TABLE perf_lab_part.ledger_entries_default"
                  " PARTITION OF perf_lab_part.ledger_entries DEFAULT")
    # An index on the parent is created on every partition.
    conn.execute(f"CREATE INDEX {V3_INDEX} ON perf_lab_part.ledger_entries"
                 " (account_id, created_at DESC, id DESC)")
    conn.execute("INSERT INTO perf_lab_part.ledger_entries SELECT * FROM perf_lab.ledger_entries")
    # The app's SQL joins ledger_transactions; reuse the lab copy through a view.
    conn.execute("CREATE VIEW perf_lab_part.ledger_transactions"
                  " AS SELECT * FROM perf_lab.ledger_transactions")
    conn.execute("ANALYZE perf_lab_part.ledger_entries")
    return len(months)  # 12 months + the default partition


def explain(conn: psycopg.Connection, schema: str, sql: str, params: dict,
            runs: int = 3) -> PlanSummary:
    """EXPLAIN ANALYZE the app's SQL against a lab schema; keep the fastest of a few runs."""
    conn.execute(f"SET search_path TO {schema}")
    try:
        best = None
        for _ in range(runs):
            plan = conn.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql,
                                params).fetchone()["QUERY PLAN"][0]
            if best is None or plan["Execution Time"] < best["Execution Time"]:
                best = plan
    finally:
        conn.execute("SET search_path TO public")
    nodes = list(_walk(best["Plan"]))
    return PlanSummary(
        execution_ms=best["Execution Time"],
        buffers=best["Plan"].get("Shared Hit Blocks", 0) + best["Plan"].get("Shared Read Blocks", 0),
        rows_removed=sum(n.get("Rows Removed by Filter", 0) * n.get("Actual Loops", 1) for n in nodes),
        indexes=sorted({n["Index Name"] for n in nodes if "Index Name" in n}),
        partitions=sorted({n["Relation Name"] for n in nodes
                           if n.get("Relation Name", "").startswith("ledger_entries_")}),
        text=_render(best["Plan"]),
    )


def first_page_query() -> tuple[str, dict]:
    """The app's history query: the busy account's newest 50 entries."""
    return ledger.history_query(BUSY_ACCOUNT, 50)


def statement_query() -> tuple[str, dict]:
    """The app's history query for February on the busy account, first page of 50."""
    return ledger.history_query(BUSY_ACCOUNT, 50, None, *FEBRUARY)


def half_fix_query() -> tuple[str, dict]:
    """The statement query as V2 would have written it: ordered by id, not by time.

    Lab only: the app never runs this. It shows why the query had to change
    together with the index.
    """
    sql, params = statement_query()
    return sql.replace("ORDER BY e.created_at DESC, e.id DESC", "ORDER BY e.id DESC"), params


def balance_query() -> tuple[str, dict]:
    return ledger.BALANCE_SQL, {"account_id": BUSY_ACCOUNT}


def drop_lab(conn: psycopg.Connection) -> None:
    conn.execute("DROP SCHEMA IF EXISTS perf_lab_part CASCADE")
    conn.execute("DROP SCHEMA IF EXISTS perf_lab CASCADE")


def _walk(node: dict):
    yield node
    for child in node.get("Plans", []):
        yield from _walk(child)


def _render(node: dict, depth: int = 0) -> str:
    """A short plan tree: node, object, rows produced and rows thrown away."""
    target = node.get("Index Name") or node.get("Relation Name") or ""
    removed = node.get("Rows Removed by Filter")
    line = (f"{'  ' * depth}-> {node['Node Type']}{' on ' + target if target else ''}"
            f"  rows={node.get('Actual Rows')} loops={node.get('Actual Loops')}"
            f"{f'  removed by filter={removed}' if removed else ''}")
    return "\n".join([line, *(_render(child, depth + 1) for child in node.get("Plans", []))])


def _print_summary(title: str, summary: PlanSummary) -> None:
    print(f"\n{title}")
    print(summary.text)
    print(f"   time {summary.execution_ms:.2f} ms | buffers {summary.buffers} | "
          f"rows read then discarded {summary.rows_removed}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--busy-entries", type=int, default=100_000,
                        help="entries for the busy account over one year")
    parser.add_argument("--other-entries", type=int, default=400_000,
                        help="transactions between other accounts (noise)")
    parser.add_argument("--keep", action="store_true", help="keep the lab schemas afterwards")
    args = parser.parse_args()

    with psycopg.connect(os.environ["CHB_DATABASE_URL"], autocommit=True,
                         row_factory=dict_row) as conn:
        print(f"Building the lab: {args.busy_entries:,} busy-account entries, "
              f"{args.other_entries:,} other transactions (synthetic)...")
        build_lab(conn, args.busy_entries, args.other_entries)
        queries = {"first page": first_page_query(), "February statement": statement_query()}

        print("\n=== 1. Index lab: history of the busy account ===")
        before = {name: explain(conn, "perf_lab", *q) for name, q in queries.items()}
        size = add_v3_index(conn)
        after = {name: explain(conn, "perf_lab", *q) for name, q in queries.items()}
        for name in queries:
            _print_summary(f"BEFORE, {name} (V2 indexes only)", before[name])
            _print_summary(f"AFTER, {name} (+ {V3_INDEX})", after[name])
        print(f"\nCost of the fix: the index takes {size / 1024 / 1024:.1f} MB, and every new"
              " entry now updates it.")

        print("\n=== 1b. The half-fix: an index on created_at, query still ordered by id ===")
        conn.execute("CREATE INDEX half_fix ON perf_lab.ledger_entries (account_id, created_at)")
        conn.execute("ANALYZE perf_lab.ledger_entries")
        half = explain(conn, "perf_lab", *half_fix_query())
        _print_summary("February statement, ORDER BY id DESC", half)
        print("The planner expects February rows to be spread evenly along the ids, so it walks"
              "\nthe primary key from the newest id and discards every newer row. The index"
              "\nhelps only when the query's ORDER BY matches it.")
        conn.execute("DROP INDEX perf_lab.half_fix")
        flat_balance = explain(conn, "perf_lab", *balance_query())

        print("\n=== 2. Partition lab: the same rows, one partition per month ===")
        count = build_partitioned_copy(conn)
        statement = explain(conn, "perf_lab_part", *statement_query())
        _print_summary(f"Statement for February: {len(statement.partitions)} of {count} "
                       "partitions scanned", statement)
        totals = explain(conn, "perf_lab_part", *balance_query())
        _print_summary(f"Balance (sums every entry): {len(totals.partitions)} of {count} "
                       "partitions scanned", totals)
        print(f"   (the same balance on the unpartitioned table: {flat_balance.execution_ms:.2f} ms)")
        print("\nPartitions help queries bounded by time (statements, archiving old months),"
              "\nnot per-account totals. See docs/performance/part-15-query-plans.md.")

        if not args.keep:
            drop_lab(conn)
            print("\nLab schemas dropped.")


if __name__ == "__main__":
    main()
