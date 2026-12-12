"""Components V2 result card layout, formatting, and Discord limit helpers."""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass
from io import BytesIO
from typing import Sequence

import discord
from discord import ui
from PIL import Image as PILImage

from cogs.utils.image_model_tips import (
    get_model_card_style,
    is_tag_style_model,
)
from cogs.utils.image_models import Models

PROMPT_CARD_PREVIEW_CHARS = 300
DISCORD_V2_MAX_COMPONENTS = 40
DISCORD_V2_MAX_TEXT_CHARS = 4000
DISCORD_ACTION_ROW_MAX_BUTTONS = 5
DISCORD_BUTTON_LABEL_MAX = 80
_LONG_PROMPT_PREFIX_CAP = 1500
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_QUOTED_SUBTEXT_PREFIX = "> -# "
_MULTILINE_WS_RE = re.compile(r"\s*\n+\s*")


@dataclass(frozen=True)
class CardTextPlan:
    """Budgeted text blocks for a Components V2 generation result card."""

    prefix: str
    header: str
    collapsed_prompt: str
    hint: str
    footer: str


def _valid_dim(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


_BOILERPLATE_TAGS: frozenset[str] = frozenset(
    {
        "masterpiece",
        "best quality",
        "amazing quality",
        "great quality",
        "good quality",
        "normal quality",
        "high quality",
        "absurdres",
        "highres",
        "very aesthetic",
        "aesthetic",
        "highly detailed",
        "ultra detailed",
        "extremely detailed",
        "incredibly detailed",
        "detailed",
        "anime",
        "anime style",
        "anime illustration",
        "highly detailed anime illustration",
        "anime artwork",
        "official art",
        "mature features",
        "solo",
        "newest",
    }
)

_SCORE_TAG_RE = re.compile(r"^score_\d+(?:_up)?$")
_SUBJECT_COUNT_TAG_RE = re.compile(
    r"^(?:(?:a|one|two|three|four|five|six)\s+|\d+\s*)(?:adult\s+)?"
    r"(?:woman|women|man|men|girl|girls|boy|boys|person|people)$"
)
_ADULT_SUBJECT_TAG_RE = re.compile(r"^(?:adult|mature)\s+(?:woman|women|man|men)$")


def _normalize_prompt_tag(tag: str) -> str:
    s = tag.strip().lower().rstrip(".").strip()
    while len(s) >= 2 and (
        (s[0] == "(" and s[-1] == ")")
        or (s[0] == "[" and s[-1] == "]")
        or (s[0] == "{" and s[-1] == "}")
    ):
        s = s[1:-1].strip()
    s = s.rstrip(".").strip()
    return re.sub(r"\s+", " ", s)


def _is_boilerplate_tag(normalized_tag: str) -> bool:
    if not normalized_tag:
        return True
    if normalized_tag in _BOILERPLATE_TAGS:
        return True
    if _SCORE_TAG_RE.fullmatch(normalized_tag):
        return True
    if _SUBJECT_COUNT_TAG_RE.fullmatch(normalized_tag):
        return True
    if _ADULT_SUBJECT_TAG_RE.fullmatch(normalized_tag):
        return True
    return False


def strip_prompt_boilerplate(text: str) -> str:
    """Strip quality/safety boilerplate comma-tags for collapsed card previews."""
    raw = (text or "").strip()
    if not raw:
        return ""
    kept: list[str] = []
    for part in raw.split(","):
        trimmed = part.strip()
        if not trimmed:
            continue
        if _is_boilerplate_tag(_normalize_prompt_tag(trimmed)):
            continue
        kept.append(trimmed)
    if not kept:
        return raw
    return ", ".join(kept)


def truncate_on_word_boundary(text: str, max_chars: int) -> str:
    """Truncate ``text`` to at most ``max_chars`` characters on a word boundary with ``…``."""
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars == 1:
        return "…"
    budget = max_chars - 1
    snippet = text[:budget]
    if budget < len(text) and text[budget].isspace():
        trimmed = snippet.rstrip()
        if trimmed:
            return trimmed + "…"
    split_idx = -1
    for idx in range(len(snippet) - 1, -1, -1):
        if snippet[idx].isspace():
            split_idx = idx
            break
    if split_idx > 0:
        trimmed = snippet[:split_idx].rstrip()
        if trimmed:
            return trimmed + "…"
    return snippet.rstrip() + "…"


def _collapse_to_single_line(text: str) -> str:
    """Collapse newlines and surrounding whitespace into single spaces."""
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return ""
    return _MULTILINE_WS_RE.sub(" ", normalized).strip()


def format_quoted_subtext(text: str) -> str:
    """Format ``text`` as a single-line Discord quoted subtext: ``> -# <text>``."""
    single_line = _collapse_to_single_line(text)
    if not single_line:
        return ""
    return f"{_QUOTED_SUBTEXT_PREFIX}{single_line}"


def fit_quoted_subtext(text: str, max_chars: int) -> str:
    """Format ``text`` as single-line ``> -# `` quoted subtext within ``max_chars``."""
    single_line = _collapse_to_single_line(text)
    if not single_line or max_chars <= 0:
        return ""
    full = f"{_QUOTED_SUBTEXT_PREFIX}{single_line}"
    if len(full) <= max_chars:
        return full
    remaining = max_chars - len(_QUOTED_SUBTEXT_PREFIX)
    if remaining >= 2:
        return f"{_QUOTED_SUBTEXT_PREFIX}{truncate_on_word_boundary(single_line, remaining)}"
    if remaining == 1:
        return f"{_QUOTED_SUBTEXT_PREFIX}…"
    return ""


def format_subtext(text: str) -> str:
    """Format ``text`` as Discord subtext with every line prefixed by ``-# ``."""
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return ""
    return "\n".join(f"-# {line}" for line in normalized.split("\n"))


def fit_subtext(text: str, max_chars: int) -> str:
    """Format ``text`` as ``-# `` subtext and cap its total length at ``max_chars``."""
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized or max_chars <= 0:
        return ""
    full_subtext = format_subtext(normalized)
    if len(full_subtext) <= max_chars:
        return full_subtext

    line_prefix = "-# "
    out_lines: list[str] = []
    used = 0
    for line in normalized.split("\n"):
        prefix = line_prefix if not out_lines else f"\n{line_prefix}"
        needed = len(prefix) + len(line)
        if used + needed <= max_chars:
            out_lines.append(f"{line_prefix}{line}")
            used += needed
            continue

        remaining = max_chars - used - len(prefix)
        if remaining >= 2:
            clipped = truncate_on_word_boundary(line, remaining)
            out_lines.append(f"{line_prefix}{clipped}")
        elif out_lines:
            if not out_lines[-1].endswith("…"):
                if used + 1 <= max_chars:
                    out_lines[-1] = out_lines[-1].rstrip() + "…"
                else:
                    prev_body = out_lines[-1][len(line_prefix) :]
                    out_lines[-1] = line_prefix + truncate_on_word_boundary(
                        prev_body, max(1, len(prev_body) - 1)
                    )
        else:
            out_lines.append(f"{line_prefix}…" if max_chars >= 4 else "…"[:max_chars])
        break

    result = "\n".join(out_lines)
    if len(result) > max_chars:
        result = result[: max(0, max_chars - 1)] + "…" if max_chars >= 1 else ""
    return result


def extract_real_seed(image) -> int | None:
    """Read the workflow seed recorded on ``image.generation_settings``."""
    settings = getattr(image, "generation_settings", None)
    if not isinstance(settings, dict):
        return None
    seed = settings.get("seed")
    if isinstance(seed, bool) or seed is None:
        return None
    if isinstance(seed, int):
        return seed
    if isinstance(seed, str) and seed.strip().isdigit():
        return int(seed.strip())
    return None


def resolve_image_dimensions(
    *,
    result_image=None,
    png_bytes: bytes | None = None,
    settings: dict | None = None,
) -> tuple[int | None, int | None]:
    """Return ``(width, height)`` from result image, PNG header/bytes, or settings fallback."""
    size = getattr(result_image, "size", None)
    if isinstance(size, (tuple, list)) and len(size) == 2 and _valid_dim(size[0]) and _valid_dim(size[1]):
        return int(size[0]), int(size[1])

    if isinstance(png_bytes, (bytes, bytearray, memoryview)):
        raw = bytes(png_bytes)
        if len(raw) >= 24 and raw[:8] == _PNG_SIGNATURE and raw[12:16] == b"IHDR":
            w, h = struct.unpack(">II", raw[16:24])
            if w > 0 and h > 0:
                return int(w), int(h)
        try:
            with PILImage.open(BytesIO(raw)) as im:
                w, h = im.size
                if _valid_dim(w) and _valid_dim(h):
                    return int(w), int(h)
        except Exception:
            pass

    if isinstance(settings, dict):
        w = settings.get("width")
        h = settings.get("height")
        if _valid_dim(w) and _valid_dim(h):
            return int(w), int(h)

    return None, None


def _resolve_who(image, attribution: str | None) -> str:
    if attribution:
        return attribution
    interaction = getattr(image, "interaction", None)
    user = getattr(interaction, "user", None)
    mention = getattr(user, "mention", None)
    if mention:
        return str(mention)
    return ""


def _hides_prompt_quote(image) -> bool:
    return (
        getattr(image, "model", None) == Models.KREA2_IDENTITY_EDIT
        and bool(getattr(image, "retain_source", False))
    )


def _format_requester(who: str) -> str:
    cleaned = who.strip()
    if not cleaned:
        return ""
    if cleaned.lower().startswith("requested by"):
        return cleaned
    return f"Requested by {cleaned}"


def format_card_header(image, attribution: str | None = None) -> str:
    """Build the card subtext header line with requester/caption semantics and model chip."""
    model = getattr(image, "model", None)
    style = get_model_card_style(model)
    chip = f"{style.emoji} {style.display_name}"

    requester = _format_requester(_resolve_who(image, attribution))
    label = getattr(image, "caption_label", "") or ""
    if label:
        lead = f"{label} — {requester}" if requester else label
        return f"-# {lead} · {chip}"
    if _hides_prompt_quote(image):
        lead = f"**Halloweenify** — {requester}" if requester else "**Halloweenify**"
        return f"-# {lead} · {chip}"
    if model == Models.KREA2_IDENTITY_EDIT:
        lead = f"**Edit** — {requester}" if requester else "**Edit**"
        return f"-# {lead} · {chip}"
    return f"-# {requester} · {chip}" if requester else f"-# {chip}"


def format_tag_hint(model) -> str:
    """Return the tag-model hint line, or empty string for plain-English models."""
    if not is_tag_style_model(model):
        return ""
    style = get_model_card_style(model)
    return f"-# 💡 {style.short_name} follows tags better than sentences. Tap the 💡 button for examples."


def format_card_footer(
    *,
    seed: int | None,
    width: int | None,
    height: int | None,
    gen_time: float | None,
) -> str:
    """Format the footer line: ``-# seed <seed> • <W>×<H> • <gen_time>s``."""
    parts: list[str] = []
    if seed is not None and not isinstance(seed, bool):
        parts.append(f"seed {seed}")
    if _valid_dim(width) and _valid_dim(height):
        parts.append(f"{width}×{height}")
    if isinstance(gen_time, (int, float)) and not isinstance(gen_time, bool) and gen_time >= 0:
        parts.append(f"{float(gen_time):.1f}s")
    if not parts:
        return ""
    return "-# " + " • ".join(parts)


def prepare_card_texts(
    *,
    image,
    user_prompt: str,
    attribution: str | None = None,
    content_prefix: str = "",
    seed: int | None = None,
    width: int | None = None,
    height: int | None = None,
    gen_time: float | None = None,
) -> CardTextPlan:
    """Compute and budget every ``TextDisplay`` string to stay within Discord's 4000-char limit."""
    header = format_card_header(image, attribution)
    hint = format_tag_hint(getattr(image, "model", None))
    footer = ""

    # Guard against unexpectedly huge headers/attribution.
    base_fixed = len(hint) + len(footer)
    max_header = max(1, DISCORD_V2_MAX_TEXT_CHARS - base_fixed)
    if len(header) > max_header:
        header = truncate_on_word_boundary(header, max_header)

    fixed_len = len(header) + len(hint) + len(footer)

    raw_prompt = (user_prompt or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    hide_prompt = _hides_prompt_quote(image) or not raw_prompt
    stripped_prompt = "" if hide_prompt else strip_prompt_boilerplate(raw_prompt)
    single_line_prompt = "" if hide_prompt else _collapse_to_single_line(stripped_prompt)
    is_long_prompt = (not hide_prompt) and (
        len(raw_prompt) > PROMPT_CARD_PREVIEW_CHARS or stripped_prompt != raw_prompt
    )

    raw_preview = (
        ""
        if hide_prompt
        else truncate_on_word_boundary(single_line_prompt, PROMPT_CARD_PREVIEW_CHARS)
    )
    initial_collapsed = "" if hide_prompt else format_quoted_subtext(raw_preview)

    raw_prefix = (content_prefix or "").strip()
    if raw_prefix:
        available_for_prefix = max(
            0, DISCORD_V2_MAX_TEXT_CHARS - fixed_len - min(len(initial_collapsed), 600)
        )
        if is_long_prompt:
            available_for_prefix = min(available_for_prefix, _LONG_PROMPT_PREFIX_CAP)
        prefix = fit_subtext(raw_prefix, available_for_prefix)
    else:
        prefix = ""

    prompt_budget = max(0, DISCORD_V2_MAX_TEXT_CHARS - fixed_len - len(prefix))
    if hide_prompt or prompt_budget == 0:
        collapsed_prompt = ""
    else:
        collapsed_prompt = fit_quoted_subtext(raw_preview, prompt_budget)

    return CardTextPlan(
        prefix=prefix,
        header=header,
        collapsed_prompt=collapsed_prompt,
        hint=hint,
        footer=footer,
    )


def build_card_items(
    *,
    texts: CardTextPlan,
    media_filenames: Sequence[str],
    action_row: ui.ActionRow,
) -> list[ui.Item]:
    """Assemble top-level Components V2 items for a generation result card."""
    items: list[ui.Item] = []

    if media_filenames:
        gallery_items = [
            discord.MediaGalleryItem(media=f"attachment://{filename}")
            for filename in media_filenames
        ]
        items.append(ui.MediaGallery(*gallery_items))

    items.append(ui.TextDisplay(texts.header))

    if texts.prefix:
        items.append(ui.TextDisplay(texts.prefix))

    if texts.collapsed_prompt:
        items.append(ui.TextDisplay(texts.collapsed_prompt))

    if texts.hint:
        items.append(ui.TextDisplay(texts.hint))

    items.append(action_row)
    return items


def count_layout_components(view: ui.LayoutView) -> int:
    """Count all Components V2 items in ``view`` (matching Discord's 40-component cap)."""
    return len(tuple(view.walk_children()))


def total_text_display_chars(view: ui.LayoutView) -> int:
    """Return total character count across every ``ui.TextDisplay`` in ``view``."""
    return view.content_length()


def assert_card_within_limits(view: ui.LayoutView) -> None:
    """Validate Discord Components V2 component count, text length, ActionRow width, and labels."""
    total_components = count_layout_components(view)
    if total_components > DISCORD_V2_MAX_COMPONENTS:
        raise ValueError(
            f"Components V2 card has {total_components} components (max {DISCORD_V2_MAX_COMPONENTS})"
        )

    total_chars = total_text_display_chars(view)
    if total_chars > DISCORD_V2_MAX_TEXT_CHARS:
        raise ValueError(
            f"Components V2 card has {total_chars} text characters (max {DISCORD_V2_MAX_TEXT_CHARS})"
        )

    for item in view.walk_children():
        if isinstance(item, ui.ActionRow):
            if len(item.children) > DISCORD_ACTION_ROW_MAX_BUTTONS:
                raise ValueError(
                    f"ActionRow has {len(item.children)} items (max {DISCORD_ACTION_ROW_MAX_BUTTONS})"
                )
        elif isinstance(item, ui.DynamicItem):
            inner = getattr(item, "item", None)
            label = getattr(inner, "label", None)
            if isinstance(label, str) and len(label) > DISCORD_BUTTON_LABEL_MAX:
                raise ValueError(
                    f"Button label length {len(label)} exceeds {DISCORD_BUTTON_LABEL_MAX}"
                )
        elif isinstance(item, ui.Button):
            label = getattr(item, "label", None)
            if isinstance(label, str) and len(label) > DISCORD_BUTTON_LABEL_MAX:
                raise ValueError(
                    f"Button label length {len(label)} exceeds {DISCORD_BUTTON_LABEL_MAX}"
                )
