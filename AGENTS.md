# Instructions for AI coding agents working in this repository

You are helping build Cedar Harbor Bank, an EDUCATIONAL SIMULATOR of a US bank. These
rules come from the course's build loop (Part 9, ADR 0010). They are not suggestions:
the build gates and the reviewers check every one of them. If a task seems to need you
to break a rule, stop and say so in your change description instead of breaking it.

## How you work

1. Work in a sandbox branch named `agent/<short-task-name>`, never on `main`. You never
   merge your own change; a person who is not you reviews it (see `.github/CODEOWNERS`).
2. Start from the spec and the ADRs (`docs/adr/`, mapped in `docs/adr/README.md`).
   Read the module you change, its tests and the ADR it follows before you write code.
3. Make the smallest change that does the task. Ask for a change, not a rewritten file.
4. Run the gates before you hand over: `python3 -m scripts.gates` (see "Gates" below),
   and paste the table into your change description. A change with a failing gate is
   not ready, whatever the tests say.

## Never

- **Never edit `tests/acceptance/`, `evals/` or `budgets.json`, or their expected
  results.** People write the pass criteria; you never write or change your own. If a
  test there fails, your code is wrong, or the spec is: say which, and stop.
- **Never write ledger entries outside `app/ledger.py`.** Every money movement asks the
  ledger module (course ADR-006). `tests/test_architecture.py` checks this.
- **Never update or delete a ledger row**, in code or in SQL, and never switch a trigger
  off. A mistake is corrected by a reversal (`app/corrections.py`, ADR-011). The
  migration safety gate refuses such SQL.
- **Never use floating point for money.** Money is whole cents (`int`, `BIGINT`) with a
  currency (course ADR-005). Rounding rules are written down where they are used
  (example: `app/interest.py`).
- **Never weaken the never list.** An AI agent in this bank never moves money, changes
  balances, opens or closes accounts, gives final KYC approval, makes credit decisions
  or sets dispute deadlines (`app/ai/disputes.py`, `NEVER`). Never add a tool to an
  agent that writes, and never remove `SET TRANSACTION READ ONLY` from tool calls.
- **Never send a model a card number or a social security number**, and never call a
  model except through the AI gateway (`app/ai/gateway.py`).
- **Never cache a balance or a funds check** (ADR 0015, `app/cache.py`).
- **Never commit a secret.** Settings come from `CHB_*` environment variables; demo
  values say "demo", "test" or "not-a-secret".
- **Never weaken a gate, a limit or a check to make your change pass** (budgets, limits
  in `scripts/quality/`, thresholds, the fence, the business checks).

## Reuse before you write

Use the shared parts that exist: money and validation (`app/schemas.py`), idempotency
(`app/idempotency.py`), the ledger, the outbox (`app/outbox.py`), the AI gateway, the
business checks (`app/business_checks.py`), the lab for demos (`scripts/lab.py`). The
duplication gate fails on copied blocks; the complexity gate fails on functions over the
limit in `budgets.json`.

## Gates

```bash
bash scripts/dev_postgres.sh start && bash scripts/dev_postgres.sh start-replica
export CHB_DATABASE_URL="$(bash scripts/dev_postgres.sh url)"
export CHB_TEST_DATABASE_URL="$CHB_DATABASE_URL"
export CHB_TEST_REPLICA_URL="$(bash scripts/dev_postgres.sh replica-url)"
python3 -m scripts.gates
```

Tests, invariant tests, duplication, complexity, secrets, migration safety, AI
evaluations, performance smoke, cost and carbon. Correctness and security are must-pass.

## Green coding and green prompting

Send what the screen needs (history: 20 rows in /v2), one query instead of a query in a
loop, size for the next stage, not for 50 million customers. Keep prompts short and
stable, use the smallest model that passes the evaluations, and stay inside the token
budgets in the AI gateway's policies.
