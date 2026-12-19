"""One writer region at a time: leases, epochs and fencing (V7, Part 26).

The failure this module exists for (spec section 13): **two regions accept
conflicting writes.** East loses touch with the rest of the world, we promote
West, and East, still running, keeps saying yes to payments. Now two ledgers
disagree about the same account, and no code can decide afterwards which
$500 payment "really" happened.

Three guards, each one closing a gap the others leave:

1. **A lease from a witness.** Only the region that holds the lease may write.
   The lease runs out after ``ttl_s`` unless it is renewed, and it can only be
   renewed by someone who can reach the witness. A failover first revokes the
   lease and then *waits until it has run out* before it promotes anyone, so
   the old and the new writer are never valid at the same moment.
2. **An epoch (fencing token).** Every grant of the lease to a new region
   raises the epoch by one. Every write carries the epoch it was issued under.
3. **The database checks the token.** A trigger on every table refuses a write
   whose epoch differs from the database's own epoch, whose lease has run out,
   or that arrives at a database that has been fenced. The check sits in the
   database, under every write path, so a forgotten check in application
   code, or a process that paused for a minute and wakes up, cannot get round it.

What the witness is here, and what it would be in a real bank: here it is a
JSON file guarded by a file lock, on the one machine that runs the simulator.
That is NOT consensus: one file is one point of failure. A real system keeps
the lease in a consensus store (etcd or Consul, which use Raft; ZooKeeper,
which uses ZAB) with three or five voters spread over three locations, so a
majority survives the loss of any one region. Patroni does exactly this for
PostgreSQL (the leader key in etcd, with a TTL). Managed databases (Aurora
Global Database, Cloud SQL, Azure) and distributed SQL databases (Spanner,
CockroachDB, YugabyteDB: Paxos or Raft per range) do it for you, and you still
decide what your application does while it happens.

Fencing is switched on per database by ``init_fence``. A database without a
``write_fence`` row (every checkpoint before V7, and every test that does not
ask for it) is a single-region database and writes as before.
"""

from __future__ import annotations

import fcntl
import json
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Iterator

import psycopg

from app.db import ConnectionPool

Clock = Callable[[], float]

# Clocks on different machines disagree a little. A new lease is granted only
# after the old one has run out by at least this much more (illustrative).
SAFETY_MARGIN_S = 0.5


class WitnessUnreachable(Exception):
    """This process cannot reach the witness (a simulated network partition)."""


class LeaseNotRenewed(Exception):
    """The witness refused a renewal: the epoch or the leader has changed."""


class LeaseStillValid(Exception):
    """A new writer cannot be granted while the old lease may still be in use."""


class NoWriter(Exception):
    """No region may write right now (a failover is in progress, or our lease ran out)."""


@dataclass(frozen=True)
class Lease:
    epoch: int
    leader: str | None     # region that may write; None while a failover is in progress
    lease_until: float     # wall-clock seconds; the holder may write until then

    def valid(self, now: float) -> bool:
        return self.leader is not None and now < self.lease_until


@dataclass(frozen=True)
class FenceToken:
    """What every write carries into the database (as session settings)."""

    epoch: int
    lease_until: float


class Witness:
    """The lease store. Stands in for etcd, Consul or ZooKeeper (see the module notes).

    Every change is a compare-and-set under a file lock, and writes are atomic
    (write a new file, then rename), so two processes never see half a lease.
    """

    def __init__(self, path: str | Path, clock: Clock = time.time) -> None:
        self.path = Path(path)
        self.clock = clock

    def initialise(self, leader: str, ttl_s: float) -> Lease:
        """Epoch 1: the first writer region."""
        with self._locked():
            lease = Lease(1, leader, self.clock() + ttl_s)
            self._write(lease, f"epoch 1 granted to {leader}")
            return lease

    def read(self) -> Lease:
        with self._locked():
            return self._read()

    def renew(self, leader: str, epoch: int, ttl_s: float) -> Lease:
        """Extend our lease, only if nothing changed since we were granted it."""
        with self._locked():
            lease = self._read()
            if lease.leader != leader or lease.epoch != epoch:
                raise LeaseNotRenewed(f"lease is now epoch {lease.epoch}, leader {lease.leader}")
            renewed = Lease(epoch, leader, max(lease.lease_until, self.clock() + ttl_s))
            self._write(renewed)
            return renewed

    def revoke(self, reason: str) -> Lease:
        """Stop all renewals. The holder may still write until lease_until: we wait it out."""
        with self._locked():
            lease = self._read()
            revoked = Lease(lease.epoch, None, lease.lease_until)
            self._write(revoked, f"epoch {lease.epoch} revoked: {reason}")
            return revoked

    def grant(self, leader: str, ttl_s: float, *, expected_epoch: int,
              wait_out_old_lease: bool = True) -> Lease:
        """Give the lease to a new region with the next epoch.

        ``wait_out_old_lease=False`` is what a hurried operator does. It exists
        only so the demo can show the conflicting writes it allows.
        """
        with self._locked():
            lease = self._read()
            if lease.epoch != expected_epoch:
                raise LeaseNotRenewed(f"expected epoch {expected_epoch}, found {lease.epoch}")
            now = self.clock()
            if wait_out_old_lease:
                if lease.leader is not None:
                    raise LeaseStillValid(f"{lease.leader} still holds epoch {lease.epoch}: revoke first")
                if now < lease.lease_until + SAFETY_MARGIN_S:
                    raise LeaseStillValid(
                        f"epoch {lease.epoch} may be in use for {lease.lease_until + SAFETY_MARGIN_S - now:.2f} s more")
            granted = Lease(lease.epoch + 1, leader, now + ttl_s)
            self._write(granted, f"epoch {granted.epoch} granted to {leader}"
                        + ("" if wait_out_old_lease else " WITHOUT waiting out the old lease"))
            return granted

    def history(self) -> list[dict]:
        with self._locked():
            return self._load().get("history", [])

    # ------------------------------------------------------------ file handling

    @contextmanager
    def _locked(self) -> Iterator[None]:
        lock_path = self.path.with_name(self.path.name + ".lock")
        with open(lock_path, "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except FileNotFoundError:
            raise WitnessUnreachable(f"no lease at {self.path}: run the setup first") from None

    def _read(self) -> Lease:
        data = self._load()
        return Lease(data["epoch"], data["leader"], data["lease_until"])

    def _write(self, lease: Lease, event: str | None = None) -> None:
        try:
            history = self._load().get("history", [])
        except WitnessUnreachable:
            history = []
        if event:
            history.append({"at": round(self.clock(), 3), "event": event})
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(asdict(lease) | {"history": history[-50:]}, indent=1))
        os.replace(tmp, self.path)


class RegionRouter:
    """Where an application instance sends its writes, and with which token.

    It follows the witness: the leader's database URL, the current epoch, and
    the lease's end. While it can reach the witness it renews the leader's
    lease when half of it is left (in a real system the database node's own
    agent renews, as Patroni does). When it cannot reach the witness it keeps
    using what it last saw, which is safe exactly as long as the lease lasts.
    """

    def __init__(self, witness: Witness, urls: dict[str, str], ttl_s: float,
                 renew: bool = True, clock: Clock = time.time) -> None:
        self.witness, self.urls, self.ttl_s, self.renew, self.clock = witness, urls, ttl_s, renew, clock
        self.reachable = True          # set False to simulate a partition from the witness
        self._last: Lease | None = None
        self._lock = threading.Lock()

    def current(self) -> tuple[str, str, FenceToken]:
        """(region, database URL, token) for the next write, or NoWriter."""
        with self._lock:
            lease = self._refresh()
        if lease.leader is None:
            raise NoWriter(f"failover in progress (epoch {lease.epoch} revoked)")
        if not lease.valid(self.clock()):
            raise NoWriter(f"lease for {lease.leader} ran out and cannot be renewed from here")
        return lease.leader, self.urls[lease.leader], FenceToken(lease.epoch, lease.lease_until)

    def leader(self) -> str | None:
        try:
            return self.current()[0]
        except NoWriter:
            return None

    def _refresh(self) -> Lease:
        if not self.reachable:
            if self._last is None:
                raise NoWriter("the witness is unreachable and we have never held a lease")
            return self._last
        try:
            lease = self.witness.read()
            if (self.renew and lease.leader is not None
                    and lease.lease_until - self.clock() < self.ttl_s / 2):
                lease = self.witness.renew(lease.leader, lease.epoch, self.ttl_s)
        except (LeaseNotRenewed, WitnessUnreachable, OSError):
            lease = self.witness.read()
        self._last = lease
        return lease


class FencedPool(ConnectionPool):
    """The primary pool when the bank runs in more than one region.

    On every checkout: ask the router where the writer is (repointing the pool
    if it moved, which is how the app follows a failover) and stamp the
    connection with the fencing token. Connections to the old writer are
    closed, never reused. Cost: one extra round trip per checkout.
    """

    def __init__(self, router: RegionRouter, size: int, timeout_s: float = 5.0) -> None:
        region, url, _ = router.current()
        super().__init__(url, size, timeout_s)
        self.router, self.region = router, region
        self._generation = 0
        self._born: dict[int, int] = {}   # id(conn) -> generation it was opened in
        self._repoint_lock = threading.Lock()

    @contextmanager
    def connection(self) -> Iterator[psycopg.Connection]:
        region, url, token = self.router.current()
        if url != self._conninfo:
            self._repoint(region, url)
        with super().connection() as conn:
            conn.execute("SELECT set_config('chb.fence_epoch', %s, false),"
                         " set_config('chb.lease_until', %s, false)",
                         (str(token.epoch), repr(token.lease_until)))
            yield conn

    def _repoint(self, region: str, url: str) -> None:
        with self._repoint_lock:
            if url == self._conninfo:
                return
            self._conninfo, self.region = url, region
            self._generation += 1
            self.close()  # idle connections to the old writer

    def _connect(self) -> psycopg.Connection:
        conn = super()._connect()
        self._born[id(conn)] = self._generation
        return conn

    def _checkout(self) -> psycopg.Connection:
        conn = super()._checkout()
        if self._born.get(id(conn)) != self._generation:
            conn.close()
            return self._connect()
        return conn

    def _checkin(self, conn: psycopg.Connection) -> None:
        if self._born.get(id(conn)) != self._generation:
            self._born.pop(id(conn), None)
            conn.close()
            return
        super()._checkin(conn)


def router_from_env() -> RegionRouter | None:
    """For processes without app Settings (the worker): CHB_REGION_DATABASE_URLS + CHB_WITNESS_PATH."""
    urls = dict(part.split("=", 1) for part in os.environ.get("CHB_REGION_DATABASE_URLS", "").split(",")
                if "=" in part)
    path = os.environ.get("CHB_WITNESS_PATH")
    if not urls or not path:
        return None
    return RegionRouter(Witness(path), {k.strip(): v.strip() for k, v in urls.items()},
                        float(os.environ.get("CHB_LEASE_TTL_S", "10")))


# ---------------------------------------------------------------- database side


def init_fence(conn: psycopg.Connection, region: str, epoch: int) -> None:
    """Switch fencing on for this database: from now on every write needs a token."""
    conn.execute(
        "INSERT INTO write_fence (id, region, epoch, accepting_writes) VALUES (1, %s, %s, true)"
        " ON CONFLICT (id) DO UPDATE SET region = EXCLUDED.region, epoch = EXCLUDED.epoch,"
        " accepting_writes = true, updated_at = now()", (region, epoch))


def fence_database(conn: psycopg.Connection) -> None:
    """Make an old primary refuse every write, now and after any restart.

    Two layers: the fence row (the trigger refuses all application writes,
    whatever token they carry) and read-only by default, written to
    postgresql.auto.conf, so a restart cannot undo it. To use this server
    again it must be rebuilt as a standby of the new primary.
    """
    # On a synchronous primary whose standby is gone, a normal commit would wait
    # for the standby forever. This one change must not wait: commit locally.
    conn.execute("SET synchronous_commit = local")
    conn.execute("UPDATE write_fence SET accepting_writes = false, updated_at = now()")
    conn.execute("ALTER SYSTEM SET default_transaction_read_only = on")
    conn.execute("SELECT pg_reload_conf()")


def fence_state(conn: psycopg.Connection) -> dict | None:
    return conn.execute(
        "SELECT region, epoch, accepting_writes FROM write_fence WHERE id = 1").fetchone()


def is_fenced_error(exc: BaseException) -> bool:
    """A write refused by the fence (or by a read-only old primary)."""
    return isinstance(exc, (psycopg.errors.ReadOnlySqlTransaction, NoWriter))
