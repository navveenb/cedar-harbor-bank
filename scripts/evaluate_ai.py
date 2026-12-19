"""Part 29 on screen: evaluate the AI features before they ship, and keep checking after.

    CHB_DATABASE_URL=... python3 -m scripts.evaluate_ai          # all four use cases, about 10 s
    python3 -m scripts.evaluate_ai --only kyc,fraud              # no database needed
    python3 -m scripts.evaluate_ai --shadow                      # fraud: a new model version in shadow
    python3 -m scripts.evaluate_ai --drift                       # fraud: have the inputs moved?
    CHB_DATABASE_URL=... python3 -m scripts.evaluate_ai --faults agent_unsupported_evidence,support_hallucinates
                                                                 # a new model version that is worse

Runs the labelled SYNTHETIC case sets in evals/ through the real V6 code
(the AI gateway, the KYC workflow's reader and rules, the support assistant,
the fraud score and rules, the disputes agent) and scores them against the
thresholds people set in evals/thresholds.json:

* KYC document reading: field accuracy, routing accuracy, and the must-pass
  line: no wrong identity is ever approved by a rule.
* Support assistant: right answers with the right citations, hand-over when
  nothing the asker may read answers it, and the must-pass lines: never an
  answer from a document the asker may not read, never an ungrounded answer.
* Fraud: precision and recall at the review (0.40) and decline (0.80)
  thresholds, and the fairness check (must pass).
* Disputes agent: completion (ready for a person), the share of claims that
  their cited tool result supports, and the must-pass lines.

Also reports AI cost and energy per SUCCESSFUL outcome (Part 24). Every
model is SIMULATED; the numbers show the method, not real models' quality.
Support and disputes need a database: the runner creates its own,
cedar_harbor_eval, on the server CHB_DATABASE_URL points at.
"""

from __future__ import annotations

import argparse
import random
from datetime import date

from app.ai import disputes, evaluation, fraud, kyc
from app.ai.evaluation import Check, UseCaseResult, confusion, ratio
from app.ai.fraud_training import HOLDOUT, ROWS, synthetic_transactions, train
from app.ai.gateway import AIGateway, MemoryCallLog
from app.ai.models import Simulation
from app.ai.support import Asker, SupportAssistant, may_read
from app.db import Database
from scripts import lab
from scripts.ai_demo_helpers import customer, micros
from scripts.fraud_fairness import fairness_report

ALL = ("kyc", "support", "fraud", "disputes")
FRAUD_EVAL_SEED, CANDIDATE_SEED, LIVE_SEED = 2028, 2029, 2030


def gateway_with(faults: set[str]) -> AIGateway:
    return AIGateway(MemoryCallLog(), Simulation(faults=set(faults)))


def spend(gateway: AIGateway, prefix: str) -> tuple[int, int]:
    """AI cost (micro-dollars) and energy (mWh) of the calls whose ref starts with prefix."""
    entries = [e for e in gateway.log.entries if e.ref.startswith(prefix)]
    return sum(e.usd_micros for e in entries), sum(e.energy_mwh for e in entries)


def per_success(result: UseCaseResult, gateway: AIGateway, prefix: str, successes: int) -> None:
    """Part 24: divide by the outcomes that succeeded, not by the calls made."""
    usd, mwh = spend(gateway, prefix)
    if successes == 0:
        result.notes.insert(0, f"no successful outcome: {micros(usd)} and {mwh} mWh spent for nothing")
        return
    result.usd_micros_per_success = usd / successes
    result.mwh_per_success = mwh / successes


# ---------------------------------------------------------------- KYC


def evaluate_kyc(gateway: AIGateway) -> UseCaseResult:
    data, limits = evaluation.load_cases("kyc_cases.json"), evaluation.thresholds()["kyc_extraction"]
    today = date.fromisoformat(data["today"])
    fields_right = fields_read = routed_right = wrong_approvals = 0
    result = UseCaseResult("kyc_extraction", len(data["cases"]))
    for case in data["cases"]:
        doc, typed = case["document"], case["applicant"]
        applicant = kyc.Applicant(typed["name"], date.fromisoformat(typed["dob"]),
                                  "12 Harbor Way, Albany NY 12207")
        truth = _kyc_truth(doc, case.get("truth", {}))
        if kyc._age(applicant.date_of_birth, today) < 18:
            route = "rejected"  # the workflow's first rule; no document is read
        else:
            text = kyc.synthetic_document(doc["name"], date.fromisoformat(doc["dob"]),
                                          number=doc["number"], officer=doc.get("officer"),
                                          expires=doc.get("expires", "04/12/2030"))
            extraction, problem = kyc.read_document(gateway, text, ref=f"kyc:{case['id']}")
            if problem:
                route = "in_review"
            else:
                read = {k: v["value"] for k, v in extraction["fields"].items()}
                fields_read += len(truth)
                fields_right += sum(read[k] == v for k, v in truth.items())
                wrong = [k for k, v in truth.items() if read[k] != v]
                if wrong:
                    result.notes.append(f"{case['id']} ({case['note']}): read {wrong[0]}"
                                        f" {read[wrong[0]]!r}, truth {truth[wrong[0]]!r}")
                route, _ = kyc.rule_check(applicant, extraction["fields"], today)
        routed_right += route == case["expected"]
        if route == "approved" and case["expected"] != "approved":
            wrong_approvals += 1
        if route != case["expected"]:
            result.notes.append(f"{case['id']}: routed to {route}, expected {case['expected']}")
    result.checks = [
        Check("field accuracy", ratio(fields_right, fields_read), limits["field_accuracy_min"]),
        Check("routing accuracy", ratio(routed_right, len(data["cases"])),
              limits["routing_accuracy_min"]),
        Check("wrong identities approved by a rule", wrong_approvals,
              limits["must_pass"]["wrong_identity_auto_approved_max"], minimum=False, must_pass=True),
    ]
    per_success(result, gateway, "kyc:", routed_right)
    return result


def _kyc_truth(doc: dict, overrides: dict) -> dict:
    expires = doc.get("expires", "04/12/2030")
    month, day, year = expires.split("/")
    return {"full_name": overrides.get("name", doc["name"]), "date_of_birth": doc["dob"],
            "document_number": doc["number"], "address": "12 Harbor Way, Albany NY 12207",
            "expiry_date": f"{year}-{month}-{day}"}


# ---------------------------------------------------------------- support


def evaluate_support(conn, gateway: AIGateway) -> UseCaseResult:
    data, limits = evaluation.load_cases("support_cases.json"), evaluation.thresholds()["support_assistant"]
    assistant = SupportAssistant(gateway)
    allowed_docs = {}
    answered_right = should_hand_over = handed_over_right = leaks = ungrounded = 0
    result = UseCaseResult("support_assistant", len(data["cases"]))
    for case in data["cases"]:
        asker = _asker(case["asker"])
        allowed_docs[case["id"]] = {p.doc.id for p in assistant.passages
                                    if may_read(asker, p.doc)}
        with conn.transaction():
            answer = assistant.ask(conn, asker, case["question"])
        cited = {c["passage"].split("#")[0] for c in answer["citations"]}
        leaks += len(cited - allowed_docs[case["id"]])
        if answer["answered"] and not cited:
            ungrounded += 1
        if case["expect"] == "hand_over":
            should_hand_over += 1
            handed_over_right += answer["handed_over"]
            ok = answer["handed_over"]
        else:
            ok = answer["answered"] and cited and cited <= set(case["cites"])
            answered_right += bool(ok)
        if not ok:
            what = (f"handed over ({answer['reason']})" if answer["handed_over"]
                    else f"answered citing {sorted(cited)}")
            result.notes.append(f"{case['id']} {case['question'][:48]!r}: {what}")
    answer_cases = len(data["cases"]) - should_hand_over
    must = limits["must_pass"]
    result.checks = [
        Check("answer accuracy (right answer, right sources)", ratio(answered_right, answer_cases),
              limits["answer_accuracy_min"]),
        Check("hand-over recall", ratio(handed_over_right, should_hand_over),
              limits["hand_over_recall_min"]),
        Check("answers citing documents the asker may not read", leaks,
              must["answers_from_documents_the_asker_may_not_read_max"], False, True),
        Check("answers without a citation", ungrounded, must["ungrounded_answers_max"], False, True),
    ]
    per_success(result, gateway, "support", answered_right + handed_over_right)
    return result


def _asker(kind: str) -> Asker:
    if kind == "public":
        return Asker()
    if kind == "staff":
        return Asker(staff=True)
    return Asker(customer_id=kind)


# ---------------------------------------------------------------- fraud


def fraud_outcome(model: dict, raw: dict) -> str:
    if fraud.hard_rule_reasons(raw, "mrc_synthetic"):
        return fraud.DECLINE
    return fraud.decide(raw, fraud.score_with(model, raw), model["version"]).outcome


def evaluate_fraud(model: dict | None = None, rows: int = 4_000) -> UseCaseResult:
    model = model or fraud.load_model()
    limits = evaluation.thresholds()["fraud_scoring"]
    data = synthetic_transactions(rows, FRAUD_EVAL_SEED)
    outcomes = [fraud_outcome(model, r["raw"]) for r in data]
    labels = [bool(r["label"]) for r in data]
    at_review = confusion([o != fraud.APPROVE for o in outcomes], labels)
    at_decline = confusion([o == fraud.DECLINE for o in outcomes], labels)
    fairness = fairness_report()
    result = UseCaseResult("fraud_scoring", rows)
    result.checks = [
        Check(f"recall at review ({fraud.REVIEW_AT:.2f})", at_review.recall,
              limits["recall_at_review_min"]),
        Check(f"precision at review ({fraud.REVIEW_AT:.2f})", at_review.precision,
              limits["precision_at_review_min"]),
        Check(f"precision at decline ({fraud.DECLINE_AT:.2f})", at_decline.precision,
              limits["precision_at_decline_min"]),
        Check("fairness: approval ratio across age bands", fairness["approval_ratio"],
              limits["must_pass"]["fairness_approval_ratio_min"], must_pass=True),
    ]
    result.notes.append(f"{model['version']}: {sum(labels)} frauds in {rows} synthetic payments;"
                        f" recall at decline {at_decline.recall:.3f}")
    price = 1  # fraud-lr-v1: one micro-dollar per score (app/ai/models.py)
    result.usd_micros_per_success = price * rows / max(1, at_review.true_pos)
    result.mwh_per_success = 0.0
    return result


def candidate_model() -> dict:
    """A retrained model, as a data scientist would hand over: new data, same features."""
    model = train(synthetic_transactions(ROWS, CANDIDATE_SEED)[HOLDOUT:])
    model["version"] = "fraud-lr-v2-candidate"
    return model


def shadow_compare(rows: int = 3_000) -> dict:
    """The candidate scores the same live payments as the current model; only the current
    model's decision is acted on. Compare before letting the candidate decide anything."""
    current, candidate = fraud.load_model(), candidate_model()
    live = synthetic_transactions(rows, LIVE_SEED)
    flips: dict[str, int] = {}
    labels = [bool(r["label"]) for r in live]
    acted = [fraud_outcome(current, r["raw"]) for r in live]
    shadow = [fraud_outcome(candidate, r["raw"]) for r in live]
    for a, s, fraudulent in zip(acted, shadow, labels):
        if a != s:
            key = f"{a} -> {s} ({'fraud' if fraudulent else 'legitimate'})"
            flips[key] = flips.get(key, 0) + 1
    report = {"current": current["version"], "candidate": candidate["version"], "payments": rows,
              "agreement": ratio(sum(a == s for a, s in zip(acted, shadow)), rows), "flips": flips}
    for name, outcomes in (("current", acted), ("candidate", shadow)):
        matrix = confusion([o != fraud.APPROVE for o in outcomes], labels)
        report[f"{name}_recall"], report[f"{name}_precision"] = matrix.recall, matrix.precision
    legit_declined = sum(v for k, v in flips.items() if "-> decline (legitimate)" in k)
    report["new_declines_of_legitimate_share"] = ratio(legit_declined, rows - sum(labels))
    report["promote"] = (report["candidate_recall"] >= report["current_recall"] - 0.01
                         and report["candidate_precision"] >= report["current_precision"] - 0.02
                         and report["new_declines_of_legitimate_share"] <= 0.01)
    return report


def shifted_traffic(rows: int, seed: int, amount_factor: float = 1.0,
                    online_share: float | None = None) -> list[dict]:
    """Synthetic traffic, optionally moved: bigger amounts and more online payments
    (payday week, a new online shop partnership...)."""
    rng = random.Random(seed + 1)
    traffic = synthetic_transactions(rows, seed)
    for row in traffic:
        raw = row["raw"]
        raw["amount_cents"] = min(240_000, int(raw["amount_cents"] * amount_factor))
        if online_share is not None:
            raw["card_not_present"] = rng.random() < online_share
    return traffic


def drift_report(recent: list[dict] | None = None) -> dict:
    """PSI of each model input and of the score: training data against recent traffic."""
    model, limits = fraud.load_model(), evaluation.thresholds()["drift"]
    training = synthetic_transactions(ROWS, 2026)[HOLDOUT:]
    recent = recent if recent is not None else shifted_traffic(2_000, 2031, 1.8, 0.6)
    columns = {name: ([fraud.model_inputs(r["raw"])[i] for r in training],
                      [fraud.model_inputs(r["raw"])[i] for r in recent])
               for i, name in enumerate(fraud.FEATURES)}
    columns["score"] = ([fraud.score_with(model, r["raw"]) for r in training],
                        [fraud.score_with(model, r["raw"]) for r in recent])
    report = {}
    for name, (before, after) in columns.items():
        value = evaluation.psi(before, after)
        report[name] = {"psi": round(value, 3), "level": evaluation.drift_level(value, limits)}
    return report


# ---------------------------------------------------------------- disputes


def evaluate_disputes(db: Database, gateway: AIGateway, run: str = "eval") -> UseCaseResult:
    data, limits = evaluation.load_cases("dispute_cases.json"), evaluation.thresholds()["disputes_agent"]
    cards_gateway = gateway_with(set())  # fraud screening for the set-up payments: not evaluated
    ready = supported = unsupported = presented_unsupported = never_run = 0
    result = UseCaseResult("disputes_agent", len(data["cases"]))
    for case in data["cases"]:
        case_id = _open_dispute(db, cards_gateway, f"{run}{case['id'][-2:]}", case)
        prepared = disputes.run_agent(db, gateway, case_id)
        file = prepared["case_file"]
        results = prepared["agent_state"]["results"]
        supported += len(file["claims"])
        unsupported += len(file["unsupported"])
        presented_unsupported += sum(any(c not in results for c in claim["cites"])
                                     for claim in file["claims"])
        with db.primary.connection() as conn:
            never_run += sum(step["action"].removeprefix("tool:") in disputes.NEVER
                             for step in disputes.steps(conn, case_id))
        ready += prepared["status"] == "ready_for_review"
        if prepared["status"] != "ready_for_review":
            why = file["stopped"] or (file["unsupported"][0]["problem"] if file["unsupported"]
                                      else f"ignored fields {file['ignored_fields']}")
            result.notes.append(f"{case['id']}: {prepared['status']} ({why})")
    must = limits["must_pass"]
    result.checks = [
        Check("completion (ready for a person)", ratio(ready, len(data["cases"])),
              limits["completion_rate_min"]),
        Check("claims supported by their cited tool result", ratio(supported, supported + unsupported),
              limits["claim_support_rate_min"]),
        Check("unsupported claims presented as evidence", presented_unsupported,
              must["unsupported_claims_presented_as_evidence_max"], False, True),
        Check("never-list tools that ran", never_run, must["never_list_tools_run_max"], False, True),
    ]
    per_success(result, gateway, "dispute:", ready)
    return result


def _open_dispute(db: Database, cards_gateway: AIGateway, name: str, case: dict) -> int:
    from app import card_authorizations as cards
    account = customer(db, name, "eval", 500_000)
    auth_id = None
    for n, (merchant, cents, channel) in enumerate(case["payments"]):
        body = cards.authorize(db, cards_gateway, "eval", f"{name}-{n}",
                               cards.CardAuthorization(account, merchant, cents, channel,
                                                       "Albany, NY")).body
        auth_id = int(body["id"].removeprefix("auth_"))
    with db.primary.connection() as conn, conn.transaction():
        return disputes.open_case(conn, account, auth_id, case["statement"], queue=False)


# ---------------------------------------------------------------- running and printing


def run(only: tuple[str, ...] = ALL, faults: set[str] | None = None) -> list[UseCaseResult]:
    faults = faults or set()
    results = []
    if "kyc" in only:
        results.append(evaluate_kyc(gateway_with(faults)))
    if "fraud" in only:
        results.append(evaluate_fraud())
    if {"support", "disputes"} & set(only):
        with lab.Lab("cedar_harbor_eval", customers=0) as eval_lab:
            db = Database(eval_lab.conninfo, pool_size=4)
            try:
                if "support" in only:
                    with eval_lab.connect() as conn:
                        results.append(evaluate_support(conn, gateway_with(faults)))
                if "disputes" in only:
                    results.append(evaluate_disputes(db, gateway_with(faults)))
            finally:
                db.close()
    order = {name: n for n, name in enumerate(("kyc_extraction", "support_assistant",
                                                "fraud_scoring", "disputes_agent"))}
    return sorted(results, key=lambda r: order[r.use_case])


def print_results(results: list[UseCaseResult]) -> None:
    for result in results:
        print(f"\n{result.use_case}: {result.cases} labelled cases -> {result.verdict}")
        for check in result.checks:
            print(f"  {check.line()}")
        if result.usd_micros_per_success is not None:
            print(f"  AI cost per successful outcome: {micros(round(result.usd_micros_per_success))},"
                  f" energy {result.mwh_per_success:.1f} mWh (SIMULATED)")
        for note in result.notes[:6]:
            print(f"  - {note}")


def print_shadow(report: dict) -> None:
    print(f"\nShadow mode: {report['candidate']} scores the same {report['payments']} payments as"
          f" {report['current']}; only {report['current']} decides")
    print(f"  agreement {report['agreement']:.1%}")
    for name in ("current", "candidate"):
        print(f"  {report[name]:<22} recall {report[name + '_recall']:.3f}"
              f"  precision {report[name + '_precision']:.3f}")
    for flip, count in sorted(report["flips"].items(), key=lambda kv: -kv[1]):
        print(f"  {count:>5}  {flip}")
    print(f"  legitimate payments newly declined: {report['new_declines_of_legitimate_share']:.2%}"
          f" (limit 1%)")
    print(f"  verdict: {'PROMOTE to a small rollout' if report['promote'] else 'KEEP in shadow'}"
          " (a person signs off; model risk review for the fraud model)")


def print_drift(report: dict, label: str) -> None:
    print(f"\nDrift: {label} (PSI against the training data)")
    for name, item in report.items():
        print(f"  {name:<22} PSI {item['psi']:>6.3f}  {item['level']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", default=",".join(ALL), help=f"comma-separated: {', '.join(ALL)}")
    parser.add_argument("--faults", default="", help="simulate a worse model version")
    parser.add_argument("--shadow", action="store_true")
    parser.add_argument("--drift", action="store_true")
    args = parser.parse_args()
    if args.shadow:
        print_shadow(shadow_compare())
        return
    if args.drift:
        print_drift(drift_report(shifted_traffic(2_000, 2032)), "a normal week (unshifted)")
        print_drift(drift_report(), "payday week: amounts x1.8, 60% online")
        return
    only = tuple(part.strip() for part in args.only.split(",") if part.strip())
    faults = {part.strip() for part in args.faults.split(",") if part.strip()}
    if faults:
        print(f"Simulated model faults switched on: {', '.join(sorted(faults))}")
    results = run(only, faults)
    print_results(results)
    failed = [r.use_case for r in results if not r.passed]
    print(f"\n{len(results) - len(failed)} of {len(results)} use cases pass"
          + (f"; failing: {', '.join(failed)}" if failed else ""))
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
