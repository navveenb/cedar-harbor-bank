# Reference environment

The numbers in the book and in `budgets.json` come from one machine. Correctness
results (the tests, the seven financial invariants, the AI evaluations, the
secrets and migration checks) should be the same on any machine. Two gates are
not: **performance smoke** and **cost and carbon** measure time and CPU, so a
slower machine, a laptop on battery or a container running under emulation can
miss their budgets while the code is unchanged.

## The machine

| Item | Value |
|---|---|
| CPU | Intel Xeon @ 2.30 GHz, 4 vCPU (cloud virtual machine) |
| Memory | 16 GB |
| OS | Linux x86_64 |
| Python | 3.13 |
| Redis | 7.0 (the cache tests need `redis-server`) |
| PostgreSQL | 16 (primary and streaming replica on the same machine) |
| Layout | app, PostgreSQL and the load generator on one machine |

## Result of `bash scripts/verify.sh` (main, after the reader-verification fixes)

| Gate | Result | Measured | Budget |
|---|---|---|---|
| tests (whole suite) | PASS | 384 passed, 2 skipped (NOT BUILT) | 0 failed |
| invariant tests | PASS | 7 passed | 0 failed |
| duplication | PASS | 0 duplicated blocks | 0 |
| complexity | PASS | 0 new or grown | 12 per function |
| secrets | PASS | 0 findings | 0 |
| migration safety | PASS | 0 findings | 0 |
| AI evaluations | PASS | 4 of 4 use cases | evals/thresholds.json |
| performance smoke | PASS | transfer p99 64 ms, balance p99 28 ms | 250 / 100 ms |
| cost and carbon | PASS | 4.43 ms CPU per successful request | 4.73 ms |

Go-live review with those gate results: **GO for the learning environment** with
9 manual items for named people; **NO-GO for production**, by design, because the
production controls in the README's security table are not built.

## If your numbers differ

- If a correctness or security gate fails, that is a real problem: open an issue
  with `/tmp/chb-verify/report.txt`.
- If only performance smoke or cost and carbon fail, compare your measurements
  with the table above. The same cloud machine type with a 2.10 GHz processor
  measured 5.73 ms of CPU per successful request and missed the 4.73 ms budget,
  so the go-live review said NO-GO there with the code unchanged. `verify.sh` exits with code 2 in that case. To hold your
  own machine to its own baseline, measure at the previous tag and record the
  result in `budgets.json` (`energy.baseline_cpu_ms_per_successful_request`), as
  its `about` line says. A budget change needs a reviewer.
- Without gate results the go-live review says NO-GO with "item(s) with no
  evidence": a system is never declared ready because the evidence that could
  challenge it is missing.
