"""V7: the Part 31 demo runs end to end and shows what the course says it shows.

The observability demo starts the bank API, the worker and the rail gateway as
real processes (stopped by their own process ids) and creates its own database
on the test server. The Part 26 demo's scenes are tested one by one in
tests/test_failover.py.
"""

from __future__ import annotations

import sys

import psycopg
from psycopg.conninfo import make_conninfo


def test_observability_demo(clean_db, capsys, monkeypatch, tmp_path):
    from scripts import observability_demo

    monkeypatch.setenv("CHB_DATABASE_URL", clean_db)
    monkeypatch.setattr(sys, "argv", ["observability_demo", "--out-dir", str(tmp_path / "obs"),
                                      "--database", "chb_test_obs_demo"])
    try:
        observability_demo.main()
    finally:
        with psycopg.connect(make_conninfo(clean_db, dbname="postgres"), autocommit=True) as conn:
            conn.execute("DROP DATABASE IF EXISTS chb_test_obs_demo WITH (FORCE)")
    out = capsys.readouterr().out
    assert "services in this trace: bank-api, bank-worker, rail-gateway" in out
    assert "worker rail.outcome" in out and "ledger.hold_capture" in out
    assert "Move money API: 43 requests, 0 server errors. Yet 2 accepted payments" in out
    assert "PAGE  Move money error budget burning" in out
    assert "PAGE  Payments stuck" in out
    assert "WARN  Possible duplicate payments: 1" in out
    page = (tmp_path / "obs" / "dashboard.html").read_text()
    assert "Is the money right?" in page
