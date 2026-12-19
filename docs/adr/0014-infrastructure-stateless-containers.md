# ADR 0014: Infrastructure: serverless, containers or VMs

The chosen design: stateless app containers behind a load balancer.

Status: accepted · Checkpoint V2 · Course part 14 (infrastructure ADR)

Course ADR-014 (file 0006 at tags v1 to v5).

## 1. What problem are we solving?
One app process is a single point of failure and a ceiling on throughput. We want several
instances, so that one can die (or be deployed) while the others keep serving.

## 2. What constraints do we have?
- A retry may land on a different instance from the original request.
  The spec's failure segment: *"A server dies after processing a payment."*
- Transfers must stay exactly-once no matter which instance handles each attempt.
- The team is small; the platform must be easy to run locally and in the course.

## 3. What alternatives exist?
- Containers behind a load balancer (nginx locally; a managed load balancer in a cloud).
- Serverless functions (one function per endpoint).
- Virtual machines with an auto-scaling group.
- Sticky sessions, so each customer always reaches the same instance.

## 4. Why did we choose this approach?
- **Stateless instances**: nothing that matters lives in process memory. Idempotency keys,
  ledger entries and stored answers are in PostgreSQL, so any instance can answer a retry
  of a request that another instance handled. `tests/test_stateless.py` kills one instance
  after a $500 transfer and retries on the other: the customer is debited once.
- Containers run the same way on a laptop, in CI and in production.
- Long-lived processes keep warm database connection pools, which serverless makes harder.
- No sticky sessions: they hide state bugs and make failover uneven.
- nginx retries a failed request on the other instance only for safe cases: it never
  retries a POST on its own. The client retries a transfer with the same key.
- Migrations run once, in a separate `migrate` job, never in each app instance.

## 5. What are we giving up?
- We run and patch the load balancer and containers ourselves (in this simulator).
- Scale-to-zero and per-request billing that serverless offers.
- Every instance opens its own pool to PostgreSQL: connections multiply with instances
  (a pooler such as PgBouncer becomes necessary as we grow).

## 6. What would make us reconsider?
- Very spiky, low-average traffic where scale-to-zero saves real money and energy.
- A managed platform that gives the same statelessness with less operations work.
- Database connections becoming the bottleneck before CPU does.
