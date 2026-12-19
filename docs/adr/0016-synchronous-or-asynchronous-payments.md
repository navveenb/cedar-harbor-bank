# ADR 0016: Communication: synchronous or asynchronous payments

Status: accepted · Checkpoint V4 · Course part 16 (Stage 5, "asynchronous payments")

## 1. What problem are we solving?
Customers now pay people at other banks over payment rails (ACH, RTP, FedNow; all mocked
here). A rail is someone else's system: it can be slow, down for minutes, or tell us the
same thing twice. On payday thousands of payments arrive at once. The spec's failure
segment: *"A payment event arrives twice."*

## 2. What constraints do we have?
- Money must never move twice and never be lost, whatever fails and whenever.
- The customer's money must be reserved the moment we accept the payment, so it cannot be
  spent again while the rail works.
- A rail outage must not take the bank's API down with it.
- Most queues and every webhook deliver **at least once**. Exactly-once delivery is not on
  offer; exactly-once *effect* is our job.
- No new infrastructure packages at this checkpoint.

## 3. What alternatives exist?
- **Synchronous**: the API calls the rail and waits. Simple, but a slow rail makes every
  payment request slow, an outage fails them all, and a timeout leaves the customer not
  knowing whether they paid.
- **Asynchronous with "commit, then publish" to a broker**: loses the message if the app
  dies between the two steps (the dual-write problem).
- **Asynchronous with a transactional outbox** (chosen), the outbox read as a queue with
  `FOR UPDATE SKIP LOCKED`.
- The outbox plus a dedicated broker (Kafka, SQS, RabbitMQ, Redis Streams) fed by a relay.

## 4. Why did we choose this approach?
The flow (`app/payments.py`, `app/outbox.py`, `app/worker.py`, `app/rails.py`; from V5 the
consumers live in `app/payment_saga.py`):

```
POST /payments ──one DB transaction──> idempotency key + ledger HOLD + payments row + outbox event
      │ 202 Accepted ("reserved and queued", not "arrived")
worker ── claims event (SKIP LOCKED, 30 s lease) ── calls rail.submit(payment_ref) ── marks "sent"
rail ──── outcome event (may arrive twice) ──> inbox check (dedupe_key) ──> outbox
worker ── applies outcome once: settled -> capture hold | rejected -> release hold
```

- **Transactional outbox**: the hold and the event commit together or not at all.
  `tests/test_payments_async.py` breaks the outbox write and shows nothing was reserved.
- **At-least-once delivery, idempotent consumers**: a crashed worker's lease runs out and
  another worker takes the event again. Duplicates are stopped by three independent guards:
  the inbox check on the rail's event id, `processed_events` per consumer, and the payment's
  status under a row lock. Underneath them all, the ledger lets a hold be captured or
  released only once. `payment_ref` (`pay_<id>`) is our idempotency key at the rail, so a
  repeated instruction is never paid twice.
- **Retries with exponential backoff and full jitter** (`outbox.backoff_delay`): 0.5 s,
  1 s, 2 s ... capped at 60 s, each a random wait inside that ceiling, so a thousand
  payments that failed together do not retry together.
- **Dead letters**: after 6 deliveries (or at once for a malformed "poison" event) the
  event moves to `dead_letters`. `python -m app.cli dead-letters` lists them;
  `python -m app.cli replay-dead-letter ID` sends one back. The money stays on hold: a dead
  letter can follow a timeout, when the rail may have paid, so nothing is released on a
  guess.
- **Backpressure**: a worker holds at most one batch (10 events) at a time, however long the
  queue. When more than `CHB_QUEUE_MAX_DEPTH` (default 1,000) events wait, `POST /payments`
  answers `503` with `Retry-After: 5` **before** reserving anything, so the client can
  retry later with the same `Idempotency-Key`.
- **PostgreSQL as the queue**: one system to run, and the outbox row *is* the message, so
  "write the event" and "enqueue it" are a single atomic step. Learners can read the queue
  with SQL.

## 5. What are we giving up?
- The customer gets "accepted", not "arrived", and the app must show a pending state.
- The queue shares the primary with the ledger: polling and done rows add load. Done rows
  are kept for the course; a real system would archive them.
- Throughput is bounded by how fast workers can claim rows from PostgreSQL. That is ample
  for Stage 5's illustrative load, not for national scale.
- Events are processed roughly in order, not strictly: an outcome can be applied before
  "sent" is recorded. The payment state machine allows that on purpose.
- More moving parts: a worker process to deploy, watch and scale; dead letters someone must
  look at.
- The mock treats every rail as instant. Real ACH works in batches with cut-off times and
  returns can arrive days later; card networks authorise and capture separately. The course
  covers these; the simulator does not.

## 6. What would make us reconsider?
- Queue polling or done rows show up as a real share of primary load, or several teams need
  to read the same events independently: keep the outbox, add a relay to a dedicated broker
  or event log. Consumers do not change, because they already handle duplicates.
- Dead letters become routine rather than rare: the retry policy or a partner is wrong;
  look before raising the attempt limit.
- A rail with batch windows (ACH) is added for real: batch payments per cut-off and
  settlement window instead of sending one by one (Part 16's efficiency discussion).
- Calls to the rail need their own failure handling (timeouts, a circuit breaker) or their
  own team: extract the rail adapter into a service (V5, Part 17, ADR 0017).

**Exercise.** In `app/payments.py` (from V5: `app/payment_saga.py`), delete the
`consume_once` check from `apply_rail_outcome` and the status check after it. Which test still protects the customer,
and why is relying on that last line of defence alone a bad idea?
