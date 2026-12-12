"""Per-model prompt style metadata, picker labels, and user-facing tips."""

from __future__ import annotations

from cogs.utils.image_models import DEFAULT_IMAGE_MODEL, Models

TAGS = "TAGS"
PLAIN = "PLAIN"

_DISCORD_LIMIT = 100

MODEL_STYLE: dict[Models, str] = {
    Models.ONE_OBSESSION_ANIMA: PLAIN,
    Models.ANIME_WAI_ILLUSTRIOUS: TAGS,
    Models.ANIMA_AESTHETIC: PLAIN,
    Models.ONE_OBSESSION_ILLUSTRIOUS: TAGS,
    Models.KREA2_TURBO: PLAIN,
    Models.FLUX3_KLEIN_INT8: PLAIN,
    Models.REDCRAFT: PLAIN,
    Models.QWEN_IMAGE_21: PLAIN,
    Models.LUSTIFY: PLAIN,
}

# Single source of truth for picker order, base labels, and descriptions.
# Default model goes first; remaining anime models follow, then realism models.
PICKER_MODELS: list[tuple[Models, str, str]] = [
    (
        DEFAULT_IMAGE_MODEL,
        "[Anime][NSFW] One Obsession Anima",
        "One Obsession Anima v5.0",
    ),
    (
        Models.ANIME_WAI_ILLUSTRIOUS,
        "[Anime][NSFW] WAI Illustrious",
        "WAI Illustrious SDXL anime",
    ),
    (
        Models.ANIMA_AESTHETIC,
        "[Anime][NSFW] Anima Aesthetic",
        "Base Anima aesthetic v1.1",
    ),
    (
        Models.ONE_OBSESSION_ILLUSTRIOUS,
        "[Anime][NSFW] One Obsession Illustrious",
        "One Obsession v24 Illustrious",
    ),
    (
        Models.KREA2_TURBO,
        "[Realism][SFW] Krea 2 Turbo",
        "Krea 2 Turbo INT8 (~8 steps)",
    ),
    (
        Models.FLUX3_KLEIN_INT8,
        "[Realism][SFW] FLUX 3 Klein INT8",
        "FLUX 3 Klein distilled INT8 (16 steps)",
    ),
    (
        Models.REDCRAFT,
        "[Realism][SFW] RedCraft",
        "RedCraft 2.3 Krea2 INT8/INT4/FP8",
    ),
    (
        Models.QWEN_IMAGE_21,
        "[Realism][SFW] Qwen-Image 2.1",
        "Qwen-Image 2.1 turbo INT8 (8 steps)",
    ),
    (
        Models.LUSTIFY,
        "[Realism][NSFW] LUSTIFY",
        "LUSTIFY v10 Krea 2 Turbo INT8 (8 steps)",
    ),
]

_PICKER_BY_MODEL: dict[Models, tuple[str, str]] = {
    model: (label, description) for model, label, description in PICKER_MODELS
}

_MODEL_DISPLAY_NAMES: dict[str, str] = {
    Models.ONE_OBSESSION_ANIMA.value: "One Obsession Anima",
    Models.ANIME_WAI_ILLUSTRIOUS.value: "WAI Illustrious",
    Models.ANIMA_AESTHETIC.value: "Anima Aesthetic",
    Models.ONE_OBSESSION_ILLUSTRIOUS.value: "One Obsession Illustrious",
    Models.KREA2_TURBO.value: "Krea 2 Turbo",
    Models.FLUX3_KLEIN_INT8.value: "FLUX 3 Klein INT8",
    Models.REDCRAFT.value: "RedCraft",
    Models.QWEN_IMAGE_21.value: "Qwen-Image 2.1",
    Models.LUSTIFY.value: "LUSTIFY",
}

_TAGS_TIPS_TEMPLATE = (
    "**Prompt Tips for {model_name}**\n"
    "This model reads **booru tags, not sentences** — think sticker labels, not a novel!\n"
    "• **Comma-separate short tags** instead of writing full English sentences.\n"
    "• **Write counts as tags** like `2girls`, `multiple girls`, or `3girls` (and `solo` for one).\n"
    "• **Before:** `2 anime girls in hip hop outfits at a rap battle in a grunge restroom`\n"
    "• **After:** `2girls, multiple girls, hip hop fashion, rap battle, grunge, restroom`"
)

_PLAIN_TIPS_TEMPLATE = (
    "**Prompt Tips for {model_name}**\n"
    "**Plain English works great here** — just tell the bot what you want to see!\n"
    "• Be specific about **who, what, where, and mood**.\n"
    "• Say how many people you want in normal words like `two girls`.\n"
    "• Mix in details like **clothing, setting, and lighting** to dial in the vibe."
)

TIPS_FALLBACK = (
    "**Prompt Tips**\n"
    "Describe who, what, where, and the mood clearly. For Illustrious/WAI models, "
    "use comma-separated booru tags like `2girls, multiple girls` instead of full sentences; "
    "for Anima and realism models, plain English works great!"
)


def _build_model_tips() -> dict[str, str]:
    tips: dict[str, str] = {}
    for model, style in MODEL_STYLE.items():
        display_name = _MODEL_DISPLAY_NAMES.get(model.value, model.value)
        template = _TAGS_TIPS_TEMPLATE if style == TAGS else _PLAIN_TIPS_TEMPLATE
        tips[model.value] = template.format(model_name=display_name)
    return tips


MODEL_TIPS: dict[str, str] = _build_model_tips()


def get_model_tips(model: Models | str | None) -> str:
    """Return prompt tips for ``model``, or ``TIPS_FALLBACK`` for unknown/empty keys."""
    if model is None:
        return TIPS_FALLBACK
    raw = getattr(model, "value", model)
    if not isinstance(raw, str):
        raw = str(raw)
    key = raw.strip().lower()
    if not key:
        return TIPS_FALLBACK
    return MODEL_TIPS.get(key, TIPS_FALLBACK)


def picker_label(model: Models) -> str:
    """Return the picker label with style suffix, truncated to Discord's 100-char limit."""
    base, _ = _PICKER_BY_MODEL[model]
    suffix = " (tags)" if MODEL_STYLE.get(model) == TAGS else " (plain English)"
    return f"{base}{suffix}"[:_DISCORD_LIMIT]


def picker_description(model: Models) -> str:
    """Return the picker description, truncated to Discord's 100-char limit."""
    _, description = _PICKER_BY_MODEL[model]
    return description[:_DISCORD_LIMIT]
