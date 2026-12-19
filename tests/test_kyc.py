"""KYC (V6, Part 21): an AI workflow with structured output; rules and people decide.

The spec's failure segment for this stage: "AI extracts the wrong identity".
All identity documents are SYNTHETIC.
"""

from __future__ import annotations

from datetime import date

import psycopg
import pytest

from app.ai import kyc
from app.ai.gateway import AIGateway, MemoryCallLog

TODAY = date(2026, 12, 19)
AVERY = kyc.Applicant("Avery Birch", date(1990, 4, 12), "12 Harbor Way, Albany NY 12207")
AVERY_LICENCE = kyc.synthetic_document("AVERY BIRCH", date(1990, 4, 12))


@pytest.fixture
def gateway() -> AIGateway:
    return AIGateway(MemoryCallLog())


@pytest.fixture
def submit(db, gateway):
    def _submit(applicant=AVERY, document=AVERY_LICENCE, mode="assist"):
        with db.primary.connection() as conn, conn.transaction():
            return kyc.submit_application(conn, gateway, applicant, document, mode, today=TODAY)
    return _submit


def queue(db):
    with db.primary.connection() as conn:
        return [row["application_id"] for row in kyc.open_reviews(conn)]


def test_a_clean_match_is_approved_by_a_rule_not_by_the_model(submit, db):
    result = submit()
    assert result["status"] == "approved"
    assert result["decided_by"] == "rule:kyc-rules-v1"
    assert result["extraction"]["model"] == "sim-small-1"       # an easy document: small model
    assert queue(db) == []


def test_ai_extracts_the_wrong_identity_and_a_person_decides(submit, db, gateway):
    """Failure segment, Part 21. The small model reads the issuing officer's name, with
    full confidence. Two rules that do not depend on the model catch it."""
    document = kyc.synthetic_document("AVERY BIRCH", date(1990, 4, 12), officer="JORDAN PINE")
    result = submit(document=document)
    assert result["extraction"]["fields"]["full_name"] == {"value": "JORDAN PINE", "confidence": 0.97}
    assert result["status"] == "in_review" and result["decided_by"] is None
    assert result["reasons"] == [
        "Name on the document (JORDAN PINE) does not match the application (Avery Birch)",
        "Issuer's record for this document number is for another person"]
    assert queue(db) == [result["id"]]
    with db.primary.connection() as conn, conn.transaction():
        decided = kyc.decide_review(conn, result["id"], "sam.reviewer", "approved",
                                    "Checked the scan: the officer's name was read.")
    assert decided["status"] == "approved" and decided["decided_by"] == "person:sam.reviewer"
    assert queue(db) == []


def test_a_forged_document_that_matches_the_application_still_goes_to_a_person(submit):
    """Wrong identity without any model error: the document matches the application,
    but its number belongs to someone else. The issuer check is independent of AI."""
    impostor = kyc.Applicant("Jordan Pine", date(1988, 1, 2), "4 Elm St, Troy NY 12180")
    forged = kyc.synthetic_document("JORDAN PINE", date(1988, 1, 2), number="D4821736")
    result = submit(applicant=impostor, document=forged)
    assert result["status"] == "in_review"
    assert result["reasons"] == ["Issuer's record for this document number is for another person"]


def test_a_noisy_scan_goes_to_the_large_model_which_reads_it(submit):
    result = submit(document=kyc.synthetic_document("AVERY B1RCH", date(1990, 4, 12)))
    assert result["extraction"]["model"] == "sim-large-1"
    assert result["extraction"]["fields"]["full_name"]["value"] == "AVERY BIRCH"
    assert result["status"] == "approved"


def test_low_confidence_goes_to_a_person():
    fields = {name: {"value": value, "confidence": 0.97} for name, value in [
        ("full_name", "AVERY B1RCH"), ("date_of_birth", "1990-04-12"),
        ("document_number", "D4821736"), ("address", "12 Harbor Way"), ("expiry_date", "2030-04-12")]}
    fields["full_name"]["confidence"] = 0.62
    status, reasons = kyc.rule_check(AVERY, fields, TODAY)
    assert status == "in_review"
    assert reasons[0] == "Low confidence reading full name (0.62)"


def test_when_the_reader_is_unavailable_a_person_reads_the_document(submit, gateway):
    gateway.sim.down |= {"self-hosted", "hosted-a"}
    result = submit()
    assert result["status"] == "in_review"
    assert result["reasons"][0].startswith("Document reader unavailable")
    assert "sim-large-b policy_blocked" in result["reasons"][0]   # keeps prompts: never used


@pytest.mark.parametrize("fault, error", [
    ("kyc_model_says_approve", "unexpected top-level keys ['decision']"),
    ("kyc_malformed_output", "fields must be exactly"),
])
def test_output_that_fails_the_schema_goes_to_a_person(submit, gateway, fault, error):
    gateway.sim.faults.add(fault)
    result = submit()
    assert result["status"] == "in_review"
    assert error in result["reasons"][0]


def test_the_database_refuses_a_decision_by_anything_but_a_rule_or_a_person(submit, db):
    result = submit(document=kyc.synthetic_document("JORDAN PINE", date(1988, 1, 2)))
    with db.primary.connection() as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("UPDATE kyc_applications SET status = 'approved',"
                         " decided_by = 'model:sim-small-1' WHERE id = %s", (result["id"],))


@pytest.mark.parametrize("reviewer", ["", "ai", "model", "Agent Smith"])
def test_reviews_are_decided_by_named_people(submit, db, reviewer):
    result = submit(document=kyc.synthetic_document("JORDAN PINE", date(1988, 1, 2)))
    with db.primary.connection() as conn, pytest.raises(kyc.KycError):
        kyc.decide_review(conn, result["id"], reviewer, "approved")


def test_shadow_mode_reads_with_the_model_but_people_decide(submit, db):
    result = submit(mode="shadow")
    assert result["status"] == "in_review" and result["extraction"]["model"] == "sim-small-1"
    assert result["reasons"][0] == "Shadow mode: a person decides (rules would say approved)"
    assert queue(db) == [result["id"]]


def test_off_mode_uses_no_model(submit, gateway):
    result = submit(mode="off")
    assert result["status"] == "in_review" and result["extraction"] is None
    assert gateway.log.entries == []


def test_under_18_is_rejected_by_a_rule_without_reading_the_document(submit, gateway):
    child = kyc.Applicant("Kai Fern", date(2012, 1, 1), "1 Oak St, Albany NY 12207")
    result = submit(applicant=child)
    assert (result["status"], result["decided_by"]) == ("rejected", "rule:kyc-rules-v1")
    assert gateway.log.entries == []


def test_an_expired_document_needs_a_new_one(submit):
    expired = kyc.synthetic_document("AVERY BIRCH", date(1990, 4, 12), expires="01/01/2025")
    result = submit(document=expired)
    assert result["status"] == "more_info_needed"
    assert result["reasons"] == ["Document has expired: ask for a valid document"]


def test_kyc_over_the_api(client):
    body = {"applicant": {"full_name": "Avery Birch", "date_of_birth": "1990-04-12",
                          "address": "12 Harbor Way, Albany NY 12207"},
            "document_text": AVERY_LICENCE}
    created = client.post("/v2/kyc/applications", json=body)
    assert created.status_code == 201, created.text
    app_id = created.json()["id"]
    fetched = client.get(f"/v2/kyc/applications/{app_id}").json()
    assert fetched == created.json()
    assert fetched["status"] == "approved" and fetched["read_by_model"] == "sim-small-1"
    assert client.get("/v2/kyc/applications/kyc_999").status_code == 404
