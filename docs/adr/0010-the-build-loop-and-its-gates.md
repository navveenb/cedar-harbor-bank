# ADR 0010: How code gets built: the build loop and its review gates

Status: accepted · Checkpoint V8 · Course parts 9 (the decision) and 32 (the gates, built)

Course ADR-010. Part 9 made the decision; V8 builds the parts a repository can hold:
`AGENTS.md`, `.github/CODEOWNERS`, the protected `tests/acceptance/` folder, the gate
runner `scripts/gates.py` with its checkers in `scripts/quality/`, the budgets in
`budgets.json` and the evaluation thresholds in `evals/thresholds.json`. Numbers are
from the simulator on the course's build machine; compare runs, not values.

## 1. What problem are we solving?
AI coding agents can write far more code than people can review line by line, and the
bank must not lose money or trust because of it. An agent that writes both the code and
its tests can mark its own homework: the tests pass because they check nothing.

## 2. What constraints do we have?
- Correctness and security are must-pass: a high score elsewhere never makes up for them.
- The pass criteria (acceptance tests, evaluation sets, budgets) come from the spec and
  are owned by people, never by the code's author or an agent.
- The team is small: checks that a machine can run must run on every change, so people
  spend review time on what machines cannot judge.
- Examiners ask how changes are made and approved; every release keeps its evidence.
- No new packages in the course repo: the checkers use the standard library.

## 3. What alternatives exist?
| Option | What it gives | What goes wrong |
|---|---|---|
| People write everything by hand | Full understanding | Wastes a capable tool; slow |
| Agents write and merge whenever their tests pass | Speed | The agent writes its own pass criteria |
| Agents write in a sandbox; AI review; human review by a non-author; gates; small release (chosen) | Speed where it is safe, people where it matters | Review becomes the slowest step |

## 4. Why did we choose this approach?
The loop, with what V8 builds for each step:

| Step | In this repo |
|---|---|
| Spec with targets and acceptance tests | `tests/acceptance/` (Part 5's scenarios and invariants), `expected_results.json`, `budgets.json`, `evals/` |
| Agent works in a sandbox, never writes its pass criteria | `AGENTS.md` (sandbox branch, the never list); the acceptance manifest makes an edit there fail the tests gate |
| Human review by a non-author | `.github/CODEOWNERS` (illustrative teams); the code host enforces it |
| Gates | `python3 -m scripts.gates`: tests, invariant tests, duplication, complexity, secrets, migration safety, AI evaluations, performance smoke, cost and carbon |
| Small release | `scripts/canary.py`: one instance, 20% of traffic, promote or roll back |
| Evidence for audit | `--json-out` keeps the gate table; CI uploads it (`.github/workflows/gates.yml`, not run here) |

Design choices inside the gates:
- **Ratchets, not wishes.** Six functions written before the complexity gate existed are
  over its limit (12). They are listed in `budgets.json` with today's score and may only
  get simpler; any new function over the limit fails. Duplication starts at zero copied
  blocks of six statements and stays there.
- **The energy budget is relative** (Part 5): CPU per successful request within 10% of the
  previous checkpoint's measured baseline (V7: 4.3 ms on the build machine), or an ADR says
  why the increase is worth it.
- **AI evaluations are a gate** (spec section 15 lists them), so a model change is
  released like a code change.

## 5. What are we giving up?
Speed: human review is the slowest step, on purpose. A full gate run takes about two
minutes here, most of it the test suite. Some agent output is rejected because it works
but is too big, too clever, or not what the spec asked for. The simple checkers miss
things mature tools catch (near-miss clones, cross-file complexity, every secret format).

## 6. What would make us reconsider?
(Part 9's triggers, illustrative.) Median wait for human review over one business day;
change failure rate rising for two months; a defect class the gates keep missing (add a
gate or a business check, and say which in the postmortem).
