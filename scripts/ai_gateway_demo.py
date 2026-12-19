"""Part 19 on screen: the AI gateway. Every model here is SIMULATED.

    python3 -m scripts.ai_gateway_demo

Needs no database: the call log is kept in memory for this demo (the app
writes it to the ai_calls table). Seven scenes:

1. The policies: what each use case may send, to which models, within what limits.
2. Routing by difficulty: the same question, easy and hard.
3. A provider is down: fallback, and the provider identity documents may not reach.
4. A model is too slow: timeout, next model, and the bill for both.
5. Data that never goes into a prompt.
6. The daily budget runs out: the no-AI path.
7. The call log: cost, energy, latency, outcome; a hash, never the prompt.
"""

from __future__ import annotations

import dataclasses

from app.ai import kyc, support  # noqa: F401 - registers the use cases' simulated tasks
from app.ai.gateway import (
    MODELS, POLICIES, PROVIDERS, AIGateway, AIUnavailable, MemoryCallLog, PolicyViolation,
)
from scripts.ai_demo_helpers import micros, scene

QUESTION = "Is there a fee for card payments abroad?"
PASSAGES = [{"id": "pub-fees#1", "text": "A card payment in another currency has a fee of 1% of"
                                         " the amount. There is no fee for ACH, RTP or FedNow"
                                         " payments to other US banks."}]


def ask(gateway: AIGateway, difficulty: str):
    return gateway.call("support_assistant", "support.compose",
                        {"question": QUESTION, "passages": PASSAGES},
                        data_classes={"customer_question", "bank_policy_text"},
                        difficulty=difficulty, ref="demo")


def show(result) -> None:
    tried = " -> ".join(f"{model} ({outcome})" for model, outcome in result.attempts)
    print(f"   tried: {tried}")
    print(f"   answer from {result.model}: {result.tokens_in} tokens in, {result.tokens_out} out,"
          f" {micros(result.usd_micros)}, {result.energy_mwh} mWh, {result.latency_ms} ms")
    if result.spent_usd_micros != result.usd_micros:
        print(f"   paid for every attempt: {micros(result.spent_usd_micros)}")


def main() -> None:
    log = MemoryCallLog()
    gateway = AIGateway(log)

    scene(1, "One door for every AI call: the policies (app/ai/gateway.py, POLICIES)")
    for policy in POLICIES.values():
        print(f" {policy.use_case:<21} data: {', '.join(sorted(policy.allowed_data))}")
        print(f" {'':<21} easy: {' > '.join(policy.routes['easy'])}")
        print(f" {'':<21} hard: {' > '.join(policy.routes['hard'])}")
        print(f" {'':<21} timeout {policy.timeout_ms} ms, at most {micros(policy.max_call_usd_micros)}"
              f" a call and {micros(policy.max_day_usd_micros)} a day; without AI: "
              f"{policy.when_unavailable}")
    print("\n Models (SIMULATED, illustrative prices per 1,000 tokens in / out):")
    for model in MODELS.values():
        provider = PROVIDERS[model.provider]
        print(f"   {model.name:<13} {model.kind:<11} {provider.name:<12} {provider.hosting:<12}"
              f" {micros(model.usd_micros_per_1k_in):>10} / {micros(model.usd_micros_per_1k_out):<10}"
              f" keeps prompts: {'no' if provider.zero_data_retention else 'yes, 30 days'}"
              + (f", plus {micros(model.usd_micros_per_call)} a call" if model.usd_micros_per_call else ""))

    scene(2, "Routing by difficulty: an easy question goes to the small model first")
    print(f' "{QUESTION}"')
    easy, hard = ask(gateway, "easy"), ask(gateway, "hard")
    print(" easy:"); show(easy)
    print(" hard:"); show(hard)
    print(f" The large model cost {hard.usd_micros / easy.usd_micros:.0f}x as much and used"
          f" {hard.energy_mwh / max(easy.energy_mwh, 1):.0f}x the energy, for the same answer.")

    scene(3, "A provider is down: fall back to the next model on the route")
    gateway.sim.down.add("hosted-a")
    print(" hosted-a is down. A hard support question:")
    show(ask(gateway, "hard"))
    print(" A hard KYC document (identity data):")
    try:
        gateway.call("kyc_extraction", "kyc.extract_identity", {"document_text": "NAME: SAM OAK"},
                     data_classes={"identity_document"}, difficulty="hard", ref="demo")
    except AIUnavailable as exc:
        print(f"   {exc}")
        print(f"   hosted-b keeps prompts for 30 days, so identity documents never go there."
              f" No-AI path: a {exc.fallback} reads the document.")
    gateway.sim.down.clear()

    scene(4, "A model is too slow: the gateway stops waiting and moves on")
    gateway.sim.slow_ms["self-hosted"] = 4_000
    print(" The small model now takes 4 s more; support's timeout is 3 s.")
    show(ask(gateway, "easy"))
    gateway.sim.slow_ms.clear()

    scene(5, "Data that never goes into a prompt")
    for text in ("my card 4111 1111 1111 1111 was charged twice", "my SSN is 123-45-6789"):
        try:
            gateway.call("support_assistant", "support.embed", {"texts": [text]},
                         data_classes={"customer_question"}, ref="demo")
        except PolicyViolation as exc:
            print(f' "{text[:24]}...": refused, {exc}')
    try:
        gateway.call("support_assistant", "support.embed", {"texts": ["x"]},
                     data_classes={"identity_document"}, ref="demo")
    except PolicyViolation as exc:
        print(f" identity documents in a support prompt: refused, {exc}")

    scene(6, "The daily budget runs out: the use case falls back to its no-AI path")
    tight = dict(POLICIES)
    tight["support_assistant"] = dataclasses.replace(POLICIES["support_assistant"],
                                                     max_day_usd_micros=log.spent_today("support_assistant") + 200)
    budget = AIGateway(log, policies=tight)
    print(f" Budget set to what was spent today plus {micros(200)}.")
    for n in (1, 2):
        try:
            result = ask(budget, "easy")
            print(f"   question {n}: answered by {result.model} for {micros(result.usd_micros)}")
        except AIUnavailable as exc:
            print(f"   question {n}: {exc}. Without AI: hand over to a {exc.fallback}.")

    scene(7, "The call log: one row per attempt, never the prompt")
    print(f" {'use case':<19}{'model':<14}{'outcome':<19}{'tokens':>7}{'cost':>12}{'mWh':>6}{'ms':>7}  prompt sha256")
    for e in log.entries:
        print(f" {e.use_case:<19}{e.model:<14}{e.outcome:<19}{e.tokens_in + e.tokens_out:>7}"
              f"{micros(e.usd_micros):>12}{e.energy_mwh:>6}{e.latency_ms:>7}  {e.prompt_sha256[:12]}")
    total = sum(e.usd_micros for e in log.entries)
    print(f"\n {len(log.entries)} attempts, {micros(total)} in all"
          f" ({sum(e.energy_mwh for e in log.entries)} mWh). All numbers SIMULATED.")


if __name__ == "__main__":
    main()
