"""SIMULATED models and providers. Nothing here calls a real AI service.

Prices, energy and latency are ILLUSTRATIVE numbers, chosen so the course's
comparisons come out the way real ones usually do: a large hosted model costs
about twenty times a small self-hosted one per token, is slower, and is better
at hard inputs. They are not measurements of any product.

Units stay integers, like money in the ledger (course ADR-005): cost in
micro-dollars (1,000,000 = $1.00), energy in milliwatt-hours, latency in ms.

A use case registers what each task "does" with @task. The behaviour is plain,
deterministic code that receives the model, so a small model can be made worse
at hard inputs than a large one, and switchable faults (Simulation.faults) can
make a model hallucinate, loop or ask for a tool it may not have.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Callable


@dataclass(frozen=True)
class Provider:
    name: str
    hosting: str                # "self-hosted" (our own cluster) or "hosted" (a vendor's API)
    zero_data_retention: bool   # contract: prompts are not kept or used for training


PROVIDERS = {
    "self-hosted": Provider("self-hosted", "self-hosted", True),
    "hosted-a": Provider("hosted-a", "hosted", True),    # contract with zero data retention
    "hosted-b": Provider("hosted-b", "hosted", False),   # keeps prompts 30 days (abuse monitoring)
}


@dataclass(frozen=True)
class Model:
    name: str
    kind: str          # "llm", "classifier", "embedding" or "reranker"
    provider: str
    tier: str          # "small", "large" or "-"
    usd_micros_per_1k_in: int
    usd_micros_per_1k_out: int
    mwh_per_1k_tokens: int
    base_latency_ms: int
    ms_per_10_out_tokens: int
    usd_micros_per_call: int = 0  # a fixed price per call (the in-house classifier)

    def cost(self, tokens_in: int, tokens_out: int) -> int:
        return self.usd_micros_per_call + math.ceil(
            (tokens_in * self.usd_micros_per_1k_in + tokens_out * self.usd_micros_per_1k_out) / 1000)

    def energy(self, tokens_in: int, tokens_out: int) -> int:
        return math.ceil((tokens_in + tokens_out) * self.mwh_per_1k_tokens / 1000)

    def latency(self, tokens_out: int) -> int:
        return self.base_latency_ms + tokens_out * self.ms_per_10_out_tokens // 10


MODELS = {m.name: m for m in [
    #     name               kind          provider       tier   $in   $out  mWh  base  ms/10
    Model("fraud-lr-v1",     "classifier", "self-hosted", "-",     0,     0,   0,    3,  0, 1),
    Model("sim-embed-1",     "embedding",  "self-hosted", "-",    20,     0,   5,   15,  0),
    Model("sim-rerank-1",    "reranker",   "self-hosted", "-",   100,   100,  20,   40,  0),
    Model("sim-small-1",     "llm",        "self-hosted", "small", 150,  600,  40,  120, 20),
    Model("sim-large-1",     "llm",        "hosted-a",    "large", 3000, 15000, 400, 600, 150),
    Model("sim-large-b",     "llm",        "hosted-b",    "large", 2500, 12000, 400, 700, 180),
]}


@dataclass
class Simulation:
    """Switches for the simulator: providers that are down or slow, and faults."""

    down: set[str] = field(default_factory=set)           # provider names refusing calls
    slow_ms: dict[str, int] = field(default_factory=dict)  # extra latency per provider
    faults: set[str] = field(default_factory=set)          # see each use case's @task


# task name -> (model kind it needs, behaviour(model, payload, faults) -> output dict)
_TASKS: dict[str, tuple[str, Callable[[Model, dict, set[str]], dict]]] = {}


def task(name: str, kind: str):
    """Register the simulated behaviour of one task, for example "kyc.extract_identity"."""
    def register(behaviour):
        _TASKS[name] = (kind, behaviour)
        return behaviour
    return register


def task_kind(name: str) -> str:
    if name not in _TASKS:
        raise KeyError(f"no simulated behaviour registered for task {name!r}")
    return _TASKS[name][0]


def run(model: Model, task_name: str, payload: dict, faults: set[str]) -> dict:
    return _TASKS[task_name][1](model, payload, faults)


def compact(payload: object) -> str:
    """The prompt as sent: compact JSON, no padding (green prompting starts here)."""
    return json.dumps(payload, separators=(",", ":"), sort_keys=True, default=str)


def count_tokens(text: str) -> int:
    """About four characters per token, as a rule of thumb for English text."""
    return max(1, (len(text) + 3) // 4)
