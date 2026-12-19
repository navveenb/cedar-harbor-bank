"""The AI gateway (V6, Part 19): the one door every AI call goes through.

A use case never talks to a model directly. It asks the gateway:

    gateway.call("kyc_extraction", "kyc.extract_identity", payload,
                 data_classes={"identity_document"}, ref="kyc_app:12")

and the gateway, in this order:

1. finds the use case's POLICY (no policy, no call);
2. checks the data: every data class in the prompt must be allowed for this
   use case, and some things are never allowed in any prompt (a full card
   number, a social security number);
3. checks the size: input tokens under the use case's limit;
4. ROUTES by difficulty: "easy" goes to the small model first, "hard" to the
   large one ("auto" decides by prompt size);
5. for each model on the route: skips providers that may not see this data,
   calls that would break the per-call or per-day cost limit, and providers
   that are DOWN; treats a call slower than the use case's TIMEOUT as failed
   and moves to the next model (FALLBACK);
6. LOGS every attempt: use case, task, model, tokens, cost, energy, latency,
   outcome and a hash of the prompt. Never the prompt itself, so no customer
   data ends up in the AI log;
7. if no model answered, raises AIUnavailable, which says what the use case
   does without AI: "rules" (fraud) or "person" (everything else).

All models are SIMULATED (app/ai/models.py).
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Protocol

import psycopg

from app.ai import models
from app.ai.models import MODELS, PROVIDERS, Simulation
from telemetry import tracing

logger = logging.getLogger("cedar_harbor")

AUTO_HARD_ABOVE_TOKENS = 600  # "auto" difficulty: longer prompts go to the large model


@dataclass(frozen=True)
class Policy:
    """What one use case may do with AI. Policy as code: reviewed like code."""

    use_case: str
    routes: dict[str, tuple[str, ...]]  # difficulty -> models, first choice first
    allowed_data: frozenset[str]        # data classes allowed in this use case's prompts
    max_input_tokens: int
    max_output_tokens: int
    max_call_usd_micros: int            # worst case for one call
    max_day_usd_micros: int             # all calls of this use case today
    timeout_ms: int
    when_unavailable: str               # "rules" or "person": the no-AI path


def _p(use_case, easy, hard, data, tokens_in, tokens_out, per_call, per_day, timeout, fallback):
    return Policy(use_case, {"easy": easy, "hard": hard}, frozenset(data), tokens_in,
                  tokens_out, per_call, per_day, timeout, fallback)


_LLMS_EASY = ("sim-small-1", "sim-large-1", "sim-large-b")
_LLMS_HARD = ("sim-large-1", "sim-large-b")
_SEARCH = ("sim-embed-1", "sim-rerank-1")

# Money limits in micro-dollars: 1,000,000 = $1.00 (illustrative budgets).
POLICIES: dict[str, Policy] = {p.use_case: p for p in [
    # Fraud: one classifier, nothing else. No LLM is on this route (Part 20).
    _p("fraud_scoring", ("fraud-lr-v1",), ("fraud-lr-v1",), {"transaction_features"},
       300, 20, 10, 50_000_000, 50, "rules"),
    # KYC: hosted-b keeps prompts for 30 days, so identity documents never reach it.
    _p("kyc_extraction", _LLMS_EASY, _LLMS_HARD, {"identity_document"},
       1_500, 400, 20_000, 20_000_000, 8_000, "person"),
    _p("support_assistant", _SEARCH + _LLMS_EASY, _SEARCH + _LLMS_HARD,
       {"customer_question", "bank_policy_text", "customer_documents"},
       3_000, 300, 20_000, 30_000_000, 3_000, "person"),
    _p("disputes_agent", _LLMS_HARD, _LLMS_HARD, {"case_facts"},
       2_500, 500, 30_000, 10_000_000, 10_000, "person"),
    _p("compliance_summaries", ("sim-small-1", "sim-large-1"), ("sim-large-1",), {"case_facts"},
       2_500, 400, 20_000, 5_000_000, 8_000, "person"),
]}

# Never in any prompt, whatever the policy says. The check is crude on purpose:
# it is the last line of defence, not the only one (forms never ask for these).
NEVER_IN_PROMPTS = [
    ("a full card number", re.compile(r"\b(?:\d[ -]?){12,18}\d\b")),
    ("a social security number", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
]
# Data a provider may see only under a zero-data-retention contract.
NEEDS_ZERO_RETENTION = {"identity_document", "customer_documents", "case_facts"}

OK, DOWN, TIMEOUT, BLOCKED, OVER_CALL, OVER_DAY = (
    "ok", "provider_down", "timeout", "policy_blocked", "over_call_limit", "over_daily_budget")


class PolicyViolation(Exception):
    """The request breaks the use case's policy. Nothing was sent to any model."""


class AIUnavailable(Exception):
    """No model answered. ``fallback`` says what to do instead: "rules" or "person"."""

    def __init__(self, use_case: str, fallback: str, attempts: list[tuple[str, str]]) -> None:
        tried = ", ".join(f"{model} {outcome}" for model, outcome in attempts) or "no model tried"
        super().__init__(f"{use_case}: no model answered ({tried})")
        self.use_case, self.fallback, self.attempts = use_case, fallback, attempts


@dataclass(frozen=True)
class AIResult:
    output: dict
    model: str
    tokens_in: int
    tokens_out: int
    usd_micros: int        # this answer
    energy_mwh: int
    latency_ms: int
    attempts: list[tuple[str, str]]  # (model, outcome) for every model tried, in order
    spent_usd_micros: int  # all attempts, including timed-out ones we still pay for


@dataclass(frozen=True)
class CallRecord:
    use_case: str
    task: str
    model: str
    provider: str
    difficulty: str
    tokens_in: int
    tokens_out: int
    usd_micros: int
    energy_mwh: int
    latency_ms: int
    outcome: str
    prompt_sha256: str
    ref: str


class CallLog(Protocol):
    def record(self, entry: CallRecord) -> None: ...
    def spent_today(self, use_case: str) -> int: ...


@dataclass
class MemoryCallLog:
    """For tests and demos without a database."""

    entries: list[CallRecord] = field(default_factory=list)
    days: list[date] = field(default_factory=list)

    def record(self, entry: CallRecord) -> None:
        self.entries.append(entry)
        self.days.append(date.today())

    def spent_today(self, use_case: str) -> int:
        today = date.today()
        return sum(e.usd_micros for e, d in zip(self.entries, self.days)
                   if e.use_case == use_case and d == today)


class PostgresCallLog:
    """The ai_calls table. Its own two connections, so logging never waits for
    (or deadlocks with) a request that already holds one from the main pool."""

    def __init__(self, conninfo: str | None, router=None) -> None:
        from app.db import ConnectionPool  # local import keeps this module light for demos
        if router is not None:  # V7: several regions; write where the writer is, with a token
            from app.fencing import FencedPool
            self.pool: ConnectionPool = FencedPool(router, size=2, timeout_s=2.0)
        else:
            self.pool = ConnectionPool(conninfo, size=2, timeout_s=2.0)

    def record(self, entry: CallRecord) -> None:
        try:
            with self.pool.connection() as conn:
                conn.execute(
                    "INSERT INTO ai_calls (use_case, task, model, provider, difficulty, tokens_in,"
                    " tokens_out, usd_micros, energy_mwh, latency_ms, outcome, prompt_sha256, ref)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (entry.use_case, entry.task, entry.model, entry.provider, entry.difficulty,
                     entry.tokens_in, entry.tokens_out, entry.usd_micros, entry.energy_mwh,
                     entry.latency_ms, entry.outcome, entry.prompt_sha256, entry.ref[:80]))
        except Exception as exc:  # noqa: BLE001 - a lost log line must not fail the request
            logger.warning("ai call log unavailable", extra={"fields": {
                "error": type(exc).__name__, "use_case": entry.use_case, "outcome": entry.outcome}})

    def spent_today(self, use_case: str) -> int:
        # Summing per call is fine for a course; a real gateway keeps a running counter.
        with self.pool.connection() as conn:
            return conn.execute(
                "SELECT COALESCE(SUM(usd_micros), 0)::bigint AS spent FROM ai_calls"
                " WHERE use_case = %s AND created_at >= date_trunc('day', now())",
                (use_case,)).fetchone()["spent"]

    def close(self) -> None:
        self.pool.close()


class AIGateway:
    def __init__(self, log: CallLog, sim: Simulation | None = None,
                 policies: dict[str, Policy] | None = None) -> None:
        self.log = log
        self.sim = sim or Simulation()
        self.policies = policies or POLICIES

    def call(self, use_case: str, task: str, payload: dict, *, data_classes: set[str],
             difficulty: str = "auto", ref: str = "") -> AIResult:
        """V7: each call is a client span ("AI trace"): use case, model, tokens, cost,
        and one event per model tried. Attribute names follow OpenTelemetry's GenAI
        conventions where one exists (gen_ai.*); cost is ours (chb.ai.*). Never the prompt."""
        with tracing.span(f"ai {task}", tracing.CLIENT,
                          attributes={"chb.ai.use_case": use_case,
                                      "gen_ai.operation.name": task}) as span:
            try:
                result = self._call(use_case, task, payload, data_classes=data_classes,
                                    difficulty=difficulty, ref=ref)
            except AIUnavailable as exc:
                for model, outcome in exc.attempts:
                    span.add_event("attempt", model=model, outcome=outcome)
                span.set_attribute("chb.ai.fallback", exc.fallback)
                raise
            for model, outcome in result.attempts:
                span.add_event("attempt", model=model, outcome=outcome)
            span.set_attribute("gen_ai.request.model", result.model)
            span.set_attribute("gen_ai.usage.input_tokens", result.tokens_in)
            span.set_attribute("gen_ai.usage.output_tokens", result.tokens_out)
            span.set_attribute("chb.ai.usd_micros", result.spent_usd_micros)
            span.set_attribute("chb.ai.energy_mwh", result.energy_mwh)
            return result

    def _call(self, use_case: str, task: str, payload: dict, *, data_classes: set[str],
              difficulty: str = "auto", ref: str = "") -> AIResult:
        policy = self.policies.get(use_case)
        if policy is None:
            raise PolicyViolation(f"no AI policy for use case {use_case!r}")
        kind = models.task_kind(task)
        prompt = models.compact(payload)
        digest = hashlib.sha256(prompt.encode()).hexdigest()
        tokens_in = models.count_tokens(prompt)
        level = difficulty if difficulty != "auto" else (
            "hard" if tokens_in > AUTO_HARD_ABOVE_TOKENS else "easy")

        def log(model_name: str, outcome: str, tokens_out=0, cost=0, energy=0, latency=0):
            provider = MODELS[model_name].provider if model_name in MODELS else "-"
            self.log.record(CallRecord(use_case, task, model_name, provider, level, tokens_in,
                                       tokens_out, cost, energy, latency, outcome, digest, ref))

        problem = self._data_problem(policy, data_classes, prompt) or (
            f"prompt of {tokens_in} tokens is over the limit of {policy.max_input_tokens}"
            if tokens_in > policy.max_input_tokens else None)
        route = [m for m in policy.routes[level] if MODELS[m].kind == kind]
        if problem is None and not route:
            problem = f"no {kind} model is allowed for {use_case}"
        if problem:
            log("-", BLOCKED)
            raise PolicyViolation(problem)

        attempts: list[tuple[str, str]] = []
        spent = 0
        for name in route:
            model = MODELS[name]
            worst_case = model.cost(tokens_in, policy.max_output_tokens)
            if data_classes & NEEDS_ZERO_RETENTION and not PROVIDERS[model.provider].zero_data_retention:
                outcome = BLOCKED
            elif worst_case > policy.max_call_usd_micros:
                outcome = OVER_CALL
            elif self._spent_today(use_case) + worst_case > policy.max_day_usd_micros:
                outcome = OVER_DAY
            elif model.provider in self.sim.down:
                outcome = DOWN
            else:
                output = models.run(model, task, payload, self.sim.faults)
                tokens_out = min(models.count_tokens(models.compact(output)), policy.max_output_tokens)
                latency = model.latency(tokens_out) + self.sim.slow_ms.get(model.provider, 0)
                cost, energy = model.cost(tokens_in, tokens_out), model.energy(tokens_in, tokens_out)
                spent += cost
                if latency > policy.timeout_ms:  # we stop waiting, but the provider still bills
                    attempts.append((name, TIMEOUT))
                    log(name, TIMEOUT, tokens_out, cost, energy, policy.timeout_ms)
                    continue
                attempts.append((name, OK))
                log(name, OK, tokens_out, cost, energy, latency)
                return AIResult(output, name, tokens_in, tokens_out, cost, energy, latency,
                                attempts, spent)
            attempts.append((name, outcome))
            log(name, outcome)
        raise AIUnavailable(use_case, policy.when_unavailable, attempts)

    def _spent_today(self, use_case: str) -> int:
        """If today's spend cannot be read, assume the budget is used up: fail closed."""
        try:
            return self.log.spent_today(use_case)
        except Exception:  # noqa: BLE001
            logger.warning("ai budget unknown", extra={"fields": {"use_case": use_case}})
            return 2 ** 62

    @staticmethod
    def _data_problem(policy: Policy, data_classes: set[str], prompt: str) -> str | None:
        extra = set(data_classes) - policy.allowed_data
        if extra:
            return f"data not allowed for {policy.use_case}: {', '.join(sorted(extra))}"
        for what, pattern in NEVER_IN_PROMPTS:
            if pattern.search(prompt):
                return f"the prompt contains {what}; it never goes to a model"
        return None


def build_gateway(database_url: str | None, providers_down: str = "", faults: str = "",
                  router=None) -> AIGateway:
    """The app's gateway: logs to ai_calls when there is a database, else to memory."""
    sim = Simulation(down=_names(providers_down), faults=_names(faults))
    log: CallLog = (PostgresCallLog(database_url, router) if database_url or router
                    else MemoryCallLog())
    return AIGateway(log, sim)


def _names(value: str) -> set[str]:
    return {part.strip() for part in value.split(",") if part.strip()}


def close_gateway(gateway: AIGateway) -> None:
    if isinstance(gateway.log, PostgresCallLog):
        gateway.log.close()


def call_summary(conn: psycopg.Connection, since_minutes: int = 60 * 24) -> list[dict]:
    """Per use case and model: calls, outcomes, tokens, cost and energy (the AI bill)."""
    return conn.execute(
        "SELECT use_case, model, outcome, count(*) AS calls,"
        " SUM(tokens_in + tokens_out)::bigint AS tokens, SUM(usd_micros)::bigint AS usd_micros,"
        " SUM(energy_mwh)::bigint AS energy_mwh,"
        " MAX(latency_ms) AS max_latency_ms FROM ai_calls"
        " WHERE created_at > now() - make_interval(mins => %s)"
        " GROUP BY use_case, model, outcome ORDER BY use_case, model, outcome",
        (since_minutes,)).fetchall()
