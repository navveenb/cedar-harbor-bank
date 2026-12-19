"""Complexity gate: cyclomatic complexity per function, with the standard library's ast.

    python3 -m scripts.quality.complexity            # report, exit 1 over the limit
    python3 -m scripts.quality.complexity --top 10   # the most complex functions

Cyclomatic complexity counts the independent paths through a function: 1,
plus one for every if, loop, except, conditional expression, comprehension
filter, extra boolean operand and match case. A function above the limit is
hard to test completely and hard to review, which matters more when an AI
agent wrote it and a person must review it (Part 9: "rejects big modules").
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_FOLDERS = ("app", "services", "telemetry")
LIMIT = 12  # per function; set by people in budgets.json, read by scripts/gates.py

_BRANCHES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.IfExp,
             ast.Assert, ast.match_case)


@dataclass(frozen=True)
class FunctionComplexity:
    path: str
    line: int
    name: str
    complexity: int

    def __str__(self) -> str:
        return f"{self.path}:{self.line} {self.name} {self.complexity}"


def complexity_of(function: ast.AST) -> int:
    score = 1
    for node in _walk_own(function):
        if isinstance(node, _BRANCHES):
            score += 1
        elif isinstance(node, ast.BoolOp):
            score += len(node.values) - 1
        elif isinstance(node, ast.comprehension):
            score += 1 + len(node.ifs)
    return score


def _walk_own(function: ast.AST):
    """Every node of the function, but not of the functions and classes nested in it."""
    stack = list(ast.iter_child_nodes(function))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        yield node
        stack.extend(ast.iter_child_nodes(node))


def measure(paths: list[Path], root: Path = ROOT) -> list[FunctionComplexity]:
    results = []
    for path in paths:
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                results.append(FunctionComplexity(_relative(path, root), node.lineno, node.name,
                                                  complexity_of(node)))
    return sorted(results, key=lambda f: -f.complexity)


def python_files(folders=DEFAULT_FOLDERS, root: Path = ROOT) -> list[Path]:
    return sorted(p for folder in folders for p in (root / folder).rglob("*.py"))


def over_limit(results: list[FunctionComplexity], limit: int = LIMIT) -> list[FunctionComplexity]:
    return [f for f in results if f.complexity > limit]


def _relative(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--limit", type=int, default=LIMIT)
    parser.add_argument("--top", type=int, default=5)
    parser.add_argument("folders", nargs="*", default=list(DEFAULT_FOLDERS))
    args = parser.parse_args()
    results = measure(python_files(args.folders))
    for item in results[:args.top]:
        print(f"  {item}")
    bad = over_limit(results, args.limit)
    print(f"{len(results)} functions, highest {results[0].complexity if results else 0},"
          f" limit {args.limit}: {len(bad)} over")
    raise SystemExit(1 if bad else 0)


if __name__ == "__main__":
    main()
