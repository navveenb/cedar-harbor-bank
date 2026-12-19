# ADR 0011: Every money-moving request carries an idempotency key; entries are immutable, corrected by reversals

Status: accepted · Checkpoint V1 · Course part 11

Course ADR-011 (file 0003 at tags v1 to v5). This record covers the idempotency key; the
immutable entries and reversals are built and explained in ADR 0001, section 4.

## 1. What problem are we solving?
The $500 scenario: a customer sends $500, the server debits the account, then the app
crashes or the network drops before the confirmation arrives. The customer taps again.
Without protection, they are debited twice.

## 2. What constraints do we have?
- Clients cannot tell "failed" from "succeeded but the answer was lost". They will retry.
- Retries can arrive at the same time as the original (double tap) or much later.
- A retry may land on a different server (from V2 on).

## 3. What alternatives exist?
- Required `Idempotency-Key` header, with the outcome stored in the database.
- Deduplicate on the request body (amount, accounts, time window).
- Tell clients never to retry.
- Keep seen keys in server memory or in a cache.

## 4. Why did we choose this approach?
- The key row, the ledger entries and the stored answer are written in **one database
  transaction**. A crash before commit leaves nothing; a crash after commit leaves an answer.
- Same key, same body: the stored answer is returned (`Idempotent-Replayed: true`).
- Same key, different body: rejected with 422 `idempotency_key_reused`, following the IETF
  Idempotency-Key draft. Missing key: 400.
- Concurrent copies of one request: the unique index makes the second wait, then it reads
  the first one's answer.
- Business rejections (for example insufficient funds) are stored too, so a retry gets the
  same answer. Infrastructure errors (5xx) are not stored, so a retry runs again.
- Keys are scoped per client, so two clients cannot collide.

## 5. What are we giving up?
- Every client must generate and keep a key per intent.
- The `idempotency_keys` table grows; it needs a retention job (not built in V1).
- Deduplicating on body alone would also catch "same payment, new key"; we do not.

## 6. What would make us reconsider?
- Moving transfers to asynchronous processing (V4, Part 16): the key must then flow through
  the queue and the outbox as well.
- Splitting services (V5): each service needs its own idempotency for its own side effects.
