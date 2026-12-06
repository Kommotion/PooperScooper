"""Mechanical guardrails from AGENTS.md: tracked secrets, tree.sync scope, and mention defaults."""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN_TRACKED_PATHS = frozenset(
    {
        "config.json",
        "palworld_config.json",
        "cogs/utils/palworld_utils/palworld.json",
        "lavalink/application.yml",
        "data/turkey_hunt_avatar_backup.png",
    }
)

ALLOWED_TREE_SYNC_FILE = "cogs/general.py"
ALLOWED_TREE_SYNC_FUNCS = frozenset({"sync_commands", "clear_commands"})
EXPECTED_ALLOWED_TREE_SYNC_CALLS = 7


def _is_tree_sync_call(node: ast.Call) -> bool:
    return (
        isinstance(node.func, ast.Attribute)
        and node.func.attr == "sync"
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "tree"
    )


class _TreeSyncVisitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self._func_stack: list[str] = []
        self.calls: list[tuple[str | None, int]] = []

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        self.visit(node.args)
        if node.returns is not None:
            self.visit(node.returns)
        self._func_stack.append(node.name)
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self._func_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_Call(self, node: ast.Call) -> None:
        if _is_tree_sync_call(node):
            enclosing = self._func_stack[-1] if self._func_stack else None
            self.calls.append((enclosing, node.lineno))
        self.generic_visit(node)


def _is_super_init_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    if not isinstance(node.func, ast.Attribute) or node.func.attr != "__init__":
        return False
    receiver = node.func.value
    if isinstance(receiver, ast.Call) and isinstance(receiver.func, ast.Name) and receiver.func.id == "super":
        return True
    if isinstance(receiver, ast.Attribute) and receiver.attr == "AutoShardedBot":
        return True
    if isinstance(receiver, ast.Name) and receiver.id == "AutoShardedBot":
        return True
    return False


def _is_autosharded_bot_base(node: ast.expr) -> bool:
    return (
        (isinstance(node, ast.Attribute) and node.attr == "AutoShardedBot")
        or (isinstance(node, ast.Name) and node.id == "AutoShardedBot")
    )


def _is_discord_allowed_mentions_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and (
            (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "AllowedMentions"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "discord"
            )
            or (isinstance(node.func, ast.Name) and node.func.id == "AllowedMentions")
        )
    )


def _is_allowed_mentions_all_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "all"
        and (
            (isinstance(node.func.value, ast.Attribute) and node.func.value.attr == "AllowedMentions")
            or (isinstance(node.func.value, ast.Name) and node.func.value.id == "AllowedMentions")
        )
    )


def _non_test_py_files() -> list[str]:
    tracked_py = _git_ls_files("--", "*.py")
    untracked_py = _git_ls_files("--others", "--exclude-standard", "--", "*.py")
    return [
        rel_posix
        for rel_posix in sorted(tracked_py | untracked_py)
        if "tests" not in rel_posix.split("/")[:-1]
    ]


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


def test_forbidden_secret_and_avatar_backup_paths_are_not_tracked():
    tracked = _git_ls_files()
    forbidden = sorted(tracked & FORBIDDEN_TRACKED_PATHS)
    assert not forbidden, f"Forbidden paths are tracked in git: {', '.join(forbidden)}"


def test_tree_sync_only_allowed_in_owner_sync_and_clear_commands():
    tracked_py = _git_ls_files("--", "*.py")
    untracked_py = _git_ls_files("--others", "--exclude-standard", "--", "*.py")
    py_files = sorted(tracked_py | untracked_py)

    allowed_calls: list[tuple[str, str, int]] = []
    violations: list[str] = []

    for rel_posix in py_files:
        if "tests" in rel_posix.split("/")[:-1]:
            continue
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

        visitor = _TreeSyncVisitor()
        visitor.visit(tree)
        for enclosing_func, lineno in visitor.calls:
            if rel_posix == ALLOWED_TREE_SYNC_FILE and enclosing_func in ALLOWED_TREE_SYNC_FUNCS:
                allowed_calls.append((rel_posix, enclosing_func, lineno))
            else:
                func_label = enclosing_func or "<module>"
                violations.append(f"{rel_posix}:{lineno} in {func_label}")

    assert not violations, (
        "Unexpected tree.sync calls outside cogs/general.py "
        "(sync_commands / clear_commands):\n" + "\n".join(violations)
    )
    assert len(allowed_calls) == EXPECTED_ALLOWED_TREE_SYNC_CALLS, (
        f"Expected {EXPECTED_ALLOWED_TREE_SYNC_CALLS} allowed tree.sync calls in "
        f"{ALLOWED_TREE_SYNC_FILE}, found {len(allowed_calls)}"
    )
    assert {func for _, func, _ in allowed_calls} == ALLOWED_TREE_SYNC_FUNCS


def test_bot_default_allowed_mentions_disable_role_and_everyone():
    source = (ROOT / "PooperScooper.py").read_text(encoding="utf-8")
    tree = ast.parse(source, filename="PooperScooper.py")

    bot_cls = next(
        (
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "PooperScooper"
        ),
        None,
    )
    assert bot_cls is not None, "PooperScooper class not found in PooperScooper.py"
    assert any(_is_autosharded_bot_base(base) for base in bot_cls.bases), (
        "PooperScooper must subclass AutoShardedBot"
    )

    init_fn = next(
        (
            node
            for node in bot_cls.body
            if isinstance(node, ast.FunctionDef) and node.name == "__init__"
        ),
        None,
    )
    assert init_fn is not None, "PooperScooper.__init__ not found"

    assigned: dict[str, ast.expr] = {}
    super_init_call: ast.Call | None = None
    allowed_mentions_expr: ast.expr | None = None

    for stmt in init_fn.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            assigned[stmt.targets[0].id] = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            assigned[stmt.target.id] = stmt.value
        elif isinstance(stmt, ast.Expr) and _is_super_init_call(stmt.value):
            assert isinstance(stmt.value, ast.Call)
            super_init_call = stmt.value
            kw = next((item for item in super_init_call.keywords if item.arg == "allowed_mentions"), None)
            if kw is not None:
                allowed_mentions_expr = assigned.get(kw.value.id) if isinstance(kw.value, ast.Name) else kw.value
            break

    assert super_init_call is not None, "PooperScooper.__init__ must call super().__init__(...)"
    assert allowed_mentions_expr is not None, (
        "PooperScooper.__init__ must pass allowed_mentions to super().__init__(...)"
    )
    assert _is_discord_allowed_mentions_call(allowed_mentions_expr), (
        "allowed_mentions passed to super().__init__ must come from discord.AllowedMentions(...)"
    )
    assert isinstance(allowed_mentions_expr, ast.Call)
    assert not allowed_mentions_expr.args, "discord.AllowedMentions should use explicit keyword arguments"
    assert all(kw.arg is not None for kw in allowed_mentions_expr.keywords), (
        "discord.AllowedMentions should not rely on **kwargs unpacking"
    )

    kwargs = {kw.arg: kw.value for kw in allowed_mentions_expr.keywords}
    expected = {"roles": False, "everyone": False, "users": True}
    for key, expected_value in expected.items():
        assert key in kwargs, f"discord.AllowedMentions missing {key}={expected_value!r}"
        value_node = kwargs[key]
        assert isinstance(value_node, ast.Constant) and value_node.value is expected_value, (
            f"discord.AllowedMentions must set {key}={expected_value!r}"
        )


def test_allowed_mentions_calls_explicitly_disable_everyone_and_unscoped_roles():
    """Every discord.AllowedMentions(...) call must explicitly disable @everyone and unscoped @roles.

    discord.py defaults AllowedMentions(everyone=True, roles=True, users=True), so
    passing e.g. discord.AllowedMentions(users=True) silently overrides the bot's
    default and re-enables @everyone and role pings.
    """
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
            if _is_allowed_mentions_all_call(node):
                violations.append(
                    f"{rel_posix}:{node.lineno}: AllowedMentions.all() enables @everyone and @roles"
                )
                continue
            if not _is_discord_allowed_mentions_call(node):
                continue
            assert isinstance(node, ast.Call)
            if node.args or any(kw.arg is None for kw in node.keywords):
                violations.append(
                    f"{rel_posix}:{node.lineno}: use explicit keyword arguments "
                    f"(everyone=False, roles=False or scoped list)"
                )
                continue

            kwargs = {kw.arg: kw.value for kw in node.keywords}
            everyone_node = kwargs.get("everyone")
            if not (isinstance(everyone_node, ast.Constant) and everyone_node.value is False):
                violations.append(
                    f"{rel_posix}:{node.lineno}: missing explicit everyone=False "
                    f"(discord.AllowedMentions defaults everyone=True)"
                )
            roles_node = kwargs.get("roles")
            if roles_node is None or (isinstance(roles_node, ast.Constant) and roles_node.value is True):
                violations.append(
                    f"{rel_posix}:{node.lineno}: missing explicit roles=False or scoped role list "
                    f"(discord.AllowedMentions defaults roles=True)"
                )

    assert not violations, (
        "Unsafe discord.AllowedMentions call(s) found. In discord.py, omitted `everyone` and `roles` "
        "default to True and override PooperScooper's bot-wide default. Use "
        "`discord.AllowedMentions.none()` or pass explicit `everyone=False, roles=False` "
        "(or a scoped `roles=[role]` list):\n"
        + "\n".join(violations)
    )
