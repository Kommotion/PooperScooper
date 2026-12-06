"""Profanity and slur word matcher for the Pooper Claus naughty list.

Counts matching whole words with case-insensitive matching, simple leetspeak
normalization, repeated-letter tolerance, and optional common suffixes. Never
logs, stores, or returns the input text — only an integer count.
"""

from __future__ import annotations

import re

# Strip Discord mentions, custom emojis, and URLs before tokenizing so ids and
# domains never produce accidental leetspeak matches.
_SKIP_RE = re.compile(
    r"https?://\S+|<a?:[A-Za-z0-9_]+:\d+>|<[@#][!&]?\d+>",
    re.IGNORECASE,
)

# Candidate word tokens include leetspeak characters (@, $, !, digits).
_TOKEN_RE = re.compile(r"[A-Za-z0-9@$!]+")

_LEET_TABLE = str.maketrans(
    {
        "0": "o",
        "1": "i",
        "3": "e",
        "4": "a",
        "5": "s",
        "7": "t",
        "@": "a",
        "$": "s",
        "!": "i",
    }
)

# Collapse runs of 3+ identical characters to 2. That preserves natural double
# letters (ass, hell, piss, nigger, coon) while normalizing stretches (fuuuck)
# and bounding regex work.
_RUN_COLLAPSE_RE = re.compile(r"(.)\1{2,}")

# Roots that take optional common suffixes: s, es, ed, er, ers, ing, in.
_INFLECTED_ROOTS: tuple[str, ...] = (
    "fuck",
    "shit",
    "bitch",
    "cunt",
    "ass",
    "dick",
    "piss",
    "damn",
    "crap",
    "wank",
    "bastard",
    "retard",
    "faggot",
    "bollock",
    "slut",
    "twat",
    "jizz",
    "motherfuck",
    "bullshit",
    "dipshit",
    "horseshit",
    "apeshit",
    "batshit",
    "chickenshit",
    "dumbshit",
    "goddamn",
    "clusterfuck",
    "mindfuck",
)

# Silent-e roots that drop e before -ing/-in and take -s/-d/-r/-rs.
_SILENT_E_ROOTS: tuple[str, ...] = (
    "whore",
    "douche",
    "arse",
)

# Roots that only take optional plural suffixes (-s/-es/-z) so common
# non-profane words (e.g. spiced, pricked, chinking, cumin, cocked, cocker)
# are not flagged.
_PLURAL_ONLY_ROOTS: tuple[str, ...] = (
    "hell",
    "cock",
    "prick",
    "cum",
    "pussy",
    "pussies",
    "shite",
    "shitty",
    "bitchy",
    "slutty",
    "pissy",
    "tits",
    "titty",
    "titties",
    "cumming",
    "cummed",
    "cumshot",
    "asshole",
    "arsehole",
    "jackass",
    "dumbass",
    "smartass",
    "badass",
    "fatass",
    "asshat",
    "asswipe",
    "assclown",
    "shithead",
    "shitshow",
    "shithole",
    "shitpost",
    "fuckface",
    "fuckhead",
    "fuckwit",
    "fuckboy",
    "fuckboi",
    "fucktard",
    "cocksucker",
    "dickhead",
    "dickwad",
    "douchebag",
    "scumbag",
    "bitchass",
    "sonofabitch",
    "cuntface",
    "twatwaffle",
    "dammit",
    "damnit",
    "goddamnit",
    "gay",
    # Common slurs
    "nigger",
    "nigga",
    "fag",
    "faggotry",
    "dyke",
    "kike",
    "spic",
    "chink",
    "coon",
    "wop",
    "gook",
    "paki",
    "tranny",
    "trannie",
    "trannies",
    "wetback",
    "beaner",
    "raghead",
    "towelhead",
    "zipperhead",
    "shemale",
    "darkie",
    "darkies",
    "redskin",
    "mongoloid",
)


def _expand_repeats(word: str) -> str:
    """Turn each letter run into a repeat-tolerant pattern.

    Single letters become ``c+`` and natural doubles (like ``ss`` in ``ass`` or
    ``gg`` in ``nigger``) require at least two occurrences (``c{2,}``) so words
    like ``as``, ``con``, and ``niger`` do not match.
    """
    parts: list[str] = []
    idx = 0
    length = len(word)
    while idx < length:
        ch = word[idx]
        end = idx + 1
        while end < length and word[end] == ch:
            end += 1
        run = end - idx
        if run == 1:
            parts.append(f"{re.escape(ch)}+")
        else:
            parts.append(f"{re.escape(ch)}{{{run},}}")
        idx = end
    return "".join(parts)


def _build_matcher() -> re.Pattern[str]:
    inflected = "|".join(_expand_repeats(word) for word in _INFLECTED_ROOTS)
    silent_e = "|".join(_expand_repeats(word[:-1]) for word in _SILENT_E_ROOTS)
    plural_only = "|".join(_expand_repeats(word) for word in _PLURAL_ONLY_ROOTS)
    pattern = (
        rf"(?:(?:{inflected})(?:s|es|ed|er|ers|ing|in)?)"
        rf"|(?:(?:{silent_e})(?:e+(?:s|d|r|rs)?|ing|in))"
        rf"|(?:(?:{plural_only})(?:s|es|z)?)"
    )
    return re.compile(pattern)


_WORD_MATCHER: re.Pattern[str] = _build_matcher()


def _normalize_token(raw: str) -> str:
    stripped = raw.strip("!")
    if not stripped or stripped.isdigit():
        return ""
    translated = stripped.lower().translate(_LEET_TABLE)
    return _RUN_COLLAPSE_RE.sub(r"\1\1", translated)


def count_profanity(text: str | None) -> int:
    """Return the count of matched profanity or slur words in ``text``."""
    if not text or not isinstance(text, str):
        return 0
    cleaned = _SKIP_RE.sub(" ", text)
    hits = 0
    for match in _TOKEN_RE.finditer(cleaned):
        normalized = _normalize_token(match.group(0))
        if normalized and _WORD_MATCHER.fullmatch(normalized) is not None:
            hits += 1
    return hits
