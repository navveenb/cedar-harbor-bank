# ADR 0102: Read routing: replicas for history, the primary for money decisions

Status: accepted · Checkpoint V2 · Course part 14

Repo-only ADR (file 0005 at tags v1 to v5). Part 14's course ADR is ADR-014 (infrastructure,
ADR 0014 here); read routing has no course number.

## 1. What problem are we solving?
At one million customers the primary's CPU sits at 85%, and most of the load is reads:
customers opening the app to look at their transactions. We want to move reads off the
primary without ever showing, or acting on, a wrong balance.

## 2. What constraints do we have?
- Streaming replicas are **asynchronous**: they lag the primary by milliseconds normally,
  and by seconds or minutes under load, during vacuum or after a network hiccup.
- A balance used to approve a payment must reflect every committed transfer.
  The spec's failure segment: *"A customer sees an outdated balance."*
- A replica can be down; the bank must still work.

## 3. What alternatives exist?
- Send all reads to the primary (simple, but it does not relieve the primary).
- Send all reads to replicas (fast, but stale balances lead to overdrafts and angry customers).
- Route by the **consistency each read needs** (chosen).
- Lag-aware routing: use the replica only while its measured lag is under a threshold.
- Synchronous replication (`synchronous_commit = remote_apply`): no lag, slower writes.

## 4. Why did we choose this approach?
Every read in `app/reads.py` declares what it needs, and `app/db.py` routes it:

| Read | Consistency | Goes to | Why |
|---|---|---|---|
| Balance (`/accounts/{id}/balance`) | STRONG | primary | Customers and code decide on it |
| Funds check inside a transfer | (part of the write) | primary, locked | It is the money decision |
| Transaction history | EVENTUAL | replica, else primary | A list one second behind is acceptable |

- The rule is one small pure function (`choose_source`), easy to test and to review.
- If the replica cannot be reached, eventual reads fall back to the primary. That is always
  safe: the primary is never staler than a replica.
- Every response says where it was read (`X-Read-Source`), so learners can see the routing.

## 5. What are we giving up?
- Read-your-writes on history: right after a transfer, the history list may not show it yet,
  even though the balance does. The UI should show the confirmation from the transfer answer.
- A newly opened account may briefly be missing on the replica, so its history can 404 for
  a moment. (V2 does not handle this; see the exercise below.)
- Balance reads still load the primary. V3 (Part 15) fixes slow queries and records why
  balances are never cached; a balance snapshot is the next step (ADR 0015).
- If the replica host hangs instead of refusing connections, each history read waits for
  the connect timeout before falling back. V7 (Part 26) adds a circuit breaker: after 3
  failed attempts in a row the replica is skipped for 10 s (`app/db.py`).

## 6. What would make us reconsider?
- Replica lag regularly above a few seconds: add lag-aware routing, or route a customer's
  reads to the primary for a short time after they write.
- Balance reads dominating primary load: snapshots and query fixes (Part 15) before anything
  else; never a cache that can serve a stale available balance.
- A regulatory need for zero data loss on failover: synchronous replication (Part 26).

**Exercise.** In `tests/test_replica.py`, open a new account while replay is paused and
request its history. What does the customer see? Propose a fix.
