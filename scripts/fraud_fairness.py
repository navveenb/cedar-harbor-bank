"""Part 20 on screen: a simple fairness check for the fraud model and its rules.

    python3 -m scripts.fraud_fairness

Scores a fresh SYNTHETIC set of card payments (a different seed from training)
through the real rules (app/ai/fraud.decide) and compares groups of customers
by a synthetic age band. The age band is NOT a model input, but a feature can
stand in for it: younger customers more often have new accounts, and account
age is a feature. So we measure:

* flag rate: legitimate payments sent to review or declined (false alarms);
* approval ratio: the lowest group's approval rate of legitimate payments
  divided by the highest. Below 0.80 (the "four-fifths" rule of thumb), the
  check fails and a person must look before this model version ships;
* false alarm ratio: the highest group's flag rate divided by the lowest.
  Above 2.0 we do not fail the model, but a person must look and record why;
* catch rate: fraudulent payments flagged, per group.

One metric is not enough: with high approval rates the four-fifths ratio
passes easily while one group still gets several times more false alarms.

A real fairness review uses real outcomes, legal advice on which attributes
may be used, and more than one metric. This shows the shape of the check.
"""

from __future__ import annotations

from app.ai import fraud
from app.ai.fraud_training import AGE_BANDS, synthetic_transactions

MIN_APPROVAL_RATIO = 0.80
WATCH_FALSE_ALARM_RATIO = 2.0


def fairness_report(seed: int = 2027, rows: int = 4_000) -> dict:
    model = fraud.load_model()
    groups = {band: {"legit": 0, "flagged": 0, "fraud": 0, "caught": 0} for band in AGE_BANDS}
    for row in synthetic_transactions(rows, seed):
        raw = row["raw"]
        if fraud.hard_rule_reasons(raw, "mrc_synthetic"):
            outcome = fraud.DECLINE
        else:
            outcome = fraud.decide(raw, fraud.score_with(model, raw), model["version"]).outcome
        group = groups[row["age_band"]]
        flagged = outcome != fraud.APPROVE
        if row["label"]:
            group["fraud"] += 1
            group["caught"] += flagged
        else:
            group["legit"] += 1
            group["flagged"] += flagged
    for group in groups.values():
        group["flag_rate"] = round(group["flagged"] / group["legit"], 4)
        group["approval_rate"] = round(1 - group["flag_rate"], 4)
        group["catch_rate"] = round(group["caught"] / group["fraud"], 4)
    approvals = [g["approval_rate"] for g in groups.values()]
    ratio = round(min(approvals) / max(approvals), 4)
    flags = [g["flag_rate"] for g in groups.values()]
    alarm_ratio = round(max(flags) / max(min(flags), 1e-9), 2)
    return {"model_version": model["version"], "groups": groups, "approval_ratio": ratio,
            "passes": ratio >= MIN_APPROVAL_RATIO, "false_alarm_ratio": alarm_ratio,
            "needs_a_person": alarm_ratio > WATCH_FALSE_ALARM_RATIO,
            "inputs_used": list(fraud.FEATURES)}


def main() -> None:
    report = fairness_report()
    print(f"Fairness check for {report['model_version']} (SYNTHETIC data, seed 2027)")
    print(f"Model inputs: {', '.join(report['inputs_used'])} (no age, no age band)\n")
    print(f"{'age band':<10}{'legit':>7}{'false alarms':>14}{'approved':>10}{'fraud':>7}{'caught':>8}")
    for band, g in report["groups"].items():
        print(f"{band:<10}{g['legit']:>7}{g['flag_rate']:>13.1%}{g['approval_rate']:>10.1%}"
              f"{g['fraud']:>7}{g['catch_rate']:>8.1%}")
    worst = max(report["groups"], key=lambda b: report["groups"][b]["flag_rate"])
    print(f"\napproval ratio (lowest / highest): {report['approval_ratio']:.3f}"
          f"  -> {'PASS' if report['passes'] else 'FAIL'} (needs {MIN_APPROVAL_RATIO:.2f})")
    print(f"false alarm ratio (highest / lowest): {report['false_alarm_ratio']:.1f}x"
          f"  -> {'A PERSON MUST REVIEW' if report['needs_a_person'] else 'ok'}"
          f" (watch above {WATCH_FALSE_ALARM_RATIO:.1f}x)")
    print(f"most false alarms: {worst}. Account age is a feature, and younger customers more"
          " often have new accounts: a proxy to watch in every model version.")


if __name__ == "__main__":
    main()
