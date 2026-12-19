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
| `v2` | Horizontal scaling: stateless instances, load balancer, read replica | 14 | Done |
| `v3` | Caching and database optimisation | 15 | Done |
| `v4` | Asynchronous payments | 16 | Done |
| `v5` | Service extraction | 17 | Done |
| `v6` | AI integration (all models simulated) | 19 to 23 | Done |
| `v7` | Resilience and observability | 26, 31 | Planned |
| `v8` | Production-readiness simulation | 32 | Planned |

Switch with `git checkout v1`, `git checkout v2` and so on (and back with `git checkout main`).
Each tag has its own README, tests and Docker Compose file for that stage.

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
  before the funds check, so two simultaneous withdrawals cannot overdraw. See ADR 0101.
- **Money is integer cents** everywhere: `BIGINT` in the database, strict `int` in the API
  (`10.50` and `"1050"` are rejected).
- **GET /accounts/{id}/balance** and **GET /accounts/{id}/transactions** (newest first,
  keyset pagination with `?before=`).
- **Structured JSON logs**, a request id on every request (`X-Request-ID`, echoed or
  generated), and **GET /health**.
- **Baseline security for a learning environment**: settings and secrets from environment
  variables, input validation at the edge, a demo API key in the `X-API-Key` header.
- **Tests**, **ADRs**, a **load script** and **Docker Compose**.

## What V2 adds (Part 14: scale out and scale reads)

- **Stateless app instances**: nothing that matters lives in process memory, so any
  instance can serve any request, including the retry of a request another instance
  handled (ADR 0014). Each response names its instance in `X-Served-By`.
- **nginx load balancer** in front of two app instances (`deploy/nginx/nginx.conf`).
- **PostgreSQL streaming read replica** (`deploy/postgres/`), built with `pg_basebackup`.
- **Read routing by consistency** (`app/db.py`, `app/reads.py`, ADR 0102):
  balances and every money decision read from the **primary**; transaction history may
  read from the **replica**, and falls back to the primary if the replica is unreachable.
  Each read response says where it came from in `X-Read-Source`.
- `/health` reports the instance and the state of the primary and the replica.
- New tests: routing rules, a real replica with replication lag created on purpose, and
  two real app processes where one dies after a $500 transfer.

## What V3 adds (Part 15: make it fast)

Fix slow queries first, then cache only what is safe to cache (ADR 0015).

- **Query fixes, measured.** `scripts/perf_lab.py` builds a synthetic copy of the ledger in
  its own schema and EXPLAINs the app's own SQL before and after. History is now ordered by
  time, newest first, and served by one index shaped like the query,
  `ledger_entries_account_created (account_id, created_at DESC, id DESC)`. The lab shows the
  February statement of a busy account going from 92,328 rows read and thrown away to the
  50 rows returned, and the tempting half-fix (an index the planner ignores). V2's
  `(account_id, id DESC)` index is dropped because nothing needs it any more.
  Results: [docs/performance/part-15-query-plans.md](docs/performance/part-15-query-plans.md).
- **Statement periods**: `GET /accounts/{id}/transactions?from_date=2026-02-01&to_date=2026-02-28`
  (inclusive UTC dates).
- **Caching rules as code** (`app/cache.py`, `POLICY`): available and posted balances, the
  funds check, idempotency answers and account data used when money moves can **never** be
  cached; any attempt raises `NeverCache`. History pages may be cached for 30 seconds.
- **A shared Redis cache** for history pages, through a small hand-written client
  (`app/redis_client.py`, no new packages). Set `CHB_REDIS_URL` to turn it on; without it
  the app behaves exactly like V2. A transfer invalidates both accounts' history after it
  commits (versioned keys). Responses show `X-Cache: hit | miss | off`, and
  `X-Read-Source: cache` on a hit.
- **Fails open**: if Redis is slow or down, reads go to the database and `/health` reports
  `"cache": "unreachable"` with status `degraded` (still 200).
- **The wrong architecture, runnable**: `scripts/wrong_balance_demo.py` caches a balance the
  "fast" way and shows the second $500 payment it would approve.
- **Partitioning by month** is shown in the lab (pruning to 1 of 13 partitions for a
  statement; 13 of 13 for a balance) and deliberately **not** applied to the live table.

What it costs: a new service to run and secure, history that can be up to 30 seconds (plus
replica lag) stale, an index that every insert must update, and a rule every new write path
must follow (invalidate history after commit).

### Try it (V3)

```bash
bash scripts/dev_postgres.sh start
export CHB_DATABASE_URL="$(bash scripts/dev_postgres.sh url)" CHB_API_KEY="pick-a-long-random-string"
python3 -m app.cli migrate && python3 -m app.cli seed --customers 1000

python3 -m scripts.perf_lab                      # before/after query plans (about 10 s)
python3 -m scripts.wrong_balance_demo            # why balances are never cached

bash scripts/dev_redis.sh start
export CHB_REDIS_URL="$(bash scripts/dev_redis.sh url)"
uvicorn app.main:create_app --factory --port 8000 --no-access-log &

for i in 1 2; do curl -s -D - -o /dev/null -H "X-API-Key: $CHB_API_KEY" \
  localhost:8000/accounts/acc_000001/transactions | grep -i -E "x-cache|x-read-source"; done
# first: X-Cache: miss, X-Read-Source: primary   second: X-Cache: hit, X-Read-Source: cache

bash scripts/dev_redis.sh stop                   # Redis gone: still 200, X-Cache: miss
curl -s localhost:8000/health                    # "cache": "unreachable", "status": "degraded"
```

Run the lab with the dev replica running (or not started at all): a stopped replica can
fall too far behind the lab's writes; `bash scripts/dev_postgres.sh destroy` resets both.

## What V4 adds (Part 16: asynchronous payments)

Payments to payees at other banks over a **mock** payment rail (ACH, RTP or FedNow in name;
no real network is involved). ADR 0016.

- **`POST /payments`** (Idempotency-Key required) answers **202 Accepted**. One database
  transaction writes the idempotency key, a **ledger hold** for the amount (money reserved,
  not moved), the `payments` row and a `payment.submitted` event in the **transactional
  outbox** (`outbox_events`). **`GET /payments/{id}`** shows `pending`, `sent`, `settled`
  or `failed`.
- **A worker** (`python -m app.worker`) claims events with `FOR UPDATE SKIP LOCKED` and a
  30-second lease, calls the rail with `payment_ref` (`pay_<id>`) as the rail's idempotency
  key, then applies the rail's outcome: **capture** the hold (settled) or **release** it
  (rejected). Run several workers; they never take the same event.
- **At-least-once delivery, idempotent consumers**: an inbox check on the rail's event id
  (`dedupe_key`), a `processed_events` row per consumer and event, the payment's status
  under a row lock, and underneath, the ledger's own "capture or release once" rule.
- **Retries with exponential backoff and full jitter**, then a **dead-letter table** after
  6 deliveries: `python -m app.cli dead-letters`, `python -m app.cli replay-dead-letter ID`,
  `python -m app.cli queue`. Money for a dead-lettered payment stays on hold.
- **Backpressure**: above `CHB_QUEUE_MAX_DEPTH` waiting events (default 1,000),
  `POST /payments` answers `503` with `Retry-After: 5` before reserving anything.
- **A mock rail that misbehaves on demand** (`app/rails.py`): `CHB_RAIL_LATENCY_MS`,
  `CHB_RAIL_FAILURE_RATE`, `CHB_RAIL_DUPLICATE_RATE`; payees starting `ben_closed` are
  rejected. Its records sit in `mock_rail_payments`, standing in for the partner's database.
- New internal account `acc_payments_outbound` receives captured payments (settlement with
  the rail operator is not simulated).

What it costs: the customer sees "accepted", not "arrived"; a worker process to run and
watch; queue load on the primary; dead letters someone must handle.

### Try it (V4)

```bash
bash scripts/dev_postgres.sh start
export CHB_DATABASE_URL="$(bash scripts/dev_postgres.sh url)" CHB_API_KEY="pick-a-long-random-string"
python3 -m app.cli migrate && python3 -m app.cli seed --customers 100

python3 -m scripts.payments_demo        # three acts: bad day, outage + dead letters, replay

uvicorn app.main:create_app --factory --port 8000 --no-access-log &
CHB_RAIL_LATENCY_MS=300 CHB_RAIL_FAILURE_RATE=0.3 CHB_RAIL_DUPLICATE_RATE=1 python3 -m app.worker &

curl -s -X POST localhost:8000/payments -H "X-API-Key: $CHB_API_KEY" \
  -H "Idempotency-Key: rent-2026-12" -H "Content-Type: application/json" \
  -d '{"from_account_id":"acc_000001","rail":"rtp","beneficiary_id":"ben_landlord","amount_cents":50000}'
# 202 {"payment_id": ..., "status": "pending", ...}; a second, identical call is a replay
curl -s -H "X-API-Key: $CHB_API_KEY" localhost:8000/payments/1     # soon "settled"
python3 -m app.cli queue                                            # {"pending": 0, "done": 2, "dead": 0}
```

Stop the background processes with `kill %1 %2` (or by their process ids).

## What V5 adds (Part 17: services, APIs and teams)

One service split out of the modular monolith, along the clearest boundary, with the rules
every call across a network needs. ADR 0017.

- **The rail gateway** (`services/rail_gateway/`): the payment rail adapter as its own
  service, process and data (schema `rail_gateway`; its own database in production), in
  front of a MOCK payment network. API `POST /v1/rail-payments` (idempotent on
  `payment_ref`), `GET /v1/rail-payments/{ref}`, `PUT /v1/chaos` (simulator only: latency,
  failures, duplicate or lost webhooks), `GET /health`. It imports nothing from `app/`.
- **Everything else stays a modular monolith**, the ledger above all: splitting it would
  put a network hop inside every money decision.
- **Timeouts, error meaning and a circuit breaker** around the call
  (`app/rail_client.py`, `app/circuit_breaker.py`): connection refused or 503 means "not
  accepted, retry"; a read timeout means "outcome unknown, ask first"; 5 failures in a row
  open the breaker for 10 s, then one trial call.
- **The payment saga** (`app/payment_saga.py`): reserve funds → send to rail → settle, or
  **compensate** by releasing the hold on a definite rejection. Never compensate on a
  timeout: ask the gateway, then carry on or resend safely. Every step is logged in
  `payment_saga_steps` (`python -m app.cli payment-log ID`). `reconcile` finds payments
  whose outcome webhook was lost; the worker runs it every 30 s.
- **Signed webhooks**: `POST /v1/webhooks/payment-rail`, HMAC-SHA256 in `X-Rail-Signature`
  (`CHB_RAIL_WEBHOOK_SECRET`); duplicates are acknowledged and dropped.
- **Versioned API**: every V1 to V4 route is now also under `/v1` (frozen contract);
  **`/v2/payments`** takes money as `{"value_cents": ..., "currency": "USD"}`, a `payee`
  object, returns string ids (`pay_123`) and the saga steps. Unversioned paths still work
  and carry `Deprecation: true` and a `Link` to their `/v1` successor.
- **Architecture tests** (`tests/test_architecture.py`): only `app/ledger.py` writes ledger
  tables (course ADR-006); the gateway never imports the bank; the bank never reads the
  gateway's tables.
- The worker uses the gateway when `CHB_RAIL_GATEWAY_URL` is set, otherwise the V4
  in-process mock rail (kept as a fast fake for tests and demos).

What it costs: a second deployable with its own keys and secrets, network failures that
did not exist inside one process, payments visibly "in between" while a saga runs, and two
API versions to maintain. Calls use HTTP and JSON, not the gRPC that course ADR-007 named
for internal calls, because the repo adds no packages (see ADR 0017).

### Try it (V5)

```bash
bash scripts/dev_postgres.sh start
export CHB_DATABASE_URL="$(bash scripts/dev_postgres.sh url)"
python3 -m app.cli migrate

python3 -m scripts.saga_demo     # starts both services, six scenes, stops them (about 10 s)
```

Or by hand, in four terminals (each with `CHB_DATABASE_URL` exported):

```bash
# 1. the rail gateway (MOCK network)
CHB_RAIL_DATABASE_URL=$CHB_DATABASE_URL CHB_RAIL_GATEWAY_KEY=gateway-key-change-me \
CHB_RAIL_WEBHOOK_SECRET=webhook-secret-change-me CHB_BANK_WEBHOOK_URL=http://127.0.0.1:8000 \
  uvicorn services.rail_gateway.app:create_gateway_app --factory --port 8100
# 2. the bank
CHB_API_KEY=pick-a-long-random-string CHB_RAIL_WEBHOOK_SECRET=webhook-secret-change-me \
  uvicorn app.main:create_app --factory --port 8000 --no-access-log
# 3. the worker, using the gateway
CHB_RAIL_GATEWAY_URL=http://127.0.0.1:8100 CHB_RAIL_GATEWAY_KEY=gateway-key-change-me \
  python3 -m app.worker
# 4. a v2 payment, then its saga log
python3 -m app.cli seed --customers 10
curl -s -X POST localhost:8000/v2/payments -H "X-API-Key: pick-a-long-random-string" \
  -H "Idempotency-Key: v2-rent" -H "Content-Type: application/json" \
  -d '{"from_account_id":"acc_000001","amount":{"value_cents":50000,"currency":"USD"},"payee":{"beneficiary_id":"ben_landlord","rail":"rtp"}}'
curl -s -H "X-API-Key: pick-a-long-random-string" localhost:8000/v2/payments/pay_1
curl -s -X PUT localhost:8100/v1/chaos -H "X-Service-Key: gateway-key-change-me" \
  -H "Content-Type: application/json" -d '{"latency_ms": 3000}'   # now watch a timeout resolve
curl -s -D - -o /dev/null -H "X-API-Key: pick-a-long-random-string" \
  localhost:8000/accounts/acc_000001/balance | grep -i -E "deprecation|link"
```

Stop each process with Ctrl+C.

## What V6 adds (Parts 19 to 23: AI integration)

> **Every model in V6 is SIMULATED.** No AI service is called and nothing is downloaded.
> The "models" in `app/ai/` are small deterministic functions that behave like real ones
> in the ways the course teaches: they cost money and energy per token, take time, fail
> when a provider is down, get hard inputs wrong, and sometimes say what their sources do
> not. Prices, energy and latency are illustrative. Documents, identities, merchants and
> card data are synthetic. The fraud model is a real logistic regression, trained on
> synthetic data.

The rule for every use case: if a rule can decide it exactly, a rule decides. Models
score, read, find and draft; rules and people decide. Nothing in `app/ai/` can write a
ledger entry (`tests/test_architecture.py`).

| Part | Use case | AI ladder step | Code | ADR |
|---|---|---|---|---|
| 19 | The AI gateway: one door for every call | platform | `app/ai/gateway.py`, `app/ai/models.py` | [0019](docs/adr/0019-ai-deployment-hosted-or-self-hosted.md) |
| 20 | Fraud screening of card authorisations | 1: one model call | `app/ai/fraud.py`, `app/card_authorizations.py` | [0020](docs/adr/0020-fraud-one-model-call-rules-decide.md) |
| 21 | KYC document reading | 2: workflow | `app/ai/kyc.py` | [0021](docs/adr/0021-kyc-workflow-rules-and-people-decide.md) |
| 22 | Support assistant | 2: workflow | `app/ai/support.py`, `app/ai/support_corpus.py` | [0022](docs/adr/0022-support-assistant-rag-with-retrieval-permissions.md) |
| 23 | Dispute case preparation | 3: agent | `app/ai/disputes.py`, `app/dispute_deadlines.py` | [0023](docs/adr/0023-disputes-fenced-agent-compliance-workflow.md) |
| 23 | Compliance case summaries (the contrast) | 2: workflow | `app/ai/compliance.py` | 0023 |

- **The AI gateway** (Part 19). A policy per use case: data classes allowed in prompts,
  models for easy and hard work, token and cost limits per call and per day, a timeout,
  and the no-AI path (`rules` or `person`). Card numbers and social security numbers never
  go into any prompt. Routing sends easy work to the small self-hosted model and hard work
  to the large hosted one; on an outage or a timeout it falls back to the next model, but
  identity documents never reach the provider that keeps prompts. Every attempt is a row
  in `ai_calls` (tokens, cost in micro-dollars, energy in mWh, latency, outcome, a prompt
  hash, never the prompt). `GET /v2/ai/usage`, `python -m app.cli ai-usage`.
- **Fraud** (Part 20). `POST /v2/card-authorizations` (Idempotency-Key required; a MOCK
  card network). Hard rules first (over $2,500, blocked merchant, 10 debits in an hour),
  then one score from `fraud-lr-v1` (`app/ai/fraud_model_v1.json`), then rules decide:
  review (customer confirms in the app) from 0.40, decline from 0.80. Features come from the
  ledger now (debits in the last hour) and from a nightly table (`fraud_account_features`,
  `python -m app.cli fraud-features`), used only while younger than 26 hours. Model down,
  too slow, not a number or stale features: rules decide alone. Each decision is stored in
  `fraud_decisions` with plain-word reasons, the score and the model version; an approval
  becomes a ledger hold. Payments to other banks (`/v1/payments`, `/v2/payments`) are
  scored in **shadow mode** only: recorded, never acted on.
- **KYC** (Part 21). `POST /v2/kyc/applications`, `GET /v2/kyc/applications/kyc_{id}`. The
  reader returns five fields with confidences, checked against a schema; rules compare them
  with the application and ask a MOCK issuer whose document number it is; a rule approves
  only a clean match; everything else waits in `kyc_reviews` for a named person
  (`python -m app.cli kyc-queue`, `kyc-decide`). A database CHECK refuses any decision not
  made by `rule:...` or `person:...`. Modes `off`, `shadow`, `assist`.
- **Support assistant** (Part 22). `POST /v2/support/questions` (demo header
  `X-Demo-Customer-ID`). Permissions first, then hybrid search (BM25 + vectors, fused by
  rank), reranking, a grounding threshold, an answer composed only from retrieved passages
  with citations, a check that every sentence appears in a passage it cites, and hand-over
  to a person (`support_handoffs`) when grounding is weak. A semantic cache
  (`support_answer_cache`) serves public FAQ answers only.
- **Disputes agent** (Part 23). `POST /v2/disputes` opens a case; rules set the Regulation
  E deadlines (simplified, `app/dispute_deadlines.py`) and a database trigger keeps them;
  the worker runs the agent from the outbox (`dispute.prepare`). Four read-only tools in
  READ ONLY transactions, the never list in code, step and cost limits, state saved after
  each step (resumes after a crash), every step in `dispute_steps`, every claim checked
  against the tool result it cites. A named person decides (`python -m app.cli
  dispute-decide`). `GET /v2/disputes/dsp_{id}`, `python -m app.cli dispute-log ID`.
- **Compliance summaries** (Part 23 contrast). A fixed workflow: rules gather facts, one
  model call drafts, rules check citations (`python -m app.cli compliance-summary ACCOUNT`).

New settings (all optional): `CHB_AI_PROVIDERS_DOWN` (for example `hosted-a`),
`CHB_AI_FAULTS` (`support_hallucinates`, `agent_unsupported_evidence`, `agent_rogue_tool`,
`agent_loops`, `agent_sets_deadline`, `kyc_model_says_approve`, `kyc_malformed_output`),
`CHB_FRAUD_PAYMENTS_MODE` (`shadow` or `off`), `CHB_FRAUD_FEATURE_MAX_AGE_S` (93600),
`CHB_KYC_AI_MODE` (`off`, `shadow`, `assist`).

What it costs (illustrative, from the demos): a fraud score about $0.000001 and 3 ms; a
support answer about $0.00007, or $0.000001 from the cache; a dispute case file about
$0.007 over six model calls. Beyond money: a model to retrain, validate and watch for
drift and fairness; a review queue to staff for KYC and support hand-overs; a GPU cluster
for the self-hosted models; the gateway on the path of every AI call.

### Try it (V6)

```bash
python3 -m scripts.ai_gateway_demo          # Part 19, no database needed (under a second)

bash scripts/dev_postgres.sh start
export CHB_DATABASE_URL="$(bash scripts/dev_postgres.sh url)"
python3 -m app.cli migrate

python3 -m scripts.fraud_demo               # Part 20: six payments, model down, stale features
python3 -m scripts.fraud_fairness           # Part 20: the fairness check (no database)
python3 -m scripts.train_fraud_model --check  # the model file is what the code trains
python3 -m scripts.kyc_demo                 # Part 21: wrong identity, review queue, modes
python3 -m scripts.support_demo             # Part 22: permissions, grounding, cache
python3 -m scripts.disputes_demo            # Part 23: the fenced agent, and the workflow contrast
python3 -m app.cli ai-usage                 # the AI bill of all of the above
```

Each demo runs in about a second. Over HTTP:

```bash
export CHB_API_KEY="pick-a-long-random-string"
python3 -m app.cli seed --customers 10 && python3 -m app.cli fraud-features
uvicorn app.main:create_app --factory --port 8000 --no-access-log &
curl -s -X POST localhost:8000/v2/card-authorizations -H "X-API-Key: $CHB_API_KEY" \
  -H "Idempotency-Key: card-1" -H "Content-Type: application/json" \
  -d '{"account_id":"acc_000001","merchant_id":"mrc_gadget_hub","amount":{"value_cents":140000,"currency":"USD"},"channel":"online","location":"online"}'
curl -s -X POST localhost:8000/v2/support/questions -H "X-API-Key: $CHB_API_KEY" \
  -H "Content-Type: application/json" -d '{"question":"Do you charge a monthly fee?"}'
curl -s -H "X-API-Key: $CHB_API_KEY" localhost:8000/v2/ai/usage
```

Start the server with `CHB_AI_PROVIDERS_DOWN=self-hosted` to watch fraud fall back to
rules, or `CHB_AI_FAULTS=support_hallucinates` to watch the grounding check. Disputes
opened over HTTP are prepared by the worker (`python3 -m app.worker`). Stop background
processes by their process ids.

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

### Scale out locally (V2)

```bash
bash scripts/dev_postgres.sh start-replica          # streaming replica on port 54330
export CHB_REPLICA_DATABASE_URL="$(bash scripts/dev_postgres.sh replica-url)"

CHB_INSTANCE_NAME=app1 uvicorn app.main:create_app --factory --port 8001 --no-access-log &
CHB_INSTANCE_NAME=app2 uvicorn app.main:create_app --factory --port 8002 --no-access-log &

curl -s -D - -o /dev/null -H "X-API-Key: $CHB_API_KEY" \
  localhost:8001/accounts/acc_000001/balance | grep -i x-        # X-Read-Source: primary
curl -s -D - -o /dev/null -H "X-API-Key: $CHB_API_KEY" \
  localhost:8002/accounts/acc_000001/transactions | grep -i x-   # X-Read-Source: replica
```

Send a transfer to port 8001, then retry it with the same `Idempotency-Key` on port 8002:
the second answer is a replay. Without Docker there is no nginx here; the Compose setup
below adds it.

Stop the databases when done: `bash scripts/dev_postgres.sh stop` (or `destroy` to delete them).

## Run it with Docker Compose

```bash
cp .env.example .env        # then edit every value
docker compose up --build
```

This starts:

```
             client
               |
        lb (nginx, 127.0.0.1:8080)
          /            \
      app1              app2          stateless; any instance serves any request
        |  \          /  |
        |   +-- history pages (30 s) ---> redis (shared cache, V3)
        |   writes, balances  ---> db-primary <--- worker (V4: outbox, saga V5)
        |                              |              | HTTP, timeouts, breaker
        +-- history reads --------> db-replica        v
                                                 rail-gateway (V5, MOCK network)
                                                 signed webhooks back to lb
```

plus a one-off `migrate` job (schema, synthetic customers and their fraud features on the
primary). V6 adds no container: the AI use cases run inside the app instances and the worker
(which also runs the disputes agent), with SIMULATED models. The API is on
http://127.0.0.1:8080. Watch `X-Served-By` alternate between `app1` and `app2`.
Try `docker compose stop app1` and keep sending requests.

For the V1 setup (one app, one database, port 8000), `git checkout v1` first.

The Compose file is updated with each checkpoint, but the course's build environment has no
Docker daemon, so it has not been run there. Treat it as untested; the scripts in "Run it
locally" run the same pieces without Docker, and those are what the tests cover.

## Tests

```bash
bash scripts/run_tests.sh   # starts a throwaway PostgreSQL primary + replica in /tmp, runs pytest, stops them
```

Or point pytest at any empty PostgreSQL database you can drop schemas in:
`CHB_TEST_DATABASE_URL=postgresql://... python3 -m pytest`. Tests that need a real replica
read `CHB_TEST_REPLICA_URL` and are skipped without it. Tests that need Redis start their own
`redis-server` on a free port and stop it at the end (skipped if the binary is missing).

| File | What it proves |
|---|---|
| `tests/test_ledger.py` | The ledger invariant (all entries sum to zero, per layer and per transaction); the database rejects an unbalanced transaction; holds, captures, releases and reversals |
| `tests/test_immutability.py` | UPDATE, DELETE and TRUNCATE on ledger tables fail |
| `tests/test_retry_500.py` | The $500 retry: lost confirmation, crash before commit, simultaneous retries; debited exactly once |
| `tests/test_concurrency.py` | Simultaneous withdrawals cannot overdraw; opposite transfers do not deadlock |
| `tests/test_transfers_api.py` | Idempotency replay and conflict, validation (integer cents only), unknown accounts, API key |
| `tests/test_api_basics.py` | Health, request ids, balances, history pagination, JSON logs |
| `tests/test_read_routing.py` | Balances read from the primary, history from the replica; money decisions never touch the replica; fallback when the replica is down |
| `tests/test_replica.py` | Against a real streaming replica: history served from it; with replay paused (lag), the balance is still correct and only the history is stale |
| `tests/test_stateless.py` | Two real app processes: one dies after a $500 transfer, the retry on the other is a replay, debited once |
| `tests/test_cache_rules.py` | V3: balances, funds checks and idempotency answers can never be cached; a balance read makes no cache call; a cache full of fake balances changes no money decision; the wrong-balance demo |
| `tests/test_history_cache.py` | V3: hit and miss, invalidation after a transfer, two instances sharing Redis vs stale in-process caches, TTL, Redis down (fail open), statement periods |
| `tests/test_redis_client.py` | V3: the hand-written RESP client against a real `redis-server` (started by the tests in `/tmp`) |
| `tests/test_perf_lab.py` | V3: the new index removes discarded rows; partition pruning for statements but not balances; the lab never touches the real ledger |
| `tests/test_payments_async.py` | V4: hold + payment + event in one transaction (and nothing when the event write fails); idempotent submit; settle and reject; a duplicating rail; the same event delivered twice; out-of-order outcomes; retries with backoff; dead letters and replay; poison events; backpressure; a worker dying mid-payment; a chaos run that keeps every invariant; the demo |
| `tests/test_outbox.py` | V4: four workers in parallel claim 200 events with none taken twice; leases; bounded queue depth; backoff ceilings and jitter; unknown topics |
| `tests/test_payment_saga.py` | V5: the saga through the real HTTP client and the gateway (in process): settle, compensate on rejection, duplicate webhooks, a timeout after and before the rail got it, the breaker opening with money still reserved, lost webhooks and reconciliation, webhook signatures |
| `tests/test_rail_gateway.py` | V5: the extracted service alone: service key, idempotency, signed outcomes, rejections, status, chaos |
| `tests/test_rail_client.py` | V5: each network failure mapped to "not accepted", "unknown" or "invalid"; the breaker stops calls |
| `tests/test_circuit_breaker.py` | V5: closed, open, half-open with one trial, with a fake clock |
| `tests/test_api_versions.py` | V5: v1 contract frozen, deprecation headers, v2 shape, one payment readable through both versions, one idempotency key across versions |
| `tests/test_architecture.py` | V5: only the ledger module writes ledger tables; the gateway and the bank do not reach into each other. V6: nothing in `app/ai` can move money or write outside its own tables; only the AI gateway runs a model |
| `tests/test_services_e2e.py` | V5: the bank and the gateway as real processes over real HTTP (runs `scripts/saga_demo.py`) |
| `tests/test_ai_gateway.py` | V6: routing by difficulty, fallback on outage and timeout (still billed), identity data never sent to a provider that keeps prompts, data classes and card or social security numbers refused, token and daily budget limits, the call log holds costs but no customer data, append-only |
| `tests/test_fraud.py` | V6: the model file is what the training code produces; approve, review and decline with plain-word reasons; **the model is unavailable** (rules decide alone); slow model; stale features; hard rules; **an LLM never authorises a payment**; idempotent authorisations; shadow scoring of payments never affects them; the fairness check |
| `tests/test_kyc.py` | V6: a rule approves a clean match; **AI extracts the wrong identity** and a person decides; a forged document caught by the issuer check; noisy scans to the large model; reader unavailable; schema failures (including a model that tries to approve); the database refuses decisions by anything but a rule or a person; off, shadow and assist modes |
| `tests/test_support_assistant.py` | V6: answers with citations; **never from a document the customer may not see** (permissions before ranking); own letters only; weak grounding and invented sentences hand over to a person; the semantic cache for public FAQ questions only; card numbers never sent |
| `tests/test_disputes_agent.py` | V6: the agent prepares and a person decides; **unsupported evidence** is caught; never-list tools refused; read-only tools even when buggy; step and cost limits; resume after a crash; deadlines from rules only; Reg E deadline rules; the worker runs cases from the outbox; compliance summaries are a fixed workflow with one model call |
| `tests/test_ai_demos.py` | V6: every AI demo runs and shows what the course says it shows |

Exercises:

- Remove `FOR UPDATE` from `app/accounts.py` and run `python3 -m pytest tests/test_concurrency.py`.
  Watch the account go negative.
- In `app/reads.py`, change the balance read to `Consistency.EVENTUAL` and run
  `bash scripts/run_tests.sh tests/test_replica.py tests/test_read_routing.py`.
  Watch a customer get an outdated balance.
- (V3) In `app/cache.py`, mark `available_balance` as cacheable and cache it in
  `reads.account_balance`. Run `bash scripts/run_tests.sh tests/test_cache_rules.py` and
  read which customer harm each failing test describes.
- (V3) In `app/ledger.py`, change the history `ORDER BY` back to `e.id DESC` and run
  `python3 -m scripts.perf_lab`. Which plan changes, and why?
- (V4) In `app/payment_saga.py` (at V4: `app/payments.py`), remove `consume_once` and the
  status check from `apply_rail_outcome`, then run
  `bash scripts/run_tests.sh tests/test_payments_async.py`.
  What still stops a double capture, and what goes wrong instead?
- (V5) In `app/payment_saga.py`, release the hold when `RailOutcomeUnknown` is raised.
  Run `bash scripts/run_tests.sh tests/test_payment_saga.py`: what happens to the bank's
  books when the rail had in fact paid?
- (V6) In `app/ai/support.py`, `SupportAssistant.search`, rank `self.passages` instead of
  `allowed`, then filter the results by permission afterwards. Run
  `bash scripts/run_tests.sh tests/test_support_assistant.py`: which customer sees what?
- (V6) In `app/ai/fraud.py`, `decide`, approve whenever the model is unavailable instead of
  applying the rules-only limits. Which test fails, and what would a fraudster do during an
  outage?
- (V6) In `app/ai/disputes.py`, add a tool `issue_provisional_credit`. What stops it, and
  where? Then remove `SET TRANSACTION READ ONLY` and run
  `tests/test_disputes_agent.py::test_tools_run_read_only_even_if_one_has_a_bug`.

## Load test

With the app running and seeded:

```bash
CHB_API_KEY=... python3 -m scripts.load --base-url http://127.0.0.1:8000 \
    --duration 20 --concurrency 20 --accounts 1000
```

It mixes transfers (30% by default, each with a fresh idempotency key) with balance and
history reads, and prints requests per second and p50 / p95 / p99 latency per operation.
With Docker Compose, use `--base-url http://127.0.0.1:8080` to go through the load balancer.
With `CHB_REDIS_URL` set (V3), history reads of a small set of accounts (`--accounts 50`)
start hitting the cache; balance reads never do.
Numbers depend entirely on your machine; compare runs, not absolute values.

## Project layout

```
app/
  main.py           app factory (uvicorn app.main:create_app --factory)
  config.py         settings from CHB_* environment variables
  db.py             small connection pool, read routing (primary / replica), schema setup
  schema.sql        tables, immutability and balance triggers
  accounts.py       customers and accounts; row locking
  ledger.py         double-entry ledger: post, hold, capture, release, reverse, balances
  idempotency.py    claim a key, remember the answer
  transfers.py      the transfer use case (one database transaction)
  reads.py          balance and history use cases, each with its consistency
  cache.py          caching rules (what may never be cached) and cache back ends
  payments.py       payments over a rail: submit, send, apply the outcome (V4)
  outbox.py         transactional outbox used as the queue; retries, dead letters
  worker.py         the payment worker process (python -m app.worker)
  rails.py          what a payment rail looks like, and the in-process MOCK rail
  payment_saga.py   the payment saga: send, settle or compensate, reconcile (V5)
  rail_client.py    HTTP client for the rail gateway: timeouts, error meaning (V5)
  circuit_breaker.py  closed / open / half-open (V5)
  api_v2.py         /v2 payments: amount with currency, saga steps (V5)
  redis_client.py   a tiny Redis client: just enough RESP for the cache
  api.py            HTTP routes
  schemas.py        request/response models and validation
  security.py       demo API key check
  observability.py  JSON logs, request ids, safe error answers
  errors.py         domain errors and their HTTP codes
  cli.py            migrate, seed, queue, dead-letters, replay-dead-letter, payment-log;
                    V6: ai-usage, fraud-features, kyc-queue, kyc-decide, dispute-log,
                    dispute-decide, compliance-summary
  card_authorizations.py  card authorisations: fraud screen, then a ledger hold (V6)
  dispute_deadlines.py    Regulation E deadlines as rules (V6, simplified)
  api_ai.py         /v2 routes for the AI use cases (V6)
  ai/               V6, every model SIMULATED:
    models.py       simulated models and providers: prices, energy, latency, faults
    gateway.py      the AI gateway: policies, routing, fallback, limits, call log
    fraud.py        features, the fraud score, rules that decide, reasons
    fraud_training.py, fraud_model_v1.json   synthetic training data and the trained model
    kyc.py          document reading workflow, schema, rules, review queue
    support.py, support_corpus.py   retrieval with permissions, grounding, cache
    disputes.py     the fenced disputes agent
    compliance.py   compliance case summaries: a fixed workflow
services/rail_gateway/  the extracted rail gateway service and its MOCK network (V5)
deploy/nginx/       load balancer configuration
deploy/postgres/    replication setup for the primary and the replica
scripts/            dev_postgres.sh, dev_redis.sh, run_tests.sh, load.py,
                    perf_lab.py, wrong_balance_demo.py, payments_demo.py, saga_demo.py;
                    V6: ai_gateway_demo.py, fraud_demo.py, fraud_fairness.py,
                    train_fraud_model.py, kyc_demo.py, support_demo.py, disputes_demo.py
tests/              pytest suite
docs/adr/           architecture decision records, numbered like the course ADR register
                    (repo-only decisions from 0101; map in docs/adr/README.md)
docs/performance/   measured query plans
```

Modules touch only their own tables and call each other through functions, so a later
checkpoint can split them along these seams (ADR 0008). V5 did that once, for the rail
gateway (ADR 0017); `tests/test_architecture.py` keeps the seams honest.

## Security: what this demo does, and what a real bank would need

| This demo | A production bank would need instead |
|---|---|
| One shared service key between the bank and the rail gateway (`X-Service-Key`); webhooks signed with one shared HMAC secret, no timestamp | mTLS or signed short-lived tokens per service; webhook signatures that include a timestamp and are rejected when old; key rotation |
| One shared API key in `X-API-Key` | Customer sign-in with OAuth 2.0 / OpenID Connect, MFA and step-up authentication for payments; mTLS or signed tokens between services; per-customer authorisation on every account |
| Secrets in environment variables | A secrets manager or HSM/KMS, rotation, short-lived database credentials |
| One database user with full rights | Least-privilege roles (the app role has no UPDATE/DELETE on ledger tables at all), separate migration role |
| HTTP on localhost | TLS everywhere, WAF, bot and DoS protection, rate limits per customer and per device |
| JSON logs to stdout | Tamper-evident audit logs, central log storage with retention rules, security monitoring and alerting |
| Synthetic data | Data classification, encryption at rest, masking, retention and deletion under GLBA and state privacy laws; PCI DSS scope control for card data |
| Simulated models behind an in-process AI gateway; policies as Python constants | Real providers under contract and vendor risk review; the gateway as a service with its own access control; model risk management for the fraud model; evaluations, red-teaming and monitoring for generative and agentic AI (NIST AI RMF) |
| `X-Demo-Customer-ID` header for the support assistant; any API key holder can decide reviews through the CLI | The customer from the signed-in session; staff roles, four-eyes approval and audit for KYC and dispute decisions |
| Unit and API tests | Plus threat modelling, code review gates, dependency and container scanning, penetration testing, change management and independent model/vendor risk reviews |

The course's regulatory companion lists the US rules to check (for example GLBA, PCI DSS,
FFIEC guidance, NYDFS Part 500). None of them is implemented here.

## Not built yet (by design)

Resilience and observability dashboards (V7) and the production-readiness simulation (V8)
arrive in later checkpoints. Only the rail gateway is a separate service; open banking
consent flows and a v1 sunset plan are discussed in Part 17, not built. Balance snapshots
are recorded as the next step for balance reads (ADR 0015) and not built. Partitioning is
shown in the lab only. Replica lag is not measured or used for routing yet (see ADR 0102).
Payment rails are mocks that settle instantly: ACH batches, cut-off times, late returns,
card networks and settlement with the rail operator are not simulated (ADR 0016).

V6: every model is simulated; no real model, embedding service, vector database, OCR,
identity verification service, card network or MCP server is used. The mock card network
only authorises: card holds are never captured or released by a clearing file. Dispute
decisions record the outcome; refunds and provisional credits are not posted. Evaluation
pipelines and AI tracing dashboards come with Parts 29 and 31; cost per successful outcome
(Part 24) is taught from the `ai_calls` numbers, not built as a feature.

## License

No license has been chosen yet. The course owner will choose one before the repo is
published; until then there is no LICENSE file.
