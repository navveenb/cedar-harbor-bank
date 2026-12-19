"""Part 31 on screen: one payment traced across three processes, SLOs, and the money checks.

    CHB_DATABASE_URL=... python3 -m scripts.observability_demo     # about 10 s

The demo needs numbers that start from zero, so it creates its own database,
cedar_harbor_obs_demo, on the server CHB_DATABASE_URL points at (dropped and
created again on every run; ``--database`` changes the name). Your own
database is not touched.

Starts three processes on free local ports, each stopped at the end by its
own process id: the bank API (uvicorn), the payment worker (python -m
app.worker) and the rail gateway (a MOCK network). All three append their
spans to one file and the bank and worker write JSON logs, all under
/tmp/chb-observability (``--out-dir``). If redis-server is installed, a
throwaway Redis is started too, so the cache hit ratio means something.

1. A normal hour: transfers, balances, history, payments, card authorisations
   (with a fraud score) and support questions. Two payees have closed accounts.
2. One payment, three processes: its trace as a waterfall, and its log lines
   found by trace id.
3. What GET /metrics serves (Prometheus text).
4. The status the dashboard reads: every HTTP number green, and a business
   check that is not. A 202 is not a completed payment.
5. A bad hour: the worker stops, the queue fills, backpressure answers 503,
   a customer sends the same payment twice under two keys. Alerts fire.
6. The dashboard, written as one HTML file.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import httpx
import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from app import cli
from app.ai import fraud
from app.db import apply_schema
from scripts import dashboard
from scripts.saga_demo import ROOT, free_port, start, stop
from telemetry.tracing import read_spans, waterfall

API_KEY = "observability-demo-key-01"
GATEWAY_KEY = "observability-demo-gateway"
WEBHOOK_SECRET = "observability-demo-webhook"
QUEUE_MAX = 12
STUCK_AFTER_S = 2


def fresh_database(server_url: str, name: str) -> str:
    """Drop and create the demo's own database on the same server; apply the schema."""
    if not name.replace("_", "").isalnum():
        raise SystemExit("--database: letters, digits and _ only")
    with psycopg.connect(make_conninfo(server_url, dbname="postgres"), autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {name}")
    url = make_conninfo(server_url, dbname=name)
    apply_schema(url)
    return url


def start_worker(env: dict[str, str], log_path: Path) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-m", "app.worker"], cwd=ROOT, env=os.environ | env,
                            stdout=open(log_path, "a"), stderr=subprocess.STDOUT)


def start_redis(workdir: Path) -> tuple[subprocess.Popen | None, str | None]:
    binary = shutil.which("redis-server")
    if binary is None:
        return None, None
    port = free_port()
    process = subprocess.Popen([binary, "--port", str(port), "--bind", "127.0.0.1", "--dir",
                                str(workdir), "--save", "", "--appendonly", "no"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.3)
    return process, f"redis://127.0.0.1:{port}/0"


class Traffic:
    def __init__(self, bank_url: str) -> None:
        self.http = httpx.Client(base_url=bank_url, headers={"X-API-Key": API_KEY}, timeout=10)
        self.run = uuid.uuid4().hex[:6]
        self.n = 0
        self.statuses: dict[int, int] = {}

    def key(self) -> str:
        self.n += 1
        return f"obs-{self.run}-{self.n}"

    def post(self, path: str, body: dict, key: str | None = None) -> httpx.Response:
        response = self.http.post(path, json=body, headers={"Idempotency-Key": key or self.key()})
        self.statuses[response.status_code] = self.statuses.get(response.status_code, 0) + 1
        return response

    def get(self, path: str) -> httpx.Response:
        response = self.http.get(path)
        self.statuses[response.status_code] = self.statuses.get(response.status_code, 0) + 1
        return response

    def payment(self, account: str, cents: int, payee: str = "ben_landlord",
                key: str | None = None) -> httpx.Response:
        return self.post("/v2/payments", {"from_account_id": account,
                                          "amount": {"value_cents": cents, "currency": "USD"},
                                          "payee": {"beneficiary_id": payee, "rail": "rtp"}}, key)

    def wait_settled(self, refs: list[str], timeout_s: float = 20) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            states = [self.http.get(f"/v2/payments/{r}").json()["status"] for r in refs]
            if all(s in ("settled", "failed") for s in states):
                return
            time.sleep(0.2)
        raise TimeoutError("payments did not finish")


def normal_hour(t: Traffic) -> tuple[str, list[str]]:
    accounts = [cli.account_id_for(n) for n in range(1, 21)]
    for i in range(30):
        t.post("/v1/transfers", {"from_account_id": accounts[i % 20],
                                 "to_account_id": accounts[(i + 1) % 20], "amount_cents": 1_000 + i})
    for i in range(60):
        t.get(f"/v1/accounts/{accounts[i % 20]}/balance")
    for i in range(40):
        t.get(f"/v1/accounts/{accounts[i % 4]}/transactions?limit=20")
    refs, traced = [], None
    for i in range(10):
        payee = "ben_closed_account" if i in (3, 7) else "ben_landlord"
        response = t.payment(accounts[i], 2_500 + i, payee)
        refs.append(response.json()["id"])
        if i == 0:
            traced = response.headers["X-Trace-ID"]
    for i, cents in enumerate((2_000, 9_500, 140_000)):
        t.post("/v2/card-authorizations", {"account_id": accounts[i], "merchant_id": "mrc_gadget_hub",
                                           "amount": {"value_cents": cents, "currency": "USD"},
                                           "channel": "online", "location": "online"})
    for question in ("Do you charge a monthly fee?", "How do I dispute a card payment?"):
        t.http.post("/v2/support/questions", json={"question": question})
    t.wait_settled(refs)
    return traced, refs


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out-dir", default="/tmp/chb-observability")
    parser.add_argument("--database", default="cedar_harbor_obs_demo")
    args = parser.parse_args()
    logging.getLogger("cedar_harbor").setLevel(logging.CRITICAL)
    conninfo = fresh_database(os.environ["CHB_DATABASE_URL"], args.database)
    out = Path(args.out_dir)
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    traces, bank_log, worker_log = out / "traces.jsonl", out / "bank.log", out / "worker.log"

    cli.seed(conninfo, 20)
    with psycopg.connect(conninfo, autocommit=True, row_factory=dict_row) as conn:
        fraud.refresh_batch_features(conn)

    bank_port, gateway_port = free_port(), free_port()
    bank_url, gateway_url = f"http://127.0.0.1:{bank_port}", f"http://127.0.0.1:{gateway_port}"
    redis_dir = Path(tempfile.mkdtemp(prefix="chb-obs-redis-"))
    redis, redis_url = start_redis(redis_dir)
    common = {"CHB_DATABASE_URL": conninfo, "CHB_TRACES_PATH": str(traces)}
    bank_env = common | {"CHB_API_KEY": API_KEY, "CHB_INSTANCE_NAME": "bank-1",
                         "CHB_RAIL_WEBHOOK_SECRET": WEBHOOK_SECRET, "CHB_LOG_LEVEL": "INFO",
                         "CHB_QUEUE_MAX_DEPTH": str(QUEUE_MAX),
                         "CHB_OPS_STUCK_AFTER_S": str(STUCK_AFTER_S),
                         "CHB_REDIS_URL": redis_url or ""}
    gateway_env = common | {"CHB_RAIL_DATABASE_URL": conninfo, "CHB_RAIL_GATEWAY_KEY": GATEWAY_KEY,
                            "CHB_RAIL_WEBHOOK_SECRET": WEBHOOK_SECRET, "CHB_BANK_WEBHOOK_URL": bank_url}
    worker_env = common | {"CHB_RAIL_GATEWAY_URL": gateway_url, "CHB_RAIL_GATEWAY_KEY": GATEWAY_KEY,
                           "CHB_WORKER_ID": "worker-1", "CHB_LOG_LEVEL": "INFO"}

    processes: list[subprocess.Popen] = []
    try:
        gateway = start("services.rail_gateway.app:create_gateway_app", gateway_port, gateway_env)
        processes.append(gateway)
        bank = _start_bank(bank_port, bank_env, bank_log)
        processes.append(bank)
        worker = start_worker(worker_env, worker_log)
        processes.append(worker)
        t = Traffic(bank_url)
        print(f"Bank API {bank_url} (bank-1), worker (worker-1), rail gateway {gateway_url} (MOCK)."
              f" Redis: {'on' if redis else 'not installed, cache off'}. Output in {out}.")

        print("\n1. A normal hour")
        traced, refs = normal_hour(t)
        print(f"  {sum(t.statuses.values())} requests; answers by status: "
              f"{dict(sorted(t.statuses.items()))}")

        print("\n2. One payment, three processes (trace from X-Trace-ID)")
        time.sleep(0.5)
        for line in waterfall(read_spans(str(traces)), traced):
            print("  " + line)
        services = sorted({s["service"] for s in read_spans(str(traces)) if s["trace_id"] == traced})
        print(f"  services in this trace: {', '.join(services)}")
        print("  its log lines, found by trace_id:")
        for path in (bank_log, worker_log):
            for line in path.read_text().splitlines():
                if traced in line:
                    entry = json.loads(line)
                    print(f"    {entry['instance']:<9} {entry['msg']:<10} " + " ".join(
                        f"{k}={entry[k]}" for k in ("route", "status", "duration_ms") if k in entry)
                        + f" span_id={entry.get('span_id')}")

        print("\n3. GET /metrics (excerpt)")
        metrics = t.http.get("/metrics").text.splitlines()
        wanted = ('chb_http_requests_total{sli="move_money",route="/v2/payments"',
                  'chb_http_request_duration_ms_count{sli="balance_read"}',
                  'chb_http_request_duration_ms_bucket{sli="balance_read",le="300"}',
                  "chb_cache_requests_total", "chb_outbox_queue_depth", "chb_dead_letters",
                  "chb_ai_cost_usd_micros_today")
        for line in metrics:
            if line.startswith(wanted):
                print("  " + line)

        print("\n4. GET /ops/status, as the dashboard shows it")
        status = t.http.get("/ops/status").json()
        print(_indent(dashboard.terminal(status)))
        move = status["requests"]["move_money"]
        failed = next(c for c in status["business_checks"] if c["name"] == "accepted_but_failed")
        print(f"\n  Move money API: {move['requests']} requests, {move['errors_5xx']} server errors."
              f" Yet {failed['count']} accepted payments did not complete: {failed['examples']}")

        print("\n5. A bad hour: the worker stops, payments pile up")
        stop(worker)
        processes.remove(worker)
        accounts = [cli.account_id_for(n) for n in range(1, 21)]
        for _ in range(2):  # the same payment pressed twice; the app lost its key in between
            t.payment(accounts[5], 7_777, "ben_plumber")
        answers: dict[int, int] = {}
        for i in range(QUEUE_MAX + 10):
            code = t.payment(accounts[i % 20], 1_000 + i).status_code
            answers[code] = answers.get(code, 0) + 1
        print(f"  2 identical payments under two keys, then {QUEUE_MAX + 10} more: answers"
              f" {dict(sorted(answers.items()))} (503 = queue full, backpressure)")
        time.sleep(STUCK_AFTER_S + 0.5)
        status = t.http.get("/ops/status").json()
        print(_indent(dashboard.terminal(status)))

        print("\n6. The dashboard")
        (out / "status.json").write_text(json.dumps(status, indent=1))
        html_path = out / "dashboard.html"
        html_path.write_text(dashboard.render(status))
        print(f"  written to {html_path} (open it in a browser);"
              f" spans in {traces}; logs in {bank_log} and {worker_log}")
        print(f"  python3 -m scripts.trace_view {traces} {traced}")
        t.http.close()
    finally:
        for process in reversed(processes):
            stop(process)
        if redis is not None:
            redis.terminate()
            redis.wait(timeout=10)
        shutil.rmtree(redis_dir, ignore_errors=True)


def _start_bank(port: int, env: dict[str, str], log_path: Path) -> subprocess.Popen:
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:create_app", "--factory", "--host",
         "127.0.0.1", "--port", str(port), "--no-access-log", "--log-level", "warning"],
        cwd=ROOT, env=os.environ | env, stdout=open(log_path, "a"), stderr=subprocess.STDOUT)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"http://127.0.0.1:{port}/health", timeout=1).status_code == 200:
                return process
        except httpx.HTTPError:
            time.sleep(0.1)
    stop(process)
    raise TimeoutError("the bank did not start")


def _indent(text: str) -> str:
    return "\n".join("  " + line for line in text.splitlines())


if __name__ == "__main__":
    main()
