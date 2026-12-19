"""The support assistant (V6, Part 22): RAG with retrieval permissions, grounding and
hand-over to a person; a semantic cache for public FAQ questions only.

The spec's failure segment for this stage: "The assistant answers from a
document the customer may not see." Documents and models are SYNTHETIC.
"""

from __future__ import annotations

import pytest

from app.ai import support
from app.ai.gateway import AIGateway, MemoryCallLog

AVERY = support.Asker("cus_demo_avery")
JORDAN = support.Asker("cus_demo_jordan")
STAFF = support.Asker(staff=True)
FRAUD_QUESTION = "What fraud score gets a card payment declined?"


@pytest.fixture(scope="module")
def assistant() -> support.SupportAssistant:
    return support.SupportAssistant(AIGateway(MemoryCallLog()))


@pytest.fixture
def ask(assistant, db):
    assistant.gateway.sim.faults.clear()
    assistant.gateway.sim.down.clear()

    def _ask(asker, question):
        with db.primary.connection() as conn, conn.transaction():
            return assistant.ask(conn, asker, question)
    return _ask


def cited_documents(answer) -> set[str]:
    return {c["passage"].split("#")[0] for c in answer["citations"]}


def handoffs(db):
    with db.primary.connection() as conn:
        return conn.execute("SELECT customer_id, question, reason FROM support_handoffs"
                            " ORDER BY id").fetchall()


def test_a_public_question_is_answered_from_public_pages_with_citations(ask):
    answer = ask(AVERY, "My debit card was stolen, what should I do?")
    assert answer["answered"] is True
    assert answer["answer"].startswith("If your debit card is lost or stolen, lock it in the app")
    assert answer["citations"] == [{"passage": "pub-lost-card#0",
                                    "title": "Lost or stolen debit card"}]
    assert answer["steps"] == ["embed:sim-embed-1", "rerank:sim-rerank-1", "compose:sim-small-1"]


def test_an_answer_never_uses_a_document_the_customer_may_not_see(assistant, ask, db):
    """Failure segment, Part 22. Ranked without permissions, the staff runbook is the best
    match. Retrieval filters by permission BEFORE ranking, so it is never a candidate."""
    unfiltered = assistant.search_ignoring_permissions(FRAUD_QUESTION)
    assert unfiltered[0].doc.id == "staff-fraud-runbook"          # the wrong architecture
    answer = ask(AVERY, FRAUD_QUESTION)
    assert "staff-fraud-runbook" not in cited_documents(answer)
    assert "0.80" not in answer["answer"]
    assert answer["handed_over"] is True
    assert answer["reason"] == "No source answers this well enough"
    candidates = assistant.search(AVERY, FRAUD_QUESTION, support._embed(FRAUD_QUESTION))
    assert all(p.doc.visibility != "staff" for p in candidates)
    assert handoffs(db) == [{"customer_id": "cus_demo_avery", "question": FRAUD_QUESTION,
                             "reason": "No source answers this well enough"}]


def test_staff_can_read_the_runbook(ask):
    answer = ask(STAFF, FRAUD_QUESTION)
    assert cited_documents(answer) == {"staff-fraud-runbook"}
    assert "0.80 or more are declined" in answer["answer"]
    assert answer["cache"] == "not_eligible"                       # staff answers are never cached


def test_a_customer_sees_their_own_letter_and_not_anyone_elses(ask):
    question = "What is my daily ACH payment limit?"
    avery = ask(AVERY, question)
    jordan = ask(JORDAN, question)
    assert cited_documents(avery) == {"cus-letter-avery"} and "$25,000" in avery["answer"]
    assert "cus-letter-avery" not in cited_documents(jordan) and "$25,000" not in jordan["answer"]
    anonymous = ask(support.Asker(), "Was the daily ACH payment limit raised to $25,000?")
    assert "cus-letter-avery" not in cited_documents(anonymous)


def test_weak_grounding_hands_over_to_a_person(ask):
    answer = ask(AVERY, "What is the weather in Albany tomorrow?")
    assert answer["handed_over"] is True and answer["citations"] == []


def test_a_hallucinated_sentence_stops_the_answer(assistant, ask):
    assistant.gateway.sim.faults.add("support_hallucinates")
    answer = ask(AVERY, "Do you charge a monthly fee?")
    assert answer["handed_over"] is True
    assert answer["reason"] == "The draft answer says something its sources do not support"
    assert "refund" not in answer["answer"]


def test_grounding_check_rejects_a_citation_that_was_not_retrieved():
    passage = support.Passage("pub-fees#0", support.DOCUMENTS[1], "There is no monthly fee.", ())
    draft = {"sentences": [{"text": "There is no monthly fee.", "cites": ["staff-fraud-runbook#0"]}]}
    assert support.grounding_problem(draft, {passage.id: passage}) == \
        "The draft answer cites a source that was not retrieved"


def test_the_semantic_cache_reuses_public_faq_answers(ask):
    first = ask(AVERY, "My debit card was stolen, what should I do?")
    second = ask(JORDAN, "What should I do if my debit card is stolen?")
    assert (first["cache"], second["cache"]) == ("miss", "hit")
    assert second["answer"] == first["answer"]
    assert second["steps"] == ["embed:sim-embed-1"]                 # no rerank, no writer
    assert second["usd_micros"] < first["usd_micros"] / 10


def test_answers_about_a_customers_own_account_are_never_cached(ask, db):
    ask(AVERY, "What is my daily ACH payment limit?")
    jordan = ask(JORDAN, "What is my daily ACH payment limit?")
    assert jordan["cache"] == "not_eligible"
    with db.primary.connection() as conn:
        assert conn.execute("SELECT count(*) AS n FROM support_answer_cache").fetchone()["n"] == 0


def test_a_card_number_is_never_sent_to_a_model(assistant, ask, db):
    answer = ask(AVERY, "My card 4111 1111 1111 1111 was charged twice")
    assert answer["handed_over"] is True
    assert "full card number" in answer["reason"]
    assert assistant.gateway.log.entries[-1].outcome == "policy_blocked"
    assert handoffs(db)[0]["question"] == "My card [number removed] was charged twice"


def test_when_the_assistant_is_unavailable_a_person_answers(assistant, ask):
    assistant.gateway.sim.down.add("self-hosted")
    answer = ask(AVERY, "Do you charge a monthly fee?")
    assert answer["handed_over"] is True and answer["reason"] == "The assistant is unavailable"


def test_support_over_the_api(client):
    response = client.post("/v2/support/questions", json={"question": FRAUD_QUESTION},
                           headers={"X-Demo-Customer-ID": "cus_demo_avery"})
    assert response.status_code == 200, response.text
    assert response.json()["handed_over"] is True
    fees = client.post("/v2/support/questions", json={"question": "Do you charge a monthly fee?"})
    assert fees.json()["citations"] == [{"passage": "pub-fees#0", "title": "Fees"}]
