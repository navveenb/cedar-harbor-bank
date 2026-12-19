"""Migration safety gate: read SQL before it reaches the running bank (Parts 18 and 32).

    python3 -m scripts.quality.migration_safety                  # app/schema.sql, migrations/
    python3 -m scripts.quality.migration_safety some/file.sql    # any file

Reads each SQL statement (DO blocks and functions included) and flags:

NEVER, whatever the annotation (the ledger is append-only: ADR-011):
* UPDATE, DELETE or TRUNCATE on ledger_entries or ledger_transactions.
  Corrections are new entries: a reversal through app/ledger.py.
* switching triggers off: ALTER TABLE ... DISABLE TRIGGER, or
  session_replication_role = replica (which skips every trigger).
* dropping a protective trigger (immutability, balance, append-only, write
  fence, dispute deadlines) without creating it again in the same file.

NEEDS A REVIEWED ANNOTATION (expand and contract, ADR-018):
* destructive steps: DROP TABLE, DROP COLUMN, ALTER COLUMN ... TYPE, RENAME.
* steps that lock a large table for a long time: ADD CONSTRAINT (CHECK or
  FOREIGN KEY) without NOT VALID, SET NOT NULL, CREATE INDEX on a large
  table without CONCURRENTLY.

An annotation is a comment line right above the statement:
``-- migration-safety: reviewed (why it is safe)``. People write it in review;
CODEOWNERS sends every SQL change to the ledger owners.
"""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass
from pathlib import Path

from scripts.quality.complexity import ROOT, _relative

LEDGER_TABLES = r"(?:ledger_entries|ledger_transactions)"
LARGE_TABLES = ("ledger_entries", "ledger_transactions", "payments", "outbox_events",
                "idempotency_keys", "ai_calls", "payment_saga_steps")
PROTECTIVE_TRIGGER = re.compile(
    r"_(immutable|no_truncate|balanced|append_only|write_fence|keep_deadlines)$")
ANNOTATION = re.compile(r"--\s*migration-safety:\s*reviewed\b", re.I)

NEVER_RULES = [
    ("rewrites ledger history; post a reversal instead (ADR-011)",
     re.compile(rf"\b(UPDATE\s+(?:ONLY\s+)?{LEDGER_TABLES}\b|DELETE\s+FROM\s+(?:ONLY\s+)?"
                rf"{LEDGER_TABLES}\b|TRUNCATE\s+(?:TABLE\s+)?(?:ONLY\s+)?{LEDGER_TABLES}\b)", re.I)),
    ("switches triggers off; the ledger's protections stop working",
     re.compile(r"\bDISABLE\s+TRIGGER\b|\bsession_replication_role\s*(=|TO)\s*'?replica", re.I)),
]
REVIEW_RULES = [
    ("destructive step (contract phase): needs a reviewed annotation",
     re.compile(r"\bDROP\s+TABLE\b|\bDROP\s+COLUMN\b|\bALTER\s+COLUMN\s+\w+\s+(SET\s+DATA\s+)?TYPE\b"
                r"|\bRENAME\s+(COLUMN\s+)?\w+\s+TO\b", re.I)),
    ("SET NOT NULL scans the table under a lock: add a NOT VALID check first",
     re.compile(r"\bSET\s+NOT\s+NULL\b", re.I)),
]
_ADD_CONSTRAINT = re.compile(r"\bADD\s+CONSTRAINT\s+\w+\s+(CHECK|FOREIGN\s+KEY)\b", re.I)
_CREATE_INDEX = re.compile(r"\bCREATE\s+(UNIQUE\s+)?INDEX\s+(CONCURRENTLY\s+)?"
                           r"(?:IF\s+NOT\s+EXISTS\s+)?\w*\s*ON\s+(?:ONLY\s+)?(\w+)", re.I)
_DROP_TRIGGER = re.compile(r"\bDROP\s+TRIGGER\s+(?:IF\s+EXISTS\s+)?(\w+)", re.I)
_CREATE_TRIGGER = re.compile(r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:CONSTRAINT\s+)?TRIGGER\s+(\w+)", re.I)


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    severity: str   # "never" or "review"
    problem: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line} [{self.severity}] {self.problem}"


@dataclass(frozen=True)
class Statement:
    sql: str           # comments removed
    line: int
    annotated: bool


def split_statements(text: str) -> list[Statement]:
    """Split on semicolons outside quotes, dollar-quoted bodies and comments."""
    statements: list[Statement] = []
    current: list[str] = []
    comments: list[str] = []
    i, line, start, in_dollar, in_quote = 0, 1, 1, False, False

    def finish() -> None:
        sql = "".join(current).strip()
        if sql:
            statements.append(Statement(sql, start, any(ANNOTATION.search(c) for c in comments)))

    while i < len(text):
        ch = text[i]
        if not in_dollar and not in_quote and text.startswith("--", i):
            end = text.find("\n", i)
            end = len(text) if end == -1 else end
            comments.append(text[i:end])
            i = end
            continue
        if ch == ";" and not in_dollar and not in_quote:
            finish()
            current, comments = [], []
            i += 1
            continue
        if not "".join(current).strip() and not ch.isspace():
            start = line  # first character of a new statement
        if not in_quote and text.startswith("$$", i):
            in_dollar = not in_dollar
            current.append("$$")
            i += 2
            continue
        if not in_dollar and ch == "'":
            in_quote = not in_quote
        line += ch == "\n"
        current.append(ch)
        i += 1
    finish()
    return statements


def check_text(text: str, path: str) -> list[Finding]:
    statements = split_statements(text)
    created = {m.group(1).lower() for s in statements for m in _CREATE_TRIGGER.finditer(s.sql)}
    findings = []
    for statement in statements:
        line = statement.line
        for problem, pattern in NEVER_RULES:
            if pattern.search(statement.sql):
                findings.append(Finding(path, line, "never", problem))
        for match in _DROP_TRIGGER.finditer(statement.sql):
            name = match.group(1).lower()
            if PROTECTIVE_TRIGGER.search(name) and name not in created:
                findings.append(Finding(path, line, "never",
                                        f"drops protective trigger {name} and does not recreate it"))
        if statement.annotated:
            continue
        for problem, pattern in REVIEW_RULES:
            if pattern.search(statement.sql):
                findings.append(Finding(path, line, "review", problem))
        for match in _ADD_CONSTRAINT.finditer(statement.sql):
            rest = statement.sql[match.end():].split(";")[0]
            if not re.search(r"\bNOT\s+VALID\b", rest[:400], re.I):
                findings.append(Finding(path, line, "review",
                                        "ADD CONSTRAINT without NOT VALID checks every row under a lock"))
        for match in _CREATE_INDEX.finditer(statement.sql):
            if not match.group(2) and match.group(3).lower() in LARGE_TABLES:
                findings.append(Finding(path, line, "review",
                                        f"CREATE INDEX on {match.group(3)} without CONCURRENTLY"
                                        " blocks writes while it builds"))
    return findings


def default_files(root: Path = ROOT) -> list[Path]:
    return [root / "app" / "schema.sql", *sorted((root / "migrations").glob("*.sql"))]


def check_files(paths: list[Path], root: Path = ROOT) -> list[Finding]:
    return [f for path in paths for f in check_text(path.read_text(), _relative(path, root))]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("files", nargs="*", type=Path)
    args = parser.parse_args()
    paths = [p.resolve() for p in args.files] or default_files()
    findings = check_files(paths)
    for finding in findings:
        print(f"  {finding}")
    statements = sum(len(split_statements(path.read_text())) for path in paths)
    print(f"{len(paths)} file(s), {statements} statements: {len(findings)} finding(s)")
    raise SystemExit(1 if findings else 0)


if __name__ == "__main__":
    main()
