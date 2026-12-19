"""Two simulated regions on one machine: East (primary) and West (standby). V7, Part 26.

    python3 -m scripts.two_regions up [--sync] [--latency-ms 15]   # build and start
    python3 -m scripts.two_regions status
    python3 -m scripts.two_regions crash east       # lose a region: link cut, server killed
    python3 -m scripts.two_regions down             # stop everything, delete the data
    python3 -m scripts.failover --to west           # the failover procedure (its own script)

What is real and what is simulated:

* Real: two PostgreSQL 16 servers, streaming replication (asynchronous, or
  synchronous with ``--sync``), promotion of the standby, the fence on the old
  primary, the fencing trigger, and the app writing through ``FencedPool``.
* Simulated: the distance. Both servers run here; West streams East's WAL
  through ``RegionLink``, a relay that adds latency and can be cut
  (scripts/region_link.py). The witness that holds the lease is a JSON file
  (app/fencing.py says what a real one is).

Ports (change with CHB_REGIONS_BASE_PORT): East 54341, West 54342, the link
54343. Data under /tmp/chb-regions (CHB_REGIONS_DIR), "trust" authentication:
never put real data in it. ``up`` prints the settings an app needs to follow
the writer: CHB_REGION_DATABASE_URLS and CHB_WITNESS_PATH.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from app import accounts, fencing
from app.db import apply_schema
from scripts.region_link import RegionLink

EAST, WEST = "east", "west"
DB_NAME = "cedar_harbor"
DEFAULT_DIR = os.environ.get("CHB_REGIONS_DIR", "/tmp/chb-regions")
DEFAULT_BASE_PORT = int(os.environ.get("CHB_REGIONS_BASE_PORT", "54341"))


def pg_bin() -> Path:
    explicit = os.environ.get("PG_BIN")
    if explicit:
        return Path(explicit)
    versions = sorted(Path("/usr/lib/postgresql").glob("*/bin"),
                      key=lambda p: int(p.parent.name) if p.parent.name.isdigit() else 0)
    if versions:
        return versions[-1]
    initdb = shutil.which("initdb")
    if initdb is None:
        raise RuntimeError("PostgreSQL binaries (initdb, pg_ctl) not found; set PG_BIN")
    return Path(initdb).parent


def as_postgres(args: list[str]) -> list[str]:
    """PostgreSQL refuses to run as root; use the postgres user when we are root."""
    return ["runuser", "-u", "postgres", "--", *args] if os.geteuid() == 0 else args


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def free_port_block(size: int = 3) -> int:
    """A base port with ``size`` free ports in a row (East, West, the link)."""
    for _ in range(50):
        base = free_port()
        socks = []
        try:
            for offset in range(size):
                sock = socket.socket()
                socks.append(sock)
                sock.bind(("127.0.0.1", base + offset))
            return base
        except OSError:
            continue
        finally:
            for sock in socks:
                sock.close()
    raise RuntimeError("no block of free ports found")


@dataclass
class TwoRegionCluster:
    base_dir: Path
    east_port: int
    west_port: int
    link_port: int
    synchronous: bool = False
    latency_ms: float = 15.0
    lease_ttl_s: float = 2.0
    link_pid: int | None = None          # when the link runs as its own process (CLI)
    link: RegionLink | None = field(default=None, repr=False)  # when it runs in this process

    # ------------------------------------------------------------ addresses

    def port(self, region: str) -> int:
        return {EAST: self.east_port, WEST: self.west_port}[region]

    def url(self, region: str) -> str:
        return f"postgresql://postgres@127.0.0.1:{self.port(region)}/{DB_NAME}"

    def urls(self) -> dict[str, str]:
        return {EAST: self.url(EAST), WEST: self.url(WEST)}

    def data_dir(self, region: str) -> Path:
        return self.base_dir / region

    @property
    def witness_path(self) -> Path:
        return self.base_dir / "witness.json"

    def witness(self) -> fencing.Witness:
        return fencing.Witness(self.witness_path)

    def router(self, renew: bool = True) -> fencing.RegionRouter:
        return fencing.RegionRouter(self.witness(), self.urls(), self.lease_ttl_s, renew=renew)

    # ------------------------------------------------------------ lifecycle

    def create(self, link_in_process: bool = True) -> "TwoRegionCluster":
        """East: a new primary with the schema and fencing on. West: its standby."""
        self.destroy()
        _make_dir(self.base_dir)
        self._initdb(EAST)
        self._pg_ctl(EAST, "start")
        self._psql_create_db()
        apply_schema(self.url(EAST))
        with psycopg.connect(self.url(EAST), autocommit=True, row_factory=dict_row) as conn:
            with conn.transaction():
                fencing.init_fence(conn, EAST, 1)   # fencing on: epoch 1 belongs to East
                conn.execute("SELECT set_config('chb.fence_epoch', '1', true),"
                             " set_config('chb.lease_until', %s, true)", (repr(time.time() + 60),))
                accounts.ensure_internal_accounts(conn)
        self.witness().initialise(EAST, self.lease_ttl_s)
        self._start_link(link_in_process)
        self._base_backup(WEST)
        self._pg_ctl(WEST, "start")
        if self.synchronous:
            with psycopg.connect(self.url(EAST), autocommit=True) as conn:
                conn.execute(f"ALTER SYSTEM SET synchronous_standby_names = '{WEST}'")
                conn.execute("SELECT pg_reload_conf()")
        self.wait_for_streaming()
        self.save()
        return self

    def wait_for_streaming(self, timeout_s: float = 20) -> None:
        wanted = "sync" if self.synchronous else "async"
        deadline = time.monotonic() + timeout_s
        with psycopg.connect(self.url(EAST), autocommit=True) as conn:
            while time.monotonic() < deadline:
                row = conn.execute("SELECT state, sync_state FROM pg_stat_replication"
                                   " WHERE application_name = %s", (WEST,)).fetchone()
                if row and row[0] == "streaming" and row[1] == wanted:
                    return
                time.sleep(0.05)
        raise TimeoutError(f"West is not streaming ({wanted}) from East")

    def crash(self, region: str) -> None:
        """Lose a whole region at once: its network goes, its server dies (no clean shutdown)."""
        self.cut_link()
        self._pg_ctl(region, "stop", "-m", "immediate")

    def cut_link(self) -> None:
        if self.link is not None:
            self.link.cut()
        elif self.link_pid:
            _kill(self.link_pid)
            self.link_pid = None
            self.save()

    def heal_link(self) -> None:
        if self.link is not None:
            self.link.heal()

    def promote(self, region: str) -> None:
        self._run([str(pg_bin() / "pg_ctl"), "-D", str(self.data_dir(region)), "-w", "promote"])

    def stop(self, region: str, mode: str = "fast") -> None:
        self._pg_ctl(region, "stop", "-m", mode)

    def is_up(self, region: str, timeout_s: float = 0.5) -> bool:
        try:
            with psycopg.connect(self.url(region), connect_timeout=max(1, int(timeout_s)),
                                 autocommit=True) as conn:
                conn.execute("SELECT 1")
            return True
        except psycopg.Error:
            return False

    def in_recovery(self, region: str) -> bool:
        with psycopg.connect(self.url(region), autocommit=True) as conn:
            return conn.execute("SELECT pg_is_in_recovery()").fetchone()[0]

    def destroy(self) -> None:
        for region in (EAST, WEST):
            if (self.data_dir(region) / "postmaster.pid").exists():
                self._pg_ctl(region, "stop", "-m", "immediate", check=False)
        if self.link is not None:
            self.link.close()
            self.link = None
        if self.link_pid:
            _kill(self.link_pid)
            self.link_pid = None
        shutil.rmtree(self.base_dir, ignore_errors=True)

    def status(self) -> dict:
        state = {}
        for region in (EAST, WEST):
            if not self.is_up(region):
                state[region] = "down"
                continue
            with psycopg.connect(self.url(region), autocommit=True, row_factory=dict_row) as conn:
                role = "standby" if conn.execute("SELECT pg_is_in_recovery() AS r").fetchone()["r"] else "primary"
                fence = fencing.fence_state(conn)
            state[region] = {"role": role, "fence": fence}
        lease = self.witness().read()
        state["witness"] = {"epoch": lease.epoch, "leader": lease.leader,
                            "lease_valid_for_s": round(lease.lease_until - time.time(), 2)}
        return state

    # ------------------------------------------------------------ state file (CLI)

    def save(self) -> None:
        data = {"base_dir": str(self.base_dir), "east_port": self.east_port,
                "west_port": self.west_port, "link_port": self.link_port,
                "synchronous": self.synchronous, "latency_ms": self.latency_ms,
                "lease_ttl_s": self.lease_ttl_s, "link_pid": self.link_pid}
        (self.base_dir / "cluster.json").write_text(json.dumps(data, indent=1))

    @classmethod
    def load(cls, base_dir: str | Path = DEFAULT_DIR) -> "TwoRegionCluster":
        path = Path(base_dir) / "cluster.json"
        if not path.exists():
            raise SystemExit(f"no cluster at {base_dir}: run python3 -m scripts.two_regions up")
        data = json.loads(path.read_text())
        data["base_dir"] = Path(data["base_dir"])
        return cls(**data)

    # ------------------------------------------------------------ helpers

    def _initdb(self, region: str) -> None:
        _make_dir(self.data_dir(region))
        self._run([str(pg_bin() / "initdb"), "-D", str(self.data_dir(region)), "-U", "postgres",
                   "--auth=trust", "--encoding=UTF8"])
        with open(self.data_dir(region) / "postgresql.conf", "a") as conf:
            conf.write("\n# two_regions.py\nwal_receiver_status_interval = 1s\n"
                       "wal_retrieve_retry_interval = 500ms\nfsync = on\n")

    def _psql_create_db(self) -> None:
        with psycopg.connect(f"postgresql://postgres@127.0.0.1:{self.east_port}/postgres",
                             autocommit=True) as conn:
            conn.execute(f"CREATE DATABASE {DB_NAME}")

    def _base_backup(self, region: str) -> None:
        _make_dir(self.data_dir(region))
        self._run([str(pg_bin() / "pg_basebackup"), "-h", "127.0.0.1", "-p", str(self.east_port),
                   "-U", "postgres", "-D", str(self.data_dir(region)), "-R", "-X", "stream",
                   "--checkpoint=fast"])
        # Stream through the simulated link, and give the standby a name the
        # primary can wait for (synchronous_standby_names).
        with open(self.data_dir(region) / "postgresql.auto.conf", "a") as conf:
            conf.write(f"primary_conninfo = 'host=127.0.0.1 port={self.link_port} user=postgres"
                       f" application_name={region}'\n")

    def _start_link(self, in_process: bool) -> None:
        if in_process:
            self.link = RegionLink(self.link_port, self.east_port, self.latency_ms).start()
            return
        process = subprocess.Popen(
            [sys.executable, "-m", "scripts.region_link", "--listen", str(self.link_port),
             "--target", str(self.east_port), "--latency-ms", str(self.latency_ms)],
            cwd=Path(__file__).resolve().parent.parent, start_new_session=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.link_pid = process.pid
        time.sleep(0.2)

    def _pg_ctl(self, region: str, action: str, *extra: str, check: bool = True) -> None:
        args = [str(pg_bin() / "pg_ctl"), "-D", str(self.data_dir(region)), "-w"]
        if action == "start":
            args += ["-l", str(self.data_dir(region) / "server.log"), "-o",
                     f"-p {self.port(region)} -k {self.base_dir} -c listen_addresses=127.0.0.1"]
        self._run(args + [action, *extra], check=check)

    @staticmethod
    def _run(args: list[str], check: bool = True) -> None:
        result = subprocess.run(as_postgres(args), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True)
        if check and result.returncode != 0:
            raise RuntimeError(f"{' '.join(args[:2])} failed: {result.stdout[-500:]}")


def scratch_cluster(synchronous: bool, latency_ms: float = 15.0, lease_ttl_s: float = 2.0,
                    base_dir: str | None = None) -> TwoRegionCluster:
    """A cluster on free ports in its own temporary directory (tests and demos)."""
    import tempfile
    base = Path(base_dir or tempfile.mkdtemp(prefix="chb-regions-"))
    cluster = TwoRegionCluster(base, free_port(), free_port(), free_port(), synchronous,
                               latency_ms, lease_ttl_s)
    try:
        return cluster.create()
    except BaseException:
        cluster.destroy()
        raise


def _make_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if os.geteuid() == 0:
        shutil.chown(path, "postgres")
    path.chmod(0o700)


def _kill(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Two simulated regions on one machine")
    parser.add_argument("action", choices=["up", "status", "crash", "down"])
    parser.add_argument("region", nargs="?", choices=[EAST, WEST])
    parser.add_argument("--sync", action="store_true", help="synchronous replication to West")
    parser.add_argument("--latency-ms", type=float, default=15.0, help="one-way link latency")
    parser.add_argument("--lease-ttl-s", type=float, default=10.0)
    parser.add_argument("--dir", default=DEFAULT_DIR)
    args = parser.parse_args()
    if args.action == "up":
        base = DEFAULT_BASE_PORT
        cluster = TwoRegionCluster(Path(args.dir), base, base + 1, base + 2, args.sync,
                                   args.latency_ms, args.lease_ttl_s)
        cluster.create(link_in_process=False)
        print(f"East (primary) {cluster.url(EAST)}\nWest (standby) {cluster.url(WEST)}"
              f" via the link on port {cluster.link_port} ({args.latency_ms} ms one way,"
              f" {'synchronous' if args.sync else 'asynchronous'})\n")
        print("For an app that follows the writer:")
        print(f'  export CHB_REGION_DATABASE_URLS="east={cluster.url(EAST)},west={cluster.url(WEST)}"')
        print(f"  export CHB_WITNESS_PATH={cluster.witness_path}")
        print(f"  export CHB_LEASE_TTL_S={args.lease_ttl_s}")
    elif args.action == "status":
        print(json.dumps(TwoRegionCluster.load(args.dir).status(), indent=1, default=str))
    elif args.action == "crash":
        if not args.region:
            parser.error("crash needs a region")
        TwoRegionCluster.load(args.dir).crash(args.region)
        print(f"{args.region} is gone: link cut, server stopped without a clean shutdown")
    elif args.action == "down":
        TwoRegionCluster.load(args.dir).destroy()
        print(f"stopped and deleted {args.dir}")


if __name__ == "__main__":
    main()
