"""The bank and the rail gateway as separate processes over real HTTP (V5).

Runs scripts/saga_demo.py end to end: a real 0.5 s read timeout against a slow
gateway, a gateway process that is stopped and started again (circuit
breaker), signed webhooks between the processes, lost webhooks and
reconciliation. Both services are stopped by their own process ids.
"""

from __future__ import annotations

import psycopg


def test_saga_across_real_processes(clean_db, capsys, monkeypatch):
    from scripts import saga_demo

    with psycopg.connect(clean_db, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS rail_gateway CASCADE")
    monkeypatch.setenv("CHB_DATABASE_URL", clean_db)
    saga_demo.main()
    out = capsys.readouterr().out
    assert "compensate_release_funds  done" in out
    assert "found at the rail as" in out                      # timeout, then ask
    assert "breaker: open (3 refused connections" in out
    assert "closed the breaker: closed; statuses: ['settled']" in out
    assert "1 outcome found" in out                           # reconciliation
    assert "ledger transactions that do not sum to zero: 0" in out
    assert "nothing on hold: True" in out
