"""Part 32's failure segment on screen: a deployment corrupts transaction records.

    python3 -m scripts.bad_deploy_demo        # about 15 s; needs initdb, pg_ctl, pg_basebackup

Builds its own PostgreSQL 16 server in a temporary folder, with write-ahead
log ARCHIVING switched on (the setting that makes point-in-time restore
possible), and a base backup: the "nightly backup". Everything is deleted at
the end; each server is stopped through its own data directory's process id.

1. Release 8.4 brings a migration that "fixes" amounts in place. The build
   gate (migration safety) refuses it.
2. Without the gate, the database still refuses the UPDATE: ledger rows are
   immutable (V1's trigger).
3. Someone with owner rights switches the trigger off and runs it anyway,
   during a busy hour. The business checks find the damage: transactions no
   longer sum to zero, and the fingerprint of yesterday's entries changed.
4. Recovery: a POINT-IN-TIME RESTORE to the named restore point taken just
   before the migration (ADR 0018), on a new server. The three transfers
   customers made after the release are replayed from the request log with
   their own idempotency keys, so each happens exactly once.
5. The other kind of bad release: code, not SQL. Every HTTP answer was a
   success, and the ledger moved twice the confirmed amount. Fixed the ledger
   way: roll back the release, then a correcting REVERSAL and a re-post,
   never an edit. The history keeps both.

Synthetic customers, simulated money. The corruption happens only in the
demo's own server.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from app import business_checks, cli, corrections, ledger, transfers
from app.db import Database, apply_schema
from app.schemas import TransferRequest
from scripts.ai_demo_helpers import dollars, scene
from scripts.quality import migration_safety
from scripts.two_regions import _make_dir, as_postgres, free_port, pg_bin

ROOT = Path(__file__).resolve().parent.parent
BAD_MIGRATION = ROOT / "scripts" / "release_demo" / "0804_fix_amounts.sql"
NAIVE_MIGRATION = ROOT / "scripts" / "release_demo" / "0804_fix_amounts_without_disable.sql"
RESTORE_POINT = "before_release_8_4"
DB_NAME = "cedar_harbor"


@dataclass
class Server:
    """One throwaway PostgreSQL server, started and stopped through its own data directory."""

    data: Path
    port: int

    @property
    def url(self) -> str:
        return f"postgresql://postgres@127.0.0.1:{self.port}/{DB_NAME}"

    def start(self) -> None:
        run([str(pg_bin() / "pg_ctl"), "-D", str(self.data), "-w", "-t", "60", "-l",
             str(self.data / "server.log"), "-o",
             f"-p {self.port} -k {self.data.parent} -c listen_addresses=127.0.0.1", "start"])

    def stop(self) -> None:
        if (self.data / "postmaster.pid").exists():
            run([str(pg_bin() / "pg_ctl"), "-D", str(self.data), "-w", "-m", "fast", "stop"],
                check=False)

    def connect(self) -> psycopg.Connection:
        return psycopg.connect(self.url, autocommit=True, row_factory=dict_row)


def run(args: list[str], check: bool = True) -> None:
    result = subprocess.run(as_postgres(args), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True)
    if check and result.returncode != 0:
        raise RuntimeError(f"{Path(args[0]).name} failed: {result.stdout[-600:]}")


def build_primary(base: Path, archive: Path) -> Server:
    """A new server that archives every finished WAL segment: the input to a restore."""
    server = Server(base / "primary", free_port())
    _make_dir(server.data)
    run([str(pg_bin() / "initdb"), "-D", str(server.data), "-U", "postgres", "--auth=trust",
         "--encoding=UTF8"])
    with open(server.data / "postgresql.conf", "a") as conf:
        conf.write(f"\n# bad_deploy_demo.py: keep every WAL segment for point-in-time restore\n"
                   f"wal_level = replica\narchive_mode = on\n"
                   f"archive_command = 'cp %p {archive}/%f'\narchive_timeout = 60\n")
    server.start()
    with psycopg.connect(server.url.replace(f"/{DB_NAME}", "/postgres"), autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {DB_NAME}")
    apply_schema(server.url)
    return server


def restore_to(point: str, backup: Path, archive: Path, base: Path) -> tuple[Server, float]:
    """Copy the base backup, replay archived WAL up to the named point, open for writes."""
    started = time.perf_counter()
    server = Server(base / "restored", free_port())
    run(["cp", "-a", str(backup), str(server.data)])
    with open(server.data / "postgresql.auto.conf", "a") as conf:
        conf.write(f"restore_command = 'cp {archive}/%f %p'\nrecovery_target_name = '{point}'\n"
                   f"recovery_target_action = 'promote'\narchive_mode = off\n")
    signal = server.data / "recovery.signal"
    signal.touch()
    if os.geteuid() == 0:
        shutil.chown(signal, "postgres")
    server.start()
    deadline = time.monotonic() + 60
    with server.connect() as conn:
        while conn.execute("SELECT pg_is_in_recovery() AS r").fetchone()["r"]:
            if time.monotonic() > deadline:
                raise TimeoutError("the restore did not finish")
            time.sleep(0.1)
    return server, time.perf_counter() - started


def transfer(db: Database, key: str, from_n: int, to_n: int, cents: int,
             faults: frozenset[str] = frozenset()) -> dict:
    request = TransferRequest(from_account_id=cli.account_id_for(from_n),
                              to_account_id=cli.account_id_for(to_n), amount_cents=cents,
                              description="Rent" if cents >= 50_000 else "Lunch")
    return transfers.create_transfer(db, "mobile-app", key, request, faults=faults).body


def health(conn: psycopg.Connection, digest_before: business_checks.LedgerDigest | None = None) -> list[str]:
    checks = business_checks.run_all(conn)
    lines = [f"{c.name}: {c.count}" + (f"  ({c.examples[0]})" if c.examples else "")
             for c in checks if c.name in ("unbalanced_ledger", "confirmed_amount_mismatch")]
    if digest_before is not None:
        now = business_checks.ledger_digest(conn, digest_before.up_to_entry_id)
        same = now.sha256 == digest_before.sha256
        lines.append(f"entries 1 to {digest_before.up_to_entry_id}: fingerprint"
                     f" {now.sha256[:12]} {'unchanged' if same else 'CHANGED (history was rewritten)'}")
    return lines


def available(conn: psycopg.Connection, number: int) -> int:
    return ledger.balance(conn, cli.account_id_for(number)).available_cents


def main() -> None:
    logging.getLogger("cedar_harbor").setLevel(logging.CRITICAL)
    base = Path(tempfile.mkdtemp(prefix="chb-bad-deploy-"))
    _make_dir(base)
    archive, backup = base / "wal-archive", base / "nightly-backup"
    _make_dir(archive)
    servers: list[Server] = []
    try:
        demo(base, archive, backup, servers)
    finally:
        for server in servers:
            server.stop()
        shutil.rmtree(base, ignore_errors=True)


def demo(base: Path, archive: Path, backup: Path, servers: list[Server]) -> None:
    scene(1, "Release 8.4 brings a migration that 'fixes' amounts in place")
    print("".join(f"   | {line}\n" for line in BAD_MIGRATION.read_text().splitlines()
                  if line and not line.startswith("--")), end="")
    findings = migration_safety.check_files([BAD_MIGRATION])
    print(" The migration safety gate (scripts/gates.py, gate 6):")
    for finding in findings:
        print(f"   {finding.severity.upper():<7}{finding.problem}")
    print(" -> BLOCKED. The release cannot pass the gates with this file in it.")

    primary = build_primary(base, archive)
    servers.append(primary)
    cli.seed(primary.url, 10)
    run([str(pg_bin() / "pg_basebackup"), "-h", "127.0.0.1", "-p", str(primary.port), "-U",
         "postgres", "-D", str(backup), "-X", "stream", "--checkpoint=fast"])
    db = Database(primary.url, pool_size=4)
    try:
        transfer(db, "morning-1", 1, 2, 50_000)   # after the nightly backup: only the WAL has these
        transfer(db, "morning-2", 3, 4, 1_250)
        with primary.connect() as conn:
            scene(2, "Without the gate, the database still says no")
            try:
                conn.execute(NAIVE_MIGRATION.read_text())
            except psycopg.errors.RestrictViolation as exc:
                print(f" The same UPDATE, trigger left on -> refused: {str(exc).splitlines()[0]}")

            scene(3, "Someone with owner rights switches the trigger off and runs it")
            conn.execute(f"SELECT pg_create_restore_point('{RESTORE_POINT}')")
            before = business_checks.ledger_digest(conn)
            alice_before = available(conn, 1)
            print(f" Before: named restore point '{RESTORE_POINT}' (ADR 0018: one before every"
                  f" migration), {before.entries} entries, fingerprint {before.sha256[:12]}")
            conn.execute(BAD_MIGRATION.read_text())
        request_log = [("after-1", 5, 6, 2_000), ("after-2", 7, 8, 3_500), ("after-3", 2, 9, 900)]
        for key, a, b, cents in request_log:  # customers keep using the bank
            transfer(db, key, a, b, cents)
        with primary.connect() as conn:
            print(f" Customers kept going: {len(request_log)} transfers after the release.")
            print(" The business checks, one minute later:")
            for line in health(conn, before):
                print(f"   {line}")
            print(f" Customer acc_000001: available {dollars(alice_before)} before, now"
                  f" {dollars(available(conn, 1))}. Every HTTP answer was a success.")
            conn.execute("SELECT pg_switch_wal()")  # close the segment, so it is archived
        time.sleep(1.0)
    finally:
        db.close()
    primary.stop()

    scene(4, "Recovery: point-in-time restore, then replay from the request log")
    restored, seconds = restore_to(RESTORE_POINT, backup, archive, base)
    servers.append(restored)
    db = Database(restored.url, pool_size=4)
    try:
        with restored.connect() as conn:
            print(f" New server from the nightly backup + archived WAL, stopped at"
                  f" '{RESTORE_POINT}': {seconds:.1f} s")
            for line in health(conn, before):
                print(f"   {line}")
            print(f" acc_000001 available: {dollars(available(conn, 1))} (the morning's $500.00"
                  f" rent is there: replayed from the WAL, not in the backup)")
        for key, a, b, cents in request_log:
            replayed = transfer(db, key, a, b, cents)
            again = transfer(db, key, a, b, cents)
            assert replayed == again
        with restored.connect() as conn:
            print(f" Replayed {len(request_log)} transfers made after the restore point, each with its"
                  f" own idempotency key (sent twice: one debit each).")
            for line in health(conn):
                print(f"   {line}")

        scene(5, "The other kind of bad release: code, not SQL")
        bug = transfer(db, "lunch-8-5", 4, 5, 1_500, faults=frozenset({"transfer_double_amount"}))
        with restored.connect() as conn:
            print(f" Release 8.5 answered 201 for {dollars(bug['amount_cents'])} (transfer"
                  f" {bug['transfer_id']}); the ledger moved"
                  f" {dollars(-min(e['amount_cents'] for e in _entries(conn, bug['transfer_id'])))}.")
            for line in health(conn):
                print(f"   {line}")
            history = business_checks.ledger_digest(conn)
            # Roll back the release first, then correct. Never an edit (app/corrections.py).
            fixed, _ = corrections.correct_amount_mismatches(conn, "release 8.5 moved double")
            print(f" Rolled back to 8.4; transfer {fixed[0].transfer_id} reversed"
                  f" ({fixed[0].reversal_id}) and re-posted ({fixed[0].repost_id}) through the ledger:")
            for line in health(conn, history):
                print(f"   {line}")
    finally:
        db.close()
    print("\nWhat caught what: the gate caught the SQL before release; the trigger caught the plain"
          "\nUPDATE; the business checks caught what got past both; the restore point and the WAL"
          "\narchive undid it; idempotency keys made the replay safe; reversals fixed the code bug.")


def _entries(conn: psycopg.Connection, transaction_id: int) -> list[dict]:
    return conn.execute("SELECT amount_cents FROM ledger_entries WHERE transaction_id = %s",
                        (transaction_id,)).fetchall()


if __name__ == "__main__":
    main()
