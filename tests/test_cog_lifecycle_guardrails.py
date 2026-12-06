"""Guardrails ensuring every @tasks.loop on a Cog is cancelled in cog_unload."""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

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


def _non_test_py_files() -> list[str]:
    tracked_py = _git_ls_files("--", "*.py")
    untracked_py = _git_ls_files("--others", "--exclude-standard", "--", "*.py")
    return [
        rel_posix
        for rel_posix in sorted(tracked_py | untracked_py)
        if "tests" not in rel_posix.split("/")[:-1]
    ]


def _is_tasks_loop_decorator(decorator: ast.expr) -> bool:
    func = decorator.func if isinstance(decorator, ast.Call) else decorator
    if isinstance(func, ast.Attribute) and func.attr == "loop":
        return True
    if isinstance(func, ast.Name) and func.id == "loop":
        return True
    return False


def _cancelled_self_attrs(unload_fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Return attribute names on `self` cancelled or stopped inside `cog_unload`."""
    aliases: dict[str, str] = {}
    cancelled: set[str] = set()

    for node in ast.walk(unload_fn):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target = node.targets[0].id
            value = node.value
            if (
                isinstance(value, ast.Attribute)
                and isinstance(value.value, ast.Name)
                and value.value.id == "self"
            ):
                aliases[target] = value.attr
            elif (
                isinstance(value, ast.Call)
                and isinstance(value.func, ast.Name)
                and value.func.id == "getattr"
                and len(value.args) >= 2
                and isinstance(value.args[0], ast.Name)
                and value.args[0].id == "self"
                and isinstance(value.args[1], ast.Constant)
                and isinstance(value.args[1].value, str)
            ):
                aliases[target] = value.args[1].value

    for node in ast.walk(unload_fn):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr not in {"cancel", "stop"}:
            continue
        receiver = node.func.value
        if (
            isinstance(receiver, ast.Attribute)
            and isinstance(receiver.value, ast.Name)
            and receiver.value.id == "self"
        ):
            cancelled.add(receiver.attr)
        elif isinstance(receiver, ast.Name) and receiver.id in aliases:
            cancelled.add(aliases[receiver.id])

    return cancelled


def test_every_cog_tasks_loop_is_cancelled_in_cog_unload():
    """Every class with @tasks.loop methods must cancel each loop in cog_unload."""
    violations: list[str] = []

    for rel_posix in _non_test_py_files():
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

        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            loops: list[tuple[str, int]] = []
            unload_fn: ast.FunctionDef | ast.AsyncFunctionDef | None = None
            for item in node.body:
                if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if any(_is_tasks_loop_decorator(dec) for dec in item.decorator_list):
                    loops.append((item.name, item.lineno))
                if item.name == "cog_unload":
                    unload_fn = item
            if not loops:
                continue
            if unload_fn is None:
                for loop_name, lineno in loops:
                    violations.append(
                        f"{rel_posix}:{lineno} {node.name}.{loop_name} has no cog_unload() "
                        f"to cancel self.{loop_name}.cancel()"
                    )
                continue
            cancelled = _cancelled_self_attrs(unload_fn)
            for loop_name, lineno in loops:
                if loop_name not in cancelled:
                    violations.append(
                        f"{rel_posix}:{lineno} {node.name}.{loop_name} is not cancelled in "
                        f"{node.name}.cog_unload(); call self.{loop_name}.cancel()"
                    )

    assert not violations, (
        "Background @tasks.loop task(s) are not cancelled on cog unload, which leaks duplicate "
        "loops when a cog is reloaded via !reload_cog. Cancel every loop in cog_unload():\n"
        + "\n".join(violations)
    )


def test_gametime_cog_unload_cancels_update_loop():
    from cogs.gametime import Gametime

    cog = Gametime.__new__(Gametime)
    loop_mock = MagicMock()
    cog.update_gametime = loop_mock
    cog.cog_unload()
    loop_mock.cancel.assert_called_once()


def test_palworld_cog_unload_cancels_watcher_loop(monkeypatch):
    import sys

    if "psutil" not in sys.modules:
        monkeypatch.setitem(sys.modules, "psutil", MagicMock())

    from cogs.palworld import PalWorld

    cog = PalWorld.__new__(PalWorld)
    loop_mock = MagicMock()
    cog.palworld_server_watcher_loop = loop_mock
    cog.cog_unload()
    loop_mock.cancel.assert_called_once()
