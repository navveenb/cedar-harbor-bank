"""V8 (Parts 9 and 32): the build gates' checkers catch what they claim to, and the repo passes.

Each checker is tested twice: on a small made-up input that must be caught
(or must not be), and on the repository itself, which must pass its own
gates. No database needed.
"""

from __future__ import annotations

import shutil

import pytest

from scripts import gates
from scripts.quality import complexity, duplication, migration_safety, secrets_scan
from scripts.quality.complexity import ROOT

ORIGINAL = '''
def pay(account, amount, rate):
    if amount <= 0:
        raise ValueError("amount")
    fee = amount * rate // 10_000
    total = amount + fee
    if total > account.limit:
        raise ValueError("limit")
    account.debit(total)
    return total
'''
RENAMED_COPY = '''
def send(acct, cents, bp):
    if cents <= 0:
        raise ValueError("amount")
    charge = cents * bp // 10_000
    whole = cents + charge
    if whole > acct.limit:
        raise ValueError("limit")
    acct.debit(whole)
    return whole
'''


def test_duplication_finds_a_copy_even_with_new_names(tmp_path):
    (tmp_path / "a.py").write_text(ORIGINAL)
    (tmp_path / "b.py").write_text(RENAMED_COPY)
    clones = duplication.find_clones([tmp_path / "a.py", tmp_path / "b.py"], window=5, min_nodes=20,
                                     root=tmp_path)
    assert len(clones) == 1 and clones[0].first.startswith("a.py") and clones[0].second.startswith("b.py")
    (tmp_path / "b.py").write_text(RENAMED_COPY.replace("//", "/"))  # different logic: not a copy
    assert duplication.find_clones([tmp_path / "a.py", tmp_path / "b.py"], window=5, min_nodes=20,
                                   root=tmp_path) == []


def test_complexity_counts_each_path(tmp_path):
    (tmp_path / "c.py").write_text(ORIGINAL + "\n\ndef simple(x):\n    return x + 1\n")
    scores = {f.name: f.complexity for f in complexity.measure([tmp_path / "c.py"], tmp_path)}
    assert scores == {"pay": 3, "simple": 1}


@pytest.mark.parametrize("line", [
    "aws_key = '" + "AKIA" + "Q3EGRMBXJ5ZL7K2T" + "'",
    "-----BEGIN RSA " + "PRIVATE KEY-----",
    "SETTLEMENT_API_KEY = '" + "q8Zr2LmX9vT4kWpN7sJd3HfB" + "'",
    "url = 'postgresql://bank:" + "Sup3rS3cretPw" + "@db.internal/ledger'",
])
def test_secret_like_strings_are_found(line):
    assert secrets_scan.scan_text(line, "x.py"), line


@pytest.mark.parametrize("line", [
    'API_KEY = "test-api-key-not-a-secret"',
    'password = "$CHB_REPLICATION_PASSWORD"',
    'CHB_API_KEY = "pick-a-long-random-string"',
    'token = "aaaaaaaaaaaaaaaaaaaaaaaa"',            # long, but not random
])
def test_demo_values_and_references_are_not_findings(line):
    assert secrets_scan.scan_text(line, "x.py") == []


def test_files_that_must_never_be_committed():
    findings = secrets_scan.scan([".env", "deploy/server.pem", ".env.example"], ROOT)
    assert [f.path for f in findings] == [".env", "deploy/server.pem"]


def test_migration_safety_refuses_the_bad_release_migration():
    path = ROOT / "scripts" / "release_demo" / "0804_fix_amounts.sql"
    findings = migration_safety.check_files([path])
    assert {f.severity for f in findings} == {"never"}
    assert any("reversal" in f.problem for f in findings)
    assert any("triggers off" in f.problem for f in findings)


def test_migration_safety_reads_statements_and_annotations():
    sql = """
    -- migration-safety: reviewed (new empty table)
    CREATE INDEX payments_by_status ON payments (status);
    CREATE INDEX payments_by_payee ON payments (beneficiary_id);
    CREATE INDEX CONCURRENTLY payments_by_rail ON payments (rail);
    ALTER TABLE payments ADD CONSTRAINT positive CHECK (amount_cents > 0) NOT VALID;
    ALTER TABLE payments ADD CONSTRAINT small CHECK (amount_cents < 10000000);
    DO $$ BEGIN PERFORM 1; END $$;
    DROP TRIGGER IF EXISTS ledger_entries_immutable ON ledger_entries;
    CREATE TRIGGER ledger_entries_immutable BEFORE UPDATE ON ledger_entries
        FOR EACH ROW EXECUTE FUNCTION reject_ledger_change();
    TRUNCATE ledger_transactions;
    """
    findings = [(f.severity, f.problem.split()[0]) for f in migration_safety.check_text(sql, "m.sql")]
    assert findings == [("review", "CREATE"), ("review", "ADD"), ("never", "rewrites")]


def test_the_repository_passes_its_own_static_gates():
    limits = gates.budgets()
    for gate in (gates.gate_duplication(limits["duplication"]),
                 gates.gate_complexity(limits["complexity"]),
                 gates.gate_secrets(), gates.gate_migrations()):
        assert gate.passed, (gate.name, gate.details)


def test_a_known_complex_function_may_only_get_simpler():
    limits = gates.budgets()["complexity"]
    tighter = limits | {"known_exceptions": limits["known_exceptions"] | {"app/ai/support.py ask": 20}}
    gate = gates.gate_complexity(tighter)
    assert not gate.passed and "support.py" in gate.details[0]


def test_an_edited_acceptance_test_fails_the_tests_gate(tmp_path, monkeypatch):
    copy = tmp_path / "acceptance"
    shutil.copytree(gates.ACCEPTANCE, copy, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(gates, "ROOT", tmp_path)
    monkeypatch.setattr(gates, "ACCEPTANCE", copy)
    monkeypatch.setattr(gates, "MANIFEST", copy / "MANIFEST.sha256")
    (copy / "MANIFEST.sha256").write_text((gates.ACCEPTANCE / "MANIFEST.sha256").read_text()
                                          .replace("tests/acceptance/", "acceptance/"))
    assert gates.manifest_problems() == []
    expected = copy / "expected_results.json"
    expected.write_text(expected.read_text().replace('"alice_after_cents": 70000',
                                                     '"alice_after_cents": 69999'))
    assert gates.manifest_problems() == ["acceptance/expected_results.json changed without an"
                                         " approved manifest update"]


def test_the_real_acceptance_manifest_matches():
    assert gates.manifest_problems() == []


def test_the_table_says_blocked_when_a_must_pass_gate_fails():
    table = gates.table([gates.Gate("tests", True, "300 passed", "0 failed"),
                         gates.Gate("secrets", False, "1 in 180 files", "0", details=["x.py:3 key"]),
                         gates.Gate("performance smoke", None, "-", "-")])
    assert table[-1].endswith("Verdict: BLOCKED")
    assert any(line.startswith("2  secrets *") and "FAIL" in line for line in table)
    assert any("skipped" in line for line in table)
