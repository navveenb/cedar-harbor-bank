"""The AI gateway (V6, Part 19): policy, routing, fallback, limits and the call log.

All models are SIMULATED (app/ai/models.py). Most tests log to memory; the
last ones use the real ai_calls table.
"""

from __future__ import annotations

import dataclasses
from datetime import date

import psycopg
import pytest
from psycopg.rows import dict_row

from app.ai import kyc, support  # noqa: F401 - registers their simulated tasks
from app.ai.gateway import (
    POLICIES, AIGateway, AIUnavailable, MemoryCallLog, PolicyViolation, PostgresCallLog,
)
from app.ai.models import MODELS

QUESTION = {"texts": ["How do I lock my card?"]}


@pytest.fixture
def gateway() -> AIGateway:
    return AIGateway(MemoryCallLog())


def compose(gateway, difficulty="easy", **kwargs):
    payload = {"question": "Is there a monthly fee?",
               "passages": [{"id": "pub-fees#0", "text": "There is no monthly fee."}]}
    return gateway.call("support_assistant", "support.compose", payload,
                        data_classes={"customer_question", "bank_policy_text"},
                        difficulty=difficulty, **kwargs)


def test_easy_work_goes_to_the_small_model_and_hard_work_to_the_large(gateway):
    assert compose(gateway, "easy").model == "sim-small-1"
    assert compose(gateway, "hard").model == "sim-large-1"
    small, large = gateway.log.entries
    assert large.usd_micros > 10 * small.usd_micros           # illustrative prices
    assert large.latency_ms > small.latency_ms


def test_auto_difficulty_sends_long_prompts_to_the_large_model(gateway):
    long_payload = {"question": "fee? " * 10,
                    "passages": [{"id": "p#0", "text": "There is no monthly fee. " * 200}]}
    result = gateway.call("support_assistant", "support.compose", long_payload,
                          data_classes={"customer_question", "bank_policy_text"})
    assert result.model == "sim-large-1" and gateway.log.entries[-1].difficulty == "hard"


def test_a_provider_outage_falls_back_to_the_next_model(gateway):
    gateway.sim.down.add("hosted-a")
    result = compose(gateway, "hard")
    assert result.model == "sim-large-b"
    assert result.attempts == [("sim-large-1", "provider_down"), ("sim-large-b", "ok")]


def test_identity_documents_never_reach_a_provider_that_keeps_prompts(gateway):
    gateway.sim.down.add("hosted-a")
    with pytest.raises(AIUnavailable) as caught:
        gateway.call("kyc_extraction", "kyc.extract_identity", {"document_text": "NAME: A B"},
                     data_classes={"identity_document"}, difficulty="hard")
    assert caught.value.attempts == [("sim-large-1", "provider_down"),
                                     ("sim-large-b", "policy_blocked")]
    assert caught.value.fallback == "person"


def test_a_slow_model_times_out_and_we_still_pay_for_it(gateway):
    gateway.sim.slow_ms["self-hosted"] = 5_000   # over support's 3,000 ms timeout
    result = compose(gateway, "easy")
    assert result.attempts == [("sim-small-1", "timeout"), ("sim-large-1", "ok")]
    timed_out = gateway.log.entries[0]
    assert timed_out.outcome == "timeout" and timed_out.usd_micros > 0
    assert result.spent_usd_micros == timed_out.usd_micros + result.usd_micros


def test_every_provider_down_raises_with_the_no_ai_path(gateway):
    gateway.sim.down |= {"self-hosted", "hosted-a", "hosted-b"}
    with pytest.raises(AIUnavailable) as caught:
        compose(gateway)
    assert caught.value.fallback == "person"
    assert [outcome for _, outcome in caught.value.attempts] == ["provider_down"] * 3


def test_data_a_use_case_may_not_send_is_refused_before_any_model(gateway):
    with pytest.raises(PolicyViolation, match="identity_document"):
        gateway.call("support_assistant", "support.embed", QUESTION,
                     data_classes={"identity_document"})
    assert [e.outcome for e in gateway.log.entries] == ["policy_blocked"]


@pytest.mark.parametrize("text, what", [
    ("my card is 4111 1111 1111 1111", "card number"),
    ("my SSN is 123-45-6789", "social security number"),
])
def test_some_data_never_goes_into_any_prompt(gateway, text, what):
    with pytest.raises(PolicyViolation, match=what):
        gateway.call("support_assistant", "support.embed", {"texts": [text]},
                     data_classes={"customer_question"})


def test_prompts_over_the_token_limit_are_refused(gateway):
    with pytest.raises(PolicyViolation, match="over the limit"):
        gateway.call("support_assistant", "support.embed", {"texts": ["word " * 20_000]},
                     data_classes={"customer_question"})


def test_the_daily_budget_stops_calls():
    policies = dict(POLICIES)
    policies["support_assistant"] = dataclasses.replace(POLICIES["support_assistant"],
                                                        max_day_usd_micros=200)
    gateway = AIGateway(MemoryCallLog(), policies=policies)
    compose(gateway)       # worst case about 190 micro-dollars: within the budget; costs about 20
    with pytest.raises(AIUnavailable) as caught:
        compose(gateway)
    assert ("sim-small-1", "over_daily_budget") in caught.value.attempts


def test_a_use_case_without_a_policy_gets_no_model(gateway):
    with pytest.raises(PolicyViolation, match="no AI policy"):
        gateway.call("marketing_emails", "support.embed", QUESTION, data_classes=set())


def test_the_fraud_route_has_no_language_model():
    kinds = {MODELS[m].kind for route in POLICIES["fraud_scoring"].routes.values() for m in route}
    assert kinds == {"classifier"}
    assert POLICIES["fraud_scoring"].when_unavailable == "rules"


def test_the_call_log_has_costs_but_no_customer_data(clean_db):
    log = PostgresCallLog(clean_db)
    gateway = AIGateway(log)
    document = kyc.synthetic_document("AVERY BIRCH", date(1990, 4, 12))
    gateway.call("kyc_extraction", "kyc.extract_identity", {"document_text": document},
                 data_classes={"identity_document"}, ref="kyc_app:1")
    log.close()
    with psycopg.connect(clean_db, row_factory=dict_row) as conn:
        rows = conn.execute("SELECT * FROM ai_calls").fetchall()
    assert len(rows) == 1
    row = rows[0]
    assert (row["use_case"], row["model"], row["outcome"]) == ("kyc_extraction", "sim-small-1", "ok")
    assert row["tokens_in"] > 0 and row["usd_micros"] > 0 and row["energy_mwh"] > 0
    stored = " ".join(str(value) for value in row.values())
    for secret in ("AVERY", "BIRCH", "D4821736", "1990"):
        assert secret not in stored


def test_the_call_log_is_append_only(clean_db):
    gateway = AIGateway(PostgresCallLog(clean_db))
    gateway.call("support_assistant", "support.embed", QUESTION, data_classes={"customer_question"})
    gateway.log.close()
    with psycopg.connect(clean_db, autocommit=True) as conn:
        with pytest.raises(psycopg.errors.RestrictViolation):
            conn.execute("UPDATE ai_calls SET usd_micros = 0")
        with pytest.raises(psycopg.errors.RestrictViolation):
            conn.execute("DELETE FROM ai_calls")


def test_the_daily_budget_is_read_from_the_log_table(clean_db):
    log = PostgresCallLog(clean_db)
    gateway = AIGateway(log)
    compose(gateway, "hard")
    assert log.spent_today("support_assistant") == gateway.log.spent_today("support_assistant") > 0
    assert log.spent_today("fraud_scoring") == 0
    log.close()
