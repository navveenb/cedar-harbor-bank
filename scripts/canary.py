"""Part 32 on screen: release gates with a canary step. Promote, or roll back.

    CHB_DATABASE_URL=... python3 -m scripts.canary        # three releases, about 20 s

Step 8 of the build loop (Part 9): a release that passed the build gates
(scripts/gates.py) still starts SMALL. Here the bank runs one stable app
instance; the new release goes to ONE more instance, the canary, and this
script, playing the load balancer, sends it 20% of the traffic. Then it
compares the canary with the stable instance:

* error rate: server errors on the canary no more than 0.5 points above stable;
* latency: canary p99 no more than 1.5 x stable p99 + 50 ms;
* the business checks (app/business_checks.py): no new failures;
* the ledger's history: the fingerprint of every entry written before the
  release is unchanged (entries never change; if they did, the release did it).

All pass: PROMOTE (the stable instance moves to the new release). Any
fails: ROLL BACK (the canary stops; only its 20% saw the bug), then correct.

Three releases, each a real process with its own CHB_RELEASE label; the two
bad ones carry SIMULATED bugs (CHB_RELEASE_FAULTS):

* 8.1, a good release            -> promoted
* 8.2, history fails             -> error rate up -> rolled back
* 8.3, transfers move double     -> every HTTP answer is a success; the business
                                    check catches it -> rolled back, then each
                                    wrong transfer is reversed and re-posted

The demo creates its own database, cedar_harbor_canary, and stops every
process it starts by its own process id.
"""

from __future__ import annotations

import logging
import random
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import httpx

from app import business_checks, cli, corrections
from scripts import lab
from scripts.load import percentile

CUSTOMERS = 200
REQUESTS_PER_RELEASE = 600
CANARY_SHARE = 0.20
MAX_ERROR_RATE_INCREASE = 0.005
P99_FACTOR, P99_SLACK_MS = 1.5, 50.0


@dataclass
class Observed:
    """What one instance did during the canary window, as the load balancer saw it."""

    requests: int = 0
    server_errors: int = 0
    latencies_ms: list[float] = field(default_factory=list)

    @property
    def error_rate(self) -> float:
        return self.server_errors / self.requests if self.requests else 0.0

    @property
    def p99_ms(self) -> float:
        return percentile(sorted(self.latencies_ms), 99) if self.latencies_ms else 0.0


@dataclass
class Verdict:
    release: str
    promote: bool
    rows: list[tuple[str, str, str, bool]]  # (signal, stable, canary, passed)


def send_traffic(stable_url: str, canary_url: str, requests: int, seed: int) -> dict[str, Observed]:
    """The load balancer: 80% to stable, 20% to the canary. Mixed reads and transfers."""
    rng = random.Random(seed)
    plan = [("canary" if rng.random() < CANARY_SHARE else "stable",
             rng.choice(("balance", "history", "transfer")), rng.randint(1, CUSTOMERS),
             rng.randint(1, CUSTOMERS), rng.randint(1, 500)) for _ in range(requests)]
    observed = {"stable": Observed(), "canary": Observed()}
    urls = {"stable": stable_url, "canary": canary_url}
    clients = {name: httpx.Client(base_url=url, headers={"X-API-Key": lab.API_KEY}, timeout=10)
               for name, url in urls.items()}

    def one(item) -> None:
        target, op, a, b, cents = item
        client, account = clients[target], cli.account_id_for(a)
        started = time.perf_counter()
        try:
            if op == "balance":
                status = client.get(f"/v1/accounts/{account}/balance").status_code
            elif op == "history":
                status = client.get(f"/v1/accounts/{account}/transactions?limit=20").status_code
            else:
                other = cli.account_id_for(b if b != a else (a % CUSTOMERS) + 1)
                status = client.post("/v1/transfers", headers={"Idempotency-Key": uuid.uuid4().hex},
                                     json={"from_account_id": account, "to_account_id": other,
                                           "amount_cents": cents}).status_code
        except httpx.HTTPError:
            status = 599
        seen = observed[target]
        seen.requests += 1
        seen.server_errors += status >= 500
        seen.latencies_ms.append((time.perf_counter() - started) * 1000)

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(one, plan))
    finally:
        for client in clients.values():
            client.close()
    return observed


def judge(release: str, observed: dict[str, Observed], checks_before: dict[str, int],
          checks_after: dict[str, int], history_unchanged: bool) -> Verdict:
    stable, canary = observed["stable"], observed["canary"]
    new_failures = {name: count - checks_before.get(name, 0) for name, count in checks_after.items()
                    if count > checks_before.get(name, 0)}
    rows = [
        ("server error rate", f"{stable.error_rate:.1%}", f"{canary.error_rate:.1%}",
         canary.error_rate <= stable.error_rate + MAX_ERROR_RATE_INCREASE),
        ("p99 latency", f"{stable.p99_ms:.0f} ms", f"{canary.p99_ms:.0f} ms",
         canary.p99_ms <= stable.p99_ms * P99_FACTOR + P99_SLACK_MS),
        ("business checks", "-", ", ".join(f"{k} +{v}" for k, v in new_failures.items()) or "no new failures",
         not new_failures),
        ("ledger history fingerprint", "-", "unchanged" if history_unchanged else "CHANGED",
         history_unchanged),
    ]
    return Verdict(release, all(row[3] for row in rows), rows)


def print_verdict(verdict: Verdict, observed: dict[str, Observed]) -> None:
    print(f"   {'signal':<28}{'stable':>12}{'canary':>32}  ok?")
    for name, stable, canary, passed in verdict.rows:
        print(f"   {name:<28}{stable:>12}{canary:>32}  {'yes' if passed else 'NO'}")
    print(f"   requests: stable {observed['stable'].requests}, canary {observed['canary'].requests}")
    print(f"   -> {'PROMOTE' if verdict.promote else 'ROLL BACK'} {verdict.release}")


def release(canary_lab: lab.Lab, stable: lab.Bank, version: str, faults: str,
            seed: int) -> tuple[lab.Bank, Verdict]:
    """Canary one release next to the stable instance; return the instance that stays stable."""
    with canary_lab.connect() as conn:
        checks_before = {c.name: c.count for c in business_checks.run_all(conn)}
        history = business_checks.ledger_digest(conn)
    canary = canary_lab.start_bank("app-canary", CHB_RELEASE=version, CHB_RELEASE_FAULTS=faults)
    observed = send_traffic(stable.url, canary.url, REQUESTS_PER_RELEASE, seed)
    with canary_lab.connect() as conn:
        checks_after = {c.name: c.count for c in business_checks.run_all(conn)}
        unchanged = business_checks.ledger_digest(conn, history.up_to_entry_id) == history
    verdict = judge(version, observed, checks_before, checks_after, unchanged)
    print_verdict(verdict, observed)
    if verdict.promote:
        canary_lab.stop(stable.process)  # the stable instance moves to the new release
        return canary_lab.start_bank("app-stable", CHB_RELEASE=version), verdict
    canary_lab.stop(canary.process)
    return stable, verdict


def main() -> None:
    logging.getLogger("cedar_harbor").setLevel(logging.CRITICAL)
    with lab.Lab("cedar_harbor_canary", customers=CUSTOMERS) as canary_lab:
        stable = canary_lab.start_bank("app-stable", CHB_RELEASE="8.0")
        print(f"Stable instance on release 8.0 ({stable.url}). Each release below passed the"
              " build gates\n(scripts/gates.py); now it meets real traffic, a little at a time.")
        releases = [("8.1", "", "a good release"),
                    ("8.2", "history_errors", "SIMULATED bug: transaction history fails"),
                    ("8.3", "transfer_double_amount", "SIMULATED bug: a transfer moves double")]
        for number, (version, faults, what) in enumerate(releases, start=1):
            print(f"\n{number}. Release {version} on one canary instance, 20% of traffic ({what})")
            stable, verdict = release(canary_lab, stable, version, faults, seed=number)
            if not verdict.promote:
                with canary_lab.connect() as conn:
                    fixed, for_a_person = corrections.correct_amount_mismatches(
                        conn, f"release {version} rolled back")
                    clean = all(c.ok for c in business_checks.run_all(conn))
                if fixed or for_a_person:
                    print(f"   corrected {len(fixed)} transfer(s): reversal + re-post through the"
                          f" ledger, never an edit; {len(for_a_person)} for a person;"
                          f" business checks now {'clean' if clean else 'NOT clean'}")
        health = httpx.get(f"{stable.url}/health").json()
        print(f"\nThe bank now runs release {health['release']} on every instance. Customers who"
              " met a bad release:\nonly the canary's 20%, for one short window.")


if __name__ == "__main__":
    main()
