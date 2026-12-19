"""Architecture rules as tests ("fitness functions"), checked on every run (V5).

Diagrams and ADRs say where the boundaries are; these tests notice when code
crosses one. They read source files only.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GATEWAY = ROOT / "services" / "rail_gateway"


def python_files(*folders: Path) -> list[Path]:
    return [path for folder in folders for path in folder.rglob("*.py")]


def imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text())
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_only_the_ledger_module_writes_ledger_tables():
    """Course ADR-006. Tests are excluded: some insert on purpose to prove the triggers."""
    writes = re.compile(r"(INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+ledger_(entries|transactions)\b", re.I)
    offenders = [str(path.relative_to(ROOT))
                 for path in python_files(ROOT / "app", ROOT / "services", ROOT / "scripts")
                 if writes.search(path.read_text()) and path.name != "ledger.py"]
    assert offenders == []


def test_the_gateway_does_not_import_the_bank():
    offenders = {str(path.relative_to(ROOT)): sorted(m for m in imported_modules(path)
                                                    if m == "app" or m.startswith("app."))
                 for path in python_files(GATEWAY)}
    assert {path: mods for path, mods in offenders.items() if mods} == {}


def test_the_bank_never_reads_the_gateways_data():
    """The bank reaches the rail gateway only through its API, never its tables."""
    offenders = [str(path.relative_to(ROOT)) for path in python_files(ROOT / "app")
                 if "rail_gateway." in path.read_text()]
    assert offenders == []


def test_the_bank_reaches_the_gateway_only_through_its_client():
    users = [str(path.relative_to(ROOT)) for path in python_files(ROOT / "app")
             if any(m.startswith("services") for m in imported_modules(path))]
    assert users == []


# ---------------------------------------------------------------- V6: AI (Parts 19 to 23)

AI = ROOT / "app" / "ai"
MONEY_MODULES = {"app.ledger", "app.payments", "app.transfers", "app.payment_saga",
                 "app.card_authorizations", "app.accounts"}


def test_ai_modules_cannot_move_money():
    """Nothing in app/ai imports a module that writes ledger entries or moves money.
    The fraud screen reads the ledger with SELECTs; the hold is placed by
    app/card_authorizations.py after the rules approve."""
    offenders = {str(path.relative_to(ROOT)): sorted(imported_modules(path) & MONEY_MODULES)
                 for path in python_files(AI)}
    assert {path: mods for path, mods in offenders.items() if mods} == {}


def test_ai_modules_write_only_their_own_tables():
    writes = re.compile(r"(INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(\w+)", re.I)
    allowed = {"ai_calls", "fraud_account_features", "fraud_decisions", "kyc_applications",
               "kyc_reviews", "support_answer_cache", "support_handoffs", "customer_messages",
               "dispute_cases", "dispute_steps", "compliance_summaries", "outbox_events"}
    written = {match[1].lower() for path in python_files(AI)
               for match in writes.findall(path.read_text())} - {"set"}
    assert written <= allowed, written - allowed


def test_every_model_call_goes_through_the_gateway():
    """Only the gateway runs a model; nothing outside app/ai reaches the simulated models."""
    runners = [str(path.relative_to(ROOT)) for path in python_files(ROOT / "app")
               if "models.run(" in path.read_text()]
    assert runners == ["app/ai/gateway.py"]
    outside = [str(path.relative_to(ROOT)) for path in python_files(ROOT / "app", ROOT / "services")
               if AI not in path.parents and "app.ai.models" in imported_modules(path)]
    assert outside == []


# ---------------------------------------------------------------- V7: resilience and observability


def test_telemetry_is_a_shared_library_that_imports_neither_service():
    """The bank and the rail gateway both use telemetry/; it depends on neither."""
    offenders = {str(path.relative_to(ROOT)): sorted(m for m in imported_modules(path)
                                                    if m.split(".")[0] in ("app", "services"))
                 for path in python_files(ROOT / "telemetry")}
    assert {path: mods for path, mods in offenders.items() if mods} == {}


def test_only_the_fencing_module_changes_the_write_fence():
    """The epoch and the fence change in one place, app/fencing.py (used by the failover script)."""
    writes = re.compile(r"(INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+write_fence\b", re.I)
    offenders = [str(path.relative_to(ROOT))
                 for path in python_files(ROOT / "app", ROOT / "services", ROOT / "scripts")
                 if writes.search(path.read_text()) and path.name != "fencing.py"]
    assert offenders == []


# ---------------------------------------------------------------- V8: production readiness


def test_pass_criteria_and_budgets_are_owned_by_people():
    """Part 9: the AI agent never writes its own pass criteria. CODEOWNERS sends every
    change to the acceptance tests, the evaluation sets and the budgets to named owners."""
    owners = {line.split()[0]: line.split()[1:] for line in
              (ROOT / ".github" / "CODEOWNERS").read_text().splitlines()
              if line.strip() and not line.startswith("#")}
    for path in ("/tests/acceptance/", "/evals/", "/budgets.json", "/app/ledger.py"):
        assert owners.get(path) and "@cedar-harbor/platform" not in owners[path], path
    rules = (ROOT / "AGENTS.md").read_text()
    for rule in ("tests/acceptance/", "app/ledger.py", "whole cents", "never list", "scripts.gates"):
        assert rule in rules, rule


def test_corrections_and_interest_move_money_only_through_the_ledger():
    for name in ("interest.py", "corrections.py"):
        path = ROOT / "app" / name
        assert "app.ledger" in imported_modules(path) or "app" in imported_modules(path)
        assert not re.search(r"INSERT\s+INTO\s+ledger_", path.read_text(), re.I)
