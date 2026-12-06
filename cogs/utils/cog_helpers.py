"""Shared JSON, role-lookup, and owner-check helpers for small file-backed cogs."""

from __future__ import annotations

import inspect
import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)
_missing_logged: set[str] = set()


@dataclass(frozen=True)
class JsonRead:
    data: dict
    status: str


def read_json(
    path: str | Path,
    default_factory: Callable[[], dict],
    *,
    logger: logging.Logger = log,
    label: str = "JSON",
    missing_logged: set[str] | None = None,
) -> JsonRead:
    """Load a JSON object. BOM is accepted. Missing and corrupt files do not raise."""
    target = Path(path)
    seen = _missing_logged if missing_logged is None else missing_logged
    if not target.is_file():
        key = str(target)
        if key not in seen:
            seen.add(key)
            logger.warning("%s file %s is missing; using defaults.", label, target)
        return JsonRead(default_factory(), "missing")
    try:
        parsed = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        logger.error("%s file %s is corrupt: %s", label, target, exc)
        return JsonRead(default_factory(), "corrupt")
    if not isinstance(parsed, dict):
        logger.error("%s file %s is corrupt: expected an object.", label, target)
        return JsonRead(default_factory(), "corrupt")
    return JsonRead(parsed, "ok")


def write_json(path: str | Path, data: dict) -> None:
    """Atomic UTF-8 write with no BOM. A temp file is replaced into place."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    if not payload.endswith("\n"):
        payload += "\n"
    tmp = target.with_name(f".{target.name}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _settings_role_id(settings: object) -> int | None:
    if not isinstance(settings, dict) or "role_id" not in settings:
        return None
    value = settings.get("role_id")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def find_role(guild: object, settings: object, *, role_name: str) -> object | None:
    """Role from settings.role_id, otherwise the first role matching role_name."""
    if guild is None:
        return None
    role_id = _settings_role_id(settings)
    if role_id is not None:
        getter = getattr(guild, "get_role", None)
        role = getter(role_id) if callable(getter) else None
        if role is not None:
            return role
    roles = getattr(guild, "roles", None) or []
    for role in roles:
        if getattr(role, "name", None) == role_name:
            return role
    return None


def _role_id(role: object) -> int | None:
    value = getattr(role, "id", None)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _member_has_role(member: object, role: object) -> bool:
    role_id = _role_id(role)
    for item in getattr(member, "roles", None) or []:
        if item is role or _role_id(item) == role_id:
            return True
    return False


async def user_is_owner(
    bot: object,
    user: object,
    *,
    logger: logging.Logger = log,
    label: str = "Bot",
) -> bool:
    if user is None:
        return False
    checker = getattr(bot, "is_owner", None)
    if not callable(checker):
        return False
    try:
        result = checker(user)
        if inspect.isawaitable(result):
            result = await result
        return bool(result)
    except Exception:
        logger.exception("%s owner check failed", label)
        return False
