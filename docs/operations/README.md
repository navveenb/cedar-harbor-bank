# Running the bank every day (V8, Part 32)

| Task | How | When |
|---|---|---|
| Go-live review | `python3 -m scripts.go_live_review` | Before the first release, and before each major one |
| Build gates | `python3 -m scripts.gates --json-out /tmp/chb-gates/result.json` | Every change (CI: `.github/workflows/gates.yml`) |
| Release with a canary | `python3 -m scripts.canary` (the rule, simulated) | Every release |
| Reconciliation | `python3 -m scripts.daily_ops reconciliation` | Every morning, before 6 AM Eastern (Part 3) |
| Stuck payments | `python3 -m scripts.daily_ops stuck` | Every hour, and when the alert pages |
| Dead letters | `python3 -m scripts.daily_ops dead-letters`, then `python3 -m app.cli replay-dead-letter ID` | Every hour |
| AI drift | `python3 -m scripts.daily_ops ai-drift`; deeper: `python3 -m scripts.evaluate_ai --drift` | Daily; weekly review by model risk |
| Cost and carbon | `python3 -m scripts.daily_ops footprint` | Daily; monthly FinOps review |
| Interest | `python3 -m app.cli accrue-interest --date YYYY-MM-DD` | Once a day, after the end of the day |
| Incident | [first-hour-incident-plan.md](first-hour-incident-plan.md) | When it happens |

Try the daily reports on a made-up day with problems in it:

```bash
python3 -m scripts.daily_ops --demo
```

It finds a transfer that moved twice the confirmed amount (a bad release), a payment
dead-lettered by a rail outage, and a payment waiting since the morning.
