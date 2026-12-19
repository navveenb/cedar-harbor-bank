# ADR 0023: Disputes: a fenced agent; compliance summaries stay a workflow

Status: accepted · Checkpoint V6 · Course part 23 (Stage 10)

Course ADR-023. The planner and the case writer are SIMULATED; card data is a MOCK.

## 1. What problem are we solving?
Debit card disputes (Regulation E) need a case file: the payment, nearby card activity,
the merchant, what the customer said. Which evidence matters depends on what the last
lookup showed, and cases stay open for weeks. Analysts spend most of their time
gathering. The spec's failure segment: *"The agent produces unsupported evidence."* The
wrong architecture: *"an agent for a deterministic workflow."*

## 2. What constraints do we have?
- Regulation E deadlines (provisional credit, investigation) are fixed by rules.
- The decision, and any money that moves, belong to a person and the ledger.
- Every piece of evidence must be traceable to its source.
- Agents loop, ask for tools they should not have, and cost more the longer they run.

## 3. What alternatives exist?
- People gather everything by hand.
- A fixed workflow that fetches the same four things for every case.
- **An agent with read-only tools, limits, evidence checks and a person who decides**
  (chosen, step 3 on the AI ladder).
- An agent that also decides, credits and closes cases.

## 4. Why did we choose this approach?
`app/ai/disputes.py`, five fences:
1. **Tools**: an allow-list of four read-only fetches, each in a READ ONLY database
   transaction, scoped to the case (the model picks the tool, never the account).
2. **The never list** in code: no tool moves money, changes balances, opens or closes
   accounts, approves KYC, makes credit decisions or sets deadlines. Requests for such a
   tool are refused and audited; two refusals stop the agent.
3. **Limits**: 8 steps and 60,000 micro-dollars per case by default.
4. **Evidence**: every claim cites a tool result and names a field; the check reads it.
   Unsupported claims are kept apart and never shown as evidence.
5. **A person decides** (`decide_case`, named reviewers only).

Deadlines come from `app/dispute_deadlines.py` when the case opens; a trigger refuses any
later change. State is saved after every step (`agent_state`), so a case survives a crash;
every step is in `dispute_steps` (append-only). The worker runs the agent from the outbox
(`dispute.prepare`). The planner gets a compact context, not every raw result (79 tokens
instead of 939 in the demo).

**Compliance case summaries stay a workflow** (`app/ai/compliance.py`): rules gather the
same facts every time, one model call drafts, rules check citations. An agent there would
add cost, latency and risk for nothing.

## 5. What are we giving up?
- An agent run costs more than a fixed workflow (about 7,000 micro-dollars per case here,
  illustrative) and is harder to test exhaustively.
- Read-only tools mean the agent cannot even draft a credit; operations post it.
- Evidence checks need claims to name their fields: free-form insight is not accepted.

## 6. What would make us reconsider?
- Cases where the same four fetches always suffice: replace the agent with the workflow.
- Measured completion rates and human intervention costs (Part 24) favouring another
  model, or no model.
- New tools: each one reviewed against the never list, read-only by default.
- Tool access moving to MCP servers: the same allow-list and scopes, enforced at the server.
