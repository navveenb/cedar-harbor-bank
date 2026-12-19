"""Part 28 on screen: mutation testing of the money logic. Do the tests notice a bug?

    CHB_TEST_DATABASE_URL=... python3 -m scripts.mutation_test          # about a minute
    python3 -m scripts.mutation_test --quick                              # interest only, no database

Tests that pass prove little on their own: tests written by the same AI
agent as the code can pass because they check nothing. A mutation test
plants one small bug at a time (a "mutant") in a copy of the code and runs
the tests. If a test fails, the mutant is KILLED: the tests guard that line.
If every test still passes, the mutant SURVIVED: either a test is missing,
or the change makes no difference (an "equivalent mutant"), which a person
must argue.

The bugs are the ones money code gets: a comparison off by one (< for <=),
a sign flipped, integer division turned into float division, a constant
nudged. Only the functions below are mutated, in a copy of the repository
under /tmp (deleted at the end); your files are never changed. Tools for real
projects: mutmut or cosmic-ray.
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from scripts.quality.complexity import ROOT

TARGETS = {
    "app/interest.py": (["daily_interest"], ["tests/test_interest.py"]),
    "app/ledger.py": (["deposit", "transfer", "post_interest", "balance", "_require_balanced",
                       "_require_available_funds"],
                      ["tests/test_ledger.py", "tests/test_interest.py",
                       "tests/acceptance/test_invariants.py", "tests/acceptance/test_send_money.py"]),
}
QUICK_TESTS = {"tests/test_interest.py": "not test_job_"}  # the property tests only
SWAPS = {ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt,
         ast.Eq: ast.NotEq, ast.NotEq: ast.Eq, ast.Add: ast.Sub, ast.Sub: ast.Add,
         ast.FloorDiv: ast.Div, ast.Mod: ast.FloorDiv, ast.Mult: ast.FloorDiv}
SYMBOL = {ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=", ast.Eq: "==", ast.NotEq: "!=",
          ast.Add: "+", ast.Sub: "-", ast.FloorDiv: "//", ast.Div: "/", ast.Mod: "%", ast.Mult: "*"}


@dataclass(frozen=True)
class Mutant:
    path: str
    function: str
    line: int
    index: int        # position of the node in ast.walk order of the whole file
    change: str


def sites(path: str, functions: list[str]) -> list[Mutant]:
    tree = ast.parse((ROOT / path).read_text())
    wanted = {id(n): n.name for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name in functions}
    inside: dict[int, str] = {}
    for node in ast.walk(tree):
        if id(node) in wanted:
            for child in ast.walk(node):
                inside[id(child)] = wanted[id(node)]
    mutants = []
    for index, node in enumerate(ast.walk(tree)):
        function = inside.get(id(node))
        if function is None:
            continue
        for change in _changes(node):
            mutants.append(Mutant(path, function, getattr(node, "lineno", 0), index, change))
    return mutants


def _changes(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Compare) and type(node.ops[0]) in SWAPS:
        return [f"{SYMBOL[type(node.ops[0])]} -> {SYMBOL[SWAPS[type(node.ops[0])]]}"]
    if isinstance(node, ast.BinOp) and type(node.op) in SWAPS:
        return [f"{SYMBOL[type(node.op)]} -> {SYMBOL[SWAPS[type(node.op)]]}"]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.Not)):
        return ["drop the minus sign" if isinstance(node.op, ast.USub) else "drop the not"]
    if isinstance(node, ast.Constant) and type(node.value) is int and node.value not in (0, 1):
        return [f"{node.value} -> {node.value + 1}"]
    return []


def mutated_source(mutant: Mutant) -> str:
    tree = ast.parse((ROOT / mutant.path).read_text())
    for index, node in enumerate(ast.walk(tree)):
        if index != mutant.index:
            continue
        if isinstance(node, ast.Compare):
            node.ops[0] = SWAPS[type(node.ops[0])]()
        elif isinstance(node, ast.BinOp):
            node.op = SWAPS[type(node.op)]()
        elif isinstance(node, ast.UnaryOp):
            node.op = ast.UAdd()  # +x: the minus or the "not" is gone, the value kept
        elif isinstance(node, ast.Constant):
            node.value += 1
        break
    return ast.unparse(tree)


def run_tests(workdir: Path, tests: list[str], quick: bool) -> tuple[bool, str]:
    command = [sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider", *tests]
    if quick:
        command += ["-k", QUICK_TESTS[tests[0]]]
    done = subprocess.run(command, cwd=workdir, capture_output=True, text=True, timeout=600,
                          env=os.environ | {"PYTHONDONTWRITEBYTECODE": "1"})
    failed = re.search(r"^FAILED (\S+?)(?: - |$)", done.stdout, re.M)
    if done.returncode != 0 and failed is None:
        raise RuntimeError(f"the tests could not run:\n{done.stdout[-800:]}{done.stderr[-400:]}")
    return failed is not None, (failed.group(1).split("::")[-1] if failed else "")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--quick", action="store_true", help="interest only; no database needed")
    args = parser.parse_args()
    targets = {"app/interest.py": TARGETS["app/interest.py"]} if args.quick else TARGETS
    workdir = Path(tempfile.mkdtemp(prefix="chb-mutants-"))
    try:
        shutil.copytree(ROOT, workdir, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache"))
        killed, survivors, total = 0, [], 0
        print(f"{'#':>3}  {'where':<44}{'change':<24}result")
        for path, (functions, tests) in targets.items():
            original = (ROOT / path).read_text()
            for mutant in sites(path, functions):
                total += 1
                (workdir / path).write_text(mutated_source(mutant))
                caught, by = run_tests(workdir, tests, args.quick)
                (workdir / path).write_text(original)
                where = f"{path}:{mutant.line} {mutant.function}"
                result = f"killed by {by}" if caught else "SURVIVED"
                print(f"{total:>3}  {where:<44}{mutant.change:<24}{result}", flush=True)
                killed += caught
                if not caught:
                    survivors.append(f"{where}: {mutant.change}")
        print(f"\nmutation score: {killed} of {total} mutants killed ({killed / max(total, 1):.0%})")
        for survivor in survivors:
            print(f"  survived: {survivor}  -> add a test, or a person argues it changes nothing")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    main()
