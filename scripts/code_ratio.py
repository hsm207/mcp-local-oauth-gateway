"""Compute AST-based test-to-production code ratios for local_mcp_gateway.

Usage:
    uv run python scripts/code_ratio.py
"""

from __future__ import annotations

import ast
import pathlib
from dataclasses import dataclass

ROOT = pathlib.Path(__file__).resolve().parent.parent
PROD_DIR = ROOT / "local_mcp_gateway"
TEST_DIR = ROOT / "tests"


@dataclass(frozen=True, slots=True)
class FileStats:
    path: str
    raw_lines: int
    sloc: int
    stmts: int
    ast_nodes: int
    defs: int
    classes: int


def _docstring_lines(tree: ast.AST) -> set[int]:
    lines: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.body:
            continue
        first = node.body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
            and first.end_lineno is not None
        ):
            lines.update(range(first.lineno, first.end_lineno + 1))
    return lines


def _is_docstring_expr(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def _measure_file(path: pathlib.Path) -> FileStats:
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    doc_lines = _docstring_lines(tree)
    raw_lines = source.splitlines()

    sloc = sum(
        1
        for line_no, line in enumerate(raw_lines, 1)
        if line.strip() and not line.strip().startswith("#") and line_no not in doc_lines
    )
    stmts = sum(1 for node in ast.walk(tree) if isinstance(node, ast.stmt) and not _is_docstring_expr(node))
    ast_nodes = sum(1 for _ in ast.walk(tree))
    defs = sum(1 for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))
    classes = sum(1 for node in ast.walk(tree) if isinstance(node, ast.ClassDef))

    return FileStats(
        path=path.relative_to(ROOT).as_posix(),
        raw_lines=len(raw_lines),
        sloc=sloc,
        stmts=stmts,
        ast_nodes=ast_nodes,
        defs=defs,
        classes=classes,
    )


def _measure_dir(directory: pathlib.Path) -> list[FileStats]:
    return [_measure_file(p) for p in sorted(directory.rglob("*.py"))]


def _sum_stats(rows: list[FileStats]) -> FileStats:
    return FileStats(
        path="TOTAL",
        raw_lines=sum(r.raw_lines for r in rows),
        sloc=sum(r.sloc for r in rows),
        stmts=sum(r.stmts for r in rows),
        ast_nodes=sum(r.ast_nodes for r in rows),
        defs=sum(r.defs for r in rows),
        classes=sum(r.classes for r in rows),
    )


def _print_table(title: str, rows: list[FileStats]) -> FileStats:
    print(f"=== {title} ===")
    for r in rows:
        print(
            f"  {r.path:48s} raw={r.raw_lines:4d} sloc={r.sloc:4d} "
            f"stmts={r.stmts:4d} ast_nodes={r.ast_nodes:5d} defs={r.defs:2d} cls={r.classes:2d}"
        )
    total = _sum_stats(rows)
    print(
        f"  {total.path:48s} raw={total.raw_lines:4d} sloc={total.sloc:4d} "
        f"stmts={total.stmts:4d} ast_nodes={total.ast_nodes:5d} defs={total.defs:2d} cls={total.classes:2d}"
    )
    return total


def main() -> None:
    prod_rows = _measure_dir(PROD_DIR)
    test_rows = _measure_dir(TEST_DIR)
    test_only_rows = [r for r in test_rows if "/fixtures/" not in r.path and not r.path.endswith("/conftest.py")]

    prod = _print_table("PROD (local_mcp_gateway)", prod_rows)
    all_tests = _print_table("TESTS (tests, incl fixtures & conftest)", test_rows)
    test_only = _print_table("TESTS ONLY (test_*.py)", test_only_rows)

    print("\n=== RATIOS (test / prod) ===")
    metrics = [
        ("raw lines", prod.raw_lines, all_tests.raw_lines, test_only.raw_lines),
        ("AST-cleaned SLOC (no blanks/comments/docstrings)", prod.sloc, all_tests.sloc, test_only.sloc),
        ("AST statements (excl docstrings)", prod.stmts, all_tests.stmts, test_only.stmts),
        ("AST nodes", prod.ast_nodes, all_tests.ast_nodes, test_only.ast_nodes),
    ]
    for label, p, a, t in metrics:
        print(f"  {label:50s}: all_tests/prod={a / p:.2f}x  |  test_files_only/prod={t / p:.2f}x")


if __name__ == "__main__":
    main()
