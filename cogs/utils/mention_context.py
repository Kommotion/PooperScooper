"""Loader and prompt-context builder for private MTS member notes and server lore."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import re
import threading
from collections.abc import Iterable, Sequence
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
    identity_prefix: str = ""
    facts: tuple[str, ...] = ()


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


_IDENTITY_COLON_RE = re.compile(r"^([^.!?;]{1,80}?):\s+(.+)$")
_NON_SPLIT_ABBREVS = frozenset({
    "mr", "mrs", "ms", "dr", "st", "jr", "sr", "prof",
    "vs", "etc", "e.g", "i.e", "u.s", "u.k",
})


def _extract_identity_prefix(
    summary: str,
    *,
    label: str = "",
    names: Iterable[str] = (),
) -> tuple[str, str]:
    """Split a leading 'Name (aliases): ' identity prefix from summary body when present."""
    match = _IDENTITY_COLON_RE.match(summary)
    if match is None:
        return "", summary
    head = match.group(1).strip()
    body = match.group(2).strip()
    if not head or not body:
        return "", summary

    has_parens = "(" in head and ")" in head and head.index("(") < head.rindex(")")
    if has_parens:
        return f"{head}:", body

    if len(head) <= 40 and len(head.split()) <= 4:
        head_cf = head.casefold()
        candidates = [label.casefold()] if label else []
        candidates.extend(name.casefold() for name in names if name)
        if not candidates or any(cand and cand in head_cf for cand in candidates):
            return f"{head}:", body

    return "", summary


def _ends_with_abbreviation(segment: str) -> bool:
    """Return True if segment (ending just before '.') ends with a common abbreviation or initial."""
    stripped = segment.rstrip()
    if not stripped:
        return False
    token = stripped.rsplit(None, 1)[-1].lstrip("(\"'[")
    if not token:
        return False
    if token.lower() in _NON_SPLIT_ABBREVS:
        return True
    return len(token) == 1 and token.isalpha()


def split_profile_facts(
    summary: str,
    *,
    label: str = "",
    names: Iterable[str] = (),
) -> tuple[str, tuple[str, ...]]:
    """Split a profile summary into an optional identity prefix and individual facts."""
    cleaned = _clean_whitespace(summary) if isinstance(summary, str) else ""
    if not cleaned:
        return "", ()

    identity_prefix, body = _extract_identity_prefix(cleaned, label=label, names=names)

    facts: list[str] = []
    start = 0
    paren_depth = 0
    length = len(body)
    i = 0

    while i < length:
        ch = body[i]
        if ch in "([":
            paren_depth += 1
        elif ch in ")]":
            if paren_depth > 0:
                paren_depth -= 1
        elif paren_depth == 0 and ch in ".!?;":
            end = i + 1
            while end < length and body[end] in ".!?\"'":
                end += 1
            if end < length and body[end] == " ":
                should_split = True
                if ch == "." and end == i + 1 and _ends_with_abbreviation(body[start:i]):
                    should_split = False
                if should_split:
                    piece = body[start:end].strip()
                    if ch == ";" and piece.endswith(";"):
                        piece = piece[:-1].rstrip()
                    if piece:
                        facts.append(piece)
                    start = end + 1
                    i = start
                    continue
        i += 1

    tail = body[start:].strip()
    if tail.endswith(";"):
        tail = tail[:-1].rstrip()
    if tail:
        facts.append(tail)

    if not facts:
        return "", (cleaned,)
    return identity_prefix, tuple(facts)


def _rotation_step(rotation_seed: int | str | None, user_id: str) -> int:
    """Compute a non-negative integer rotation step for a (reply, member) pair."""
    uid_offset = int.from_bytes(
        hashlib.blake2b(user_id.encode("utf-8"), digest_size=4).digest(),
        "big",
    )
    if rotation_seed is None:
        return random.randrange(0, 1 << 30) + uid_offset
    if isinstance(rotation_seed, int) and not isinstance(rotation_seed, bool):
        mixed = (rotation_seed >> 22) ^ (rotation_seed & 0x3FFFFF)
        return abs(mixed) + uid_offset
    seed_str = str(rotation_seed).strip()
    if seed_str.isdigit():
        seed_int = int(seed_str)
        mixed = (seed_int >> 22) ^ (seed_int & 0x3FFFFF)
        return abs(mixed) + uid_offset
    digest = hashlib.blake2b(f"{seed_str}:{user_id}".encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big")


def select_profile_facts(
    facts: Sequence[str],
    *,
    user_id: str = "",
    rotation_seed: int | str | None = None,
) -> tuple[str, ...]:
    """Select 1 or 2 facts for a member, rotating deterministically from rotation_seed."""
    count = len(facts)
    if count == 0:
        return ()
    if count == 1:
        return (facts[0],)

    step = _rotation_step(rotation_seed, user_id)
    if count <= 3:
        return (facts[step % count],)

    if count % 2 == 0:
        half = count // 2
        first = (2 * step + (step // half)) % count
    else:
        first = (2 * step) % count
    second = (first + 1) % count
    return (facts[first], facts[second])


def _join_profile_facts(identity_prefix: str, selected_facts: Sequence[str]) -> str:
    if not selected_facts:
        return ""
    combined = selected_facts[0]
    for fact in selected_facts[1:]:
        if combined[-1] in ".!?\"'":
            combined = f"{combined} {fact}"
        else:
            combined = f"{combined}; {fact}"
    if identity_prefix:
        return f"{identity_prefix} {combined}"
    return combined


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
        identity_prefix, facts = split_profile_facts(summary, label=label, names=names)
        parsed[uid] = ProfileEntry(
            user_id=uid,
            label=label,
            names=tuple(names),
            patterns=tuple(patterns),
            summary=summary,
            avoid=tuple(avoid),
            identity_prefix=identity_prefix,
            facts=facts,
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
    rotation_seed: int | str | None = None,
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
        if profile.facts:
            identity_prefix = profile.identity_prefix
            facts = profile.facts
        else:
            identity_prefix, facts = split_profile_facts(
                profile.summary,
                label=profile.label,
                names=profile.names,
            )
        selected_facts = select_profile_facts(
            facts,
            user_id=profile.user_id,
            rotation_seed=rotation_seed,
        )
        rendered_summary = _join_profile_facts(identity_prefix, selected_facts) or profile.summary
        summary_text = _truncate(rendered_summary, PROFILE_SUMMARY_MAX_CHARS)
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
