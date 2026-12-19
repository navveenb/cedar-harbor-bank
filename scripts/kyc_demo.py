"""Part 21 on screen: KYC as an AI workflow. The model reads; rules and people decide.

    CHB_DATABASE_URL=... python3 -m scripts.kyc_demo

Uses your database (the schema is applied if needed). Identity documents are
SYNTHETIC text (what OCR of a scan would give); the document reader is a
SIMULATED model behind the AI gateway; the issuer check is a MOCK.

1. Five applications through the workflow (mode: assist).
2. What could go wrong: AI extracts the wrong identity. Which rules catch it.
3. The review queue: a person decides.
4. The reader is down: people read documents; nothing is approved by default.
5. From experiment to production: the same application in off, shadow and assist modes.
"""

from __future__ import annotations

from datetime import date

from app.ai import kyc
from scripts.ai_demo_helpers import connect, micros, scene, wrap

AVERY = kyc.Applicant("Avery Birch", date(1990, 4, 12), "12 Harbor Way, Albany NY 12207")
JORDAN = kyc.Applicant("Jordan Pine", date(1988, 1, 2), "4 Elm St, Troy NY 12180")
RILEY = kyc.Applicant("Riley Cedar", date(1979, 9, 30), "9 Dune Rd, Hudson NY 12534")
OFFICER_DOCUMENT = kyc.synthetic_document("AVERY BIRCH", date(1990, 4, 12), officer="JORDAN PINE")
APPLICATIONS = [
    ("Avery, clean licence", AVERY, kyc.synthetic_document("AVERY BIRCH", date(1990, 4, 12))),
    ("Riley, noisy scan", RILEY, kyc.synthetic_document("R1LEY CEDAR", date(1979, 9, 30),
                                                        number="D5118094")),
    ("Avery, licence with an officer line", AVERY, OFFICER_DOCUMENT),
    ("'Jordan', forged licence", JORDAN, kyc.synthetic_document("JORDAN PINE", date(1988, 1, 2),
                                                               number="D4821736")),
    ("Jordan, expired licence", JORDAN, kyc.synthetic_document("JORDAN PINE", date(1988, 1, 2),
                                                              number="D7730215",
                                                              expires="01/02/2025")),
]


def main() -> None:
    db, gateway, _ = connect()
    with db.primary.connection() as conn:
        started = conn.execute("SELECT now() AS t").fetchone()["t"]

    def submit(applicant, document, mode="assist"):
        with db.primary.connection() as conn, conn.transaction():
            return kyc.submit_application(conn, gateway, applicant, document, mode)

    def show(label, result):
        reader = (result["extraction"] or {}).get("model") or "no model"
        who = result["decided_by"] or "waiting for a person"
        print(f" kyc_{result['id']:<5}{label:<38}{reader:<13}{result['status']:<18}{who}")
        for reason in result["reasons"]:
            print(wrap(f"- {reason}", indent="        "))

    scene(1, "Five applications: the model reads, rules decide what they can")
    print(f" {'id':<10}{'application':<38}{'read by':<13}{'status':<18}decided by")
    results = {label: submit(applicant, document) for label, applicant, document in APPLICATIONS}
    for label, result in results.items():
        show(label, result)

    scene(2, "What could go wrong? AI extracts the wrong identity")
    print(" The document:\n" + "\n".join(f"   | {line}" for line in OFFICER_DOCUMENT.splitlines()))
    wrong = results["Avery, licence with an officer line"]
    name = wrong["extraction"]["fields"]["full_name"]
    print(f"\n {wrong['extraction']['model']} read the name as {name['value']!r} with confidence"
          f" {name['confidence']:.2f}: it matched 'NAME' inside 'ISSUING OFFICER NAME'.")
    print(" Confidence did not help: the model was sure, and wrong. Two rules that do not depend")
    print(" on the model caught it: the name does not match the application, and the issuer says")
    print(" document D4821736 belongs to someone else. The forged licence ('Jordan') read")
    print(" perfectly and matched its application; only the issuer check stopped it.")

    scene(3, "The review queue: a person decides")
    with db.primary.connection() as conn:
        waiting = [r for r in kyc.open_reviews(conn)
                   if r["application_id"] in {x["id"] for x in results.values()}]
        for row in waiting:
            print(f" kyc_{row['application_id']}  {row['full_name']}: {row['reasons'][0]}")
        with conn.transaction():
            decided = kyc.decide_review(conn, wrong["id"], "sam.reviewer", "approved",
                                        "Scan checked by hand; the officer line was misread.")
            forged = kyc.decide_review(conn, results["'Jordan', forged licence"]["id"],
                                       "sam.reviewer", "rejected", "Issuer record is for another person.")
    print(f"\n kyc_{decided['id']}: {decided['status']} by {decided['decided_by']}")
    print(f" kyc_{forged['id']}: {forged['status']} by {forged['decided_by']}")

    scene(4, "The document reader is down")
    gateway.sim.down |= {"self-hosted", "hosted-a"}
    show("Avery, clean licence", submit(AVERY, APPLICATIONS[0][2]))
    gateway.sim.down.clear()
    print(" The backup provider keeps prompts for 30 days, so identity documents never go there.")

    scene(5, "From experiment to production: off, shadow, assist")
    for mode in kyc.MODES:
        show(f"Avery, clean licence ({mode})", submit(AVERY, APPLICATIONS[0][2], mode))
    print(" Shadow runs the model on real traffic while people still decide, so its accuracy")
    print(" is measured before any rule may approve on its reading.")

    with db.primary.connection() as conn:
        cost = conn.execute("SELECT count(*) AS n, COALESCE(SUM(usd_micros), 0) AS c FROM ai_calls"
                            " WHERE use_case = 'kyc_extraction' AND created_at >= %s",
                            (started,)).fetchone()
    print(f"\n Document reader attempts in this demo: {cost['n']}, {micros(cost['c'])} (SIMULATED).")
    gateway.log.close()
    db.close()


if __name__ == "__main__":
    main()
