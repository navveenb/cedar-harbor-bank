"""Duplication gate: copied blocks of code, found with the standard library's ast.

    python3 -m scripts.quality.duplication          # report, exit 1 over the limit

Part 9: an AI coding agent "will happily write its own money handling" if
nothing tells it a shared one exists. Copies drift apart. This checker finds
runs of WINDOW consecutive statements that are the same after renaming every
variable and argument to "_" (so a copy with new names still counts), and
ignoring docstrings. Overlapping windows of one copy are merged and reported
once, as a pair of places.

It is deliberately simple: no near-miss clones, no cross-language checks.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
from dataclasses import dataclass
from pathlib import Path

from scripts.quality.complexity import DEFAULT_FOLDERS, ROOT, _relative, python_files

WINDOW = 6           # statements in a row that must match
MIN_NODES = 40       # ignore windows of trivial statements (imports, short assignments)
LIMIT = 0            # duplicated blocks allowed beyond the baseline in budgets.json


@dataclass(frozen=True)
class Clone:
    first: str   # "path:line"
    second: str
    statements: int

    def key(self) -> str:
        return f"{self.first.split(':')[0]} <> {self.second.split(':')[0]}"

    def __str__(self) -> str:
        return f"{self.first} and {self.second} ({self.statements} statements)"


class _Normalise(ast.NodeTransformer):
    """Rename variables and arguments; keep attribute names, calls and constants."""

    def visit_Name(self, node: ast.Name) -> ast.AST:
        return ast.copy_location(ast.Name(id="_", ctx=node.ctx), node)

    def visit_arg(self, node: ast.arg) -> ast.AST:
        node.arg, node.annotation = "_", None
        return node


def _fingerprint(statements: list[ast.stmt]) -> tuple[str, int]:
    module = ast.Module(body=[_Normalise().visit(_copy(s)) for s in statements], type_ignores=[])
    dumped = ast.dump(module, annotate_fields=False, include_attributes=False)
    nodes = sum(1 for _ in ast.walk(module))
    return hashlib.sha256(dumped.encode()).hexdigest(), nodes


def _copy(node: ast.AST) -> ast.AST:
    return ast.parse(ast.unparse(node)).body[0] if isinstance(node, ast.stmt) else node


def _statement_lists(tree: ast.AST):
    """Every list of statements in the file (function bodies, loop bodies, ...), docstrings out."""
    for node in ast.walk(tree):
        for field in ("body", "orelse", "finalbody"):
            body = getattr(node, field, None)
            if isinstance(body, list) and body and isinstance(body[0], ast.stmt):
                if (isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
                        and isinstance(body[0].value.value, str)):
                    body = body[1:]
                yield body


def find_clones(paths: list[Path], window: int = WINDOW, min_nodes: int = MIN_NODES,
                root: Path = ROOT) -> list[Clone]:
    seen: dict[str, tuple[str, int]] = {}
    clones: dict[tuple[str, str], Clone] = {}
    for path in paths:
        tree = ast.parse(path.read_text(), filename=str(path))
        for body in _statement_lists(tree):
            for start in range(0, len(body) - window + 1):
                chunk = body[start:start + window]
                digest, nodes = _fingerprint(chunk)
                if nodes < min_nodes:
                    continue
                here = (_relative(path, root), chunk[0].lineno)
                if digest not in seen:
                    seen[digest] = here
                    continue
                first = seen[digest]
                if first == here:
                    continue
                _merge(clones, first, here, window)
    return sorted(clones.values(), key=lambda c: (c.first, c.second))


def _merge(clones: dict, first: tuple[str, int], second: tuple[str, int], window: int) -> None:
    """Overlapping windows of the same copy become one clone with more statements."""
    for (a, b), clone in list(clones.items()):
        a_path, a_line = a.rsplit(":", 1)
        b_path, b_line = b.rsplit(":", 1)
        if (a_path, b_path) == (first[0], second[0]) and \
                0 < first[1] - int(a_line) <= clone.statements * 3 and \
                0 < second[1] - int(b_line) <= clone.statements * 3:
            clones[(a, b)] = Clone(a, b, clone.statements + 1)
            return
    key = (f"{first[0]}:{first[1]}", f"{second[0]}:{second[1]}")
    clones[key] = Clone(*key, window)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--window", type=int, default=WINDOW)
    parser.add_argument("folders", nargs="*", default=list(DEFAULT_FOLDERS))
    args = parser.parse_args()
    clones = find_clones(python_files(args.folders), args.window)
    for clone in clones:
        print(f"  {clone}")
    print(f"{len(clones)} duplicated block(s) of {args.window}+ statements"
          f" in {', '.join(args.folders)}")
    raise SystemExit(1 if len(clones) > LIMIT else 0)


if __name__ == "__main__":
    main()
