"""Guardrails keeping GitHub Actions workflows aligned with pyproject.toml and Node 24 actions."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = ROOT / ".github" / "workflows"
PYPROJECT_PATH = ROOT / "pyproject.toml"

MIN_ACTION_MAJOR: dict[str, int] = {
    "actions/checkout": 7,
    "actions/setup-python": 7,
}

_REQUIRES_PYTHON_RE = re.compile(r">=\s*(\d+)\.(\d+)")
_VERSION_PAIR_RE = re.compile(r"^(\d+)\.(\d+)(?:\.\d+)?$")
_ACTION_REF_RE = re.compile(r"^([^@\s]+)@v(\d+)(?:\.\d+)*$")


def _min_python_version() -> tuple[int, int]:
    data = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
    spec = data.get("project", {}).get("requires-python", "")
    match = _REQUIRES_PYTHON_RE.search(str(spec))
    assert match is not None, f"Could not parse requires-python from {PYPROJECT_PATH}: {spec!r}"
    return (int(match.group(1)), int(match.group(2)))


def _workflow_files() -> list[Path]:
    assert WORKFLOWS_DIR.is_dir(), f"Missing workflows directory: {WORKFLOWS_DIR}"
    files = sorted(
        list(WORKFLOWS_DIR.glob("*.yml")) + list(WORKFLOWS_DIR.glob("*.yaml"))
    )
    assert files, f"No GitHub Actions workflow files found in {WORKFLOWS_DIR}"
    return files


def _extract_python_versions(job: dict[str, Any]) -> list[str]:
    versions: list[str] = []
    matrix = job.get("strategy", {}).get("matrix", {})
    if isinstance(matrix, dict):
        raw_matrix_py = matrix.get("python-version")
        if isinstance(raw_matrix_py, list):
            versions.extend(str(item) for item in raw_matrix_py)
        elif raw_matrix_py is not None:
            versions.append(str(raw_matrix_py))
    for step in job.get("steps", []) or []:
        if not isinstance(step, dict):
            continue
        with_cfg = step.get("with", {})
        if not isinstance(with_cfg, dict):
            continue
        raw_py = with_cfg.get("python-version")
        if raw_py is None:
            continue
        text = str(raw_py).strip()
        if "${{" in text:
            continue
        versions.append(text)
    return versions


def test_ci_workflows_match_pyproject_minimum_python_version():
    """Every workflow python-version must satisfy pyproject.toml requires-python."""
    min_py = _min_python_version()
    violations: list[str] = []

    for workflow_path in _workflow_files():
        rel = workflow_path.relative_to(ROOT).as_posix()
        doc = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        assert isinstance(doc, dict), f"{rel} did not parse to a YAML mapping"
        jobs = doc.get("jobs") or {}
        for job_name, job in jobs.items():
            if not isinstance(job, dict):
                continue
            for version_str in _extract_python_versions(job):
                match = _VERSION_PAIR_RE.match(version_str.strip())
                if match is None:
                    violations.append(
                        f"{rel} (job {job_name}): unparseable python-version {version_str!r}"
                    )
                    continue
                parsed = (int(match.group(1)), int(match.group(2)))
                if parsed < min_py:
                    violations.append(
                        f"{rel} (job {job_name}): python-version {version_str!r} is older than "
                        f"pyproject.toml requires-python >= {min_py[0]}.{min_py[1]}"
                    )

    assert not violations, (
        "GitHub Actions workflow(s) target unsupported Python versions. Update python-version "
        f"to >= {min_py[0]}.{min_py[1]} (matching pyproject.toml) or remove stale workflows:\n"
        + "\n".join(violations)
    )


def test_ci_workflows_use_current_node24_actions():
    """Core GitHub Actions (checkout, setup-python) must stay on Node 24 majors (v7+)."""
    violations: list[str] = []

    for workflow_path in _workflow_files():
        rel = workflow_path.relative_to(ROOT).as_posix()
        doc = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        assert isinstance(doc, dict), f"{rel} did not parse to a YAML mapping"
        jobs = doc.get("jobs") or {}
        for job_name, job in jobs.items():
            if not isinstance(job, dict):
                continue
            for step in job.get("steps", []) or []:
                if not isinstance(step, dict):
                    continue
                uses = step.get("uses")
                if not isinstance(uses, str):
                    continue
                match = _ACTION_REF_RE.match(uses.strip())
                if match is None:
                    continue
                action_name, major = match.group(1), int(match.group(2))
                required_major = MIN_ACTION_MAJOR.get(action_name)
                if required_major is not None and major < required_major:
                    violations.append(
                        f"{rel} (job {job_name}): uses {uses!r}; bump to "
                        f"{action_name}@v{required_major} (Node 24)"
                    )

    assert not violations, (
        "GitHub Actions workflow(s) use outdated action versions that will fail or warn on "
        "deprecated Node runtimes:\n"
        + "\n".join(violations)
    )
