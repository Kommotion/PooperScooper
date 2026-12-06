"""Guardrail and unit tests for shared JSON, role, and owner helpers."""

from __future__ import annotations

import ast
import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SHARED_MODULE = "cogs/utils/cog_helpers.py"
COG_FILES = ("cogs/malfoyd.py", "cogs/updates.py")
FORBIDDEN_LOCAL_DEFS = frozenset(
    {
        "read_json",
        "write_json",
        "find_role",
        "_member_has_role",
        "_settings_role_id",
        "_role_id",
    }
)
FORBIDDEN_LOCAL_CLASSES = frozenset({"JsonRead"})


def test_malfoyd_and_updates_do_not_redefine_shared_helpers():
    violations: list[str] = []
    for rel_posix in COG_FILES:
        source = (ROOT / rel_posix).read_text(encoding="utf-8-sig")
        tree = ast.parse(source, filename=rel_posix)
        for node in tree.body:
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name in FORBIDDEN_LOCAL_DEFS
            ):
                violations.append(
                    f"{rel_posix}:{node.lineno}: defines `def {node.name}` locally; "
                    f"import from {SHARED_MODULE} instead"
                )
            elif isinstance(node, ast.ClassDef) and node.name in FORBIDDEN_LOCAL_CLASSES:
                violations.append(
                    f"{rel_posix}:{node.lineno}: defines `class {node.name}` locally; "
                    f"import from {SHARED_MODULE} instead"
                )

    assert not violations, (
        f"Duplicated helpers found; share them via {SHARED_MODULE}:\n"
        + "\n".join(f"  - {item}" for item in violations)
    )


def test_shared_helpers_preserve_module_exports_and_cog_behavior(tmp_path, caplog):
    from cogs import malfoyd, updates
    from cogs.utils import cog_helpers

    assert malfoyd.JsonRead is cog_helpers.JsonRead
    assert updates.JsonRead is cog_helpers.JsonRead
    assert malfoyd.write_json is cog_helpers.write_json
    assert updates.write_json is cog_helpers.write_json
    assert malfoyd._settings_role_id is cog_helpers._settings_role_id
    assert updates._settings_role_id is cog_helpers._settings_role_id
    assert malfoyd._role_id is cog_helpers._role_id
    assert updates._role_id is cog_helpers._role_id
    assert malfoyd._member_has_role is cog_helpers._member_has_role
    assert updates._member_has_role is cog_helpers._member_has_role

    malfoyd_missing = tmp_path / "malfoyd_missing.json"
    updates_missing = tmp_path / "updates_missing.json"
    with caplog.at_level(logging.WARNING, logger="cogs.malfoyd"):
        m_res = malfoyd.read_json(malfoyd_missing, malfoyd.default_settings)
    assert m_res.status == "missing"
    assert "Malfoyd file" in caplog.text

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="cogs.updates"):
        u_res = updates.read_json(updates_missing, updates.default_settings)
    assert u_res.status == "missing"
    assert "Updates file" in caplog.text

    m_role = SimpleNamespace(id=10, name=malfoyd.ROLE_NAME)
    u_role = SimpleNamespace(id=20, name=updates.ROLE_NAME)
    guild = SimpleNamespace(roles=[m_role, u_role], get_role=lambda _rid: None)
    assert malfoyd.find_role(guild, {}) is m_role
    assert updates.find_role(guild, {}) is u_role

    async def _check_owner() -> tuple[bool, bool, bool]:
        async def _yes(_u):
            return True

        def _boom(_u):
            raise RuntimeError("boom")

        ok = await cog_helpers.user_is_owner(SimpleNamespace(is_owner=_yes), object())
        none_user = await cog_helpers.user_is_owner(SimpleNamespace(is_owner=_yes), None)
        err = await cog_helpers.user_is_owner(SimpleNamespace(is_owner=_boom), object())
        return ok, none_user, err

    assert asyncio.run(_check_owner()) == (True, False, False)
