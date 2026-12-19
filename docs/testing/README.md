# Testing in V8 (Parts 28 to 30)

The course's three sides of testing (spec section 16), and where each lives in the repo.

## 1. Testing code that AI wrote (Part 28)

**Tests come from the spec first, and people own the expected results.**
`tests/acceptance/` holds Part 5's send-money scenarios and the seven financial
invariants, written from the spec, with the expected values in `expected_results.json`.
An AI coding agent never edits the folder (`AGENTS.md`); `CODEOWNERS` routes every change
to the product owner and the ledger owners; the tests gate fails if a file changes without
an approved manifest update. Two scenarios are not built, and say so when they run.

**Property tests** state what must hold for every input and try hundreds of inputs.
`tests/proptest.py` is a hundred-line helper (seeded, edge values first, shrinking);
`tests/test_interest.py` uses it on the interest rounding rule. The helper also finds the
bug in a tempting floating-point version: `balances=[10083], rate=181`.

**Contract tests** pin what one service relies on from another.
`tests/contracts/rail_gateway_v1.json` lists the bank's requests to the rail gateway, the
answers it relies on, and the webhook it accepts. `tests/test_contracts.py` checks the
gateway against it alone, and the bank against it alone (an `httpx.MockTransport` that
fails on any request the contract does not list).

**Mutation tests** check the tests. `scripts/mutation_test.py` plants one small bug at a
time in interest and the ledger's core functions (in a copy under /tmp) and runs the
relevant tests: 18 of 21 killed at V8; the three survivors are equivalent mutants.

## 2. Evaluating the AI features (Part 29)

`scripts/evaluate_ai.py` with the case sets and thresholds in `evals/` (owned by people;
`evals/thresholds.json` records why each threshold is where it is). It also runs a
candidate model in shadow (`--shadow`), checks drift with PSI (`--drift`), plays a worse
model version (`--faults ...`), and reports AI cost and energy per successful outcome.
The AI evaluations are one of the build gates.

## 3. Performance, load, chaos and penetration testing (Part 30)

| Test | Where |
|---|---|
| Performance smoke, every change | `scripts/quality/perf_smoke.py` (gate 8), budgets in `budgets.json` |
| Payday load test | `payday-load-test-plan.md`, `scripts/load.py --ramp`, `scripts/load_lab.py` |
| Stress to the breaking point | `scripts/load.py --stress` |
| Chaos experiments | `scripts/chaos.py` |
| Attacks on the AI features | `scripts/ai_red_team.py` |

People decide what counts as a pass: the thresholds, the budgets and the acceptance
results are theirs. AI helps by drafting cases, generating synthetic data and exploring
edge cases (the property helper is a small, deterministic version of that).
