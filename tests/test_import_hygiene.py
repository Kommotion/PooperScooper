"""AST import-hygiene guardrails: disallow wildcard (star) imports."""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_EXCLUDED_DIR_PREFIXES = (".venv", "venv", ".git")


def _is_excluded(rel_posix: str) -> bool:
    parts = rel_posix.split("/")[:-1]
    return any(
        part == prefix or part.startswith(".venv")
        for part in parts
        for prefix in _EXCLUDED_DIR_PREFIXES
    )


def _tracked_python_files() -> list[str]:
    try:
        result = subprocess.run(
            ["git", "ls-files", "-z", "--", "*.py"],
            cwd=ROOT,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        result = None

    if result is not None and result.returncode == 0:
        files = [
            entry.replace("\\", "/")
            for entry in result.stdout.decode("utf-8", errors="replace").split("\0")
            if entry
        ]
    else:
        files = [
            path.relative_to(ROOT).as_posix()
            for path in ROOT.rglob("*.py")
            if path.is_file()
        ]

    return sorted(f for f in files if not _is_excluded(f) and (ROOT / f).is_file())


def test_no_star_imports():
    violations: list[str] = []
    for rel_posix in _tracked_python_files():
        source = (ROOT / rel_posix).read_text(encoding="utf-8-sig")
        tree = ast.parse(source, filename=rel_posix)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and any(
                alias.name == "*" for alias in node.names
            ):
                dots = "." * node.level
                mod = f"{dots}{node.module or ''}"
                violations.append(
                    f"{rel_posix}:{node.lineno}: `from {mod} import *` — import the names explicitly"
                )

    assert not violations, (
        "Wildcard star imports are disallowed; import the names explicitly:\n"
        + "\n".join(f"  - {item}" for item in violations)
    )
