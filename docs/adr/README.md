# Architecture Decision Records

Every major decision answers the course's six questions:

1. What problem are we solving?
2. What constraints do we have?
3. What alternatives exist?
4. Why did we choose this approach?
5. What are we giving up?
6. What would make us reconsider?

The sixth question matters most: it says when this decision should change.

| ADR | Decision | Checkpoint | Course part |
|---|---|---|---|
| [0001](0001-modular-monolith-at-launch.md) | Modular monolith at launch | V1 | 8, 10 |
| [0002](0002-relational-database-for-the-ledger.md) | Relational database (PostgreSQL) with a double-entry, append-only ledger | V1 | 11, 12 |
| [0003](0003-idempotency-keys.md) | Idempotency keys on every money-moving request | V1 | 11 |
| [0004](0004-concurrency-row-locking.md) | Pessimistic row locking for balance checks | V1 | 7, 11 |
| [0005](0005-read-routing-and-replication-lag.md) | Read routing: replicas for history, the primary for money decisions | V2 | 14 |
| [0006](0006-stateless-containers-behind-a-load-balancer.md) | Stateless app containers behind a load balancer | V2 | 14 |
