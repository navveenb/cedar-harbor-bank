"""KYC (V6, Part 21, ADR 0021): an AI workflow; rules and people decide.

Step 2 on the AI ladder: a workflow, a fixed sequence of steps in which one
step uses a model. For each account application:

1. READ the identity document through the AI gateway. The (SIMULATED) extractor
   returns structured output: five fields, each with a confidence.
2. VALIDATE the output against a schema. Anything else (missing fields, extra
   fields such as a "decision", wrong formats) goes to a person.
3. RULES compare what was read with what the applicant typed, ask the
   (MOCK) issuer whom the document number belongs to, and check the
   document's expiry, the applicant's age and a (synthetic) watch list. The
   issuer check is independent of the model: it catches a wrong identity
   whether the model misread it or the document is forged.
4. DECIDE: a rule approves only when everything matches with high confidence;
   anything uncertain or mismatched goes to the human REVIEW QUEUE, and a
   person decides. The model never approves anyone: kyc_applications has a
   CHECK that a decision was made by "rule:..." or "person:...".

Modes (CHB_KYC_AI_MODE), the path from experiment to production:
off (people read every document), shadow (the model reads, people still
decide, so its accuracy can be measured), assist (rules may approve clean
matches; the rest go to people).

Synthetic identity documents only. Never real documents or real people.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date

import psycopg
from psycopg.types.json import Jsonb

from app.ai import models
from app.ai.gateway import AIGateway, AIUnavailable, PolicyViolation

RULESET = "rule:kyc-rules-v1"
MIN_CONFIDENCE = 0.90
MODES = ("off", "shadow", "assist")
LABELS = {"full_name": "NAME", "date_of_birth": "DOB", "document_number": "DL NO",
          "address": "ADDRESS", "expiry_date": "EXP"}
# Synthetic watch list (no real names). A match never blocks by itself: a person checks.
WATCH_LIST = {"VIKTOR NORTHWIND", "MARA QUELL"}
# MOCK issuer check: what the licence's issuer says about a document number
# (in the US, a driver's licence data verification service). Synthetic records.
MOCK_ISSUER_RECORDS = {"D4821736": ("AVERY BIRCH", "1990-04-12"),
                       "D7730215": ("JORDAN PINE", "1988-01-02"),
                       "D5118094": ("RILEY CEDAR", "1979-09-30")}
_REVIEWER = re.compile(r"^[a-z][a-z0-9._-]{1,40}$")
NOT_PEOPLE = {"ai", "model", "agent", "assistant", "system", "bot"}


class KycError(ValueError):
    pass


@dataclass(frozen=True)
class Applicant:
    full_name: str
    date_of_birth: date
    address: str


# ---------------------------------------------------------------- the model (simulated)


@models.task("kyc.extract_identity", "llm")
def _simulated_extractor(model: models.Model, payload: dict, faults: set[str]) -> dict:
    """Reads "LABEL: value" lines. The small model matches labels loosely, so on a
    document with an "ISSUING OFFICER NAME" line it can read the officer's name,
    with full confidence. The large model matches exact labels and repairs OCR
    noise in names (B1RCH -> BIRCH); the small one lowers its confidence instead."""
    lines = [line.partition(":") for line in payload["document_text"].splitlines() if ":" in line]
    fields = {}
    for field, label in LABELS.items():
        value = next((v.strip() for k, _, v in lines
                      if (k.strip() == label if model.tier == "large" else label in k)), None)
        confidence = 0.97 if value else 0.0
        if value and field == "full_name" and re.search(r"[A-Z][0-9]|[0-9][A-Z]", value):
            if model.tier == "large":
                value = value.translate(str.maketrans("0145", "OIAS"))
            else:
                confidence = 0.62
        if value and field in ("date_of_birth", "expiry_date"):
            value = _iso(value)
        fields[field] = {"value": value or "", "confidence": confidence}
    output = {"fields": fields}
    if "kyc_model_says_approve" in faults:
        output["decision"] = "approved"     # a model trying to decide: the schema refuses it
    if "kyc_malformed_output" in faults:
        del fields["date_of_birth"]
    return output


def _iso(us_date: str) -> str:
    match = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", us_date)
    return f"{match[3]}-{match[1]}-{match[2]}" if match else us_date


# ---------------------------------------------------------------- schema


FIELD_PATTERNS = {
    "full_name": r"[A-Za-z0-9][A-Za-z0-9 .'-]{1,80}",  # a misread name is still a string
    "date_of_birth": r"\d{4}-\d{2}-\d{2}",
    "document_number": r"[A-Z0-9]{6,12}",
    "address": r"[A-Za-z0-9 ,.'#-]{5,120}",
    "expiry_date": r"\d{4}-\d{2}-\d{2}",
}


def schema_errors(output: object) -> list[str]:
    """Structured output is only useful if it is checked. Returns what is wrong."""
    if not isinstance(output, dict) or set(output) != {"fields"}:
        extra = sorted(set(output) - {"fields"}) if isinstance(output, dict) else []
        return [f"unexpected top-level keys {extra}" if extra else "output must be {'fields': ...}"]
    fields = output["fields"]
    if not isinstance(fields, dict) or set(fields) != set(FIELD_PATTERNS):
        return [f"fields must be exactly {sorted(FIELD_PATTERNS)}"]
    errors = []
    for name, pattern in FIELD_PATTERNS.items():
        item = fields[name]
        if not isinstance(item, dict) or set(item) != {"value", "confidence"}:
            errors.append(f"{name}: needs value and confidence")
            continue
        confidence = item["confidence"]
        if not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
            errors.append(f"{name}: confidence must be a number from 0 to 1")
        if not isinstance(item["value"], str) or not re.fullmatch(pattern, item["value"]):
            errors.append(f"{name}: value has the wrong format")
    return errors


# ---------------------------------------------------------------- rules


def rule_check(applicant: Applicant, fields: dict, today: date) -> tuple[str, list[str]]:
    """Return ("approved" | "in_review" | "more_info_needed" | "rejected", reasons)."""
    if _age(applicant.date_of_birth, today) < 18:
        return "rejected", ["Applicant is under 18"]
    reasons = [f"Low confidence reading {name.replace('_', ' ')} ({item['confidence']:.2f})"
               for name, item in fields.items() if item["confidence"] < MIN_CONFIDENCE]
    read_name = _normal(fields["full_name"]["value"])
    if read_name != _normal(applicant.full_name):
        reasons.append(f"Name on the document ({fields['full_name']['value']}) does not match"
                       f" the application ({applicant.full_name})")
    if fields["date_of_birth"]["value"] != applicant.date_of_birth.isoformat():
        reasons.append("Date of birth on the document does not match the application")
    issuer = MOCK_ISSUER_RECORDS.get(fields["document_number"]["value"])
    if issuer is None:
        reasons.append("Document number not found at the issuer (mock check)")
    elif issuer != (read_name, fields["date_of_birth"]["value"]):
        reasons.append("Issuer's record for this document number is for another person")
    if _normal(applicant.full_name) in WATCH_LIST or read_name in WATCH_LIST:
        reasons.append("Name matches an entry on the (synthetic) watch list: a person must check")
    if reasons:
        return "in_review", reasons
    if date.fromisoformat(fields["expiry_date"]["value"]) < today:
        return "more_info_needed", ["Document has expired: ask for a valid document"]
    return "approved", ["All fields match the application with high confidence"]


def _normal(name: str) -> str:
    return " ".join(name.upper().split())


def _age(born: date, today: date) -> int:
    return today.year - born.year - ((today.month, today.day) < (born.month, born.day))


# ---------------------------------------------------------------- the workflow


def submit_application(conn: psycopg.Connection, gateway: AIGateway, applicant: Applicant,
                       document_text: str, mode: str = "assist",
                       today: date | None = None) -> dict:
    """Run the workflow once. Call inside a transaction: the application and
    its review-queue entry are written together."""
    if mode not in MODES:
        raise KycError(f"unknown KYC mode {mode!r}")
    today = today or date.today()
    app_id = conn.execute(
        "INSERT INTO kyc_applications (full_name, date_of_birth, address, document_sha256, mode,"
        " status) VALUES (%s, %s, %s, %s, %s, 'in_review') RETURNING id",
        (applicant.full_name, applicant.date_of_birth, applicant.address,
         hashlib.sha256(document_text.encode()).hexdigest(), mode)).fetchone()["id"]
    if _age(applicant.date_of_birth, today) < 18:  # a rule needs no document reader
        return _finish(conn, app_id, "rejected", RULESET, ["Applicant is under 18"], None)
    if mode == "off":
        return _to_person(conn, app_id, ["AI reading is off: a person reads the document"], None)

    extraction, problem = read_document(gateway, document_text, f"kyc_app:{app_id}")
    if problem:
        return _to_person(conn, app_id, [problem], extraction)
    status, reasons = rule_check(applicant, extraction["fields"], today)
    if mode == "shadow":
        return _to_person(conn, app_id, [f"Shadow mode: a person decides (rules would say"
                                         f" {status})", *reasons], extraction)
    if status == "in_review":
        return _to_person(conn, app_id, reasons, extraction)
    return _finish(conn, app_id, status, RULESET, reasons, extraction)


def read_document(gateway: AIGateway, document_text: str,
                  ref: str = "kyc") -> tuple[dict | None, str | None]:
    """Steps 1 and 2: read the document through the gateway and check the schema.

    Returns (extraction, problem). Used by the workflow above and, without a
    database, by the evaluation runner (V8, scripts/evaluate_ai.py).
    """
    # A scan with digits inside words is "hard": it goes to the large model first.
    noisy = re.search(r"[A-Z][0-9][A-Z]", document_text)
    try:
        result = gateway.call("kyc_extraction", "kyc.extract_identity",
                              {"document_text": document_text},
                              data_classes={"identity_document"},
                              difficulty="hard" if noisy else "easy", ref=ref)
    except AIUnavailable as exc:
        return None, f"Document reader unavailable ({exc}): a person reads the document"
    except PolicyViolation as exc:
        return None, f"Document not sent to a model ({exc}): a person reads the document"
    errors = schema_errors(result.output)
    extraction = {"model": result.model, "attempts": result.attempts,
                  "fields": result.output.get("fields") if not errors else None,
                  "schema_errors": errors}
    if errors:
        return extraction, f"Model output failed the schema check ({'; '.join(errors)})"
    return extraction, None


def _to_person(conn, app_id, reasons, extraction) -> dict:
    conn.execute(
        "UPDATE kyc_applications SET reasons = %s, extraction = %s WHERE id = %s",
        (Jsonb(reasons), Jsonb(extraction), app_id))
    conn.execute("INSERT INTO kyc_reviews (application_id, reasons) VALUES (%s, %s)",
                 (app_id, Jsonb(reasons)))
    return load(conn, app_id)


def _finish(conn, app_id, status, decided_by, reasons, extraction) -> dict:
    conn.execute(
        "UPDATE kyc_applications SET status = %s, decided_by = %s, reasons = %s, extraction = %s,"
        " decided_at = now() WHERE id = %s",
        (status, decided_by, Jsonb(reasons), Jsonb(extraction), app_id))
    return load(conn, app_id)


def decide_review(conn: psycopg.Connection, application_id: int, reviewer: str,
                  decision: str, note: str = "") -> dict:
    """A person closes a review. The only way a reviewed application is decided."""
    if not _REVIEWER.match(reviewer or "") or reviewer in NOT_PEOPLE:
        raise KycError("a review is decided by a named person")
    if decision not in ("approved", "rejected", "more_info_needed"):
        raise KycError(f"unknown decision {decision!r}")
    review = conn.execute(
        "UPDATE kyc_reviews SET status = 'closed', reviewer = %s, decision = %s, note = %s,"
        " closed_at = now() WHERE application_id = %s AND status = 'open' RETURNING id",
        (reviewer, decision, note[:500], application_id)).fetchone()
    if review is None:
        raise KycError(f"no open review for application {application_id}")
    conn.execute(
        "UPDATE kyc_applications SET status = %s, decided_by = %s, decided_at = now()"
        " WHERE id = %s", (decision, f"person:{reviewer}", application_id))
    return load(conn, application_id)


def load(conn: psycopg.Connection, application_id: int) -> dict:
    row = conn.execute(
        "SELECT id, full_name, status, decided_by, reasons, extraction, mode, created_at,"
        " decided_at FROM kyc_applications WHERE id = %s", (application_id,)).fetchone()
    if row is None:
        raise KycError(f"application {application_id} does not exist")
    return dict(row)


def open_reviews(conn: psycopg.Connection) -> list[dict]:
    return conn.execute(
        "SELECT r.application_id, a.full_name, r.reasons, r.created_at FROM kyc_reviews r"
        " JOIN kyc_applications a ON a.id = r.application_id WHERE r.status = 'open'"
        " ORDER BY r.id").fetchall()


def synthetic_document(name: str, born: date, number: str = "D4821736",
                       address: str = "12 Harbor Way, Albany NY 12207",
                       expires: str = "04/12/2030", officer: str | None = None) -> str:
    """A SYNTHETIC driver's licence as text (what OCR of a scan would give)."""
    lines = ["CEDAR STATE DRIVER LICENSE - SPECIMEN, SYNTHETIC DATA"]
    if officer:
        lines.append(f"ISSUING OFFICER NAME: {officer}")
    lines += [f"DL NO: {number}", f"NAME: {name}", f"DOB: {born:%m/%d/%Y}",
              f"ADDRESS: {address}", f"EXP: {expires}"]
    return "\n".join(lines)
