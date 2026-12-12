"""Components V2 result card layout, formatting, and Discord limit helpers."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from io import BytesIO
from typing import Sequence

import discord
from discord import ui
from PIL import Image as PILImage

from cogs.utils.image_model_tips import (
    ModelCardStyle,
    get_model_card_style,
    is_tag_style_model,
    model_style_label,
)
from cogs.utils.image_models import Models

PROMPT_CARD_PREVIEW_CHARS = 300
DISCORD_V2_MAX_COMPONENTS = 40
DISCORD_V2_MAX_TEXT_CHARS = 4000
DISCORD_ACTION_ROW_MAX_BUTTONS = 5
DISCORD_BUTTON_LABEL_MAX = 80
SHOW_FULL_PROMPT_LABEL = "Show full prompt"
SHOW_LESS_PROMPT_LABEL = "Show less"
_LONG_PROMPT_PREFIX_CAP = 1500
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


@dataclass(frozen=True)
class CardTextPlan:
    """Budgeted text blocks for a Components V2 generation result card."""

    prefix: str
    header: str
    collapsed_prompt: str
    expanded_prompt: str
    has_prompt_toggle: bool
    hint: str
    footer: str


def _valid_dim(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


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


def format_prompt_quote(text: str) -> str:
    """Format a user prompt as a markdown quote with every line prefixed by ``> ``."""
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return ""
    return "\n".join(f"> {line}" for line in normalized.split("\n"))


def fit_quoted_prompt(text: str, max_quoted_chars: int) -> str:
    """Quote ``text`` (``> `` per line) and cap its total length at ``max_quoted_chars``."""
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized or max_quoted_chars <= 0:
        return ""
    full_quote = format_prompt_quote(normalized)
    if len(full_quote) <= max_quoted_chars:
        return full_quote

    out_lines: list[str] = []
    used = 0
    for line in normalized.split("\n"):
        prefix = "> " if not out_lines else "\n> "
        needed = len(prefix) + len(line)
        if used + needed <= max_quoted_chars:
            out_lines.append(f"> {line}")
            used += needed
            continue

        remaining = max_quoted_chars - used - len(prefix)
        if remaining >= 2:
            clipped = truncate_on_word_boundary(line, remaining)
            out_lines.append(f"> {clipped}")
        elif out_lines:
            if not out_lines[-1].endswith("…"):
                if used + 1 <= max_quoted_chars:
                    out_lines[-1] = out_lines[-1].rstrip() + "…"
                else:
                    prev_body = out_lines[-1][2:]
                    out_lines[-1] = "> " + truncate_on_word_boundary(
                        prev_body, max(1, len(prev_body) - 1)
                    )
        else:
            out_lines.append("> …" if max_quoted_chars >= 3 else "…"[:max_quoted_chars])
        break

    result = "\n".join(out_lines)
    if len(result) > max_quoted_chars:
        result = result[: max(0, max_quoted_chars - 1)] + "…" if max_quoted_chars >= 1 else ""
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


def format_card_header(image, attribution: str | None = None) -> str:
    """Build the card header line with requester/caption semantics and model chip."""
    model = getattr(image, "model", None)
    style = get_model_card_style(model)
    style_label = model_style_label(model)
    chip = f"{style.emoji} **{style.display_name} · {style_label}**"

    who = _resolve_who(image, attribution)
    label = getattr(image, "caption_label", "") or ""
    if label:
        lead = f"{label} — {who}" if who else label
        return f"{lead} {chip}"
    if _hides_prompt_quote(image):
        lead = f"**Halloweenify** — {who}" if who else "**Halloweenify**"
        return f"{lead} {chip}"
    if model == Models.KREA2_IDENTITY_EDIT:
        lead = f"**Edit** — {who}" if who else "**Edit**"
        return f"{lead} {chip}"
    return f"{who} {chip}" if who else chip


def format_tag_hint(model) -> str:
    """Return the tag-model hint line, or empty string for plain-English models."""
    if not is_tag_style_model(model):
        return ""
    style = get_model_card_style(model)
    return f"-# 💡 {style.short_name} follows tags better than sentences. Tap **Tips** for examples."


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
    footer = format_card_footer(seed=seed, width=width, height=height, gen_time=gen_time)

    # Guard against unexpectedly huge headers/attribution.
    base_fixed = len(hint) + len(footer)
    max_header = max(1, DISCORD_V2_MAX_TEXT_CHARS - base_fixed)
    if len(header) > max_header:
        header = truncate_on_word_boundary(header, max_header)

    fixed_len = len(header) + len(hint) + len(footer)

    raw_prompt = (user_prompt or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    hide_prompt = _hides_prompt_quote(image) or not raw_prompt
    is_long_prompt = (not hide_prompt) and len(raw_prompt) > PROMPT_CARD_PREVIEW_CHARS

    raw_preview = (
        ""
        if hide_prompt
        else (
            truncate_on_word_boundary(raw_prompt, PROMPT_CARD_PREVIEW_CHARS)
            if is_long_prompt
            else raw_prompt
        )
    )
    initial_collapsed = "" if hide_prompt else format_prompt_quote(raw_preview)

    raw_prefix = (content_prefix or "").strip()
    if raw_prefix:
        available_for_prefix = max(
            0, DISCORD_V2_MAX_TEXT_CHARS - fixed_len - min(len(initial_collapsed), 600)
        )
        if is_long_prompt:
            available_for_prefix = min(available_for_prefix, _LONG_PROMPT_PREFIX_CAP)
        prefix = truncate_on_word_boundary(raw_prefix, available_for_prefix)
    else:
        prefix = ""

    prompt_budget = max(0, DISCORD_V2_MAX_TEXT_CHARS - fixed_len - len(prefix))
    if hide_prompt or prompt_budget == 0:
        collapsed_prompt = ""
        expanded_prompt = ""
        has_prompt_toggle = False
    else:
        collapsed_prompt = fit_quoted_prompt(raw_preview, prompt_budget)
        if is_long_prompt:
            expanded_prompt = fit_quoted_prompt(raw_prompt, prompt_budget)
            has_prompt_toggle = expanded_prompt != collapsed_prompt
        else:
            expanded_prompt = collapsed_prompt
            has_prompt_toggle = False

    return CardTextPlan(
        prefix=prefix,
        header=header,
        collapsed_prompt=collapsed_prompt,
        expanded_prompt=expanded_prompt,
        has_prompt_toggle=has_prompt_toggle,
        hint=hint,
        footer=footer,
    )


def build_card_container(
    *,
    style: ModelCardStyle,
    texts: CardTextPlan,
    media_filenames: Sequence[str],
    action_row: ui.ActionRow,
    prompt_toggle_button: ui.Button | None = None,
) -> tuple[ui.Container, ui.TextDisplay | None]:
    """Assemble the single ``ui.Container`` for a generation result card."""
    children: list[ui.Item] = []

    if texts.prefix:
        children.append(ui.TextDisplay(texts.prefix))

    children.append(ui.TextDisplay(texts.header))

    prompt_display: ui.TextDisplay | None = None
    if texts.collapsed_prompt:
        prompt_display = ui.TextDisplay(texts.collapsed_prompt)
        if texts.has_prompt_toggle and prompt_toggle_button is not None:
            children.append(ui.Section(prompt_display, accessory=prompt_toggle_button))
        else:
            children.append(prompt_display)

    if media_filenames:
        gallery_items = [
            discord.MediaGalleryItem(media=f"attachment://{filename}")
            for filename in media_filenames
        ]
        children.append(ui.MediaGallery(*gallery_items))

    if texts.hint:
        children.append(ui.TextDisplay(texts.hint))

    children.append(ui.Separator())
    children.append(action_row)

    if texts.footer:
        children.append(ui.TextDisplay(texts.footer))

    container = ui.Container(*children, accent_colour=style.accent_color)
    return container, prompt_display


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
