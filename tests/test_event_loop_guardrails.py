"""Guardrails preventing blocking synchronous I/O directly on the asyncio event loop."""

from __future__ import annotations

import ast
import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]

BLOCKING_CALL_NAMES: frozenset[str] = frozenset(
    {
        "requests.get",
        "requests.post",
        "requests.put",
        "requests.delete",
        "requests.patch",
        "requests.head",
        "requests.options",
        "requests.request",
        "urllib.request.urlopen",
        "time.sleep",
        "subprocess.run",
        "subprocess.call",
        "subprocess.check_call",
        "subprocess.check_output",
        "comfy_client.is_comfy_running",
        "comfy_client.free_memory",
        "comfy_client.ensure_comfy_running",
        "comfy_client.get_comfy_status",
        "comfy_client.wait_until_ready",
        "comfy_client.post_prompt",
        "comfy_client.wait_for_result",
        "comfy_client.get_image_bytes",
        "comfy_client.upload_image",
        "comfy_client.delete_media_file",
        "comfy_client.delete_media_files",
        "get_comfy_status",
        "self._read_comfy_status",
    }
)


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


def _non_test_runtime_py_files() -> list[str]:
    tracked_py = _git_ls_files("--", "*.py")
    untracked_py = _git_ls_files("--others", "--exclude-standard", "--", "*.py")
    return [
        rel_posix
        for rel_posix in sorted(tracked_py | untracked_py)
        if rel_posix == "PooperScooper.py" or rel_posix.startswith("cogs/")
    ]


class _BlockingCallVisitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self._scopes: list[tuple[str, str]] = []
        self.findings: list[tuple[int, str, str]] = []

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._scopes.append(("async", node.name))
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self._scopes.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._scopes.append(("sync", node.name))
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self._scopes.pop()

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._scopes.append(("sync", "<lambda>"))
        try:
            self.visit(node.body)
        finally:
            self._scopes.pop()

    def visit_Call(self, node: ast.Call) -> None:
        if self._scopes and self._scopes[-1][0] == "async":
            call_name = ast.unparse(node.func)
            if call_name in BLOCKING_CALL_NAMES:
                self.findings.append((node.lineno, self._scopes[-1][1], call_name))
        self.generic_visit(node)


def test_no_blocking_io_calls_inside_async_functions():
    """Blocking HTTP, sleep, and subprocess calls must run off the Discord event loop."""
    violations: list[str] = []

    for rel_posix in _non_test_runtime_py_files():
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

        visitor = _BlockingCallVisitor()
        visitor.visit(tree)
        for lineno, func_name, call_name in visitor.findings:
            fix = (
                "await asyncio.sleep(...)"
                if call_name == "time.sleep"
                else f"await asyncio.to_thread({call_name}, ...)"
            )
            violations.append(
                f"{rel_posix}:{lineno} in async def {func_name}: {call_name}() -> use {fix}"
            )

    assert not violations, (
        "Blocking synchronous I/O call(s) found directly inside `async def` functions. "
        "Running blocking network/subprocess/sleep calls on the event loop stalls Discord "
        "heartbeats and slash-command acknowledgments:\n"
        + "\n".join(violations)
    )


def test_general_image_facts_offloads_comfy_status_via_to_thread(monkeypatch):
    from cogs.general import General

    to_thread_calls: list[object] = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, /, *args, **kwargs):
        to_thread_calls.append(func)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr("cogs.general.asyncio.to_thread", spy_to_thread)

    fake_bot = SimpleNamespace(get_cog=lambda _name: None)
    cog = General(fake_bot)
    monkeypatch.setattr(cog, "_read_comfy_status", lambda: {"running": True, "source": "external"})

    facts = asyncio.run(cog._image_facts(details=True))
    assert facts["running"] is True
    assert cog._read_comfy_status in to_thread_calls


def test_comfy_health_watcher_offloads_is_comfy_running_via_to_thread(monkeypatch):
    import cogs.imagediffusion as imagediffusion

    to_thread_calls: list[object] = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, /, *args, **kwargs):
        to_thread_calls.append(func)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(imagediffusion.asyncio, "to_thread", spy_to_thread)
    monkeypatch.setattr(imagediffusion.comfy_client, "is_comfy_running", lambda: True)

    cog = imagediffusion.ImageDiffusion.__new__(imagediffusion.ImageDiffusion)
    cog._generation_in_progress = False
    cog.comfy_startup_error = "stale error"

    asyncio.run(imagediffusion.ImageDiffusion.comfy_health_watcher.coro(cog))
    assert cog.comfy_startup_error is None
    assert imagediffusion.comfy_client.is_comfy_running in to_thread_calls
