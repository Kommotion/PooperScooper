"""Loader and prompt-context builder for private MTS member notes and server lore."""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from cogs.utils.constants import PROJECT_ROOT

log = logging.getLogger(__name__)

MENTION_CONTEXT_DIR = PROJECT_ROOT / "private" / "mention_context"
PROFILES_PATH = MENTION_CONTEXT_DIR / "profiles.json"
LORE_PATH = MENTION_CONTEXT_DIR / "lore.json"

MENTION_CONTEXT_MAX_CHARS = 1500
MAX_CONTEXT_PROFILES = 3
MAX_CONTEXT_LORE = 2
PROFILE_SUMMARY_MAX_CHARS = 420
LORE_TEXT_MAX_CHARS = 260
BLURB_MAX_CHARS = 320

_MIN_ALIAS_LENGTH = 3
_CONTEXT_HEADER = (
    "MTS background (private notes, use only as inspiration for roasts; "
    "never quote or recite them, never mention that you have notes):"
)
_UNSET = object()


@dataclass(frozen=True)
class ProfileEntry:
    """Validated member profile entry."""

    user_id: str
    label: str
    names: tuple[str, ...]
    patterns: tuple[re.Pattern[str], ...]
    summary: str
    avoid: tuple[str, ...]


@dataclass(frozen=True)
class LoreEntry:
    """Validated server lore entry."""

    keywords: tuple[str, ...]
    patterns: tuple[re.Pattern[str], ...]
    text: str


@dataclass(frozen=True)
class LoreData:
    """Validated server lore file contents."""

    blurb: str = ""
    entries: tuple[LoreEntry, ...] = ()


def _clean_whitespace(text: str) -> str:
    return " ".join(text.split())


def _truncate(text: str, limit: int) -> str:
    """Word-safe truncation adding '...' only when the text exceeds limit."""
    cleaned = _clean_whitespace(text) if isinstance(text, str) else ""
    if len(cleaned) <= limit:
        return cleaned
    if limit <= 0:
        return ""
    if limit <= 3:
        return cleaned[:limit]

    budget = limit - 3
    prefix = cleaned[:budget]
    if len(cleaned) > budget and cleaned[budget] != " ":
        space_idx = prefix.rfind(" ")
        if space_idx >= budget // 2:
            prefix = prefix[:space_idx]
    cut = prefix.rstrip(" ,;:-")
    if not cut:
        cut = cleaned[:budget].rstrip()
    return cut + "..."


def _compile_term_pattern(term: str) -> re.Pattern[str]:
    parts = term.split()
    body = r"\s+".join(re.escape(part) for part in parts)
    return re.compile(rf"(?<!\w){body}(?!\w)", re.IGNORECASE)


def _name_from_summary(summary: str) -> str:
    cleaned = _clean_whitespace(summary)
    if not cleaned:
        return "Member"
    for sep in ("(", ":"):
        idx = cleaned.find(sep)
        if 0 < idx <= 40:
            candidate = cleaned[:idx].strip(" -,:;")
            if candidate:
                return candidate
    first_word = cleaned.split(" ", 1)[0].strip(" -,:;()")
    return first_word or "Member"


def _normalize_user_id(value: object) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def _parse_profiles(raw: object) -> dict[str, ProfileEntry] | None:
    if not isinstance(raw, dict):
        return None

    parsed: dict[str, ProfileEntry] = {}
    for raw_uid, raw_entry in raw.items():
        if not isinstance(raw_uid, str):
            continue
        uid = raw_uid.strip()
        if not uid or not isinstance(raw_entry, dict):
            continue

        raw_summary = raw_entry.get("summary")
        if not isinstance(raw_summary, str):
            continue
        summary = _clean_whitespace(raw_summary)
        if not summary:
            continue

        raw_names = raw_entry.get("names", [])
        if raw_names is None:
            raw_names = []
        if not isinstance(raw_names, list):
            continue

        names: list[str] = []
        patterns: list[re.Pattern[str]] = []
        seen_names: set[str] = set()
        first_display: str | None = None
        has_non_string_name = False
        for item in raw_names:
            if not isinstance(item, str):
                has_non_string_name = True
                break
            stripped = _clean_whitespace(item)
            lowered = stripped.lower()
            if len(lowered) < _MIN_ALIAS_LENGTH:
                continue
            if lowered in seen_names:
                continue
            seen_names.add(lowered)
            if first_display is None:
                first_display = stripped
            names.append(lowered)
            patterns.append(_compile_term_pattern(lowered))
        if has_non_string_name:
            continue

        raw_avoid = raw_entry.get("avoid", [])
        if raw_avoid is None:
            raw_avoid = []
        if not isinstance(raw_avoid, list):
            continue

        avoid: list[str] = []
        seen_avoid: set[str] = set()
        has_non_string_avoid = False
        for item in raw_avoid:
            if not isinstance(item, str):
                has_non_string_avoid = True
                break
            topic = _clean_whitespace(item)
            if not topic:
                continue
            topic_cf = topic.casefold()
            if topic_cf in seen_avoid:
                continue
            seen_avoid.add(topic_cf)
            avoid.append(topic)
        if has_non_string_avoid:
            continue

        label = first_display if first_display is not None else _name_from_summary(summary)
        parsed[uid] = ProfileEntry(
            user_id=uid,
            label=label,
            names=tuple(names),
            patterns=tuple(patterns),
            summary=summary,
            avoid=tuple(avoid),
        )

    return parsed


def _parse_lore(raw: object) -> LoreData | None:
    if not isinstance(raw, dict):
        return None

    raw_blurb = raw.get("blurb", "")
    if raw_blurb is None:
        blurb = ""
    elif isinstance(raw_blurb, str):
        blurb = _clean_whitespace(raw_blurb)
    else:
        blurb = ""

    raw_entries = raw.get("entries", [])
    if raw_entries is None:
        raw_entries = []
    if not isinstance(raw_entries, list):
        return LoreData(blurb=blurb, entries=())

    entries: list[LoreEntry] = []
    for item in raw_entries:
        if not isinstance(item, dict):
            continue
        raw_text = item.get("text")
        if not isinstance(raw_text, str):
            continue
        text = _clean_whitespace(raw_text)
        if not text:
            continue

        raw_keywords = item.get("keywords")
        if not isinstance(raw_keywords, list):
            continue

        keywords: list[str] = []
        patterns: list[re.Pattern[str]] = []
        seen_kw: set[str] = set()
        has_non_string_kw = False
        for raw_kw in raw_keywords:
            if not isinstance(raw_kw, str):
                has_non_string_kw = True
                break
            kw = _clean_whitespace(raw_kw).lower()
            if not kw or kw in seen_kw:
                continue
            seen_kw.add(kw)
            keywords.append(kw)
            patterns.append(_compile_term_pattern(kw))
        if has_non_string_kw or not keywords:
            continue

        entries.append(
            LoreEntry(
                keywords=tuple(keywords),
                patterns=tuple(patterns),
                text=text,
            )
        )

    return LoreData(blurb=blurb, entries=tuple(entries))


class MentionContextStore:
    """Cached, mtime-aware loader for private member profiles and server lore."""

    def __init__(
        self,
        profiles_path: Path | str = PROFILES_PATH,
        lore_path: Path | str = LORE_PATH,
    ) -> None:
        self.profiles_path = Path(profiles_path)
        self.lore_path = Path(lore_path)
        self._lock = threading.Lock()
        self._profiles_sig: object = _UNSET
        self._profiles_data: dict[str, ProfileEntry] = {}
        self._lore_sig: object = _UNSET
        self._lore_data: LoreData = LoreData()

    def _stat_file(self, path: Path) -> tuple[object, str | None]:
        try:
            st = os.stat(path)
        except FileNotFoundError:
            return (("missing",), "missing")
        except OSError as exc:
            return (("oserror", type(exc).__name__), type(exc).__name__)
        return (("file", st.st_mtime_ns, st.st_size), None)

    def _load_json(self, path: Path, label: str) -> tuple[bool, object]:
        try:
            with open(path, encoding="utf-8") as handle:
                return (True, json.load(handle))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            log.warning(
                "Could not load mention context %s file %s (%s).",
                label,
                path,
                type(exc).__name__,
            )
            return (False, None)

    def get_profiles(self) -> dict[str, ProfileEntry]:
        """Return cached validated profiles, reloading only when file mtime/size changes."""
        with self._lock:
            sig, err = self._stat_file(self.profiles_path)
            if sig == self._profiles_sig:
                return self._profiles_data

            self._profiles_sig = sig
            if err is not None:
                log.warning(
                    "Mention context profiles file unavailable: %s (%s).",
                    self.profiles_path,
                    err,
                )
                self._profiles_data = {}
                return self._profiles_data

            ok, raw = self._load_json(self.profiles_path, "profiles")
            if not ok:
                self._profiles_data = {}
                return self._profiles_data

            parsed = _parse_profiles(raw)
            if parsed is None:
                log.warning(
                    "Mention context profiles file has unexpected shape: %s.",
                    self.profiles_path,
                )
                self._profiles_data = {}
                return self._profiles_data

            self._profiles_data = parsed
            return self._profiles_data

    def get_lore(self) -> LoreData:
        """Return cached validated server lore, reloading only when file mtime/size changes."""
        with self._lock:
            sig, err = self._stat_file(self.lore_path)
            if sig == self._lore_sig:
                return self._lore_data

            self._lore_sig = sig
            if err is not None:
                log.warning(
                    "Mention context lore file unavailable: %s (%s).",
                    self.lore_path,
                    err,
                )
                self._lore_data = LoreData()
                return self._lore_data

            ok, raw = self._load_json(self.lore_path, "lore")
            if not ok:
                self._lore_data = LoreData()
                return self._lore_data

            parsed = _parse_lore(raw)
            if parsed is None:
                log.warning(
                    "Mention context lore file has unexpected shape: %s.",
                    self.lore_path,
                )
                self._lore_data = LoreData()
                return self._lore_data

            self._lore_data = parsed
            return self._lore_data


_default_store: MentionContextStore | None = None


def get_default_store() -> MentionContextStore:
    """Return the lazily initialized module-level MentionContextStore."""
    global _default_store
    if _default_store is None:
        _default_store = MentionContextStore(PROFILES_PATH, LORE_PATH)
    return _default_store


def build_mention_context(
    store: MentionContextStore,
    *,
    author_id: int | str | None = None,
    mentioned_ids: Iterable[int | str] = (),
    replied_author_id: int | str | None = None,
    text: str = "",
    max_chars: int = MENTION_CONTEXT_MAX_CHARS,
) -> str:
    """Build a bounded plain-text MTS background block for the Gemini prompt."""
    if max_chars <= 0:
        return ""

    profiles = store.get_profiles()
    lore = store.get_lore()
    search_text = text if isinstance(text, str) else ""

    # Select members in priority order:
    # 1) mentioned_ids (in order)
    # 2) replied_author_id
    # 3) members whose alias appears in text (ordered by first match position)
    # 4) author_id
    selected_ids: list[str] = []
    seen_ids: set[str] = set()

    def _try_add(raw_uid: object) -> None:
        if len(selected_ids) >= MAX_CONTEXT_PROFILES:
            return
        uid = _normalize_user_id(raw_uid)
        if uid is not None and uid in profiles and uid not in seen_ids:
            seen_ids.add(uid)
            selected_ids.append(uid)

    for raw_uid in mentioned_ids or ():
        _try_add(raw_uid)

    _try_add(replied_author_id)

    if search_text and profiles and len(selected_ids) < MAX_CONTEXT_PROFILES:
        alias_hits: list[tuple[int, int, str]] = []
        for idx, (uid, profile) in enumerate(profiles.items()):
            if uid in seen_ids:
                continue
            best_pos: int | None = None
            for pattern in profile.patterns:
                match = pattern.search(search_text)
                if match is not None:
                    pos = match.start()
                    if best_pos is None or pos < best_pos:
                        best_pos = pos
            if best_pos is not None:
                alias_hits.append((best_pos, idx, uid))
        alias_hits.sort(key=lambda item: (item[0], item[1]))
        for _, _, uid in alias_hits:
            _try_add(uid)

    _try_add(author_id)

    # Select lore entries ranked by distinct keyword hits desc, then file order.
    selected_lore: list[LoreEntry] = []
    if search_text and lore.entries:
        lore_hits: list[tuple[int, int, LoreEntry]] = []
        for idx, entry in enumerate(lore.entries):
            hit_count = sum(
                1 for pattern in entry.patterns if pattern.search(search_text) is not None
            )
            if hit_count > 0:
                lore_hits.append((-hit_count, idx, entry))
        lore_hits.sort(key=lambda item: (item[0], item[1]))
        selected_lore = [entry for _, _, entry in lore_hits[:MAX_CONTEXT_LORE]]

    candidate_lines: list[str] = []
    if lore.blurb:
        blurb_text = _truncate(lore.blurb, BLURB_MAX_CHARS)
        if blurb_text:
            candidate_lines.append(f"Server: {blurb_text}")

    for uid in selected_ids:
        profile = profiles[uid]
        summary_text = _truncate(profile.summary, PROFILE_SUMMARY_MAX_CHARS)
        if not summary_text:
            continue
        if profile.avoid:
            avoid_text = ", ".join(profile.avoid)
            candidate_lines.append(
                f"About {profile.label}: {summary_text} (Never bring up: {avoid_text})"
            )
        else:
            candidate_lines.append(f"About {profile.label}: {summary_text}")

    for entry in selected_lore:
        lore_text = _truncate(entry.text, LORE_TEXT_MAX_CHARS)
        if lore_text:
            candidate_lines.append(f"Lore: {lore_text}")

    if not candidate_lines:
        return ""

    if len(_CONTEXT_HEADER) > max_chars:
        return ""

    lines: list[str] = [_CONTEXT_HEADER]
    current_len = len(_CONTEXT_HEADER)
    for piece in candidate_lines:
        added_len = 1 + len(piece)
        if current_len + added_len <= max_chars:
            lines.append(piece)
            current_len += added_len

    if len(lines) <= 1:
        return ""
    return "\n".join(lines)
