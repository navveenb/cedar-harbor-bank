"""Part 22 on screen: the support assistant. RAG with retrieval permissions.

    CHB_DATABASE_URL=... python3 -m scripts.support_demo

Uses your database for the semantic cache and the hand-over queue (the schema
is applied if needed). Documents are SYNTHETIC (app/ai/support_corpus.py);
embedding, reranking and writing are SIMULATED models behind the AI gateway.

1. Public questions: answered from public pages, with citations.
2. Whose documents? The same question from two customers.
3. What could go wrong: an answer drawn from a document the customer may not see.
4. Grounding: weak sources and an invented sentence both go to a person.
5. The semantic cache: public FAQ questions only.
"""

from __future__ import annotations

from app.ai import support
from scripts.ai_demo_helpers import connect, micros, scene, wrap

AVERY, JORDAN = support.Asker("cus_demo_avery"), support.Asker("cus_demo_jordan")
STAFF = support.Asker(staff=True)
FRAUD_QUESTION = "What fraud score gets a card payment declined?"


def main() -> None:
    db, gateway, _ = connect()
    with db.primary.connection() as conn:
        started = conn.execute("SELECT now() AS t").fetchone()["t"]
    with db.primary.connection() as conn:
        conn.execute("TRUNCATE support_answer_cache")  # a cache: safe to empty for the demo
    assistant = support.SupportAssistant(gateway)
    print(f" Index: {len(assistant.passages)} passages from {len(support.DOCUMENTS)} documents,"
          " embedded at start-up (one call per document).")

    def ask(asker, question, label=None):
        with db.primary.connection() as conn, conn.transaction():
            answer = assistant.ask(conn, asker, question)
        who = label or (asker.customer_id or "staff")
        print(f'\n {who}: "{question}"')
        if answer["answered"]:
            print(wrap(answer["answer"], indent="   > "))
            print(f"   sources: {', '.join(c['passage'] for c in answer['citations'])}")
        else:
            print(f"   handed to a person: {answer['reason']}")
        print(f"   steps: {', '.join(answer['steps']) or 'none'}; cache: {answer['cache']};"
              f" cost {micros(answer['usd_micros'])}")
        return answer

    scene(1, "Public questions: answers from public pages, with citations")
    ask(AVERY, "My debit card was stolen, what should I do?")
    ask(AVERY, "Is there a fee for card payments abroad?")

    scene(2, "Whose documents? Permissions are applied before anything is ranked")
    ask(AVERY, "What is my daily ACH payment limit?")
    ask(JORDAN, "What is my daily ACH payment limit?")
    print("\n Avery's letter is a candidate only for Avery. Jordan's question is about Jordan's own"
          "\n limit, and the public page does not answer it well enough: a person replies.")

    scene(3, "What could go wrong? An answer from a document the customer may not see")
    top = assistant.search_ignoring_permissions(FRAUD_QUESTION)[0]
    print(f' Ranked without permissions, the best match for "{FRAUD_QUESTION}" is:')
    print(f"   {top.id} ({top.doc.visibility}): {top.text[:80]}...")
    print(" That is the wrong architecture: rank everything, then filter (or worse, let the"
          "\n model see it and hope it stays quiet). Ours filters first:")
    ask(AVERY, FRAUD_QUESTION)
    ask(STAFF, FRAUD_QUESTION, label="fraud analyst (staff)")

    scene(4, "Grounding: weak sources and invented sentences go to a person")
    ask(AVERY, "What is the weather in Albany tomorrow?")
    gateway.sim.faults.add("support_hallucinates")
    print("\n (fault switched on: the writer adds a sentence of its own)")
    ask(AVERY, "Do you charge a monthly fee?")
    gateway.sim.faults.clear()
    ask(AVERY, "My card 4111 1111 1111 1111 was charged twice")

    scene(5, "The semantic cache: public FAQ questions only")
    first = ask(AVERY, "What happens when a card payment is pending?")
    again = ask(JORDAN, "What should I do if my debit card is stolen?")
    print(f'\n Jordan\'s question matched Avery\'s from scene 1, "{again.get("cached_question", "")}":'
          f"\n cost {micros(again['usd_micros'])} (one embedding) instead of about"
          f" {micros(first['usd_micros'])}. A public answer is the same for everyone.")
    print(" Never cached: answers that use a customer's own documents, staff answers, and"
          "\n questions about the asker's own account or with numbers in them.")
    with db.primary.connection() as conn:
        waiting = conn.execute("SELECT count(*) AS n FROM support_handoffs WHERE created_at >= %s",
                               (started,)).fetchone()["n"]
    print(f"\n Questions handed to a person in this demo: {waiting} (card numbers removed before"
          " storing).")
    gateway.log.close()
    db.close()


if __name__ == "__main__":
    main()
