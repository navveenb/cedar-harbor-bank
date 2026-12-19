# ADR 0017: Splitting services and versioning APIs

Status: accepted · Checkpoint V5 · Course part 17 (Stage 6, "services, APIs and teams")

## 1. What problem are we solving?
The bank now has several teams. The payments-integration team changes rail code often
(new rails, partner quirks, certificates) and does not want to ship the whole bank each
time. Partners and open banking clients need an API that does not break under them while
it improves. The spec's failure segment: *"A downstream service times out."*

## 2. What constraints do we have?
- Money must stay correct when a call crosses a network: timeouts, partial failures and
  duplicates are now normal, and no database transaction spans two services.
- Only the ledger module writes ledger entries (course ADR-006); the ledger must stay
  strongly consistent and in one place.
- Existing clients must keep working.
- A small team: every new service is a new thing to deploy, monitor and secure.
- No new packages in the course repo.

## 3. What alternatives exist?
- Stay a modular monolith (ADR 0001 and course ADR-008).
- Microservices everywhere: accounts, ledger, transfers, payments, notifications.
- Extract the ledger.
- Extract **one** service along the clearest boundary: the payment rail adapter (chosen).
- For the API: change v1 in place; version in a header; version in the path (chosen).

## 4. Why did we choose this approach?
**Extract the rail gateway, and only it** (`services/rail_gateway/`):
- It is already a boundary: it talks to outside partners, changes for outside reasons,
  belongs to one team, and the bank used it through one interface (`submit`, `status`).
  V4's `MockRail` and V5's `HttpRailClient` offer the same two calls, so the extraction
  changed one line in the worker's wiring.
- It owns its data (schema `rail_gateway`; its own database in production) and imports
  nothing from the bank. `tests/test_architecture.py` checks both directions, and that only
  `app/ledger.py` writes ledger tables.
- **Never the ledger**: splitting it would put a network hop inside every money decision and
  turn simple ACID transactions into distributed ones, for no team or scaling need.
- Everything else stays a **modular monolith**: accounts, ledger, transfers, payments,
  reads and caching. Their boundaries are module boundaries, cheap to change.

**Calls across the boundary** (`app/rail_client.py`, `app/circuit_breaker.py`):
- **Timeouts**: connect 0.5 s, read 2 s.
- **Errors sorted by meaning**: refused or 503 means *not accepted* (retry later); a read
  timeout or 5xx means *outcome unknown* (ask before acting); other 4xx means *invalid*
  (dead-letter it).
- **Circuit breaker**: 5 failures in a row open it for 10 s; then one trial call. While open,
  calls fail in microseconds without touching the network. State is per worker process.

**A saga instead of a distributed transaction** (`app/payment_saga.py`): reserve funds
(local) → send to rail (remote) → settle (local) or **compensate** by releasing the hold
(local). Each step is committed on its own and logged in `payment_saga_steps`
(`GET /v2/payments/{id}` shows them; `python -m app.cli payment-log ID`).
**Compensate only on a definite no**: after a timeout the saga asks the gateway
(`GET /v1/rail-payments/{ref}`); if the rail has it, carry on; if not, sending again is safe
because `payment_ref` is the rail's idempotency key. Lost webhooks are found by
`reconcile`, which the worker runs every 30 s.

**Signed webhooks**: the gateway signs each outcome with HMAC-SHA256 over the raw body
(`X-Rail-Signature`); the bank checks it with its own code (`app/security.py`).

**Path versioning**: `/v1/...` is the V1 to V4 contract, frozen
(`tests/test_api_versions.py` pins its fields). `/v2/payments` carries money as an amount
**with its currency** (course ADR-005), payees as an object, string ids (`pay_123`) and
the saga steps. Both versions are adapters over the same use case: a payment made through
v2 can be read through v1. Unversioned paths keep working, marked `Deprecation: true` with
a `Link` to their `/v1` successor. Path versions are visible in logs, easy to route in a
gateway, and obvious to partners.

**HTTP and JSON between the services, not gRPC.** Course ADR-007 named gRPC as the default
for an internal call once a module is split. The repo uses HTTP and JSON because it adds no
packages and learners can read every request with `curl`. The decisions that matter here
(timeouts, error meaning, idempotency, breaker) are the same with gRPC. A real bank would
follow ADR-007 or record why not.

## 5. What are we giving up?
- A second deployable, a second schema, service keys and webhook secrets to manage, and
  network failures that did not exist inside one process.
- No atomic commit across services: a payment can sit in "sent" until its outcome arrives
  or reconciliation finds it. The customer sees intermediate states.
- Each worker has its own breaker; a fleet of workers learns about an outage separately.
- Two API versions to maintain, test and document until v1 is retired. Retiring it needs a
  published date and usage numbers, which this simulator does not have.
- The webhook signature has no timestamp, so a captured webhook could be replayed (the
  bank's duplicate checks make that harmless here, but a real integration signs a time).

## 6. What would make us reconsider?
- Another part needs its own release cycle, team or scaling profile (for example
  notifications or fraud scoring): extract it the same way, along a module boundary, with
  the same rules for calls.
- The gateway becomes a bottleneck or a single point of failure: run several instances
  behind a load balancer (it is stateless apart from its database).
- Calls between services multiply: a service mesh or gRPC with shared deadlines and retries
  (course ADR-007).
- Many teams consume payment events: move from the outbox-as-queue to a broker (ADR 0016).
- v1 traffic falls to zero: announce a sunset date and remove it.

**Exercise.** In `app/payment_saga.py`, release the hold when `RailOutcomeUnknown` is raised
(compensate on a timeout). Run `bash scripts/run_tests.sh tests/test_payment_saga.py`.
What would the customer and the bank's books look like after
`test_timeout_after_the_rail_accepted_is_resolved_by_asking`?
