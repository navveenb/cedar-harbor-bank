# The first hour of an incident (V8, Part 32)

> Educational simulator. Cedar Harbor Bank is fictional; roles, times and tools are an
> example for the course. A real bank's plan is approved by its own incident, legal and
> compliance teams, and names real people.

The goal of the first hour is not to find the root cause. It is to **stop the harm, keep
the money right, and start the clocks that the rules start.** The root cause comes later,
in a blameless postmortem (Part 31).

## Roles (named before go-live; the go-live review checks it)

| Role | Does | Does not |
|---|---|---|
| Incident commander (IC) | Declares the incident, decides, keeps time, assigns the roles below | Debug |
| Operations lead | Runs the commands: rollback, freeze, failover, replay | Decide alone to restore or fail over |
| Ledger owner | Judges money correctness: what is wrong, which customers, how to correct | Edit ledger rows (never) |
| Communications lead | Status page, customer messages, internal updates every 30 minutes | Guess at causes in public |
| Compliance on call | Decides whether a notification clock has started, records when | Wait for the root cause before deciding |
| Scribe | Writes the timeline as it happens: times, decisions, who | Leave gaps to fill in later |

## Minute 0 to 5: detect and declare

- An alert pages (app/alerts.py: every page has a first runbook step), a business check
  fails (`/ops/status`), or a customer reports a problem.
- The person paged declares an incident if **money may be wrong, customers cannot move
  money, or data may have left the bank.** Declaring early is cheap; declaring late is not.
- Open the incident record. Write the time of detection. Name the IC.

## Minute 5 to 15: stop the harm

Pick by what is broken. Smallest step that stops the harm first.

| What we see | First step | Command (simulator) |
|---|---|---|
| A release just went out | Freeze deployments; roll the canary back | scripts/canary.py shows the rule |
| Money moved wrongly (`confirmed_amount_mismatch`, `unbalanced_ledger`) | Stop money movement for the affected path; keep reads up | page the ledger owner |
| History rewritten (ledger fingerprint changed) | Stop writes; take no step that loses evidence | scripts/bad_deploy_demo.py, scene 3 |
| Payments stuck or dead-lettered | Check the worker and the rail; do not replay yet | `python3 -m scripts.daily_ops stuck` |
| A region lost | The failover procedure, run by the operations lead, decided by the IC | `python3 -m scripts.failover` (Part 26) |
| An AI feature misbehaving | Turn its AI off: rules or people take over (every use case has a no-AI path) | `CHB_KYC_AI_MODE=off`, `CHB_FRAUD_PAYMENTS_MODE=off`, provider down list |

Never, in any incident: edit or delete ledger rows, switch a trigger off, or replay
payments before the ledger owner has said what already happened.

## Minute 15 to 30: know the damage

- Run the business checks and the reconciliation (`python3 -m scripts.daily_ops`).
- List the customers and transactions affected, by id, from the checks' examples.
- Decide the repair with the ledger owner:
  - wrong amounts from code: **roll back, then reverse and re-post** (`app/corrections.py`);
  - history rewritten in place: **point-in-time restore** to the last named restore point
    (ADR 0018), then replay the requests after it with their own idempotency keys;
  - stuck or dead-lettered payments: fix the cause, then replay (`app.cli replay-dead-letter`).
- Record when the bank **determined** what happened. The notification clocks run from
  that moment, not from the root cause.

## Minute 30 to 60: tell the people who need to know

- Customers affected: what happened to their money and what we are doing, in plain words.
- Inside the bank: an update every 30 minutes until resolved, even when nothing changed.
- Regulators (decided by compliance, from the time the bank determined it): the course's
  spec names a federal regulator notification no later than 36 hours after determining a
  notification incident, and 72 hours for a cyber incident under NYDFS Part 500 (Part 5).
  Check the current rules with compliance; this document is not legal advice.
- Keep the evidence: logs, traces (`CHB_TRACES_PATH`), the gate table of the release, the
  business check output, the timeline.

## After the hour

Keep going until the checks are clean and the customers are made whole. Then a blameless
postmortem within five business days: timeline, what helped, what got in the way, and
actions with owners (a new gate, a new business check, a runbook step). The chaos finding
in V8 (payments dead-lettered after a short rail outage) is the kind of action that
comes out of one.
