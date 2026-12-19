# Architecture Decision Records

Every major decision answers the course's six questions:

1. What problem are we solving?
2. What constraints do we have?
3. What alternatives exist?
4. Why did we choose this approach?
5. What are we giving up?
6. What would make us reconsider?

The sixth question matters most: it says when this decision should change.

## Numbering: repo ADRs and course ADRs

A repo ADR takes the number of the course ADR register entry that records the same
decision: `0015` here is course ADR-015, "What may and may never be cached". Decisions the
course register does not list keep a repo-only number from `0101` upward, so they can never
collide with a course number. The register has 26 entries (ADR-001 to ADR-026); repo files
exist only for the decisions this code has made so far.

| Repo ADR | Course ADR | Decision | Checkpoint | Course part |
|---|---|---|---|---|
| [0001](0001-relational-database-for-the-ledger.md) | ADR-001 | Relational database for the ledger at launch (PostgreSQL, double-entry, append-only) | V1 | 11, 12 |
| [0008](0008-modular-monolith-first.md) | ADR-008 | Application architecture: modular monolith first | V1 | 8, 10 |
| [0010](0010-the-build-loop-and-its-gates.md) | ADR-010 | How code gets built: the build loop and its review gates (agents in a sandbox, CODEOWNERS, protected acceptance tests, nine gates, canary) | V8 | 9, 32 |
| [0011](0011-idempotency-keys-and-immutable-entries.md) | ADR-011 | Every money-moving request carries an idempotency key; entries are immutable, corrected by reversals | V1 | 11 |
| [0014](0014-infrastructure-stateless-containers.md) | ADR-014 | Infrastructure: serverless, containers or VMs (stateless containers behind a load balancer) | V2 | 14 |
| [0015](0015-what-may-and-may-never-be-cached.md) | ADR-015 | What may and may never be cached (queries first, then a shared cache for history only) | V3 | 15 |
| [0016](0016-synchronous-or-asynchronous-payments.md) | ADR-016 | Communication: synchronous or asynchronous payments (transactional outbox, idempotent consumers, retries, dead letters) | V4 | 16 |
| [0017](0017-splitting-services-and-versioning-apis.md) | ADR-017 | Splitting services and versioning APIs (one service, saga, circuit breaker, /v1 beside /v2) | V5 | 17 |
| [0018](0018-how-we-change-the-running-bank.md) | ADR-018 | How we change the running bank: expand and contract read by a gate, named restore points, corrections by reversal, canary releases | V8 | 18, 32 |
| [0019](0019-ai-deployment-hosted-or-self-hosted.md) | ADR-019 | AI deployment: hosted API or self-hosted model (a mix, behind one AI gateway) | V6 | 19 |
| [0020](0020-fraud-one-model-call-rules-decide.md) | ADR-020 | Fraud: one model call, rules decide | V6 | 20 |
| [0021](0021-kyc-workflow-rules-and-people-decide.md) | ADR-021 | KYC: AI workflow with structured outputs, rules and people decide | V6 | 21 |
| [0022](0022-support-assistant-rag-with-retrieval-permissions.md) | ADR-022 | Support assistant: RAG with retrieval permissions | V6 | 22 |
| [0023](0023-disputes-fenced-agent-compliance-workflow.md) | ADR-023 | Disputes: a fenced agent; compliance summaries stay a workflow | V6 | 23 |
| [0026](0026-deployment-single-region-or-multi-region.md) | ADR-026 | Deployment: single region or multi-region (one writer region, synchronous standby in a second region, lease + epoch fencing, scripted failover) | V7 | 26 |
| [0101](0101-pessimistic-row-locking.md) | none (repo only) | Pessimistic row locking for balance checks | V1 | 7, 11 |
| [0102](0102-read-routing-and-replication-lag.md) | none (repo only) | Read routing: replicas for history, the primary for money decisions (V7: a circuit breaker for the replica) | V2 | 14 |

Course decisions this repo follows without a file of its own: money stored as whole cents
with currency (course ADR-005) and "only the ledger module writes ledger entries" (course
ADR-006, checked by `tests/test_architecture.py`).

Parts 28 to 30 and 32 (V8) add no new course ADR: V8 builds what ADR-010 (Part 9) and
ADR-018 (Part 18) decided, so their repo files arrive with it. The testing material is
described in `docs/testing/README.md`, operations in `docs/operations/README.md`.

Part 31 (V7, observability) has no course ADR; its design is described in
`docs/observability/README.md`. Part 26's recovery targets and measured numbers are in
`docs/resilience/recovery-targets.md`.

**Old numbers.** Tags `v1` to `v5` were cut before this renumbering. There the same files
are numbered 0001 to 0006:

| At tags v1 to v5 | Now |
|---|---|
| 0001 Modular monolith at launch | 0008 |
| 0002 Relational database for the ledger | 0001 |
| 0003 Idempotency keys | 0011 |
| 0004 Pessimistic row locking | 0101 |
| 0005 Read routing and replication lag | 0102 |
| 0006 Stateless containers behind a load balancer | 0014 |
