"""Guardrails catching bare `except:` clauses and unawaited calls to repo async functions."""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _git_ls_files(*args: str) -> set[str]:
    try:
        result = subprocess.run(
            ["git", "ls-files", "-z", *args],
            cwd=ROOT,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        pytest.skip(f"git unavailable: {exc}")

    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        pytest.skip(f"git ls-files could not run from repo root: {stderr or result.returncode}")

    return {
        entry.replace("\\", "/")
        for entry in result.stdout.decode("utf-8", errors="replace").split("\0")
        if entry
    }


def _runtime_py_files() -> list[str]:
    tracked_py = _git_ls_files("--", "*.py")
    untracked_py = _git_ls_files("--others", "--exclude-standard", "--", "*.py")
    return [
        rel_posix
        for rel_posix in sorted(tracked_py | untracked_py)
        if rel_posix == "PooperScooper.py" or rel_posix.startswith("cogs/")
    ]


def _module_name(rel_posix: str) -> str:
    without_ext = rel_posix[:-3] if rel_posix.endswith(".py") else rel_posix
    if without_ext.endswith("/__init__"):
        without_ext = without_ext[: -len("/__init__")]
    return without_ext.replace("/", ".")


def _parse_files(rel_paths: list[str]) -> list[tuple[str, ast.Module]]:
    parsed: list[tuple[str, ast.Module]] = []
    for rel_posix in rel_paths:
        path = ROOT / rel_posix
        if not path.is_file():
            continue
        try:
            source = path.read_text(encoding="utf-8").lstrip("\ufeff")
        except UnicodeDecodeError:
            continue
        try:
            tree = ast.parse(source, filename=rel_posix)
        except SyntaxError as exc:
            pytest.fail(f"SyntaxError while parsing {rel_posix}:{exc.lineno}: {exc.msg}")
        parsed.append((rel_posix, tree))
    return parsed


def test_no_bare_except_clauses():
    """Never use bare `except:` — it swallows asyncio.CancelledError and KeyboardInterrupt."""
    violations: list[str] = []

    for rel_posix, tree in _parse_files(_runtime_py_files()):
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and node.type is None:
                violations.append(
                    f"{rel_posix}:{node.lineno}: bare `except:` -> replace with `except Exception:`"
                )

    assert not violations, (
        "Bare `except:` clause(s) found. Bare except catches BaseException subclasses including "
        "asyncio.CancelledError and KeyboardInterrupt, breaking clean task cancellation:\n"
        + "\n".join(violations)
    )


def test_no_unawaited_repo_async_calls():
    """Calls to repo-defined `async def` functions/methods must not be dropped or tested for truthiness."""
    parsed_files = _parse_files(_runtime_py_files())

    module_async_funcs: dict[str, set[str]] = {}
    class_async_methods: dict[tuple[str, str], set[str]] = {}

    for rel_posix, tree in parsed_files:
        mod = _module_name(rel_posix)
        funcs: set[str] = set()
        for node in tree.body:
            if isinstance(node, ast.AsyncFunctionDef):
                funcs.add(node.name)
            elif isinstance(node, ast.ClassDef):
                methods = {
                    item.name
                    for item in node.body
                    if isinstance(item, ast.AsyncFunctionDef)
                }
                class_async_methods[(rel_posix, node.name)] = methods
        module_async_funcs[mod] = funcs

    # Parent AST node types where a raw coroutine object is definitely a bug:
    # discarded statement, boolean/conditional test, negation, or comparison.
    bad_parent_types = (
        ast.Expr,
        ast.If,
        ast.While,
        ast.IfExp,
        ast.BoolOp,
        ast.UnaryOp,
        ast.Compare,
        ast.Assert,
    )

    violations: list[str] = []

    for rel_posix, tree in parsed_files:
        mod = _module_name(rel_posix)
        local_async_names: set[str] = set(module_async_funcs.get(mod, set()))

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                target_funcs = module_async_funcs.get(node.module, set())
                for alias in node.names:
                    if alias.name in target_funcs:
                        local_async_names.add(alias.asname or alias.name)

        class _UnawaitedVisitor(ast.NodeVisitor):
            def __init__(self) -> None:
                self._parents: list[ast.AST] = []
                self._classes: list[str] = []

            def visit(self, node: ast.AST) -> None:
                self._parents.append(node)
                try:
                    super().visit(node)
                finally:
                    self._parents.pop()

            def visit_ClassDef(self, node: ast.ClassDef) -> None:
                self._classes.append(node.name)
                try:
                    self.generic_visit(node)
                finally:
                    self._classes.pop()

            def visit_Call(self, node: ast.Call) -> None:
                parent = self._parents[-2] if len(self._parents) >= 2 else None
                if isinstance(parent, bad_parent_types):
                    if isinstance(node.func, ast.Name) and node.func.id in local_async_names:
                        violations.append(
                            f"{rel_posix}:{node.lineno}: unawaited coroutine `{ast.unparse(node)}` "
                            f"-> add `await`"
                        )
                    elif (
                        isinstance(node.func, ast.Attribute)
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id == "self"
                        and self._classes
                        and node.func.attr in class_async_methods.get((rel_posix, self._classes[-1]), set())
                    ):
                        violations.append(
                            f"{rel_posix}:{node.lineno}: unawaited coroutine `{ast.unparse(node)}` "
                            f"-> add `await`"
                        )
                self.generic_visit(node)

        _UnawaitedVisitor().visit(tree)

    assert not violations, (
        "Unawaited call(s) to repo `async def` coroutine(s) found. An unawaited coroutine never "
        "executes and always evaluates truthy in `if`/`not` checks:\n"
        + "\n".join(violations)
    )
