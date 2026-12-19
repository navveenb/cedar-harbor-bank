"""A throwaway lab for the V8 demos and gates: a fresh database and real bank processes.

Each V8 script that needs a running bank uses this, so every one of them
starts from the same known state and stops what it started:

    with Lab("cedar_harbor_load_lab", customers=200) as lab:
        bank = lab.start_bank("bank-1")          # uvicorn on a free port
        httpx.get(f"{bank.url}/health")

* The database is created on the server CHB_DATABASE_URL points at, and
  dropped at the end (``keep=True`` keeps it). Your own database is not touched.
* Every process is stopped by its own process id when the block ends, even
  after an error. Logs go to a temporary folder that is deleted at the end.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from app import cli
from app.ai import fraud
from scripts.observability_demo import _start_bank, fresh_database, start_worker
from scripts.saga_demo import free_port, start, stop

API_KEY = "v8-lab-api-key-not-a-secret"
GATEWAY_KEY = "v8-lab-gateway-key-not-a-secret"
WEBHOOK_SECRET = "v8-lab-webhook-secret-not-a-secret"


@dataclass
class Bank:
    name: str
    url: str
    process: subprocess.Popen

    @property
    def pid(self) -> int:
        return self.process.pid


@dataclass
class Lab:
    database: str
    customers: int = 100
    server_url: str = field(default_factory=lambda: os.environ.get(
        "CHB_DATABASE_URL") or os.environ["CHB_TEST_DATABASE_URL"])
    conninfo: str = ""
    workdir: Path = field(default_factory=lambda: Path(tempfile.mkdtemp(prefix="chb-v8-lab-")))
    processes: list[subprocess.Popen] = field(default_factory=list)
    gateway_url: str | None = None
    keep: bool = False  # keep the database afterwards, to look around in it

    def __enter__(self) -> "Lab":
        self.conninfo = fresh_database(self.server_url, self.database)
        cli.seed(self.conninfo, self.customers)  # also creates the internal accounts
        if self.customers:
            with self.connect() as conn:
                fraud.refresh_batch_features(conn)
        return self

    def __exit__(self, *exc) -> None:
        for process in reversed(self.processes):
            stop(process)
        self.processes.clear()
        shutil.rmtree(self.workdir, ignore_errors=True)
        if not self.keep:
            with psycopg.connect(make_conninfo(self.server_url, dbname="postgres"),
                                 autocommit=True) as conn:
                conn.execute(f"DROP DATABASE IF EXISTS {self.database} WITH (FORCE)")

    def connect(self) -> psycopg.Connection:
        return psycopg.connect(self.conninfo, autocommit=True, row_factory=dict_row)

    def env(self, **extra: str) -> dict[str, str]:
        return {"CHB_DATABASE_URL": self.conninfo, "CHB_API_KEY": API_KEY,
                "CHB_RAIL_WEBHOOK_SECRET": WEBHOOK_SECRET, "CHB_LOG_LEVEL": "WARNING",
                "CHB_TRACES_PATH": ""} | extra

    def start_bank(self, name: str, **extra: str) -> Bank:
        port = free_port()
        process = _start_bank(port, self.env(CHB_INSTANCE_NAME=name, **extra),
                              self.workdir / f"{name}.log")
        self.processes.append(process)
        return Bank(name, f"http://127.0.0.1:{port}", process)

    def stop(self, process: subprocess.Popen) -> None:
        stop(process)
        if process in self.processes:
            self.processes.remove(process)

    def start_gateway(self, bank_url: str) -> str:
        """The rail gateway (MOCK network), sending its webhooks to ``bank_url``."""
        port = free_port()
        env = {"CHB_RAIL_DATABASE_URL": self.conninfo, "CHB_RAIL_GATEWAY_KEY": GATEWAY_KEY,
               "CHB_RAIL_WEBHOOK_SECRET": WEBHOOK_SECRET, "CHB_BANK_WEBHOOK_URL": bank_url}
        self.processes.append(start("services.rail_gateway.app:create_gateway_app", port, env))
        self.gateway_url = f"http://127.0.0.1:{port}"
        return self.gateway_url

    def start_worker(self, name: str = "worker-1", **extra: str) -> subprocess.Popen:
        env = self.env(CHB_WORKER_ID=name, **extra)
        if self.gateway_url:
            env |= {"CHB_RAIL_GATEWAY_URL": self.gateway_url, "CHB_RAIL_GATEWAY_KEY": GATEWAY_KEY}
        process = start_worker(env, self.workdir / f"{name}.log")
        self.processes.append(process)
        return process
