"""scripts/perf_lab.py on a small data set: the plans change the way Part 15 says.

Planner choices depend on data size, so the assertions are about the shape of
the plans (which index, how many partitions), not about milliseconds.
"""

from __future__ import annotations

import psycopg
import pytest
from psycopg.rows import dict_row

from scripts import perf_lab


@pytest.fixture
def lab(clean_db):
    with psycopg.connect(clean_db, autocommit=True, row_factory=dict_row) as conn:
        perf_lab.build_lab(conn, busy_entries=20_000, other_entries=40_000)
        yield conn
        perf_lab.drop_lab(conn)


def test_v3_index_serves_history_without_discarding_rows(lab):
    sql, params = perf_lab.statement_query()
    before = perf_lab.explain(lab, "perf_lab", sql, params, runs=1)
    perf_lab.add_v3_index(lab)
    after = perf_lab.explain(lab, "perf_lab", sql, params, runs=1)
    assert perf_lab.V3_INDEX not in before.indexes
    assert after.indexes == [perf_lab.V3_INDEX, "ledger_transactions_pkey"]
    assert after.rows_removed == 0
    assert after.buffers < before.buffers


def test_partitioning_prunes_by_time_but_not_for_balances(lab):
    perf_lab.add_v3_index(lab)
    count = perf_lab.build_partitioned_copy(lab)
    statement = perf_lab.explain(lab, "perf_lab_part", *perf_lab.statement_query(), runs=1)
    balance = perf_lab.explain(lab, "perf_lab_part", *perf_lab.balance_query(), runs=1)
    assert statement.partitions == ["ledger_entries_2026_02"]
    assert len(balance.partitions) == count  # every month and the default partition
    assert {"ledger_entries_2026_01", "ledger_entries_2026_12"} <= set(balance.partitions)


def test_lab_never_touches_the_real_ledger(lab):
    rows = lab.execute("SELECT count(*) AS n FROM public.ledger_entries").fetchone()
    assert rows["n"] == 0
