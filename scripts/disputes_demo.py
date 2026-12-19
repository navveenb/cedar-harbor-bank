"""Part 23 on screen: the disputes agent, fenced in; and a workflow where an agent is wrong.

    CHB_DATABASE_URL=... python3 -m scripts.disputes_demo

Uses your database (the schema is applied if needed): a synthetic customer
with three card payments, one of them disputed. The planner and the case
writer are SIMULATED models behind the AI gateway; card data is a MOCK.

1. A case opens: rules set the Regulation E deadlines (simplified).
2. The agent prepares the case file: step by step, read-only tools, audited.
3. What could go wrong: the agent produces unsupported evidence.
4. The fence: a tool on the never list, a looping agent, a crash mid-case.
5. A person decides.
6. The contrast: compliance case summaries are a fixed workflow, not an agent.
"""

from __future__ import annotations

from app import card_authorizations as cards
from app.ai import compliance, disputes
from app.ai.models import compact, count_tokens
from scripts.ai_demo_helpers import connect, customer, dollars, micros, scene, wrap

STATEMENT = "I cancelled Streamly in November but was charged again."


def main() -> None:
    db, gateway, run = connect()
    account = customer(db, run, "riley", 100_000)
    auth_ids = []
    for n, (merchant, cents, channel) in enumerate([("mrc_harbor_coffee", 450, "chip"),
                                                    ("mrc_streamly", 1_599, "online"),
                                                    ("mrc_streamly", 1_599, "online")]):
        body = cards.authorize(db, gateway, "demo", f"disputes-demo-{run}-{n}",
                               cards.CardAuthorization(account, merchant, cents, channel,
                                                       "Albany, NY")).body
        auth_ids.append(int(body["id"][5:]))

    def open_case(statement=STATEMENT):
        with db.primary.connection() as conn, conn.transaction():
            return disputes.open_case(conn, account, auth_ids[-1], statement, queue=False)

    def show_trail(case_id):
        with db.primary.connection() as conn:
            for step in disputes.steps(conn, case_id):
                detail = step["detail"]
                extra = detail.get("why") or detail.get("reason") or detail.get("status") or ""
                tool = f" {detail['tool']}" if step["action"] == "refused" else ""
                print(f"   {step['step_no']:>3}  {step['actor']:<7}{step['action'] + tool:<48}"
                      f"{micros(step['usd_micros']):>11}  {str(extra)[:40]}")

    def show_file(case):
        print(f" status: {case['status']}")
        for claim in case["case_file"]["claims"]:
            print(wrap(f"[step {', '.join(claim['cites'])}] {claim['text']}", indent="   + "))
        for claim in case["case_file"]["unsupported"]:
            print(wrap(f"NOT EVIDENCE ({claim['problem']}): {claim['text']}", indent="   x "))
        if case["case_file"]["stopped"]:
            print(f"   stopped: {case['case_file']['stopped']}")

    scene(1, "A customer disputes a card payment: rules set the deadlines")
    case_id = open_case()
    with db.primary.connection() as conn:
        case = disputes.load(conn, case_id)
    print(f' Customer: "{STATEMENT}" ({dollars(1_599)} at mrc_streamly)')
    print(f" dsp_{case_id}: provisional credit due {case['provisional_credit_due']},"
          f" investigation due {case['investigation_due']} ({case['deadline_rule']})")
    print(" A new account (opened today), so 20 business days; a point-of-sale card payment, so 90"
          " days.\n These dates come from rules when the case opens. The agent cannot change them.")

    scene(2, "The agent prepares the case file: read-only tools, every step audited")
    case = disputes.run_agent(db, gateway, case_id)
    show_trail(case_id)
    show_file(case)
    lean = count_tokens(compact(disputes.context(case, case["agent_state"])))
    everything = count_tokens(compact(disputes.naive_context(case, case["agent_state"])))
    print(f" Context engineering: the planner's last prompt was {lean} tokens; sending everything"
          f" would be {everything}.")
    print(f" Cost of this case: {micros(case['case_file']['usd_micros'])} (SIMULATED),"
          f" {case['case_file']['steps']} steps.")

    scene(3, "What could go wrong? The agent produces unsupported evidence")
    gateway.sim.faults.add("agent_unsupported_evidence")
    show_file(disputes.run_agent(db, gateway, open_case("Second look at the same charge.")))
    gateway.sim.faults.clear()
    print(" Each claim must cite a tool result and name the field it rests on; the check reads"
          "\n that field. Invented claims are kept apart, marked, and never shown as evidence.")

    scene(4, "The fence: never-list tools, a looping agent, a crash")
    gateway.sim.faults.add("agent_rogue_tool")
    rogue = open_case("Please just refund me.")
    disputes.run_agent(db, gateway, rogue)
    gateway.sim.faults.clear()
    print(" The model asks for issue_provisional_credit:")
    show_trail(rogue)
    gateway.sim.faults.add("agent_loops")
    looping = disputes.run_agent(db, gateway, open_case("Loop test."), disputes.Limits(max_steps=4))
    gateway.sim.faults.clear()
    print(f" A model that keeps asking for the same tool: {looping['case_file']['stopped']}.")
    crashed = open_case("Crash test.")
    try:
        disputes.run_agent(db, gateway, crashed, crash_after_step=2)
    except disputes.SimulatedCrash as exc:
        print(f" A worker dies mid-case ({exc}). State saved after each step; another worker"
              " resumes:")
    resumed = disputes.run_agent(db, gateway, crashed)
    show_trail(crashed)
    print(f"   -> {resumed['status']}: each tool ran once.")

    scene(5, "A person decides")
    with db.primary.connection() as conn:
        decided = disputes.decide_case(conn, case_id, "sam.reviewer", "accept_claim",
                                       "Cancellation confirmed in the customer's message.")
        try:
            disputes.decide_case(conn, crashed, "agent", "accept_claim")
        except disputes.DisputeError as exc:
            print(f" decided_by 'agent': refused ({exc})")
    print(f" dsp_{case_id}: {decided['decision']} by {decided['decided_by']}. Any credit is then"
          " posted by operations through the ledger, like any correction.")

    scene(6, "The contrast: compliance case summaries are a fixed workflow")
    for n in range(2):
        cards.authorize(db, gateway, "demo", f"disputes-demo-{run}-laptop-{n}",
                        cards.CardAuthorization(account, "mrc_gadget_hub", 140_000, "online", "online"))
    with db.primary.connection() as conn, conn.transaction():
        summary = compliance.summarise_account(conn, gateway, account)
    print(" Rules gather the facts; one model call drafts; rules check the citations:")
    for sentence in summary["sentences"]:
        print(wrap(f"[{', '.join(sentence['cites'])}] {sentence['text']}", indent="   "))
    print(f" {summary['fact_count']} facts, 1 model call ({summary['model']}), status"
          f" {summary['status']}. Same steps every time: an agent here would only add cost and risk.")
    gateway.log.close()
    db.close()


if __name__ == "__main__":
    main()
