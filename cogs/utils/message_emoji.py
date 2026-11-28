"""Parse Discord custom emojis from message text without retaining content."""

from __future__ import annotations

import re

_TOKEN_RE = re.compile(
    r"```[\s\S]*?```"
    r"|``[^\n]*?``"
    r"|`[^`\n]*?`"
    r"|<(?P<animated>a)?:(?P<name>[A-Za-z0-9_]{2,32}):(?P<id>[0-9]{17,20})>"
)


def parse_custom_emojis(content: str | None) -> list[tuple[str, str, bool]]:
    """Return ``(emoji_id, name, animated)`` for each custom emoji outside code spans."""
    if not content or not isinstance(content, str):
        return []
    if "<" not in content or ":" not in content:
        return []
    found: list[tuple[str, str, bool]] = []
    for match in _TOKEN_RE.finditer(content):
        emoji_id = match.group("id")
        if emoji_id is None:
            continue
        found.append((emoji_id, match.group("name"), match.group("animated") == "a"))
    return found
