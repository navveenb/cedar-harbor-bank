"""AI use cases (V6, course Parts 19 to 23). EVERYTHING HERE IS SIMULATED.

No module in this package calls a real AI service or downloads a model. The
"models" are small deterministic Python functions (app/ai/models.py) that
behave like real ones in the ways the course teaches: they cost money and
energy per token, take time, fail when a provider is down, make mistakes on
hard inputs, and now and then say something their sources do not support.

The rule for every use case: if a rule can decide it exactly, a rule decides.
Models score, read, find and draft; rules and people decide. Nothing in this
package writes ledger entries or moves money (tests/test_architecture.py).

    gateway.py      the one door every AI call goes through (Part 19)
    fraud.py        one model call, rules decide (Part 20)
    kyc.py          a workflow with structured output; rules and people decide (Part 21)
    support.py      retrieval with permissions, grounded answers, hand-over (Part 22)
    disputes.py     a fenced agent that prepares a case file for a person (Part 23)
    compliance.py   case summaries as a fixed workflow, not an agent (Part 23)
"""
