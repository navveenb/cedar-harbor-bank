"""Part 17 on screen: a payment saga across two real services.

    CHB_DATABASE_URL=... python3 -m scripts.saga_demo

Starts two processes on free local ports, both stopped at the end by their
own process ids:

* the bank API (uvicorn app.main), with the signed rail webhook switched on;
* the rail gateway service (uvicorn services.rail_gateway.app), a MOCK network,
  keeping its data in its own schema (rail_gateway) of the same database.

The payment worker runs in this process and calls the gateway over real HTTP
with a 0.5 s read timeout and a circuit breaker (3 failures, 2 s cool-down).
Six scenes:

1. A payment through /v2: reserve, send, settle.
2. A payee whose account is closed: the compensating action releases the money.
3. The gateway answers slowly: a timeout, then "did you get it?", then carry on.
4. The gateway goes down: the breaker opens and calls fail fast; it comes back.
5. Webhooks get lost: reconciliation asks the gateway and finishes the payment.
6. The invariants, and one payment's saga log.
"""

from __future__ import annotations

import logging
import os
import random
import socket
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import httpx

from app import accounts, ledger, payment_saga
from app.circuit_breaker import CircuitBreaker
from app.db import Database
from app.rail_client import HttpRailClient
from app.worker import Worker, payment_handlers

ROOT = Path(__file__).resolve().parent.parent
API_KEY = "saga-demo-api-key-0001"
GATEWAY_KEY = "saga-demo-gateway-key"
WEBHOOK_SECRET = "saga-demo-webhook-secret"
START_CENTS = 100_000


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def service(module: str, port: int, env: dict[str, str]):
    """Run one uvicorn service; yield its base URL; stop it by its own pid."""
    process = start(module, port, env)
    try:
        yield process
    finally:
        stop(process)


def start(module: str, port: int, env: dict[str, str]) -> subprocess.Popen:
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", module, "--factory", "--host", "127.0.0.1",
         "--port", str(port), "--no-access-log", "--log-level", "warning"],
        cwd=ROOT, env=os.environ | env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"http://127.0.0.1:{port}/health", timeout=1).status_code == 200:
                return process
        except httpx.HTTPError:
            time.sleep(0.1)
    stop(process)
    raise TimeoutError(f"{module} did not start")


def stop(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)


class Scene:
    def __init__(self, conninfo: str, bank_url: str, gateway_url: str) -> None:
        self.db = Database(conninfo, pool_size=4)
        self.bank = httpx.Client(base_url=bank_url, headers={"X-API-Key": API_KEY}, timeout=10)
        self.gateway = httpx.Client(base_url=gateway_url,
                                    headers={"X-Service-Key": GATEWAY_KEY}, timeout=10)
        self.rail = HttpRailClient(gateway_url, GATEWAY_KEY, read_timeout_s=0.5,
                                   breaker=CircuitBreaker("rail-gateway", failure_threshold=3,
                                                          reset_after_s=2.0))
        self.worker = Worker(self.db, payment_handlers(self.db, self.rail), worker_id="demo",
                             base_delay_s=0.2, max_delay_s=1.0, max_attempts=30,
                             rng=random.Random(4))
        self.run = uuid.uuid4().hex[:6]
        self.keys = 0

    def customer(self) -> str:
        account_id = f"acc_saga_{self.run}_{self.keys}"
        self.keys += 1
        with self.db.primary.connection() as conn, conn.transaction():
            accounts.ensure_internal_accounts(conn)
            accounts.create_customer(conn, f"cus_{account_id}", "Demo Customer",
                                     f"cus_{account_id}@example.invalid")
            accounts.open_account(conn, account_id, "Demo checking", f"cus_{account_id}")
            ledger.deposit(conn, account_id, START_CENTS, "Synthetic deposit")
        return account_id

    def pay(self, account_id: str, cents: int, beneficiary: str = "ben_landlord") -> str:
        self.keys += 1
        body = {"from_account_id": account_id, "amount": {"value_cents": cents, "currency": "USD"},
                "payee": {"beneficiary_id": beneficiary, "rail": "rtp"}}
        response = self.bank.post("/v2/payments", json=body,
                                  headers={"Idempotency-Key": f"saga-{self.run}-{self.keys}"})
        response.raise_for_status()
        return response.json()["id"]

    def payment(self, ref: str) -> dict:
        return self.bank.get(f"/v2/payments/{ref}").json()

    def work_until(self, refs: list[str], done=("settled", "failed"), timeout_s: float = 20) -> None:
        """Run the worker until every payment reaches a state in ``done``."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            self.worker.run_once()
            if all(self.payment(ref)["status"] in done for ref in refs):
                return
            time.sleep(0.05)
        raise TimeoutError(f"payments did not finish: {[self.payment(r)['status'] for r in refs]}")

    def chaos(self, **settings) -> None:
        self.gateway.put("/v1/chaos", json=settings).raise_for_status()

    def show(self, ref: str) -> None:
        payment = self.payment(ref)
        print(f"  {ref}: {payment['status']}"
              f"{' (' + payment['failure_reason'] + ')' if payment['failure_reason'] else ''}")
        for step in payment["steps"]:
            print(f"     {step['step']:<26}{step['outcome']:<16}{step['detail']}")

    def close(self) -> None:
        self.rail.close()
        self.bank.close()
        self.gateway.close()
        self.db.close()


def main() -> None:
    logging.getLogger("cedar_harbor").setLevel(logging.CRITICAL)
    conninfo = os.environ["CHB_DATABASE_URL"]
    bank_port, gateway_port = free_port(), free_port()
    bank_url, gateway_url = f"http://127.0.0.1:{bank_port}", f"http://127.0.0.1:{gateway_port}"
    bank_env = {"CHB_DATABASE_URL": conninfo, "CHB_API_KEY": API_KEY, "CHB_INSTANCE_NAME": "bank",
                "CHB_RAIL_WEBHOOK_SECRET": WEBHOOK_SECRET, "CHB_LOG_LEVEL": "WARNING"}
    gateway_env = {"CHB_RAIL_DATABASE_URL": conninfo, "CHB_RAIL_GATEWAY_KEY": GATEWAY_KEY,
                   "CHB_RAIL_WEBHOOK_SECRET": WEBHOOK_SECRET, "CHB_BANK_WEBHOOK_URL": bank_url}
    gateway_module = "services.rail_gateway.app:create_gateway_app"

    with service("app.main:create_app", bank_port, bank_env), \
            service(gateway_module, gateway_port, gateway_env) as gateway_process:
        scene = Scene(conninfo, bank_url, gateway_url)
        try:
            print(f"Bank API on {bank_url}, rail gateway (MOCK) on {gateway_url}.")
            alice = scene.customer()

            print("\n1. A payment through /v2: reserve, send, settle")
            first = scene.pay(alice, 12_000)
            scene.work_until([first])
            scene.show(first)

            print("\n2. The payee's account is closed: compensate")
            closed = scene.pay(alice, 8_000, beneficiary="ben_closed_account")
            scene.work_until([closed])
            scene.show(closed)

            print("\n3. The gateway takes the payment but answers after 1.5 s (our timeout: 0.5 s)")
            scene.chaos(latency_ms=1_500)
            slow = scene.pay(alice, 5_000)
            scene.work_until([slow])
            scene.chaos(latency_ms=0)
            scene.show(slow)
            print("  a timeout is not a 'no': we asked, the rail had it, nothing was sent twice")

            print("\n4. The gateway goes down")
            stop(gateway_process)
            refs = [scene.pay(alice, 1_000 + n) for n in range(4)]
            started = time.perf_counter()
            scene.worker.run_once()
            print(f"  4 attempts in {1000 * (time.perf_counter() - started):.0f} ms; breaker:"
                  f" {scene.rail.breaker.state} (3 refused connections, then no more calls)")
            print(f"  money for the 4 payments stays reserved: available"
                  f" {available(scene.db, alice) / 100:,.2f}")
            gateway_process = start(gateway_module, gateway_port, gateway_env)
            scene.work_until(refs)
            print(f"  gateway back; after the 2 s cool-down one trial call closed the breaker:"
                  f" {scene.rail.breaker.state}; statuses:"
                  f" {sorted({scene.payment(r)['status'] for r in refs})}")

            print("\n5. Webhooks get lost")
            scene.chaos(deliver_webhooks=False)
            lost = scene.pay(alice, 2_500)
            scene.work_until([lost], done=("sent",))
            print(f"  {lost}: {scene.payment(lost)['status']} and no outcome arrives")
            found = payment_saga.reconcile(scene.db, scene.rail, older_than_s=0)
            scene.work_until([lost])
            print(f"  reconciliation asked the gateway: {found} outcome found;"
                  f" {lost}: {scene.payment(lost)['status']}")
            scene.chaos(deliver_webhooks=True)

            print("\n6. Invariants")
            with scene.db.primary.connection() as conn:
                unbalanced = conn.execute(
                    "SELECT count(*) AS n FROM (SELECT 1 FROM ledger_entries GROUP BY"
                    " transaction_id, layer HAVING SUM(amount_cents) <> 0) AS bad").fetchone()["n"]
                balance = ledger.balance(conn, alice)
            settled = sum(scene.payment(r)["amount"]["value_cents"]
                          for r in [first, slow, *refs, lost])
            print(f"  ledger transactions that do not sum to zero: {unbalanced}")
            print(f"  balance = start - settled, nothing on hold:"
                  f" {balance == ledger.Balance(START_CENTS - settled, 0, START_CENTS - settled)}")
        finally:
            stop(gateway_process)
            scene.close()


def available(db: Database, account_id: str) -> int:
    with db.primary.connection() as conn:
        return ledger.balance(conn, account_id).available_cents


if __name__ == "__main__":
    main()
