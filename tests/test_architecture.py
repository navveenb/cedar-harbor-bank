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
