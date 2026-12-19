"""A tiny property-testing helper (V8, Part 28). Standard library only.

A property test states something that must hold for EVERY input, then tries
hundreds of random inputs instead of three hand-picked ones. The real tool
is Hypothesis; it is not installed here, so this file shows the idea in
about a hundred lines:

    from tests.proptest import for_all, ints, lists

    @for_all(balance=ints(-10**9, 10**12), rate=ints(0, 2_000))
    def test_interest_is_never_negative(balance, rate):
        assert daily_interest(balance, rate).interest_cents >= 0

* Values come from ``random.Random(seed)``: the same seed gives the same cases,
  so a failure can be replayed exactly. The seed is fixed (2026) unless
  CHB_PROP_SEED is set; CHB_PROP_RUNS changes how many cases run.
* Edge values (the bounds, 0, 1, -1) are tried first: most money bugs live there.
* On a failure it SHRINKS: it tries simpler values (closer to 0, shorter lists)
  while the property still fails, and reports the smallest failing case.
"""

from __future__ import annotations

import os
import random
from dataclasses import dataclass
from typing import Any, Callable, Iterator

DEFAULT_SEED = 2026
DEFAULT_RUNS = 300


@dataclass(frozen=True)
class Gen:
    """How to draw a value, which values to try first, and how to simplify one."""

    draw: Callable[[random.Random], Any]
    edges: tuple = ()
    shrink: Callable[[Any], Iterator[Any]] = lambda value: iter(())


def ints(lo: int, hi: int) -> Gen:
    """Integers from lo to hi. Draws across magnitudes, so 7 and 7,000,000,000 both come up."""
    def draw(rng: random.Random) -> int:
        top = max(abs(lo), abs(hi))
        size = 10 ** rng.uniform(0, len(str(top)))
        value = int(rng.uniform(-size, size))
        return min(hi, max(lo, value))

    target = min(hi, max(lo, 0))

    def shrink(value: int) -> Iterator[int]:
        """The target first, then ever smaller steps towards it: halves, quarters ... one."""
        if value == target:
            return
        yield target
        step = int((value - target) / 2)
        while step:
            yield value - step
            step = int(step / 2)

    edges = tuple(dict.fromkeys(v for v in (lo, hi, 0, 1, -1) if lo <= v <= hi))
    return Gen(draw, edges, shrink)


def sampled_from(values: list) -> Gen:
    return Gen(lambda rng: rng.choice(values), tuple(values[:2]),
               lambda value: (v for v in values[:values.index(value)]))


def lists(item: Gen, min_len: int = 0, max_len: int = 30) -> Gen:
    def draw(rng: random.Random) -> list:
        return [item.draw(rng) for _ in range(rng.randint(min_len, max_len))]

    def shrink(value: list) -> Iterator[list]:
        if len(value) > min_len:
            yield value[:max(min_len, len(value) // 2)]
            yield value[1:]
        for i, element in enumerate(value):
            for simpler in item.shrink(element):
                yield value[:i] + [simpler] + value[i + 1:]

    return Gen(draw, ([item.edges[0]] * max(min_len, 1),) if item.edges else (), shrink)


def for_all(runs: int | None = None, seed: int | None = None, **gens: Gen):
    """Decorator: run the test once per drawn case; shrink and report the first failure."""
    runs = int(os.environ.get("CHB_PROP_RUNS", runs or DEFAULT_RUNS))
    seed = int(os.environ.get("CHB_PROP_SEED", seed or DEFAULT_SEED))

    def decorate(test: Callable[..., None]) -> Callable[[], None]:
        def run() -> None:
            failure = find_failure(test, gens, runs, seed)
            if failure is not None:
                case, error, number = failure
                raise AssertionError(
                    f"property failed on case {number} of {runs} (seed {seed});"
                    f" smallest failing case: {case}\n  {type(error).__name__}: {error}\n"
                    f"  replay: CHB_PROP_SEED={seed} python3 -m pytest -k {test.__name__}"
                ) from error
        # Not functools.wraps: pytest would read the test's parameters as fixtures.
        run.__name__, run.__doc__, run.__module__ = test.__name__, test.__doc__, test.__module__
        return run
    return decorate


def find_failure(test: Callable[..., None], gens: dict[str, Gen], runs: int,
                 seed: int) -> tuple[dict, Exception, int] | None:
    """The smallest failing case found, its error and its number; None if all passed."""
    rng = random.Random(seed)
    for number, case in enumerate(_cases(gens, rng, runs), start=1):
        error = _fails(test, case)
        if error is not None:
            case, error = _shrink(test, gens, case, error)
            return case, error, number
    return None


def _cases(gens: dict[str, Gen], rng: random.Random, runs: int) -> Iterator[dict]:
    longest_edges = max((len(g.edges) for g in gens.values()), default=0)
    for i in range(longest_edges):  # every generator's edges, in step
        yield {name: g.edges[i % len(g.edges)] if g.edges else g.draw(rng) for name, g in gens.items()}
    for _ in range(max(0, runs - longest_edges)):
        yield {name: g.draw(rng) for name, g in gens.items()}


def _fails(test: Callable[..., None], case: dict) -> Exception | None:
    try:
        test(**case)
    except Exception as error:  # noqa: BLE001 - AssertionError and any crash count
        return error
    return None


def _shrink(test, gens, case, error, max_steps: int = 500) -> tuple[dict, Exception]:
    steps, improved = 0, True
    while improved and steps < max_steps:
        improved = False
        for name, gen in gens.items():
            for simpler in gen.shrink(case[name]):
                steps += 1
                candidate = case | {name: simpler}
                found = _fails(test, candidate)
                if found is not None:
                    case, error, improved = candidate, found, True
                    break
            if improved:
                break
    return case, error
