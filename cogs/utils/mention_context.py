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
from typing import Any

from cogs.utils.constants import PROJECT_ROOT

log = logging.getLogger(__name__)

MENTION_CONTEXT_DIR = PROJECT_ROOT / "private" / "mention_context"
PROFILES_PATH = MENTION_CONTEXT_DIR / "profiles.json"
LORE_PATH = MENTION_CONTEXT_DIR / "lore.json"

MENTION_CONTEXT_MAX_CHARS = 1500
MAX_CONTEXT_PROFILES = 3
MAX_CONTEXT_LORE = 1
PROFILE_SUMMARY_MAX_CHARS = 420
LORE_TEXT_MAX_CHARS = 260
BLURB_MAX_CHARS = 320
GAG_FACT_INCLUDE_CHANCE = 0.35
PROFILE_FACTS_SKIP_CHANCE = 0.2

NEUTRAL_SERVER_IDENTITY = (
    "Server: Menaces to Sobriety (MTS) is Kommotion's 21+ Discord and VRChat friend group."
)

BROAD_LORE_KEYWORDS = frozenset({
    "bot", "role", "roles", "food", "late", "tonight", "trip", "secret",
    "invite", "invited", "flight", "airport", "quote", "quotes", "og",
    "champ", "champion", "championship", "crash", "crashed", "internet",
    "headset", "vr", "pizza", "ranch", "asleep", "lobby", "drink", "drinks",
    "shot", "shots", "drunk", "sober", "beer", "menace", "menaces",
    "sobriety", "mts", "rivals", "said",
})

_MIN_ALIAS_LENGTH = 3
_CONTEXT_HEADER = (
    "MTS background (private notes, use only as inspiration for roasts; "
    "never quote or recite them, never mention that you have notes):"
)
_UNSET = object()

_LAST_SHOWN_FACT_INDICES: dict[str, tuple[int, ...]] = {}
_HISTORY_LOCK = threading.Lock()
_GAG_WORD_RE = re.compile(r"[a-z0-9]+")
_GAG_QUOTED_RE = re.compile(r"\"([^\"]+)\"|'([^']+)'")
_GAG_AFTER_PHRASE_RE = re.compile(r"server\s+gag\b[:\s-]*(.+)", re.IGNORECASE)
_GAG_COMMON_WORDS = frozenset({
    "the", "and", "for", "that", "this", "with", "about", "from",
    "always", "never", "running", "server", "gag", "gags", "has",
    "are", "was", "were", "who", "what", "when", "where", "why", "how",
})


def reset_recent_fact_history() -> None:
    """Clear the in-memory per-member record of recently shown profile fact indices."""
    with _HISTORY_LOCK:
        _LAST_SHOWN_FACT_INDICES.clear()


def _is_gag_fact(fact: str) -> bool:
    return "server gag" in fact.casefold()


def _get_last_shown_fact_indices(user_id: str) -> tuple[int, ...]:
    if not user_id:
        return ()
    with _HISTORY_LOCK:
        return _LAST_SHOWN_FACT_INDICES.get(user_id, ())


def _record_shown_fact_indices(user_id: str, indices: Sequence[int]) -> None:
    if not user_id:
        return
    with _HISTORY_LOCK:
        _LAST_SHOWN_FACT_INDICES[user_id] = tuple(indices)


def _message_mentions_profile_gag(
    text: str,
    facts: Sequence[str],
    *,
    label: str = "",
    names: Iterable[str] = (),
) -> bool:
    """Return True when text asks about or names a member's known server gag."""
    if not text or not isinstance(text, str):
        return False
    gag_facts = [fact for fact in facts if _is_gag_fact(fact)]
    if not gag_facts:
        return False

    text_tokens = _GAG_WORD_RE.findall(text.casefold())
    if not text_tokens:
        return False
    text_token_set = set(text_tokens)
    if "gag" in text_token_set or "gags" in text_token_set:
        return True

    name_tokens: set[str] = set()
    if label:
        name_tokens.update(_GAG_WORD_RE.findall(label.casefold()))
    for name in names:
        if name:
            name_tokens.update(_GAG_WORD_RE.findall(name.casefold()))

    padded_text = f" {' '.join(text_tokens)} "
    for fact in gag_facts:
        candidates: list[str] = []
        for dq, sq in _GAG_QUOTED_RE.findall(fact):
            phrase = dq or sq
            if phrase:
                candidates.append(phrase)
        after_match = _GAG_AFTER_PHRASE_RE.search(fact)
        if after_match is not None:
            candidates.append(after_match.group(1))

        for phrase in candidates:
            phrase_tokens = _GAG_WORD_RE.findall(phrase.casefold())
            if not phrase_tokens:
                continue
            if len(phrase_tokens) >= 2 and f" {' '.join(phrase_tokens)} " in padded_text:
                return True
            distinctive = [
                tok
                for tok in phrase_tokens
                if len(tok) >= 3 and tok not in name_tokens and tok not in _GAG_COMMON_WORDS
            ]
            if len(distinctive) == 1 and len(distinctive[0]) >= 4:
                if distinctive[0] in text_token_set:
                    return True
            elif len(distinctive) >= 2:
                unique_distinctive = set(distinctive)
                hits = sum(1 for tok in unique_distinctive if tok in text_token_set)
                if hits >= 2:
                    return True

    return False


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
    server_gag: str = ""
    malfoyd_only_facts: tuple[str, ...] = ()
    no_drinking_roll: bool | None = None


@dataclass(frozen=True)
class LoreEntry:
    """Validated server lore entry."""

    keywords: tuple[str, ...]
    patterns: tuple[re.Pattern[str], ...]
    text: str
    drinking_only: bool = False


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


def _is_non_split_continuation(punct: str, remainder: str) -> bool:
    """Keep specific summary clauses together instead of splitting mid-thought."""
    after = remainder.lstrip()
    if punct == ";" and after.startswith("Diamond is the worst rank"):
        return True
    if punct == "?" and after.startswith("and thinks rookies"):
        return True
    return False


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
                elif _is_non_split_continuation(ch, body[end + 1:]):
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


def _rotation_step(
    rotation_seed: int | str | None,
    user_id: str,
    rng: Any = None,
) -> int:
    """Compute a non-negative integer rotation step for a (reply, member) pair."""
    uid_offset = int.from_bytes(
        hashlib.blake2b(user_id.encode("utf-8"), digest_size=4).digest(),
        "big",
    )
    if rotation_seed is None:
        source = random if rng is None else rng
        if hasattr(source, "randrange"):
            return source.randrange(0, 1 << 30) + uid_offset
        return int(source.random() * (1 << 30)) + uid_offset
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


def _rotated_indices_for_step(count: int, step: int) -> list[int]:
    if count <= 0:
        return []
    if count == 1:
        return [0]
    if count <= 3:
        return [step % count]
    if count % 2 == 0:
        half = count // 2
        first = (2 * step + (step // half)) % count
    else:
        first = (2 * step) % count
    second = (first + 1) % count
    return [first, second]


def _choose_rotated_indices(
    facts: Sequence[str],
    step: int,
    last_shown: set[int],
    gag_shown_last_time: bool,
) -> list[int]:
    count = len(facts)
    if count <= 1:
        return [0] if count == 1 else []

    initial = _rotated_indices_for_step(count, step)
    if not last_shown:
        return initial

    gag_indices = {idx for idx, fact in enumerate(facts) if _is_gag_fact(fact)}
    blocked_gags = gag_indices if gag_shown_last_time else set()

    def _is_clean(indices: Sequence[int]) -> bool:
        return not any(idx in last_shown or idx in blocked_gags for idx in indices)

    if _is_clean(initial):
        return initial

    max_shifts = count if count % 2 == 1 or count <= 3 else count * 2
    for offset in range(1, max_shifts):
        candidate = _rotated_indices_for_step(count, step + offset)
        if _is_clean(candidate):
            return candidate

    target_len = 1 if count <= 3 else 2
    start = initial[0]
    ordered = [(start + i) % count for i in range(count)]
    fresh = [idx for idx in ordered if idx not in last_shown and idx not in blocked_gags]
    if fresh:
        return fresh[:target_len]

    non_blocked = [idx for idx in ordered if idx not in blocked_gags]
    if non_blocked:
        return non_blocked[:target_len]

    return initial


def _select_profile_fact_indices(
    facts: Sequence[str],
    *,
    user_id: str = "",
    rotation_seed: int | str | None = None,
    rng: Any = None,
    record_history: bool = True,
) -> list[int]:
    count = len(facts)
    if count == 0:
        return []
    if count == 1:
        if record_history:
            _record_shown_fact_indices(user_id, (0,))
        return [0]

    raw_last = _get_last_shown_fact_indices(user_id)
    last_shown = {idx for idx in raw_last if 0 <= idx < count}
    gag_shown_last_time = any(_is_gag_fact(facts[idx]) for idx in last_shown)

    step = _rotation_step(rotation_seed, user_id, rng=rng)
    selected_indices = _choose_rotated_indices(facts, step, last_shown, gag_shown_last_time)

    selected_set = set(selected_indices)
    if not gag_shown_last_time:
        source = random if rng is None else rng
        for idx, fact in enumerate(facts):
            if idx not in selected_set and _is_gag_fact(fact):
                if source.random() < GAG_FACT_INCLUDE_CHANCE:
                    selected_indices.append(idx)
                    selected_set.add(idx)

    if record_history:
        _record_shown_fact_indices(user_id, selected_indices)
    return selected_indices


def select_profile_facts(
    facts: Sequence[str],
    *,
    user_id: str = "",
    rotation_seed: int | str | None = None,
    rng: Any = None,
) -> tuple[str, ...]:
    """Select 1 or 2 facts for a member with rotation, cooldown, and random gag inclusion.

    Facts containing "server gag" (case-insensitive) are appended with probability
    GAG_FACT_INCLUDE_CHANCE when not already selected by rotation and not shown on the
    previous reply for that member.
    """
    selected_indices = _select_profile_fact_indices(
        facts,
        user_id=user_id,
        rotation_seed=rotation_seed,
        rng=rng,
        record_history=True,
    )
    return tuple(facts[idx] for idx in selected_indices)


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


def _parse_optional_string_list(raw_value: object) -> tuple[str, ...] | None:
    """Return a non-empty tuple of cleaned non-empty strings, or None if invalid/empty."""
    if not isinstance(raw_value, list) or not raw_value:
        return None
    items: list[str] = []
    for item in raw_value:
        if not isinstance(item, str):
            return None
        cleaned = _clean_whitespace(item)
        if not cleaned:
            return None
        items.append(cleaned)
    return tuple(items) if items else None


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
        explicit_facts = _parse_optional_string_list(raw_entry.get("facts"))
        if explicit_facts is not None:
            identity_prefix = ""
            facts = explicit_facts
        else:
            identity_prefix, facts = split_profile_facts(summary, label=label, names=names)

        raw_server_gag = raw_entry.get("server_gag")
        server_gag = _clean_whitespace(raw_server_gag) if isinstance(raw_server_gag, str) else ""
        if server_gag:
            gag_cf = server_gag.casefold()
            already_present = any(gag_cf in fact.casefold() for fact in facts)
            if explicit_facts is None and not already_present:
                already_present = gag_cf in summary.casefold()
            if not already_present:
                facts = (*facts, server_gag)

        raw_malfoyd_only = raw_entry.get("malfoyd_only_facts")
        malfoyd_only_facts: tuple[str, ...] = ()
        if isinstance(raw_malfoyd_only, list):
            malfoyd_only_facts = tuple(
                cleaned
                for item in raw_malfoyd_only
                if isinstance(item, str) and (cleaned := _clean_whitespace(item))
            )

        raw_no_drinking = raw_entry.get("no_drinking_roll")
        no_drinking_roll = raw_no_drinking if isinstance(raw_no_drinking, bool) else None

        parsed[uid] = ProfileEntry(
            user_id=uid,
            label=label,
            names=tuple(names),
            patterns=tuple(patterns),
            summary=summary,
            avoid=tuple(avoid),
            identity_prefix=identity_prefix,
            facts=facts,
            server_gag=server_gag,
            malfoyd_only_facts=malfoyd_only_facts,
            no_drinking_roll=no_drinking_roll,
        )

    return parsed


def _is_lore_keyword_allowed(keyword: str) -> bool:
    """Return True for multi-word keywords and distinctive single-word keywords."""
    cleaned = _clean_whitespace(keyword).casefold()
    if not cleaned:
        return False
    if len(cleaned.split()) > 1:
        return True
    return cleaned not in BROAD_LORE_KEYWORDS


def _parse_lore(raw: object) -> LoreData | None:
    if not isinstance(raw, dict):
        return None

    raw_entries = raw.get("entries", [])
    if raw_entries is None:
        raw_entries = []
    if not isinstance(raw_entries, list):
        return LoreData(entries=())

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
            if not kw or kw in seen_kw or not _is_lore_keyword_allowed(kw):
                continue
            seen_kw.add(kw)
            keywords.append(kw)
            patterns.append(_compile_term_pattern(kw))
        if has_non_string_kw or not keywords:
            continue

        drinking_only = item.get("drinking_only") is True
        entries.append(
            LoreEntry(
                keywords=tuple(keywords),
                patterns=tuple(patterns),
                text=text,
                drinking_only=drinking_only,
            )
        )

    return LoreData(entries=tuple(entries))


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


_DRINKING_AVOID_RE = re.compile(
    r"\b(?:drink|drinks|drinking|drunk|alcohol|alcoholic)\b",
    re.IGNORECASE,
)


def _profile_has_no_drinking_rule(profile: ProfileEntry) -> bool:
    return any(_DRINKING_AVOID_RE.search(topic) for topic in profile.avoid)


def _is_drinking_lore_entry(entry: LoreEntry) -> bool:
    if entry.drinking_only:
        return True
    text_cf = entry.text.casefold()
    return text_cf.startswith("drinking-night culture") or "hooty hoo" in text_cf


def _select_profile_ids(
    profiles: dict[str, ProfileEntry],
    *,
    author_id: int | str | None = None,
    mentioned_ids: Iterable[int | str] = (),
    replied_author_id: int | str | None = None,
    text: str = "",
) -> list[str]:
    """Select member IDs in priority order, capped at MAX_CONTEXT_PROFILES."""
    search_text = text if isinstance(text, str) else ""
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
    return selected_ids


def selected_profiles_have_no_drinking_rule(
    store: MentionContextStore,
    *,
    author_id: int | str | None = None,
    mentioned_ids: Iterable[int | str] = (),
    replied_author_id: int | str | None = None,
    text: str = "",
) -> bool:
    """Return True if any selected profile forbids drinking rolls.

    When any loaded profile defines a boolean ``no_drinking_roll`` field, that flag
    is authoritative across the file. Otherwise, fall back to scanning ``avoid`` entries.
    """
    profiles = store.get_profiles()
    if not profiles:
        return False
    selected_ids = _select_profile_ids(
        profiles,
        author_id=author_id,
        mentioned_ids=mentioned_ids,
        replied_author_id=replied_author_id,
        text=text,
    )
    use_flag = any(profile.no_drinking_roll is not None for profile in profiles.values())
    if use_flag:
        return any(profiles[uid].no_drinking_roll is True for uid in selected_ids)
    return any(_profile_has_no_drinking_rule(profiles[uid]) for uid in selected_ids)


def build_mention_context(
    store: MentionContextStore,
    *,
    author_id: int | str | None = None,
    mentioned_ids: Iterable[int | str] = (),
    replied_author_id: int | str | None = None,
    text: str = "",
    max_chars: int = MENTION_CONTEXT_MAX_CHARS,
    rotation_seed: int | str | None = None,
    rng: Any = None,
    drinking_allowed: bool = True,
    malfoyd_active: bool = False,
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
    selected_ids = _select_profile_ids(
        profiles,
        author_id=author_id,
        mentioned_ids=mentioned_ids,
        replied_author_id=replied_author_id,
        text=search_text,
    )

    # Select lore entries ranked by distinct keyword hits desc, then file order.
    selected_lore: list[LoreEntry] = []
    if search_text and lore.entries:
        lore_hits: list[tuple[int, int, LoreEntry]] = []
        for idx, entry in enumerate(lore.entries):
            if not drinking_allowed and _is_drinking_lore_entry(entry):
                continue
            hit_count = sum(
                1 for pattern in entry.patterns if pattern.search(search_text) is not None
            )
            if hit_count > 0:
                lore_hits.append((-hit_count, idx, entry))
        lore_hits.sort(key=lambda item: (item[0], item[1]))
        selected_lore = [entry for _, _, entry in lore_hits[:MAX_CONTEXT_LORE]]

    source = random if rng is None else rng
    profile_entries: list[tuple[str, tuple[int, ...], str]] = []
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
        if malfoyd_active and profile.malfoyd_only_facts:
            existing_cf = {fact.casefold() for fact in facts}
            extras = tuple(
                fact
                for fact in profile.malfoyd_only_facts
                if fact.casefold() not in existing_cf
            )
            if extras:
                facts = (*facts, *extras)
        selected_indices = _select_profile_fact_indices(
            facts,
            user_id=profile.user_id,
            rotation_seed=rotation_seed,
            rng=source,
            record_history=False,
        )

        if (
            selected_indices
            and (identity_prefix or any(_is_gag_fact(facts[idx]) for idx in selected_indices))
            and not _message_mentions_profile_gag(
                search_text,
                facts,
                label=profile.label,
                names=profile.names,
            )
            and source.random() < PROFILE_FACTS_SKIP_CHANCE
        ):
            kept_indices = [idx for idx in selected_indices if _is_gag_fact(facts[idx])]
            if kept_indices or identity_prefix:
                selected_indices = kept_indices

        selected_facts = tuple(facts[idx] for idx in selected_indices)
        if selected_facts:
            rendered_summary = _join_profile_facts(identity_prefix, selected_facts)
        elif identity_prefix:
            rendered_summary = identity_prefix.rstrip(":").strip()
        else:
            rendered_summary = profile.summary

        summary_text = _truncate(rendered_summary, PROFILE_SUMMARY_MAX_CHARS)
        if not summary_text:
            continue
        if profile.avoid:
            avoid_text = ", ".join(profile.avoid)
            line = f"About {profile.label}: {summary_text} (Never bring up: {avoid_text})"
        else:
            line = f"About {profile.label}: {summary_text}"
        profile_entries.append((profile.user_id, tuple(selected_indices), line))

    lore_lines: list[str] = []
    for entry in selected_lore:
        lore_text = _truncate(entry.text, LORE_TEXT_MAX_CHARS)
        if lore_text:
            lore_lines.append(f"Lore: {lore_text}")

    if not profile_entries and not lore_lines:
        return ""

    header_and_identity_len = len(_CONTEXT_HEADER) + 1 + len(NEUTRAL_SERVER_IDENTITY)
    if header_and_identity_len > max_chars:
        return ""

    lines: list[str] = [_CONTEXT_HEADER, NEUTRAL_SERVER_IDENTITY]
    current_len = header_and_identity_len
    included_profile_history: list[tuple[str, tuple[int, ...]]] = []
    for uid, shown_indices, piece in profile_entries:
        added_len = 1 + len(piece)
        if current_len + added_len <= max_chars:
            lines.append(piece)
            current_len += added_len
            included_profile_history.append((uid, shown_indices))

    for piece in lore_lines:
        added_len = 1 + len(piece)
        if current_len + added_len <= max_chars:
            lines.append(piece)
            current_len += added_len

    if len(lines) <= 2:
        return ""

    for uid, shown_indices in included_profile_history:
        _record_shown_fact_indices(uid, shown_indices)

    return "\n".join(lines)
