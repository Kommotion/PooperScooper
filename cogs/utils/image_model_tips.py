"""Per-model prompt style metadata, card styles, picker labels, and user-facing tips."""

from __future__ import annotations

from dataclasses import dataclass

from cogs.utils.image_models import DEFAULT_IMAGE_MODEL, Models

TAGS = "TAGS"
PLAIN = "PLAIN"

_DISCORD_LIMIT = 100


@dataclass(frozen=True)
class ModelCardStyle:
    """Visual metadata for a model's Components V2 result card."""

    accent_color: int
    emoji: str
    display_name: str
    short_name: str


MODEL_STYLE: dict[Models, str] = {
    Models.ONE_OBSESSION_ANIMA: PLAIN,
    Models.ANIME_WAI_ILLUSTRIOUS: TAGS,
    Models.ANIMA_AESTHETIC: PLAIN,
    Models.ONE_OBSESSION_ILLUSTRIOUS: TAGS,
    Models.MOSS_IMAGE_SFT: PLAIN,
    Models.ANIMA_GEM_29B_V2: PLAIN,
    Models.ANIMA_29B_P1_TURBO11: PLAIN,
    Models.KREA2_TURBO: PLAIN,
    Models.FLUX3_KLEIN_INT8: PLAIN,
    Models.REDCRAFT: PLAIN,
    Models.QWEN_IMAGE_21: PLAIN,
    Models.LUSTIFY: PLAIN,
    Models.KREA2_IDENTITY_EDIT: PLAIN,
    Models.KREA2_GENERAL_EDIT: PLAIN,
    Models.FLUX3_KLEIN_EDIT: PLAIN,
    Models.QWEN_IMAGE_21_EDIT: PLAIN,
    Models.ANIMA_REF_ADAPTER_V2_EDIT: PLAIN,
}

MODEL_CARD_STYLES: dict[Models, ModelCardStyle] = {
    Models.ANIME_WAI_ILLUSTRIOUS: ModelCardStyle(
        accent_color=0xF28C28,
        emoji="🟠",
        display_name="WAI Illustrious",
        short_name="WAI",
    ),
    Models.ANIMA_AESTHETIC: ModelCardStyle(
        accent_color=0x9B59B6,
        emoji="🟣",
        display_name="Anima Aesthetic",
        short_name="Anima",
    ),
    Models.ONE_OBSESSION_ANIMA: ModelCardStyle(
        accent_color=0x3498DB,
        emoji="🔵",
        display_name="One Obsession Anima",
        short_name="OneObsession Anima",
    ),
    Models.ONE_OBSESSION_ILLUSTRIOUS: ModelCardStyle(
        accent_color=0xF1C40F,
        emoji="🟡",
        display_name="One Obsession Illustrious",
        short_name="OneObsession",
    ),
    Models.MOSS_IMAGE_SFT: ModelCardStyle(
        accent_color=0x27AE60,
        emoji="🟢",
        display_name="MOSS-Image SFT",
        short_name="MOSS",
    ),
    Models.ANIMA_GEM_29B_V2: ModelCardStyle(
        accent_color=0xAB47BC,
        emoji="🟣",
        display_name="Anima-Gem-2.9B v3",
        short_name="Anima-Gem v3",
    ),
    Models.ANIMA_29B_P1_TURBO11: ModelCardStyle(
        accent_color=0xFFB300,
        emoji="🟡",
        display_name="Anima-2.9B Turbo 1.1",
        short_name="Anima Turbo 1.1",
    ),
    Models.KREA2_TURBO: ModelCardStyle(
        accent_color=0x2ECC71,
        emoji="🟢",
        display_name="Krea 2 Turbo",
        short_name="Krea 2",
    ),
    Models.FLUX3_KLEIN_INT8: ModelCardStyle(
        accent_color=0x00BCD4,
        emoji="🔵",
        display_name="FLUX 3 Klein INT8",
        short_name="FLUX 3 Klein",
    ),
    Models.REDCRAFT: ModelCardStyle(
        accent_color=0xE74C3C,
        emoji="🔴",
        display_name="RedCraft",
        short_name="RedCraft",
    ),
    Models.QWEN_IMAGE_21: ModelCardStyle(
        accent_color=0x6C5CE7,
        emoji="🟣",
        display_name="Qwen-Image 2.1",
        short_name="Qwen 2.1",
    ),
    Models.LUSTIFY: ModelCardStyle(
        accent_color=0xD81B60,
        emoji="🔴",
        display_name="LUSTIFY",
        short_name="LUSTIFY",
    ),
    Models.KREA2_IDENTITY_EDIT: ModelCardStyle(
        accent_color=0x546E7A,
        emoji="⚪",
        display_name="Identity Edit",
        short_name="Identity Edit",
    ),
    Models.KREA2_GENERAL_EDIT: ModelCardStyle(
        accent_color=0x16A085,
        emoji="🟢",
        display_name="Krea 2 General Edit",
        short_name="Krea 2 General",
    ),
    Models.FLUX3_KLEIN_EDIT: ModelCardStyle(
        accent_color=0x0097A7,
        emoji="🔵",
        display_name="FLUX 3 Klein Edit",
        short_name="FLUX 3 Edit",
    ),
    Models.QWEN_IMAGE_21_EDIT: ModelCardStyle(
        accent_color=0x5E35B1,
        emoji="🟣",
        display_name="Qwen-Image 2.1 Edit",
        short_name="Qwen 2.1 Edit",
    ),
    Models.ANIMA_REF_ADAPTER_V2_EDIT: ModelCardStyle(
        accent_color=0x8E24AA,
        emoji="🟣",
        display_name="Anima Ref Adapter v2",
        short_name="Anima Ref v2",
    ),
}

DEFAULT_MODEL_CARD_STYLE = ModelCardStyle(
    accent_color=0x72767D,
    emoji="⚪",
    display_name="Image Model",
    short_name="This model",
)

# Single source of truth for picker order, base labels, and descriptions.
# Default model goes first; remaining anime models follow, then general, then realism models.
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
        Models.ANIMA_GEM_29B_V2,
        "[Anime][NSFW] Anima-Gem-2.9B v3 (tags + English)",
        "Pure 2D Pixiv anime; hybrid tags + natural language (30 steps)",
    ),
    (
        Models.ANIMA_29B_P1_TURBO11,
        "[Anime][NSFW] Anima-2.9B Turbo 1.1 (fast, tags + English)",
        "Fast 8-step anime; hybrid tags + natural language",
    ),
    (
        Models.MOSS_IMAGE_SFT,
        "[General][SFW] MOSS-Image SFT",
        "Plain-English general prompts; detailed backgrounds & text (12 steps)",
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
    model.value: style.display_name for model, style in MODEL_CARD_STYLES.items()
}

MODEL_TIPS: dict[str, str] = {
    Models.ANIME_WAI_ILLUSTRIOUS.value: (
        "**Prompt Tips for WAI Illustrious**\n"
        "Reads **booru tags, not sentences** — think sticker labels, not a novel!\n"
        "• Comma-separate short tags; put your main subject first.\n"
        "• Write counts as tags like `1girl`, `2girls`, `multiple girls`, or `solo`.\n"
        "• Negative prompts work well here (CFG 5) — use them to block unwanted styles or extras.\n"
        "**Before:**\n"
        "> 2 anime girls in hip hop outfits at a rap battle in a grunge restroom\n"
        "**After:**\n"
        "> 2girls, multiple girls, hip hop fashion, rap battle, grunge, restroom"
    ),
    Models.ONE_OBSESSION_ILLUSTRIOUS.value: (
        "**Prompt Tips for One Obsession Illustrious**\n"
        "Another **booru-tag** Illustrious model, tuned for tall portrait shots (832×1216)!\n"
        "• Comma-separate short tags — outfits, expressions, poses, and framing tags shine.\n"
        "• Write counts as tags like `1girl`, `2girls`, `1boy`, or `solo`.\n"
        "• Negative prompts are active here (CFG 5), and defaults already guard hands and anatomy.\n"
        "**Before:**\n"
        "> an anime knight standing in the rain holding a glowing sword\n"
        "**After:**\n"
        "> 1girl, solo, knight, armor, glowing sword, rain, night, dramatic lighting"
    ),
    Models.ONE_OBSESSION_ANIMA.value: (
        "**Prompt Tips for One Obsession Anima**\n"
        "**Plain English works great** — describe your anime scene naturally!\n"
        "• Lead with who, what they're doing, setting, and lighting in normal sentences.\n"
        "• Sprinkle in a few booru tags like `2girls` or `solo` if you want tighter count or pose control.\n"
        "• Negative prompts work here (CFG 4), and default quality tags are already wired in.\n"
        "**Example:**\n"
        "> Two anime girls laughing on a neon-lit Tokyo rooftop at night, wind in their hair, vibrant colors"
    ),
    Models.ANIMA_AESTHETIC.value: (
        "**Prompt Tips for Anima Aesthetic**\n"
        "Reads **plain English** with a painterly anime look — paint the scene in normal words!\n"
        "• Describe subject, mood, color palette, and lighting; a few simple tags like `solo` or `rain` can help.\n"
        "• Its default quality prefix is just `masterpiece, best quality`, so there's no need to add quality tags yourself.\n"
        "• Negative prompts work (CFG 3.5) to steer away from styles or clutter you don't want.\n"
        "**Example:**\n"
        "> A lone witch reading by candlelight in a cozy wooden attic, soft pastel glow, rain on the window"
    ),
    Models.MOSS_IMAGE_SFT.value: (
        "**Prompt Tips for MOSS-Image SFT**\n"
        "Write **plain English sentences** — no tag soup needed! Great for detailed backgrounds, scenes, and **text in quotes**.\n"
        "• Describe the scene, lighting, composition, and mood naturally; put visible text in `\"quotes\"`.\n"
        "• Runs the 12-step Fast-12 path at CFG 1, so negative prompts are ignored — state what you want positively.\n"
        "• No default quality tags are added, so specify the art style you want (e.g. anime illustration).\n"
        "**Example:**\n"
        "> Anime-style illustration of a girl with short silver hair and a blue scarf on a rainy neon street at night, holding a clear umbrella beside a glowing pink sign reading \"OPEN\""
    ),
    Models.ANIMA_GEM_29B_V2.value: (
        "**Prompt Tips for Anima-Gem-2.9B v3**\n"
        "Pure 2D Pixiv-style anime using **hybrid prompts** — tags plus natural language!\n"
        "• Lead with lowercase Danbooru-style tags using **spaces** (not underscores), like `1girl`, `silver hair`, `blue scarf`.\n"
        "• Follow with 1–2 natural-language sentences for pose, lighting, and background.\n"
        "• `@artist` tags are supported; skip `score_` tags. Negative prompts work well here (30 steps, CFG 4).\n"
        "**Example:**\n"
        "> 1girl, solo, silver hair, blue scarf, rain, night, neon lights, she stands on a wet city street holding a clear umbrella with colorful reflections on the pavement"
    ),
    Models.ANIMA_29B_P1_TURBO11.value: (
        "**Prompt Tips for Anima-2.9B Turbo 1.1**\n"
        "Fast **8-step** anime model using **hybrid prompts** — tags plus natural language!\n"
        "• Start with lowercase Danbooru-style tags using **spaces** (not underscores), then add 1–2 natural-language sentences.\n"
        "• `@artist` tags are supported; skip `score_` tags — default quality tags are already wired in.\n"
        "• Runs distilled at CFG 1, so negative prompts are ignored — describe what you want positively.\n"
        "**Example:**\n"
        "> 1girl, solo, red hoodie, rooftops, sunset, she leans on a railing overlooking a glowing city skyline with warm wind blowing her hair"
    ),
    Models.KREA2_TURBO.value: (
        "**Prompt Tips for Krea 2 Turbo**\n"
        "Fast 8-step **plain English** realism — talk to it like a photographer!\n"
        "• Skip the negative prompt: it runs distilled at CFG 1, so negatives are ignored.\n"
        "• Call out camera feel, lighting, and textures (golden hour, 35mm film, shallow depth of field).\n"
        "• Short idea? Flip on **LLM prompt enhance** to flesh it out automatically (takes longer).\n"
        "**Example:**\n"
        "> Candid 35mm photo of a tabby cat napping on a sunny wooden windowsill, warm afternoon light"
    ),
    Models.FLUX3_KLEIN_INT8.value: (
        "**Prompt Tips for FLUX 3 Klein INT8**\n"
        "Distilled 16-step **plain English** model — crisp compositions when you're specific!\n"
        "• Negative prompts are ignored at CFG 1, so describe what *should* be there instead.\n"
        "• No built-in prompt enhancer runs here, so spell out the setting, lighting, and framing yourself.\n"
        "• Natural captions beat tag spam — keep details focused and concrete.\n"
        "**Example:**\n"
        "> Close-up photo of a traveler on a misty mountain trail at dusk, dark wool cloak, soft overcast light"
    ),
    Models.REDCRAFT.value: (
        "**Prompt Tips for RedCraft**\n"
        "RedCraft 2.3 is an alternate **Krea 2 fine-tune** on the same 8-step graph as Krea 2 Turbo — worth trying when Krea 2 Turbo results feel flat!\n"
        "• Runs at CFG 1, so negative prompts are ignored — put everything you want in the positive prompt.\n"
        "• Talk to it in **plain English** like a photographer: call out lighting, lens feel, and textures.\n"
        "• Supports **LLM prompt enhance** if you want a short idea fleshed out automatically (takes longer).\n"
        "**Example:**\n"
        "> Natural 50mm photo of a ceramicist shaping clay at a sunlit studio wheel, soft window light, shallow depth of field"
    ),
    Models.QWEN_IMAGE_21.value: (
        "**Prompt Tips for Qwen-Image 2.1**\n"
        "Fast 8-step **plain English** model with strong scene layout and **text rendering**!\n"
        "• Want words in the image? Put the exact text in `\"quotes\"` and say where it goes.\n"
        "• Runs distilled at CFG 1, so negative prompts are mostly ignored — state what you want positively.\n"
        "• Handles spatial layout well (left, right, foreground, background).\n"
        "**Example:**\n"
        "> A cozy coffee shop chalkboard sign reading \"FRESH BREW\" in neat white chalk, warm morning window light"
    ),
    Models.LUSTIFY.value: (
        "**Prompt Tips for LUSTIFY**\n"
        "**NSFW photoreal** model on the Krea 2 Turbo stack — write natural **plain English** captions!\n"
        "• Runs distilled at CFG 1 with zeroed-out negatives, so skip the negative prompt.\n"
        "• Describe pose, outfit, expression, lighting, and camera angle like a real photo caption.\n"
        "• Skip booru tag soup and buzzwords — natural sentences look much more realistic here.\n"
        "**Example:**\n"
        "> Natural candid portrait in warm bedroom window light, soft shadows, 50mm lens, shallow depth of field"
    ),
    Models.KREA2_IDENTITY_EDIT.value: (
        "**Prompt Tips for Identity Edit**\n"
        "Edits your **uploaded image** in place — write a direct instruction, not a fresh scene!\n"
        "• Say *what to change* and *what to keep* (outfit, background, lighting, art style).\n"
        "• Runs Turbo at CFG 1, so negative prompts aren't used — tell it what to add or replace.\n"
        "• Keep instructions clear and focused; one or two targeted edits work best.\n"
        "**Example:**\n"
        "> Change her jacket to worn red leather and set the background to a rainy neon street, keep her face and pose"
    ),
    Models.KREA2_GENERAL_EDIT.value: (
        "**Prompt Tips for Krea 2 General Edit**\n"
        "Powered by **Krea 2 Efficient Edit** for faster local edits on your uploaded image — untouched background pixels stay steady, and global edits auto-fall back to full frame!\n"
        "• Great for swapping props, changing environments, relighting, or shifting art styles.\n"
        "• Runs 8-step Turbo at CFG 1, so negative prompts are ignored — describe the target change directly.\n"
        "• For strict face or likeness preservation on people, pick **Krea 2 Identity** instead.\n"
        "**Example:**\n"
        "> Replace the wooden coffee table with a dark marble table and shift the lighting to warm golden hour"
    ),
    Models.FLUX3_KLEIN_EDIT.value: (
        "**Prompt Tips for FLUX 3 Klein Edit**\n"
        "Fast 16-step distilled **general image editor** with crisp spatial control!\n"
        "• Describe the edited result clearly in plain English, folding in the exact changes you want.\n"
        "• Runs distilled at CFG 1 with zeroed negatives — state what should appear rather than using negative prompts.\n"
        "• Works well for object swaps, lighting shifts, and cohesive scene edits.\n"
        "**Example:**\n"
        "> Place the ceramic mug on a rainy café windowsill at dusk with warm bokeh street lights outside"
    ),
    Models.QWEN_IMAGE_21_EDIT.value: (
        "**Prompt Tips for Qwen-Image 2.1 Edit**\n"
        "8-step Turbo editor built for **text editing, photo restoration, and transparent cutouts**!\n"
        "• Editing signs or labels? Put the exact replacement words in `\"quotes\"`.\n"
        "• Ask to remove the background for a clean transparent PNG cutout with alpha preserved.\n"
        "• Runs at CFG 1, so negative prompts are mostly ignored — write clear positive instructions.\n"
        "**Example:**\n"
        "> Change the shop sign text to \"OPEN LATE\" in warm neon letters, keeping the brick wall and lighting intact"
    ),
    Models.ANIMA_REF_ADAPTER_V2_EDIT.value: (
        "**Prompt Tips for Anima Ref Adapter v2**\n"
        "Restages an **anime character** from your reference image while keeping the pure 2D anime style!\n"
        "• Attach an anime character image as the reference, then describe **only the new scene and pose** in the instruction — no need to describe the character's look.\n"
        "• Hybrid tags with spaces plus a short sentence work best; quality tags are prepended automatically.\n"
        "• Runs 10-step turbo at CFG 1 (negative prompt is fixed) and outputs a portrait at 832×1216.\n"
        "**Example:**\n"
        "> 1girl, solo, full body, sitting at a sunny window cafe holding a warm mug of coffee, smiling at viewer"
    ),
}

TIPS_FALLBACK = (
    "**Prompt Tips**\n"
    "Describe who, what, where, and the mood clearly. For Illustrious/WAI models, "
    "use comma-separated booru tags like `2girls` and `solo` instead of full sentences; "
    "for Anima and realism models, plain English works great!"
)


def _resolve_model(model: Models | str | None) -> Models | None:
    if isinstance(model, Models):
        return model
    if model is None:
        return None
    raw = getattr(model, "value", model)
    if not isinstance(raw, str):
        raw = str(raw)
    key = raw.strip().lower()
    if not key:
        return None
    try:
        return Models(key)
    except ValueError:
        return None


def get_model_card_style(model: Models | str | None) -> ModelCardStyle:
    """Return accent colour, circle emoji, display name, and short name for ``model``."""
    resolved = _resolve_model(model)
    if resolved is not None and resolved in MODEL_CARD_STYLES:
        return MODEL_CARD_STYLES[resolved]
    if isinstance(model, str) and model.strip():
        label = model.strip()
        return ModelCardStyle(
            accent_color=DEFAULT_MODEL_CARD_STYLE.accent_color,
            emoji=DEFAULT_MODEL_CARD_STYLE.emoji,
            display_name=label,
            short_name=label,
        )
    return DEFAULT_MODEL_CARD_STYLE


def is_tag_style_model(model: Models | str | None) -> bool:
    """True only when ``model`` uses booru-tag prompting."""
    resolved = _resolve_model(model)
    return resolved is not None and MODEL_STYLE.get(resolved) == TAGS


def model_style_label(model: Models | str | None) -> str:
    """Short human-readable style label: ``tags`` or ``plain English``."""
    return "tags" if is_tag_style_model(model) else "plain English"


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
    if base.endswith(")"):
        return base[:_DISCORD_LIMIT]
    suffix = " (tags)" if MODEL_STYLE.get(model) == TAGS else " (plain English)"
    return f"{base}{suffix}"[:_DISCORD_LIMIT]


def picker_description(model: Models) -> str:
    """Return the picker description, truncated to Discord's 100-char limit."""
    _, description = _PICKER_BY_MODEL[model]
    return description[:_DISCORD_LIMIT]
