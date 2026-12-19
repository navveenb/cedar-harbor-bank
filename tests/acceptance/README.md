# Acceptance tests (owned by people)

These tests come from the spec, not from the code. Part 5 wrote five send-money
scenarios and seven financial invariants; Part 6 gave the answer. People wrote the
tests and their expected results (`expected_results.json`). The build loop's rule
(Part 9, ADR 0010): **an AI coding agent never writes its own pass criteria.**

How the folder is protected:

1. `AGENTS.md` tells AI coding agents never to edit anything here.
2. `.github/CODEOWNERS` sends every change here to the product owner and the ledger
   owners for review.
3. `MANIFEST.sha256` records every file's hash. `scripts/gates.py` fails the
   "tests" gate when a file changes and the manifest does not match. After an
   approved change, a person runs `python3 -m scripts.gates --write-acceptance-manifest`
   and commits the new manifest with it.

| File | What it checks |
|---|---|
| `test_send_money.py` | Scenarios 1 to 5 for send money (4 and 5 are marked NOT BUILT and skip with the reason) |
| `test_invariants.py` | The seven invariants (pytest marker `invariant`, its own gate) |

Two scenarios are not built in the simulator, and the tests say so instead of
disappearing: a payment held for fraud review, and an ACH payment after the
cut-off. A test that cannot pass yet stays visible. Nobody deletes it to get a
green build.
