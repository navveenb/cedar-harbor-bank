# Cedar Harbor Bank: reference repo for the system design course

> **Educational simulator. Not a bank.** Cedar Harbor Bank is a fictional bank.
> This repository uses synthetic customers, simulated money and mock integrations
> only. It is not a deployable or regulated banking platform, has not been
> security-reviewed for production, and must not hold real customer data or real money.

This repo grows with the course: each checkpoint is a git tag that matches a part
of the course, so you can see exactly what changed and why.

## Checkpoints

| Tag | What you experience | Course part | Status |
|---|---|---|---|
| `v1` | One application and one database: ledger, transfers, idempotency | 10, 11 | Done |
| `v2` | Horizontal scaling | 14 | Planned |
| `v3` | Caching and database optimisation | 15 | Planned |
| `v4` | Asynchronous payments | 16 | Planned |
| `v5` | Service extraction | 17 | Planned |
| `v6` | AI integration | 19 to 23 | Planned |
| `v7` | Resilience and observability | 26, 31 | Planned |
| `v8` | Production-readiness simulation | 32 | Planned |

Switch with `git checkout v1` (and back with `git checkout main`).

## What is in V1

- **Accounts** for synthetic customers, plus two internal accounts (a funding source for
  opening deposits and a mock card-merchant pool).
- **Double-entry ledger** (`app/ledger.py`): every transaction's entries sum to zero.
  Entries are **immutable**: database triggers reject UPDATE, DELETE and TRUNCATE.
  Mistakes are fixed with a **reversal**, a new transaction.
- **Pending, posted and available balances**: a hold (card authorisation) sits in the
  pending layer until it is captured or released. Available = posted + open hold debits.
- **POST /transfers** with a required `Idempotency-Key` header. Same key and same body
  returns the same answer; same key with a different body is rejected (422). The key, the
  ledger entries and the stored answer commit in **one database transaction**.
- **Concurrency safety**: account rows are locked (`SELECT ... FOR UPDATE`, in id order)
  before the funds check, so two simultaneous withdrawals cannot overdraw. See ADR 0004.
- **Money is integer cents** everywhere: `BIGINT` in the database, strict `int` in the API
  (`10.50` and `"1050"` are rejected).
- **GET /accounts/{id}/balance** and **GET /accounts/{id}/transactions** (newest first,
  keyset pagination with `?before=`).
- **Structured JSON logs**, a request id on every request (`X-Request-ID`, echoed or
  generated), and **GET /health**.
- **Baseline security for a learning environment**: settings and secrets from environment
  variables, input validation at the edge, a demo API key in the `X-API-Key` header.
- **Tests**, **ADRs**, a **load script** and **Docker Compose**.

## Run it locally (no Docker)

Needs Python 3.11+ and PostgreSQL 14+ binaries (`initdb`, `pg_ctl`) on the machine.

```bash
python3 -m pip install -r requirements.txt

# A throwaway PostgreSQL under /tmp (trust auth, for learning only)
bash scripts/dev_postgres.sh start
export CHB_DATABASE_URL="$(bash scripts/dev_postgres.sh url)"
export CHB_API_KEY="pick-a-long-random-string"      # never commit real secrets

python3 -m app.cli migrate
python3 -m app.cli seed --customers 1000            # synthetic customers acc_000001...

uvicorn app.main:create_app --factory --port 8000 --no-access-log
```

Try it:

```bash
curl -s localhost:8000/health

curl -s -H "X-API-Key: $CHB_API_KEY" localhost:8000/accounts/acc_000001/balance

# The $500 transfer. Run it twice: the second answer is a replay, not a second debit.
curl -s -i -X POST localhost:8000/transfers \
  -H "X-API-Key: $CHB_API_KEY" -H "Idempotency-Key: rent-2026-12" \
  -H "Content-Type: application/json" \
  -d '{"from_account_id":"acc_000001","to_account_id":"acc_000002","amount_cents":50000,"description":"Rent"}'

curl -s -H "X-API-Key: $CHB_API_KEY" "localhost:8000/accounts/acc_000001/transactions?limit=5"
```

Interactive API docs: http://localhost:8000/docs

Stop the database when done: `bash scripts/dev_postgres.sh stop` (or `destroy` to delete it).

## Run it with Docker Compose

```bash
cp .env.example .env        # then edit every value
docker compose up --build
```

This starts PostgreSQL, runs a one-off `migrate` job (schema + synthetic customers) and
starts the app on http://127.0.0.1:8000.

## Tests

```bash
bash scripts/run_tests.sh          # starts a throwaway PostgreSQL in /tmp, runs pytest, stops it
```

Or point pytest at any empty PostgreSQL database you can drop schemas in:
`CHB_TEST_DATABASE_URL=postgresql://... python3 -m pytest`.

| File | What it proves |
|---|---|
| `tests/test_ledger.py` | The ledger invariant (all entries sum to zero, per layer and per transaction); the database rejects an unbalanced transaction; holds, captures, releases and reversals |
| `tests/test_immutability.py` | UPDATE, DELETE and TRUNCATE on ledger tables fail |
| `tests/test_retry_500.py` | The $500 retry: lost confirmation, crash before commit, simultaneous retries; debited exactly once |
| `tests/test_concurrency.py` | Simultaneous withdrawals cannot overdraw; opposite transfers do not deadlock |
| `tests/test_transfers_api.py` | Idempotency replay and conflict, validation (integer cents only), unknown accounts, API key |
| `tests/test_api_basics.py` | Health, request ids, balances, history pagination, JSON logs |

Exercise: remove `FOR UPDATE` from `app/accounts.py` and run
`python3 -m pytest tests/test_concurrency.py`. Watch the account go negative.

## Load test

With the app running and seeded:

```bash
CHB_API_KEY=... python3 -m scripts.load --base-url http://127.0.0.1:8000 \
    --duration 20 --concurrency 20 --accounts 1000
```

It mixes transfers (30% by default, each with a fresh idempotency key) with balance and
history reads, and prints requests per second and p50 / p95 / p99 latency per operation.
Numbers depend entirely on your machine; compare runs, not absolute values.

## Project layout

```
app/
  main.py           app factory (uvicorn app.main:create_app --factory)
  config.py         settings from CHB_* environment variables
  db.py             small connection pool, schema setup
  schema.sql        tables, immutability and balance triggers
  accounts.py       customers and accounts; row locking
  ledger.py         double-entry ledger: post, hold, capture, release, reverse, balances
  idempotency.py    claim a key, remember the answer
  transfers.py      the transfer use case (one database transaction)
  reads.py          balance and history use cases
  api.py            HTTP routes
  schemas.py        request/response models and validation
  security.py       demo API key check
  observability.py  JSON logs, request ids, safe error answers
  errors.py         domain errors and their HTTP codes
  cli.py            migrate and seed commands
scripts/            dev_postgres.sh, run_tests.sh, load.py
tests/              pytest suite
docs/adr/           architecture decision records
```

Modules touch only their own tables and call each other through functions, so a later
checkpoint can split them along these seams (ADR 0001).

## Security: what this demo does, and what a real bank would need

| This demo | A production bank would need instead |
|---|---|
| One shared API key in `X-API-Key` | Customer sign-in with OAuth 2.0 / OpenID Connect, MFA and step-up authentication for payments; mTLS or signed tokens between services; per-customer authorisation on every account |
| Secrets in environment variables | A secrets manager or HSM/KMS, rotation, short-lived database credentials |
| One database user with full rights | Least-privilege roles (the app role has no UPDATE/DELETE on ledger tables at all), separate migration role |
| HTTP on localhost | TLS everywhere, WAF, bot and DoS protection, rate limits per customer and per device |
| JSON logs to stdout | Tamper-evident audit logs, central log storage with retention rules, security monitoring and alerting |
| Synthetic data | Data classification, encryption at rest, masking, retention and deletion under GLBA and state privacy laws; PCI DSS scope control for card data |
| Unit and API tests | Plus threat modelling, code review gates, dependency and container scanning, penetration testing, change management and independent model/vendor risk reviews |

The course's regulatory companion lists the US rules to check (for example GLBA, PCI DSS,
FFIEC guidance, NYDFS Part 500). None of them is implemented here.

## Not in V1 (by design)

Caching, queues, payment rails (ACH, cards, FedNow, RTP), multiple services, AI features,
read replicas and load balancing all arrive in later checkpoints. Holds exist in the
ledger module and the seed data, but V1 has no HTTP endpoint for card authorisations.

## License

No license has been chosen yet. The course owner will choose one before the repo is
published; until then there is no LICENSE file.
