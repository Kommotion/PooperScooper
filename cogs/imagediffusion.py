import asyncio
import copy
from io import BytesIO
import random
import re
import time
import typing
import unicodedata
from typing import Literal, Optional
import discord
import logging
from enum import Enum, StrEnum
from discord.ext import commands, tasks
from discord.ext.commands import Cog
from discord import app_commands, ui
from cogs.utils.identity_edit import (
    AVATAR_EDIT_SIZE,
    HALLOWEEN_FRAMES,
    apply_halloween_frame,
    build_identity_edit_creation,
    enqueue_identity_edit,
    normalize_halloween_frame,
    resolve_identity_edit_source,
    static_png_avatar,
)
from cogs.utils.image_models import (
    DEFAULT_IMAGE_MODEL,
    Models,
    NsfwLevel,
    ImageCreation,
    BackgroundImage,
    ComfyWaiIllustriousModel,
    ComfyAnimaAestheticModel,
    ComfyOneObsessionIllustriousModel,
    ComfyOneObsessionAnimaModel,
    ComfyMossImageSftModel,
    ComfyAnimaGem29BV2Model,
    ComfyAnima29BP1Turbo11Model,
    ComfyKrea2TurboModel,
    ComfyFlux3KleinInt8Model,
    ComfyRedCraftModel,
    ComfyQwenImage21Model,
    ComfyLustifyKrea2Model,
    ComfyKrea2IdentityEditModel,
    ComfyKrea2GeneralEditModel,
    ComfyFlux3KleinEditModel,
    ComfyQwenImage21EditModel,
    ComfyAnimaRefAdapterV2EditModel,
    is_edit_model,
    sample_facts_for_image,
    _optional_guild_id,
)
from cogs.utils.image_model_tips import (
    PICKER_MODELS,
    get_model_card_style,
    get_model_tips,
    picker_description,
    picker_label,
)
from cogs.utils.image_result_card import (
    PROMPT_CARD_PREVIEW_CHARS,
    assert_card_within_limits,
    build_card_items,
    extract_real_seed,
    prepare_card_texts,
    resolve_image_dimensions,
)
from PIL import Image as PILImage
from cogs.utils import comfy_client
from cogs.utils.config import load_config
from cogs.utils.server_config import get_guild_config

log = logging.getLogger(__name__)

# asyncio / Comfy wait budgets (seconds). LLM TextGenerate on Krea-family can run long.
GENERATION_TIMEOUT_SEC = 600
GENERATION_TIMEOUT_LLM_ENHANCE_SEC = 1800  # 30 min — enhance + sample
# Added only to the outer asyncio.wait_for. The Comfy wait stays on the budget
# above, then interrupts the prompt and deletes files. This grace lets that
# cleanup finish before the outer wait cancels the worker.
GENERATION_CANCEL_GRACE_SEC = 60
# Max chars for short prompt previews in queued/error messages.
PROMPT_PREVIEW_MAX_CHARS = 160
# Discord embed field value limit.
DISCORD_EMBED_FIELD_MAX = 1024


# Guardrails shared by every /halloweenify costume. The costume line is appended.
HALLOWEENIFY_BASE_PROMPT = (
    "Transform this into a spooky Halloween version of the same picture. "
    "Keep the same subject, identity, face, pose, and composition, recognizable and fun. "
    "Use Halloween night lighting with glowing jack-o'-lanterns, bats, and a full moon. "
    "Not gory, no blood, no nudity."
)
# One instruction for every costume and every AI edit. Appended to the built prompt.
# The edit must stay the original picture plus a Halloween element.
HALLOWEENIFY_STYLE_PRESERVATION = (
    "Edit the original image in place and preserve its art style exactly: "
    "anime stays anime, cartoon stays cartoon, pixel art stays pixel art, and a photo stays a photo. "
    "Keep the same character identity, face, pose, composition, framing, and color palette. "
    "Add only the Halloween element on top of this same picture. Do not generate a new picture."
)
# Krea 2 Identity Edit samples an empty latent, so KSampler denoise does not keep
# the source (lowering it would keep empty-latent noise). The fidelity dial is
# ref_boost: higher clings harder to the original. The v2 workflow default is 2
# (8 steps, CFG 1). 6 is 3x that default and stays under the over-copy cliff near 10.
# TODO: re-tune HALLOWEENIFY_EDIT_STRENGTH for Identity Edit LoRA v2 before next Halloween.
HALLOWEENIFY_EDIT_STRENGTH = 6.0
# Older name for the guardrail text. The full job prompt is build_halloweenify_prompt().
HALLOWEENIFY_PROMPT = HALLOWEENIFY_BASE_PROMPT
HALLOWEENIFY_SIZE = AVATAR_EDIT_SIZE
HALLOWEENIFY_DETAILS_MAX = 200
HALLOWEENIFY_AVATAR_FILENAME = "halloweenify_avatar.png"


def halloweenify_enabled_from_config() -> bool:
    """True only when config.json sets halloween_enabled. Any read error hides the command."""
    try:
        return bool(load_config().halloween_enabled)
    except Exception:
        log.error("Could not read halloween_enabled; hiding /halloweenify")
        return False


# Follows config.json halloween_enabled. Missing key or a read error leaves
# /halloweenify off the app command tree. Nothing else in this cog has to change.
HALLOWEENIFY_ENABLED = halloweenify_enabled_from_config()
QUEUE_FULL_MESSAGE = "The image queue is full right now, try again in a minute."
# Pending jobs waiting on the serial worker. Only one generation runs at a time.
IMAGE_QUEUE_MAXSIZE = 30
IMAGE_COUNT_MIN = 1
IMAGE_COUNT_MAX = 4
_SEED_MODULUS = 1 << 64


def _normalize_image_count(count) -> int:
    """Validate and clamp /imagegen generate count into [1, 4] (None -> 1)."""
    if count is None or isinstance(count, bool):
        return IMAGE_COUNT_MIN
    try:
        value = int(count)
    except (TypeError, ValueError):
        return IMAGE_COUNT_MIN
    return max(IMAGE_COUNT_MIN, min(IMAGE_COUNT_MAX, value))


def _clone_image_for_seed(image: ImageCreation, seed: int) -> ImageCreation:
    """Create a shallow per-image copy for sequential multi-image generation."""
    sub_image = copy.copy(image)
    sub_image.requested_seed = seed % _SEED_MODULUS
    sub_image.generation_settings = None
    sub_image.count = 1
    return sub_image

# Costume key -> sentence appended to the base prompt. "random" is not a costume.
HALLOWEENIFY_COSTUMES = {
    "vampire": "an elegant vampire with a high-collared cape, pale makeup, and small fangs",
    "witch": "a classic witch with a pointed hat, dark cloak, and a broom",
    "skeleton": "a skeleton costume with bone-white face paint and a black suit",
    "zombie": "a friendly zombie with pale green makeup, messy hair, and torn clothes",
    "pumpkin king": "a pumpkin king with a carved jack-o'-lantern crown, a regal cape, and candlelight",
    "werewolf": "a werewolf with furred ears, a moonlit cloak, and light facial fur",
    "ghost": "a friendly ghost in a flowing white sheet with a soft glow",
}
HALLOWEENIFY_PRESET_ORDER = tuple(HALLOWEENIFY_COSTUMES)
_MENTION_RE = re.compile(
    r"<@!?\d+>|<@&\d+>|<#\d+>|(?<!\w)@(?:everyone|here)\b",
    re.IGNORECASE,
)
_WORD_BOUNDARY_SLACK = 40


def app_commands_for_tree(commands):
    """Drop /halloweenify before discord.py attaches cog commands to the tree.

    ``cog_load`` runs before those commands are added, so a disabled command
    never becomes global or guild-scoped.
    """
    if HALLOWEENIFY_ENABLED:
        return list(commands)
    return [command for command in commands if getattr(command, "name", None) != "halloweenify"]


def halloweenify_preset_label(preset: str) -> str:
    """Display name for a costume key, e.g. ``pumpkin king`` -> ``Pumpkin King``."""
    return " ".join(part.capitalize() for part in str(preset).split())


def _normalize_halloween_preset(preset) -> str:
    """Return a costume key or ``random``. Raise ValueError when it is unknown."""
    key = "random" if preset is None else str(preset).strip().lower()
    if key in {"", "random"}:
        return "random"
    if key not in HALLOWEENIFY_COSTUMES:
        raise ValueError(f"unknown halloween costume: {preset}")
    return key


def sanitize_halloween_details(text: str | None) -> str:
    """Clean optional /halloweenify details. Empty means the line is omitted.

    Strips Discord mentions, drops control characters, collapses whitespace,
    and caps the result at 200 characters, on a word boundary when one is close.
    """
    if text is None:
        return ""
    cleaned = _MENTION_RE.sub(" ", str(text))
    cleaned = "".join(" " if unicodedata.category(ch) == "Cc" else ch for ch in cleaned)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) <= HALLOWEENIFY_DETAILS_MAX:
        return cleaned
    window = cleaned[:HALLOWEENIFY_DETAILS_MAX]
    space = window.rfind(" ")
    if space >= 0 and (HALLOWEENIFY_DETAILS_MAX - space) <= _WORD_BOUNDARY_SLACK:
        window = window[:space]
    return window.rstrip()


def build_halloweenify_prompt(preset, details=None, rng=None) -> tuple[str, str]:
    """Return ``(resolved_preset, prompt)`` for a halloweenify job.

    ``preset`` is a costume key or ``random``. ``random`` picks one of the seven
    costumes. Pass ``rng`` (a ``random.Random``) to make that pick repeatable.
    Sanitized ``details`` are appended as ``Extra details: ...`` when anything
    is left after cleaning. ``HALLOWEENIFY_STYLE_PRESERVATION`` is always
    appended so every costume is an edit of the original picture.
    """
    key = _normalize_halloween_preset(preset)
    if key == "random":
        chooser = rng if rng is not None else random
        key = chooser.choice(HALLOWEENIFY_PRESET_ORDER)
    description = HALLOWEENIFY_COSTUMES[key]
    prompt = f"{HALLOWEENIFY_BASE_PROMPT} Costume: {description}."
    extra = sanitize_halloween_details(details)
    if extra:
        prompt = f"{prompt} Extra details: {extra}"
    return key, f"{prompt} {HALLOWEENIFY_STYLE_PRESERVATION}"


def build_halloweenify_image(
    source_bytes: bytes,
    interaction,
    preset: str = "random",
    details: str | None = None,
    rng=None,
    *,
    filename: str = HALLOWEENIFY_AVATAR_FILENAME,
    width: int = HALLOWEENIFY_SIZE,
    height: int = HALLOWEENIFY_SIZE,
    frame: str | None = None,
) -> ImageCreation:
    """Identity-edit job. ``preset`` is resolved once and stored on the image."""
    if not source_bytes:
        raise ValueError("halloweenify requires the caller's avatar bytes")
    resolved, prompt = build_halloweenify_prompt(preset, details, rng=rng)
    label = halloweenify_preset_label(resolved)
    creation = build_identity_edit_creation(
        (source_bytes, filename, width, height),
        interaction,
        prompt,
        model=Models.KREA2_IDENTITY_EDIT,
        caption_label=f"**Halloweenify** ({label})",
        retain_source=True,
        preset=label,
        details=sanitize_halloween_details(details),
        edit_strength=HALLOWEENIFY_EDIT_STRENGTH,
    )
    creation.halloween_frame = frame or ""
    return creation


def _png_file(data: bytes, filename: str) -> discord.File:
    """A PNG attachment. Non-PNG bytes are re-encoded so the name matches the file."""
    buffer = BytesIO()
    try:
        with PILImage.open(BytesIO(data)) as image:
            image.convert("RGBA").save(buffer, format="PNG")
    except Exception:
        buffer = BytesIO(data)
    buffer.seek(0)
    return discord.File(buffer, filename=filename)


def halloweenify_result_files(
    source_bytes: bytes | None,
    result: PILImage.Image,
    frame: str | None = None,
) -> list[discord.File]:
    """Original first, then the framed result. ``frame`` is drawn on the result only."""
    image = result
    if frame:
        try:
            image = apply_halloween_frame(result, frame)
        except Exception:
            log.warning("Could not draw Halloween frame %s", frame, exc_info=True)
            image = result
    files: list[discord.File] = []
    if source_bytes:
        files.append(_png_file(source_bytes, "original.png"))
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    buffer.seek(0)
    files.append(discord.File(buffer, filename="halloweenified.png"))
    return files


def release_source_bytes(image: ImageCreation) -> None:
    """Drop image-edit uploads after the result exists. Halloweenify keeps them."""
    if is_edit_model(image.model) and not image.retain_source:
        image.source_image_bytes = None


def generation_caption(image: ImageCreation, preview: str, attribution: str | None = None) -> str:
    """Public caption above the image.

    ``attribution`` replaces the user mention. Slash commands omit it and use
    ``image.interaction.user.mention``. Inbox jobs pass plain text so the
    caption does not ping anyone.
    """
    who = attribution if attribution else image.interaction.user.mention
    label = getattr(image, "caption_label", "") or ""
    if label:
        return f"{label} — {who}"
    if image.model == Models.KREA2_IDENTITY_EDIT and image.retain_source:
        return f"**Halloweenify** — {who}"
    if is_edit_model(image.model):
        return f"**Edit:** {preview} — `{image.model}` — {who}"
    return f"**{preview} — `{image.model}` — {who}**"


def _image_diffusion_from(interaction):
    """The ImageDiffusion cog on this interaction's client, or None."""
    client = getattr(interaction, "client", None)
    getter = getattr(client, "get_cog", None)
    if not callable(getter):
        return None
    return getter("ImageDiffusion")


async def _ignore_discord_http(
    awaitable,
    *,
    expired: str,
    failed: str,
    expired_debug: bool = False,
) -> None:
    """Await a Discord call. NotFound and HTTPException are logged, not raised."""
    try:
        await awaitable
    except discord.NotFound as exc:
        if expired_debug:
            log.debug("%s: %s", expired, exc)
        else:
            log.info("%s: %s", expired, exc)
    except discord.HTTPException as exc:
        log.info("%s: %s", failed, exc)


async def _respond_quietly(interaction, *args, **kwargs) -> None:
    """Send a button reply. Follow up only after the interaction was acknowledged."""
    response = getattr(interaction, "response", None)
    if response is None:
        return
    is_done = getattr(response, "is_done", None)
    if callable(is_done) and is_done():
        followup = getattr(interaction, "followup", None)
        if followup is None:
            return
        send = followup.send(*args, **kwargs)
    else:
        send = response.send_message(*args, **kwargs)
    await _ignore_discord_http(
        send,
        expired="Image button interaction expired",
        failed="Image button response failed",
    )


async def _reject_missing_image_cog(interaction) -> None:
    await _respond_quietly(
        interaction,
        "Image generation is unavailable right now.",
        ephemeral=True,
    )


def _record_stats(bot, method_name, *args, **kwargs) -> None:
    """Forward one aggregate to WeeklyStats. A missing cog or a stats error is ignored."""
    try:
        getter = getattr(bot, "get_cog", None)
        if not callable(getter):
            return
        cog = getter("WeeklyStats")
        if cog is None:
            return
        method = getattr(cog, method_name, None)
        if not callable(method):
            return
        method(*args, **kwargs)
    except Exception:
        log.debug("weekly stats hook %s failed", method_name, exc_info=True)


_EDIT_MODEL_STATS_MODE: dict[Models, str] = {
    Models.KREA2_IDENTITY_EDIT: "identity_edit",
    Models.KREA2_GENERAL_EDIT: "general_edit",
    Models.FLUX3_KLEIN_EDIT: "flux3_klein_edit",
    Models.QWEN_IMAGE_21_EDIT: "qwen_image_21_edit",
    Models.ANIMA_REF_ADAPTER_V2_EDIT: "anima_ref_adapter_v2_edit",
}


def _imagegen_stats_kwargs(image, *, seconds, success: bool) -> dict:
    """Counters for one generation. Prompt text is intentionally left out."""
    model = getattr(image, "model", None)
    model_name = getattr(model, "value", None) or (str(model) if model is not None else "")
    width = getattr(image, "output_width", None)
    height = getattr(image, "output_height", None)
    edit_mode = None
    if is_edit_model(model):
        edit_mode = _EDIT_MODEL_STATS_MODE.get(model, "edit")
        if width is None:
            width = getattr(image, "edit_width", None)
        if height is None:
            height = getattr(image, "edit_height", None)
    elif getattr(image, "source_image_bytes", None):
        edit_mode = "img2img"
    steps = None
    sampler = None
    loras: tuple[str, ...] = ()
    try:
        steps, sampler, loras = sample_facts_for_image(image)
        loras = tuple(loras or ())
    except Exception:
        log.debug("imagegen stats could not read the workflow sampler")
        steps, sampler, loras = None, None, ()
    measured = seconds if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) else None
    return {
        "model": model_name,
        "loras": loras,
        "edit_mode": edit_mode,
        "width": width,
        "height": height,
        "steps": steps,
        "sampler": sampler,
        "seconds": measured,
        "success": success,
    }


def _record_image_result(bot, image, *, seconds, success: bool) -> None:
    guild_id = _optional_guild_id(getattr(image, "guild_id", None))
    if guild_id is None:
        interaction = getattr(image, "interaction", None)
        guild_id = (
            _optional_guild_id(getattr(interaction, "guild_id", None))
            if interaction is not None
            else None
        )
    if guild_id is None:
        return
    _record_stats(
        bot,
        "record_imagegen",
        guild_id,
        **_imagegen_stats_kwargs(image, seconds=seconds, success=success),
    )


def build_generation_card(
    image: ImageCreation,
    *,
    positive: str,
    negative: str,
    gen_time: float,
    author_id: int,
    guild_id: int | None,
    attribution: str | None = None,
    content_prefix: str = "",
    media_filenames: typing.Sequence[str] = ("generated.png",),
    result_image: PILImage.Image | None = None,
    png_bytes: bytes | None = None,
    seeds: typing.Sequence[int | None] | None = None,
    image_count: int | None = None,
) -> "PromptDetailButton":
    """Build the Components V2 LayoutView card for one generation result."""
    settings = getattr(image, "generation_settings", None)
    seed = extract_real_seed(image)
    if seed is None and seeds:
        first_seed = seeds[0]
        if isinstance(first_seed, int) and not isinstance(first_seed, bool):
            seed = first_seed
    width, height = resolve_image_dimensions(
        result_image=result_image,
        png_bytes=png_bytes,
        settings=settings,
    )
    return PromptDetailButton(
        user_prompt=image.prompt,
        user_negative=image.negative_prompt,
        positive=positive,
        negative=negative,
        image=image,
        author_id=author_id,
        gen_time=gen_time,
        guild_id=guild_id,
        attribution=attribution,
        content_prefix=content_prefix,
        media_filenames=tuple(media_filenames),
        image_width=width,
        image_height=height,
        seed=seed,
        seeds=seeds,
        image_count=image_count,
    )


async def post_generation_result(
    channel,
    image: ImageCreation,
    *,
    positive: str,
    negative: str,
    gen_time: float,
    author_id: int,
    guild_id: int | None,
    allowed_mentions: discord.AllowedMentions,
    result_image: PILImage.Image | None = None,
    png_bytes: bytes | None = None,
    result_images: typing.Sequence[PILImage.Image] | None = None,
    seeds: typing.Sequence[int | None] | None = None,
    attribution: str | None = None,
    content_prefix: str = "",
):
    """Post one /imagegen result as a Components V2 card with PNG attachment(s).

    Slash commands leave ``attribution`` empty so the card header mentions the
    requester with their allowed mentions. Inbox generate jobs pass plain-text
    ``attribution``, ``author_id`` 0, and mentions none. ``content_prefix`` is
    placed first inside the card container when present. ``view.message`` is set
    so the button timeout can disable the controls.
    """
    # Drop Identity Edit uploads once the result exists. Halloweenify sets
    # retain_source so Regenerate can still reuse the caller's avatar.
    release_source_bytes(image)

    result_files: list[discord.File] = []
    result_buffers: list[BytesIO] = []
    single_buffer: BytesIO | None = None
    single_file: discord.File | None = None
    card_result_image = result_image
    card_seeds: tuple[int | None, ...] | None = None
    card_image_count: int | None = None
    try:
        if image.retain_source:
            if result_image is None:
                raise ValueError("retained-source generation needs a PIL image")
            result_files = halloweenify_result_files(
                image.source_image_bytes,
                result_image,
                getattr(image, "halloween_frame", "") or None,
            )
            media_filenames = tuple(item.filename for item in result_files)
            card_image_count = 1
        elif result_images is not None:
            images_list = list(result_images)
            if not images_list:
                raise ValueError("post_generation_result needs at least one image")
            card_result_image = images_list[0]
            if len(images_list) == 1:
                single_buffer = BytesIO()
                card_result_image.save(single_buffer, format="PNG")
                single_buffer.seek(0)
                single_file = discord.File(single_buffer, filename="generated.png")
                media_filenames = ("generated.png",)
                card_image_count = 1
                if seeds is not None:
                    card_seeds = (seeds[0],) if len(seeds) > 0 else None
            else:
                media_names: list[str] = []
                for idx, item_image in enumerate(images_list, start=1):
                    buf = BytesIO()
                    item_image.save(buf, format="PNG")
                    buf.seek(0)
                    result_buffers.append(buf)
                    filename = f"generated_{idx}.png"
                    result_files.append(discord.File(buf, filename=filename))
                    media_names.append(filename)
                media_filenames = tuple(media_names)
                card_image_count = len(images_list)
                if seeds is not None:
                    card_seeds = tuple(seeds)
        elif png_bytes is not None:
            single_buffer = BytesIO(png_bytes)
            single_file = discord.File(single_buffer, filename="generated.png")
            media_filenames = ("generated.png",)
        elif result_image is not None:
            single_buffer = BytesIO()
            result_image.save(single_buffer, format="PNG")
            single_buffer.seek(0)
            single_file = discord.File(single_buffer, filename="generated.png")
            media_filenames = ("generated.png",)
        else:
            raise ValueError("post_generation_result needs png bytes or a PIL image")

        card_view = build_generation_card(
            image,
            positive=positive,
            negative=negative,
            gen_time=gen_time,
            author_id=author_id,
            guild_id=guild_id,
            attribution=attribution,
            content_prefix=content_prefix,
            media_filenames=media_filenames,
            result_image=card_result_image,
            png_bytes=png_bytes,
            seeds=card_seeds,
            image_count=card_image_count,
        )
        send_kwargs = {
            "view": card_view,
            "allowed_mentions": allowed_mentions,
        }
        if result_files:
            send_kwargs["files"] = result_files
        else:
            send_kwargs["file"] = single_file
        card_view.message = await channel.send(**send_kwargs)
        return card_view.message
    finally:
        for item in result_files:
            try:
                item.close()
            except Exception:
                pass
        for buf in result_buffers:
            try:
                buf.close()
            except Exception:
                pass
        if single_buffer is not None:
            try:
                single_buffer.close()
            except Exception:
                pass


async def _send_ephemeral(interaction, message: str) -> None:
    response = getattr(interaction, "response", None)
    if response is None:
        return
    is_done = getattr(response, "is_done", None)
    if callable(is_done) and is_done():
        return
    await response.send_message(message, ephemeral=True)


async def _send_frame_only(interaction, data: bytes, frame_key: str) -> None:
    """Draw a local frame on the caller's image and send both files. No AI."""
    try:
        with PILImage.open(BytesIO(data)) as image:
            files = halloweenify_result_files(data, image, frame=frame_key)
    except Exception:
        log.warning("Could not draw a frame-only halloweenify", exc_info=True)
        await _send_ephemeral(
            interaction,
            "Could not read that image. Attach a PNG, JPG, WEBP, or GIF.",
        )
        return
    label = HALLOWEEN_FRAMES.get(frame_key, frame_key)
    try:
        await interaction.response.send_message(
            content=f"**Halloweenify** ({label})",
            files=files,
        )
    finally:
        for item in files:
            item.close()


IMAGE_EDIT_MODEL_CHOICES = [
    app_commands.Choice(
        name="Krea 2 General (objects / scenes / restyle)",
        value=Models.KREA2_GENERAL_EDIT.value,
    ),
    app_commands.Choice(
        name="Krea 2 Identity (people / likeness)",
        value=Models.KREA2_IDENTITY_EDIT.value,
    ),
    app_commands.Choice(
        name="FLUX 3 Klein (fast general edit)",
        value=Models.FLUX3_KLEIN_EDIT.value,
    ),
    app_commands.Choice(
        name="Qwen-Image 2.1 Turbo (text / restore / cutout)",
        value=Models.QWEN_IMAGE_21_EDIT.value,
    ),
    app_commands.Choice(
        name="Anima Ref Adapter v2 (anime character restage)",
        value=Models.ANIMA_REF_ADAPTER_V2_EDIT.value,
    ),
]

HALLOWEENIFY_COSTUME_CHOICES = [
    app_commands.Choice(name="None (frame only)", value="none"),
    app_commands.Choice(name="Random", value="random"),
    *[
        app_commands.Choice(name=halloweenify_preset_label(key), value=key)
        for key in HALLOWEENIFY_PRESET_ORDER
    ],
]
HALLOWEEN_FRAME_CHOICES = [
    app_commands.Choice(name=label, value=key) for key, label in HALLOWEEN_FRAMES.items()
]


def _preview_prompt(text: str, max_chars: int = PROMPT_PREVIEW_MAX_CHARS) -> str:
    """Short one-line-ish preview for the public channel message."""
    text = (text or "").replace("\n", " ").strip()
    if len(text) <= max_chars:
        return text
    return text[: max(1, max_chars - 1)].rstrip() + "…"


def _add_long_embed_field(embed: discord.Embed, name: str, value: str, *, max_total: int = 4000) -> None:
    """Add a field, splitting long text across continuation fields (Discord 1024/field)."""
    value = value if value else "None"
    if len(value) <= DISCORD_EMBED_FIELD_MAX:
        embed.add_field(name=name, value=value, inline=False)
        return
    clipped = value[:max_total]
    chunks = [
        clipped[i : i + DISCORD_EMBED_FIELD_MAX]
        for i in range(0, len(clipped), DISCORD_EMBED_FIELD_MAX)
    ]
    for i, chunk in enumerate(chunks):
        field_name = name if i == 0 else f"{name} (cont. {i + 1})"
        embed.add_field(name=field_name, value=chunk, inline=False)
    if len(value) > max_total:
        embed.add_field(
            name=f"{name} (truncated)",
            value=f"…and {len(value) - max_total} more characters not shown.",
            inline=False,
        )


class PromptType(StrEnum):
    POSITIVE = 'positive'
    NEGATIVE = 'negative'

    @classmethod
    def _missing_(cls, value):
        # Check against name (case-insensitive)
        for member in cls:
            if member.name.lower() == value.lower():
                return member
        raise ValueError(f"{value} is not a valid {cls.__name__}")

class DefaultChoice(StrEnum):
    YES = 'yes'
    NO = 'No'


class ImageGenPrefView(ui.View):
    def __init__(self, cog: 'ImageDiffusion',
                 default_model: Optional[Models] = None,
                 default_pos: DefaultChoice = DefaultChoice.YES,
                 default_neg: DefaultChoice = DefaultChoice.YES,
                 nsfw_level: NsfwLevel = NsfwLevel.NOT_SPECIFIED,
                 llm_prompt_enhance: DefaultChoice = DefaultChoice.NO,
                 initial_prompt: str = "",
                 initial_negative_prompt: str = ""):
        super().__init__(timeout=300)
        self.cog = cog

        # Generate dropdown only. A retired or non-generate default (Identity Edit,
        # or any value Models did not map onto one of these options) must not mark
        # a missing option or leave the view on a model the dropdown cannot show.
        generate_models = {model for model, _, _ in PICKER_MODELS}
        if default_model not in generate_models:
            default_model = DEFAULT_IMAGE_MODEL

        self.model = default_model
        self.default_pos = default_pos
        self.default_neg = default_neg
        self.nsfw = nsfw_level
        self.llm_prompt_enhance = llm_prompt_enhance
        self.initial_prompt = initial_prompt
        self.initial_negative_prompt = initial_negative_prompt

        self.model_select = ui.Select(
            placeholder="Select a model (required)",
            options=[
                discord.SelectOption(
                    label=picker_label(model),
                    value=model,
                    description=picker_description(model),
                    default=(default_model == model),
                )
                for model, _, _ in PICKER_MODELS
            ],
        )
        self.model_select.callback = self.model_callback
        self.add_item(self.model_select)

        self.default_pos_select = ui.Select(
            placeholder="Include default positive prompt?",
            options=[
                discord.SelectOption(label="Yes", value=DefaultChoice.YES,
                                     description="Include model's default positive prompt", default=(default_pos == DefaultChoice.YES)),
                discord.SelectOption(label="No", value=DefaultChoice.NO,
                                     description="Exclude model's default positive prompt", default=(default_pos == DefaultChoice.NO))
            ]
        )
        self.default_pos_select.callback = self.default_pos_callback
        self.add_item(self.default_pos_select)

        self.default_neg_select = ui.Select(
            placeholder="Include default negative prompt?",
            options=[
                discord.SelectOption(label="Yes", value=DefaultChoice.YES,
                                     description="Include model's default negative prompt", default=(default_neg == DefaultChoice.YES)),
                discord.SelectOption(label="No", value=DefaultChoice.NO,
                                     description="Exclude model's default negative prompt", default=(default_neg == DefaultChoice.NO))
            ]
        )
        self.default_neg_select.callback = self.default_neg_callback
        self.add_item(self.default_neg_select)

        self.nsfw_select = ui.Select(
            placeholder="Select NSFW level",
            options=[
                discord.SelectOption(label="General", value=NsfwLevel.GENERAL, default=(nsfw_level == NsfwLevel.GENERAL)),
                discord.SelectOption(label="Sensitive", value=NsfwLevel.SENSITIVE, default=(nsfw_level == NsfwLevel.SENSITIVE)),
                discord.SelectOption(label="NSFW", value=NsfwLevel.NSFW, default=(nsfw_level == NsfwLevel.NSFW)),
                discord.SelectOption(label="Explicit", value=NsfwLevel.EXPLICIT, default=(nsfw_level == NsfwLevel.EXPLICIT)),
                discord.SelectOption(label="Not Specified", value=NsfwLevel.NOT_SPECIFIED, default=(nsfw_level == NsfwLevel.NOT_SPECIFIED))
            ]
        )
        self.nsfw_select.callback = self.nsfw_callback
        self.add_item(self.nsfw_select)

        # Discord allows 5 action rows: 4 selects above + 1 button row with Continue + LLM toggle.
        self._llm_enhance_on = llm_prompt_enhance == DefaultChoice.YES
        self.llm_toggle_button = ui.Button(
            label=self._llm_enhance_label(),
            style=discord.ButtonStyle.secondary if not self._llm_enhance_on else discord.ButtonStyle.primary,
            row=4,
        )
        self.llm_toggle_button.callback = self.llm_toggle_callback
        self.add_item(self.llm_toggle_button)

        self.continue_button = ui.Button(
            label="Continue",
            style=discord.ButtonStyle.green,
            row=4,
        )
        self.continue_button.callback = self.continue_callback
        self.add_item(self.continue_button)

    def _llm_enhance_label(self) -> str:
        state = "ON" if self._llm_enhance_on else "OFF"
        return f"LLM prompt enhance: {state}"

    async def model_callback(self, interaction: discord.Interaction):
        raw_model = self.model_select.values[0]
        try:
            self.model = Models(raw_model)
        except ValueError:
            self.model = raw_model
        await interaction.response.defer()

    async def default_pos_callback(self, interaction: discord.Interaction):
        self.default_pos = self.default_pos_select.values[0]
        await interaction.response.defer()

    async def default_neg_callback(self, interaction: discord.Interaction):
        self.default_neg = self.default_neg_select.values[0]
        await interaction.response.defer()

    async def nsfw_callback(self, interaction: discord.Interaction):
        self.nsfw = self.nsfw_select.values[0]
        await interaction.response.defer()

    async def llm_toggle_callback(self, interaction: discord.Interaction):
        self._llm_enhance_on = not self._llm_enhance_on
        self.llm_prompt_enhance = DefaultChoice.YES if self._llm_enhance_on else DefaultChoice.NO
        self.llm_toggle_button.label = self._llm_enhance_label()
        self.llm_toggle_button.style = (
            discord.ButtonStyle.primary if self._llm_enhance_on else discord.ButtonStyle.secondary
        )
        await interaction.response.edit_message(view=self)

    async def continue_callback(self, interaction: discord.Interaction):
        if not self.model:
            await interaction.response.send_message("Please select a model before continuing.", ephemeral=True)
            return
        image_gen_modal = ImageGenPromptModal(
            cog=self.cog,
            model=self.model,
            add_default_positive=self.default_pos,
            add_default_negative=self.default_neg,
            nsfw_level=self.nsfw,
            llm_prompt_enhance=self._llm_enhance_on,
            initial_prompt=self.initial_prompt,
            initial_negative_prompt=self.initial_negative_prompt,
        )
        await interaction.response.send_modal(image_gen_modal)
        await image_gen_modal.wait()
        for child in self.children:
            if isinstance(child, (ui.Button, ui.Select)):
                child.disabled = True
        try:
            await interaction.edit_original_response(view=self)
        except Exception:
            pass


class ImageGenPromptModal(ui.Modal, title="🖼️ Enter Prompt for Image Generation"):
    def __init__(self, cog: 'ImageDiffusion', model: Models, add_default_positive: DefaultChoice,
                 add_default_negative: DefaultChoice, nsfw_level: NsfwLevel,
                 llm_prompt_enhance: bool = False,
                 initial_prompt: str = "", initial_negative_prompt: str = "", view: ui.View = None,
                 original_response=None):
        super().__init__()
        self.cog = cog
        self.model = model
        self.add_default_positive = add_default_positive
        self.add_default_negative = add_default_negative
        self.nsfw_level = nsfw_level
        self.llm_prompt_enhance = llm_prompt_enhance
        self.view = view
        self.ephemeral_message = original_response

        self.prompt = ui.TextInput(
            label="Prompt",
            placeholder="e.g., A futuristic cyberpunk city at night",
            required=True,
            max_length=1000,
            style=discord.TextStyle.paragraph,
            default=initial_prompt,
        )

        self.negative_prompt = ui.TextInput(
            label="Negative Prompt (Optional)",
            placeholder="e.g., blurry, out of focus",
            required=False,
            max_length=1000,
            default=initial_negative_prompt,
        )
        self.add_item(self.prompt)
        self.add_item(self.negative_prompt)

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog.schedule_generation(
            prompt=self.prompt.value,
            model=self.model,
            interaction=interaction,
            negative_prompt=self.negative_prompt.value,
            use_default_positive=self.add_default_positive == DefaultChoice.YES,
            use_default_negative=self.add_default_negative == DefaultChoice.YES,
            nsfw=self.nsfw_level,
            llm_prompt_enhance=self.llm_prompt_enhance,
        )


class ModelTipsButton(
    ui.DynamicItem[ui.Button],
    template=r"imgtips:(?P<model>[a-z0-9_]+)",
):
    """Persistent button showing prompt tips for the post's generation model."""

    def __init__(self, model: Models | str) -> None:
        model_key = getattr(model, "value", str(model or "")).strip().lower()
        self.model = model_key
        super().__init__(
            ui.Button(
                label=None,
                style=discord.ButtonStyle.secondary,
                emoji="💡",
                custom_id=f"imgtips:{model_key}",
            )
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: ui.Button,
        match: re.Match[str],
    ) -> "ModelTipsButton":
        return cls(match.group("model"))

    async def callback(self, interaction: discord.Interaction) -> None:
        await _respond_quietly(
            interaction,
            get_model_tips(self.model),
            ephemeral=True,
        )


class MultiImagePickerView(ui.View):
    """Ephemeral #1..#N picker for regenerating or editing one image on a multi-image card."""

    def __init__(
        self,
        card: "PromptDetailButton",
        *,
        action: Literal["regenerate", "edit"],
        image_count: int,
        timeout: float = 120,
    ):
        super().__init__(timeout=timeout)
        self.card = card
        self.action = action
        self.image_count = max(1, int(image_count))
        style = (
            discord.ButtonStyle.green
            if action == "regenerate"
            else discord.ButtonStyle.blurple
        )
        for index in range(1, self.image_count + 1):
            btn = ui.Button(label=f"#{index}", style=style)

            async def _pick_cb(interaction: discord.Interaction, _idx: int = index):
                await self._handle_pick(interaction, _idx)

            btn.callback = _pick_cb
            self.add_item(btn)

    async def _handle_pick(self, interaction: discord.Interaction, image_index: int) -> None:
        if self.action == "regenerate":
            await self.card.regenerate_button(interaction, None, image_index=image_index)
        elif self.action == "edit":
            await self.card.edit_regenerate_button(interaction, None, image_index=image_index)

    async def on_timeout(self) -> None:
        for child in self.children:
            if isinstance(child, (ui.Button, ui.Select)):
                child.disabled = True
        message = getattr(self, "message", None)
        if message is None:
            return
        await _ignore_discord_http(
            message.edit(view=self),
            expired="Image picker timed out after message was dismissed",
            failed="Could not disable image picker buttons after timeout",
            expired_debug=True,
        )


class PromptDetailButton(ui.LayoutView):
    def __init__(
        self,
        user_prompt: str,
        user_negative: str,
        positive: str,
        negative: str,
        image: ImageCreation,
        author_id: int,
        gen_time: float,
        guild_id: int | None,
        *,
        attribution: str | None = None,
        content_prefix: str = "",
        media_filenames: typing.Sequence[str] = ("generated.png",),
        image_width: int | None = None,
        image_height: int | None = None,
        seed: int | None = None,
        seeds: typing.Sequence[int | None] | None = None,
        image_count: int | None = None,
    ):
        super().__init__(timeout=3600)

        self.user_prompt = user_prompt
        self.user_negative = user_negative
        self.positive = positive
        self.negative = negative

        self.model = image.model
        self.use_default_positive = image.use_default_positive
        self.use_default_negative = image.use_default_negative
        self.nsfw_level = image.nsfw
        self.llm_prompt_enhance = image.llm_prompt_enhance
        self.source_image_bytes = image.source_image_bytes
        self.source_image_filename = image.source_image_filename
        self.edit_width = image.edit_width
        self.edit_height = image.edit_height
        self.retain_source = bool(getattr(image, "retain_source", False))
        self.caption_label = getattr(image, "caption_label", "") or ""
        self.prompt_preset = getattr(image, "prompt_preset", "") or ""
        self.prompt_details = getattr(image, "prompt_details", "") or ""
        self.halloween_frame = getattr(image, "halloween_frame", "") or ""
        self.edit_strength = getattr(image, "edit_strength", None)
        self.author_id = author_id
        self.gen_time = gen_time
        self.guild_id = guild_id
        self.already_clicked_prompt_details = set()
        self._cooldown = {}
        self._cooldown_seconds = 30

        settings = getattr(image, "generation_settings", None)
        resolved_seed = seed if seed is not None else extract_real_seed(image)
        if image_width is None or image_height is None:
            fallback_w, fallback_h = resolve_image_dimensions(settings=settings)
            image_width = image_width if image_width is not None else fallback_w
            image_height = image_height if image_height is not None else fallback_h

        seeds_tuple = tuple(seeds) if seeds is not None else None
        if image_count is not None:
            resolved_count = max(1, int(image_count))
        elif seeds_tuple is not None and len(seeds_tuple) > 1:
            resolved_count = len(seeds_tuple)
        elif not self.retain_source and len(media_filenames) > 1:
            resolved_count = len(media_filenames)
        else:
            resolved_count = 1

        self.image_count: int = resolved_count
        self.is_multi_image: bool = resolved_count > 1
        if seeds_tuple is not None:
            self.seeds: tuple[int | None, ...] = seeds_tuple
        elif self.is_multi_image:
            self.seeds = tuple(None for _ in range(resolved_count))
        else:
            self.seeds = (resolved_seed,) if resolved_seed is not None else ()

        self.seed = resolved_seed
        self.image_width = image_width
        self.image_height = image_height
        self._texts = prepare_card_texts(
            image=image,
            user_prompt=user_prompt,
            attribution=attribution,
            content_prefix=content_prefix,
            seed=resolved_seed,
            width=image_width,
            height=image_height,
            gen_time=gen_time,
        )

        regen_btn = ui.Button(label=None, emoji="🔁", style=discord.ButtonStyle.green)

        async def _regen_cb(interaction: discord.Interaction, _btn=regen_btn):
            await self.regenerate_button(interaction, _btn)

        regen_btn.callback = _regen_cb

        edit_btn = ui.Button(label=None, emoji="✏️", style=discord.ButtonStyle.blurple)

        async def _edit_cb(interaction: discord.Interaction, _btn=edit_btn):
            await self.edit_regenerate_button(interaction, _btn)

        edit_btn.callback = _edit_cb

        settings_btn = ui.Button(label=None, emoji="⚙️", style=discord.ButtonStyle.secondary)

        async def _settings_cb(interaction: discord.Interaction, _btn=settings_btn):
            await self.show_prompts(interaction, _btn)

        settings_btn.callback = _settings_cb

        tips_btn = ModelTipsButton(image.model)

        delete_btn = ui.Button(label=None, emoji="🗑️", style=discord.ButtonStyle.red)

        async def _delete_cb(interaction: discord.Interaction, _btn=delete_btn):
            await self.delete_button(interaction, _btn)

        delete_btn.callback = _delete_cb

        self.action_row = ui.ActionRow(regen_btn, edit_btn, settings_btn, tips_btn, delete_btn)
        for item in build_card_items(
            texts=self._texts,
            media_filenames=tuple(media_filenames),
            action_row=self.action_row,
        ):
            self.add_item(item)
        assert_card_within_limits(self)

    async def on_timeout(self) -> None:
        for item in self.walk_children():
            target = item.item if isinstance(item, ui.DynamicItem) else item
            if isinstance(target, ui.Button):
                target.disabled = True
        message = getattr(self, "message", None)
        if message is None:
            return
        await _ignore_discord_http(
            message.edit(view=self),
            expired="Prompt buttons timed out after the image message was deleted",
            failed="Could not disable prompt buttons after timeout",
            expired_debug=True,
        )

    async def show_prompts(self, interaction: discord.Interaction, button: ui.Button):
        if interaction.user.id in self.already_clicked_prompt_details:
            response = getattr(interaction, "response", None)
            is_done = getattr(response, "is_done", None) if response is not None else None
            if response is not None and callable(is_done) and not is_done():
                await _ignore_discord_http(
                    response.defer(),
                    expired="Prompt details interaction expired",
                    failed="Prompt details interaction could not be acknowledged",
                )
            return

        embed = discord.Embed(
            title="🖼️ Image Generation Details",
            description=f"**Model:** `{self.model}`",
            color=discord.Color.blurple()
        )

        if self.prompt_preset:
            embed.add_field(name="Costume", value=self.prompt_preset, inline=False)
        if self.prompt_details:
            embed.add_field(name="Extra details", value=self.prompt_details, inline=False)
        _add_long_embed_field(embed, "User Prompt", self.user_prompt)
        _add_long_embed_field(embed, "Positive Prompt", self.positive)
        _add_long_embed_field(embed, "Negative Prompt", self.negative or "None")
        embed.add_field(name="Added default positive prompt", value=str(self.use_default_positive), inline=False)
        embed.add_field(name="Added default negative prompt", value=str(self.use_default_negative), inline=False)
        embed.add_field(name="Nsfw Level", value=str(self.nsfw_level), inline=False)
        embed.add_field(name="LLM prompt enhance", value=str(self.llm_prompt_enhance), inline=False)
        if self.is_multi_image:
            seed_lines = []
            for idx in range(self.image_count):
                seed_val = self.seeds[idx] if idx < len(self.seeds) else None
                formatted_seed = (
                    str(seed_val)
                    if seed_val is not None and not isinstance(seed_val, bool)
                    else "Unknown"
                )
                seed_lines.append(f"#{idx + 1}: {formatted_seed}")
            embed.add_field(name="Seeds", value="\n".join(seed_lines), inline=False)
        else:
            seed_value = (
                str(self.seed)
                if self.seed is not None and not isinstance(self.seed, bool)
                else "Unknown"
            )
            embed.add_field(name="Seed", value=seed_value, inline=False)
        has_size = (
            isinstance(self.image_width, int)
            and not isinstance(self.image_width, bool)
            and self.image_width > 0
            and isinstance(self.image_height, int)
            and not isinstance(self.image_height, bool)
            and self.image_height > 0
        )
        size_value = f"{self.image_width}×{self.image_height}" if has_size else "Unknown"
        embed.add_field(name="Size", value=size_value, inline=False)
        time_label = "Total generation time" if self.is_multi_image else "Generation time"
        embed.add_field(name=time_label, value=f"{self.gen_time:.2f} seconds", inline=False)
        self.already_clicked_prompt_details.add(interaction.user.id)
        await _respond_quietly(interaction, embed=embed, ephemeral=True)

    async def _check_cooldown(self, interaction: discord.Interaction, *, consume: bool) -> bool:
        now = time.time()
        last_used = self._cooldown.get(interaction.user.id, 0)
        if now - last_used < self._cooldown_seconds:
            await _respond_quietly(
                interaction,
                f"You're using this too quickly! Try again in {int(self._cooldown_seconds - (now - last_used))}s.",
                ephemeral=True,
            )
            return False
        if consume:
            self._cooldown[interaction.user.id] = now
        return True

    async def edit_regenerate_button(
        self,
        interaction: discord.Interaction,
        button: ui.Button | None,
        *,
        image_index: int | None = None,
    ):
        """Opens the same editor as before to tweak prompts/settings before regenerating."""
        if self.is_multi_image and image_index is None:
            if not await self._check_cooldown(interaction, consume=False):
                return

            if is_edit_model(self.model):
                edit_label = get_model_card_style(self.model).display_name
                await _respond_quietly(
                    interaction,
                    f"Option editing isn’t available for {edit_label}. "
                    "Use **Regenerate** for a new seed, or `/imagegen edit` with a new instruction.",
                    ephemeral=True,
                )
                return

            cog = _image_diffusion_from(interaction)
            if cog is None:
                await _reject_missing_image_cog(interaction)
                return

            picker = MultiImagePickerView(self, action="edit", image_count=self.image_count)
            await _respond_quietly(
                interaction,
                "Which image do you want to edit?",
                view=picker,
                ephemeral=True,
            )
            return

        if not await self._check_cooldown(interaction, consume=True):
            return

        if is_edit_model(self.model):
            edit_label = get_model_card_style(self.model).display_name
            await _respond_quietly(
                interaction,
                f"Option editing isn’t available for {edit_label}. "
                "Use **Regenerate** for a new seed, or `/imagegen edit` with a new instruction.",
                ephemeral=True,
            )
            return

        cog = _image_diffusion_from(interaction)
        if cog is None:
            await _reject_missing_image_cog(interaction)
            return

        _record_stats(
            getattr(interaction, "client", None),
            "record_imagegen_followup",
            self.guild_id,
            "edit",
        )

        view = ImageGenPrefView(
            cog=cog,
            default_model=self.model,
            default_pos=DefaultChoice.YES if self.use_default_positive else DefaultChoice.NO,
            default_neg=DefaultChoice.YES if self.use_default_negative else DefaultChoice.NO,
            nsfw_level=self.nsfw_level,
            llm_prompt_enhance=DefaultChoice.YES if self.llm_prompt_enhance else DefaultChoice.NO,
            initial_prompt=self.user_prompt,
            initial_negative_prompt=self.user_negative,
        )

        await _respond_quietly(
            interaction,
            "Edit your options before regenerating:",
            view=view,
            ephemeral=True,
        )

    async def regenerate_button(
        self,
        interaction: discord.Interaction,
        button: ui.Button | None,
        *,
        image_index: int | None = None,
    ):
        """Regenerates the image with the exact same settings (no editing)."""
        if self.is_multi_image and image_index is None:
            if not await self._check_cooldown(interaction, consume=False):
                return

            if is_edit_model(self.model) and not self.source_image_bytes:
                again = (
                    "`/halloweenify`"
                    if self.retain_source
                    else "`/imagegen edit` again with the attachment"
                )
                await _respond_quietly(
                    interaction,
                    "Cannot regenerate this edit — source image is no longer available. "
                    f"Run {again}.",
                    ephemeral=True,
                )
                return

            cog = _image_diffusion_from(interaction)
            if cog is None or not hasattr(cog, "enqueue_image"):
                await _reject_missing_image_cog(interaction)
                return

            picker = MultiImagePickerView(self, action="regenerate", image_count=self.image_count)
            await _respond_quietly(
                interaction,
                "Which image do you want to regenerate?",
                view=picker,
                ephemeral=True,
            )
            return

        if not await self._check_cooldown(interaction, consume=True):
            return

        if is_edit_model(self.model) and not self.source_image_bytes:
            again = (
                "`/halloweenify`"
                if self.retain_source
                else "`/imagegen edit` again with the attachment"
            )
            await _respond_quietly(
                interaction,
                "Cannot regenerate this edit — source image is no longer available. "
                f"Run {again}.",
                ephemeral=True,
            )
            return

        # Reuse the exact same creation parameters (single image, fresh random seed)
        image_entry = ImageCreation(
            prompt=self.user_prompt,
            model=self.model,
            interaction=interaction,
            negative_prompt=self.user_negative,
            use_default_negative=self.use_default_negative,
            use_default_positive=self.use_default_positive,
            nsfw=self.nsfw_level,
            llm_prompt_enhance=self.llm_prompt_enhance,
            source_image_bytes=self.source_image_bytes,
            source_image_filename=self.source_image_filename,
            edit_width=self.edit_width,
            edit_height=self.edit_height,
            retain_source=self.retain_source,
            caption_label=self.caption_label,
            prompt_preset=self.prompt_preset,
            prompt_details=self.prompt_details,
            halloween_frame=self.halloween_frame,
            edit_strength=self.edit_strength,
        )

        cog = _image_diffusion_from(interaction)
        if cog is None or not hasattr(cog, "enqueue_image"):
            await _reject_missing_image_cog(interaction)
            return
        _record_stats(
            getattr(interaction, "client", None),
            "record_imagegen_followup",
            self.guild_id,
            "regenerate",
        )
        queued_message = (
            f"Queued a new generation for image #{image_index} with the same settings!"
            if image_index is not None
            else "Queued a new generation with the same settings!"
        )
        await _ignore_discord_http(
            cog.enqueue_image(
                image_entry,
                interaction,
                queued_message=queued_message,
                ephemeral=True,
            ),
            expired="Regenerate interaction expired",
            failed="Regenerate response failed",
        )

    async def delete_button(self, interaction: discord.Interaction, button: ui.Button):
        is_author = interaction.user.id == self.author_id
        moderator_role_id = None
        guild_config = get_guild_config(self.guild_id)
        if guild_config is not None:
            moderator_role_id = guild_config.image_diffusion_moderator_role_id
        is_moderator = (
            moderator_role_id is not None
            and any(role.id == moderator_role_id for role in interaction.user.roles)
        )

        if not (is_author or is_moderator):
            await _respond_quietly(
                interaction,
                "You don't have permission to delete this message.",
                ephemeral=True,
            )
            return

        # Deleting the message does not acknowledge the click. Ack first so
        # Discord does not expire the interaction while the delete is in flight.
        response = getattr(interaction, "response", None)
        if response is not None:
            is_done = getattr(response, "is_done", None)
            if not (callable(is_done) and is_done()):
                await _ignore_discord_http(
                    response.defer(),
                    expired="Delete interaction expired before it could be acknowledged",
                    failed="Delete interaction could not be acknowledged",
                )

        message = getattr(interaction, "message", None)
        if message is None:
            return
        await _ignore_discord_http(
            message.delete(),
            expired="Image message was already deleted",
            failed="Could not delete the image message",
            expired_debug=True,
        )


class ImageDiffusion(Cog):
    """Optimized Commands for image diffusion."""
    def __init__(self, bot):
        self.bot = bot
        self.image_queue = asyncio.Queue(maxsize=IMAGE_QUEUE_MAXSIZE)
        self.next_image = asyncio.Event()

        self.active_model: Optional[Models] = None

        self.models_to_load_on_boot = [
            Models.ANIME_WAI_ILLUSTRIOUS,
            Models.ANIMA_AESTHETIC,
            Models.ONE_OBSESSION_ILLUSTRIOUS,
            Models.ONE_OBSESSION_ANIMA,
            Models.MOSS_IMAGE_SFT,
            Models.ANIMA_GEM_29B_V2,
            Models.ANIMA_29B_P1_TURBO11,
            Models.KREA2_TURBO,
            Models.FLUX3_KLEIN_INT8,
            Models.REDCRAFT,
            Models.QWEN_IMAGE_21,
            Models.LUSTIFY,
            Models.KREA2_IDENTITY_EDIT,
            Models.KREA2_GENERAL_EDIT,
            Models.FLUX3_KLEIN_EDIT,
            Models.QWEN_IMAGE_21_EDIT,
            Models.ANIMA_REF_ADAPTER_V2_EDIT,
        ]

        # Map front-end choices to ComfyUI workflows. Generate order, then Edit models.
        self.models = {
            Models.ANIME_WAI_ILLUSTRIOUS: ComfyWaiIllustriousModel(),
            Models.ANIMA_AESTHETIC: ComfyAnimaAestheticModel(),
            Models.ONE_OBSESSION_ILLUSTRIOUS: ComfyOneObsessionIllustriousModel(),
            Models.ONE_OBSESSION_ANIMA: ComfyOneObsessionAnimaModel(),
            Models.MOSS_IMAGE_SFT: ComfyMossImageSftModel(),
            Models.ANIMA_GEM_29B_V2: ComfyAnimaGem29BV2Model(),
            Models.ANIMA_29B_P1_TURBO11: ComfyAnima29BP1Turbo11Model(),
            Models.KREA2_TURBO: ComfyKrea2TurboModel(),
            Models.FLUX3_KLEIN_INT8: ComfyFlux3KleinInt8Model(),
            Models.REDCRAFT: ComfyRedCraftModel(),
            Models.QWEN_IMAGE_21: ComfyQwenImage21Model(),
            Models.LUSTIFY: ComfyLustifyKrea2Model(),
            Models.KREA2_IDENTITY_EDIT: ComfyKrea2IdentityEditModel(),
            Models.KREA2_GENERAL_EDIT: ComfyKrea2GeneralEditModel(),
            Models.FLUX3_KLEIN_EDIT: ComfyFlux3KleinEditModel(),
            Models.QWEN_IMAGE_21_EDIT: ComfyQwenImage21EditModel(),
            Models.ANIMA_REF_ADAPTER_V2_EDIT: ComfyAnimaRefAdapterV2EditModel(),
        }

        self.comfy_ready = asyncio.Event()
        self.comfy_startup_error: Optional[str] = None
        self._generation_in_progress = False

        self.bot.loop.create_task(self._startup())
        self.image_generation.start()
        self.comfy_health_watcher.start()

    def _is_allowed_channel(self, guild_id: int, channel_id: int) -> bool:
        config = get_guild_config(guild_id)
        if config is None or not config.enabled:
            return False
        return config.is_image_diffusion_channel(channel_id)

    async def _startup(self):
        await self.bot.wait_until_ready()
        try:
            comfy_client.apply_config_defaults()
            await asyncio.to_thread(comfy_client.ensure_comfy_running)
            await self.load_pipelines()
        except Exception as e:
            self.comfy_startup_error = str(e)
            log.exception("ComfyUI startup failed")
        finally:
            self.comfy_ready.set()

    async def load_pipelines(self):
        """Preload all specified ComfyUI workflows into memory."""
        log.info("Loading all ComfyUI workflows...")
        for model in self.models_to_load_on_boot:
            await self.models[model].load_pipeline()
        log.info("All specified workflows loaded successfully.")

    imagegen_group = app_commands.Group(name="imagegen", description="Image Generation Commands.")

    @imagegen_group.command(name="show_default_prompts", description='Print the default negative or positive prompts for the given model.')
    @app_commands.describe(
        model=f'The model you want to see the default prompt of.',
        prompt_type='Whether you want to see the default positive or negative prompt.'
    )
    @app_commands.guild_only()
    async def default_prompt(self, interaction: discord.Interaction,
                             model: Models,
                             prompt_type: PromptType
        ) -> None:

        if not self._is_allowed_channel(interaction.guild_id, interaction.channel_id):
            await interaction.response.send_message("This command is not allowed in this channel!", ephemeral=True)
            return

        try:
            model_class = self.models[model]
        except KeyError:
            await interaction.response.send_message("You did not specify a correct model.", ephemeral=True)
            return

        if prompt_type == PromptType.POSITIVE:
            default_prompt = model_class.default_pos
        else:  # Default Negative
            default_prompt = model_class.default_neg

        await interaction.response.send_message(f"The default {prompt_type.value} prompt for {model.value} is:\n{default_prompt}")

    @imagegen_group.command(name="generate", description='Generate an image using text to image model.')
    @app_commands.describe(
        model='Choose the generation model.',
        prompt='Describe your image. WAI/Illustrious models want tags (2girls, ...). Tap Tips on results.',
        negative_prompt="(Optional) Avoid these elements in the image.",
        add_default_negative="(Optional) Whether to include the default negative prompt (default: Yes).",
        add_default_positive="(Optional) Whether to include the default positive prompt (default: Yes).",
        nsfw_level='(Optional) General, sensitive, explicit, nsfw, or Not Specified (default: Not Specified).',
        llm_prompt_enhance='(Optional) Expand prompt with LLM first — Krea family only (default: No).',
        count='(Optional) How many images to make, 1-4 (default: 1).',
    )
    @app_commands.choices(model=[
        app_commands.Choice(name=picker_label(model), value=model.value)
        for model, _, _ in PICKER_MODELS
    ])
    @app_commands.guild_only()
    async def generate(self, interaction: discord.Interaction,
                       model: str,
                       prompt: str,
                       negative_prompt: Optional[str] = '',
                       add_default_negative: Optional[DefaultChoice] = DefaultChoice.YES,
                       add_default_positive: Optional[DefaultChoice] = DefaultChoice.YES,
                       nsfw_level: Optional[NsfwLevel] = NsfwLevel.NOT_SPECIFIED,
                       llm_prompt_enhance: Optional[DefaultChoice] = DefaultChoice.NO,
                       count: app_commands.Range[int, 1, 4] = 1,
                       ) -> None:
        if not self._is_allowed_channel(interaction.guild_id, interaction.channel_id):
            await interaction.response.send_message("This command is not allowed in this channel!", ephemeral=True)
            return

        try:
            model_enum = Models(model)
        except ValueError:
            await interaction.response.send_message("Invalid model selection.", ephemeral=True)
            return

        add_default_positive = True if add_default_positive == DefaultChoice.YES else False
        add_default_negative = True if add_default_negative == DefaultChoice.YES else False
        enhance = True if llm_prompt_enhance == DefaultChoice.YES else False
        normalized_count = _normalize_image_count(count)

        await self.schedule_generation(
            prompt,
            model_enum,
            interaction=interaction,
            negative_prompt=negative_prompt,
            use_default_negative=add_default_negative,
            use_default_positive=add_default_positive,
            nsfw=nsfw_level,
            llm_prompt_enhance=enhance,
            count=normalized_count,
        )

    @imagegen_group.command(
        name="edit",
        description="Edit an image with an instruction.",
    )
    @app_commands.describe(
        image="Source image to edit (attach a PNG/JPG).",
        model="Edit model to use.",
        instruction="Plain-English edit instruction, e.g. 'Change her jacket to red leather'.",
    )
    @app_commands.choices(model=IMAGE_EDIT_MODEL_CHOICES)
    @app_commands.guild_only()
    async def edit_image(
        self,
        interaction: discord.Interaction,
        image: discord.Attachment,
        model: str,
        instruction: str,
    ) -> None:
        if not self._is_allowed_channel(interaction.guild_id, interaction.channel_id):
            await interaction.response.send_message(
                "This command is not allowed in this channel!", ephemeral=True
            )
            return

        if not instruction or not instruction.strip():
            await interaction.response.send_message(
                "Please provide an edit instruction.", ephemeral=True
            )
            return

        try:
            model_enum = model if isinstance(model, Models) else Models(model)
        except ValueError:
            await interaction.response.send_message(
                "Invalid edit model selection.", ephemeral=True
            )
            return

        if not is_edit_model(model_enum):
            await interaction.response.send_message(
                "Invalid edit model selection.", ephemeral=True
            )
            return

        # Same downscale path as halloweenify attachments. Avatars are not
        # involved here; edit always has an attachment.
        source = await resolve_identity_edit_source(interaction, image)
        if isinstance(source, str):
            await interaction.response.send_message(source, ephemeral=True)
            return

        image_entry = build_identity_edit_creation(
            source,
            interaction,
            instruction.strip(),
            model=model_enum,
        )
        edit_w = image_entry.edit_width
        edit_h = image_entry.edit_height
        edit_label = get_model_card_style(model_enum).display_name

        if await self.enqueue_image(
            image_entry,
            interaction,
            queued_message=(
                f"Queued {edit_label} ({edit_w}×{edit_h}). "
                f"Instruction: {_preview_prompt(instruction, 80)}"
            ),
        ):
            log.info(
                "Queued %s (%s) from user=%s size=%sx%s instruction=%r",
                edit_label,
                model_enum.value,
                interaction.user.id,
                edit_w,
                edit_h,
                instruction[:100],
            )

    @app_commands.command(
        name="halloweenify",
        description="Add a Halloween frame, or edit your picture into a costume.",
    )
    @app_commands.describe(
        frame="Border drawn on your picture: pumpkin, vines, bats, candy corn, or orange and black.",
        costume="Costume to apply. None, the default, adds only a frame. Random picks one.",
        details="Optional extra details. Mentions are removed. Max 200 characters.",
        image="Optional PNG, JPG, WEBP, or GIF to use instead of your avatar.",
    )
    @app_commands.choices(frame=HALLOWEEN_FRAME_CHOICES, costume=HALLOWEENIFY_COSTUME_CHOICES)
    @app_commands.guild_only()
    async def halloweenify(
        self,
        interaction: discord.Interaction,
        frame: Optional[str] = None,
        costume: str = "none",
        details: Optional[str] = None,
        image: Optional[discord.Attachment] = None,
    ) -> None:
        """Frame the caller's picture, or identity-edit a costume onto it.

        Omitting the costume adds only a local frame and does not call the AI.
        No other member's avatar is used.
        """
        if not HALLOWEENIFY_ENABLED:
            await _send_ephemeral(interaction, "This command is unavailable.")
            return

        guild_id = getattr(interaction, "guild_id", None)
        channel_id = getattr(interaction, "channel_id", None)
        if guild_id is None or channel_id is None or not self._is_allowed_channel(guild_id, channel_id):
            await _send_ephemeral(interaction, "This command is not allowed in this channel!")
            return

        try:
            frame_key = normalize_halloween_frame(frame)
        except ValueError:
            await _send_ephemeral(
                interaction,
                "Unknown frame. Choose a pumpkin border, spooky vines, bats, candy corn, or orange and black.",
            )
            return

        costume_key = "none" if costume is None else str(costume).strip().lower()
        if not costume_key:
            costume_key = "none"
        if costume_key == "none":
            if frame_key is None:
                await _send_ephemeral(interaction, "Pick a frame to use without a costume.")
                return
        else:
            try:
                _normalize_halloween_preset(costume_key)
            except ValueError:
                names = ", ".join((*HALLOWEENIFY_PRESET_ORDER, "random", "none"))
                await _send_ephemeral(interaction, f"Unknown costume. Choose one of: {names}.")
                return

        source = await resolve_identity_edit_source(
            interaction,
            image,
            avatar_filename=HALLOWEENIFY_AVATAR_FILENAME,
            avatar_size=HALLOWEENIFY_SIZE,
        )
        if isinstance(source, str):
            await _send_ephemeral(interaction, source)
            return

        data, filename, width, height = source
        if costume_key == "none":
            await _send_frame_only(interaction, data, frame_key)
            return

        image_entry = build_halloweenify_image(
            data,
            interaction,
            costume,
            details,
            filename=filename,
            width=width,
            height=height,
            frame=frame_key,
        )
        subject = "avatar" if image is None else "image"
        queued_message = (
            f"Queued a Halloween version of your {subject} "
            f"({image_entry.edit_width}×{image_entry.edit_height})."
        )
        if await enqueue_identity_edit(self, interaction, image_entry, queued_message):
            log.info(
                "Queued halloweenify for user=%s preset=%s size=%sx%s attachment=%s frame=%s",
                getattr(interaction.user, "id", None),
                image_entry.prompt_preset,
                image_entry.edit_width,
                image_entry.edit_height,
                image is not None,
                frame_key or "none",
            )

    async def enqueue_image(
        self,
        image_entry: ImageCreation,
        interaction: discord.Interaction,
        *,
        queued_message: str = "Added your prompt to the generation queue",
        ephemeral: bool = False,
    ) -> bool:
        if not self.comfy_ready.is_set():
            await interaction.response.send_message(
                "ComfyUI is still starting up. Please try again in a moment.",
                ephemeral=True,
            )
            return False

        if self.comfy_startup_error:
            await interaction.response.send_message(
                f"Image generation is unavailable: {self.comfy_startup_error}",
                ephemeral=True,
            )
            return False

        if self.image_queue.full():
            await interaction.response.send_message(
                QUEUE_FULL_MESSAGE,
                ephemeral=ephemeral,
            )
            return False

        await self.image_queue.put(image_entry)
        await interaction.response.send_message(queued_message, ephemeral=ephemeral)
        return True

    async def enqueue_background(self, image_entry: ImageCreation) -> bool:
        """Put a background job on the shared image queue.

        The caller sets ``image_entry.result_future``. The worker delivers a
        ``BackgroundImage`` on that future and does not post to Discord.
        Returns False when Comfy is not ready or the queue is full. This does
        not send a slash-command reply and does not need an Interaction.
        """
        if getattr(image_entry, "result_future", None) is None:
            raise ValueError("background generation requires result_future")
        if not self.comfy_ready.is_set():
            return False
        if self.comfy_startup_error:
            return False
        if self.image_queue.full():
            return False
        await self.image_queue.put(image_entry)
        return True

    async def schedule_generation(self, prompt: str, model: Models,
                                  interaction: discord.Interaction = None, negative_prompt='', use_default_negative=True,
                                  use_default_positive=True, nsfw: NsfwLevel = NsfwLevel.NOT_SPECIFIED,
                                  llm_prompt_enhance: bool = False,
                                  count: Optional[int] = 1) -> None:
        # LLM enhance is only implemented for Krea-family graphs (Krea 2 Turbo, RedCraft).
        # FLUX 3 Klein, Qwen-Image 2.1, and LUSTIFY are not in that set.
        krea_family = {Models.KREA2_TURBO, Models.REDCRAFT}
        if llm_prompt_enhance and model not in krea_family:
            log.info(
                "llm_prompt_enhance requested for %s but only Krea-family models support it; ignoring",
                model,
            )
            llm_prompt_enhance = False

        normalized_count = _normalize_image_count(count)
        image_entry = ImageCreation(
            prompt,
            model,
            interaction=interaction,
            negative_prompt=negative_prompt,
            use_default_negative=use_default_negative,
            use_default_positive=use_default_positive,
            nsfw=nsfw,
            llm_prompt_enhance=llm_prompt_enhance,
        )
        image_entry.count = normalized_count

        enqueue_kwargs = {}
        if normalized_count > 1:
            enqueue_kwargs["queued_message"] = (
                f"Added your prompt ({normalized_count} images) to the generation queue"
            )
        if await self.enqueue_image(image_entry, interaction, **enqueue_kwargs):
            log.info(
                f"Added prompt to queue: {prompt} for model: {model} "
                f"(llm_prompt_enhance={llm_prompt_enhance}, count={normalized_count})"
            )

    @tasks.loop(seconds=1)
    async def image_generation(self) -> None:
        if self.image_queue.empty():
            return
        if self.comfy_startup_error:
            return
        log.debug("Processing next queued image...")
        self.next_image.clear()

        image: ImageCreation = await self.image_queue.get()
        if self.active_model != image.model:
            await asyncio.to_thread(comfy_client.free_memory)
        self.active_model = image.model

        self._generation_in_progress = True
        try:
            await self._image_generation_interaction(image)
        except Exception:
            log.exception("image generation worker failed")
        finally:
            self._generation_in_progress = False

        self.bot.loop.call_soon_threadsafe(self.next_image.set)
        await self.next_image.wait()

    @image_generation.before_loop
    async def before_image_generation(self) -> None:
        await self.bot.wait_until_ready()
        await self.comfy_ready.wait()

    @tasks.loop(seconds=30)
    async def comfy_health_watcher(self) -> None:
        if self._generation_in_progress:
            return
        if await asyncio.to_thread(comfy_client.is_comfy_running):
            if self.comfy_startup_error:
                self.comfy_startup_error = None
            return
        log.warning("ComfyUI is not responding; attempting to ensure it is running")
        try:
            await asyncio.to_thread(comfy_client.ensure_comfy_running)
            self.comfy_startup_error = None
        except Exception as e:
            self.comfy_startup_error = str(e)
            log.exception("ComfyUI health watcher failed to restore ComfyUI")

    @comfy_health_watcher.before_loop
    async def before_comfy_health_watcher(self) -> None:
        await self.bot.wait_until_ready()
        await self.comfy_ready.wait()

    async def _complete_background_generation(self, image: ImageCreation) -> None:
        """Run the shared Comfy pipeline and deliver bytes on ``result_future``.

        No Interaction and no channel send. Failures land on the future so the
        inbox cog can fail the job without a slash-command reply.
        """
        future = getattr(image, "result_future", None)
        result = None
        error: BaseException | None = None
        started = time.perf_counter()
        try:
            result = await self._render_background_image(image)
        except Exception as exc:
            error = exc
            log.error("Background image generation failed: %s", exc)
            _record_image_result(
                getattr(self, "bot", None),
                image,
                seconds=time.perf_counter() - started,
                success=False,
            )
        else:
            _record_image_result(
                getattr(self, "bot", None),
                image,
                seconds=getattr(result, "gen_time", None),
                success=True,
            )
        if future is None or future.done():
            return
        if error is not None:
            future.set_exception(error)
            return
        future.set_result(result)

    async def _render_background_image(self, image: ImageCreation) -> BackgroundImage:
        budget = (
            GENERATION_TIMEOUT_LLM_ENHANCE_SEC
            if image.llm_prompt_enhance
            else GENERATION_TIMEOUT_SEC
        )
        outer_timeout = budget + GENERATION_CANCEL_GRACE_SEC
        try:
            model = self.models[image.model]
        except KeyError as exc:
            raise RuntimeError(f"Unknown model: {image.model}") from exc

        if not await asyncio.to_thread(comfy_client.is_comfy_running):
            try:
                await asyncio.to_thread(comfy_client.ensure_comfy_running)
                self.comfy_startup_error = None
            except Exception as exc:
                raise RuntimeError(f"ComfyUI is not available: {exc}") from exc

        try:
            output, positive, negative, gen_time = await asyncio.wait_for(
                model.generate(image), timeout=outer_timeout
            )
        except asyncio.TimeoutError as exc:
            minutes = budget // 60
            raise TimeoutError(f"Image generation timed out after {minutes} minutes.") from exc

        images = getattr(output, "images", None)
        if not images:
            raise RuntimeError("ComfyUI returned no image")
        img = images[0]
        save_image = img if getattr(img, "mode", "RGB") in {"RGB", "RGBA"} else img.convert("RGB")
        buffer = BytesIO()
        try:
            save_image.save(buffer, format="PNG")
            png = buffer.getvalue()
        finally:
            buffer.close()
        release_source_bytes(image)
        return BackgroundImage(
            png_bytes=png,
            image=save_image,
            positive="" if positive is None else str(positive),
            negative="" if negative is None else str(negative),
            gen_time=0 if gen_time is None else gen_time,
        )

    async def _image_generation_interaction(self, image: ImageCreation) -> None:
        """Handles image generation but with an interaction.

        A background job sets ``result_future`` and rides this same worker.
        That path returns the image on the future and does not post.
        """
        if getattr(image, "result_future", None) is not None:
            await self._complete_background_generation(image)
            return
        # LLM enhance needs a longer budget (TextGenerate + sampling).
        # The outer wait is longer than that budget so wait_for_result can
        # interrupt Comfy and delete the upload before this wait fires.
        budget = (
            GENERATION_TIMEOUT_LLM_ENHANCE_SEC
            if image.llm_prompt_enhance
            else GENERATION_TIMEOUT_SEC
        )
        outer_timeout = budget + GENERATION_CANCEL_GRACE_SEC
        model = self.models.get(image.model)

        async def _send_generation_error(message: str):
            # Discord message content limit is 2000 chars; keep room for prefix.
            safe_message = message if len(message) <= 1800 else f"{message[:1800]}... [truncated]"
            try:
                await image.interaction.channel.send(
                    content=safe_message,
                    allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True),
                )
            except Exception as send_error:
                log.error(f"Failed to send generation error message: {send_error}")

        if model is None:
            await _send_generation_error(f"Unknown image model: {image.model}")
            _record_image_result(getattr(self, "bot", None), image, seconds=None, success=False)
            return

        if not await asyncio.to_thread(comfy_client.is_comfy_running):
            try:
                await asyncio.to_thread(comfy_client.ensure_comfy_running)
                self.comfy_startup_error = None
            except Exception as e:
                await _send_generation_error(f"ComfyUI is not available: {e}")
                _record_image_result(getattr(self, "bot", None), image, seconds=None, success=False)
                return

        count = _normalize_image_count(getattr(image, "count", 1))
        if count == 1:
            started = time.perf_counter()
            try:
                output, positive, negative, gen_time = await asyncio.wait_for(
                    model.generate(image), timeout=outer_timeout
                )
            except asyncio.TimeoutError:
                log.error(
                    "Image generation timed out after %ss (llm_enhance=%s)",
                    budget,
                    image.llm_prompt_enhance,
                )
                minutes = budget // 60
                if image.llm_prompt_enhance:
                    timeout_message = (
                        f"Image generation timed out after {minutes} minutes. "
                        "Try again without LLM enhance or with a simpler prompt."
                    )
                else:
                    timeout_message = (
                        f"Image generation timed out after {minutes} minutes. "
                        "The image may be too large or too complex. "
                        "Try a smaller photo or a simpler prompt."
                    )
                await _send_generation_error(timeout_message)
                _record_image_result(getattr(self, "bot", None), image, seconds=time.perf_counter() - started, success=False)
                return
            except discord.HTTPException:
                await _send_generation_error(
                    f"Error generating prompt: {_preview_prompt(image.prompt, 200)}."
                )
                _record_image_result(getattr(self, "bot", None), image, seconds=time.perf_counter() - started, success=False)
                return
            except Exception as e:
                log.error(f"Generation failed: {str(e)}")
                await _send_generation_error(f"Image generation failed: {str(e)}")
                _record_image_result(getattr(self, "bot", None), image, seconds=time.perf_counter() - started, success=False)
                return

            images = getattr(output, "images", None) or []
            if not images:
                await _send_generation_error("Image generation produced no images.")
                _record_image_result(getattr(self, "bot", None), image, seconds=gen_time, success=False)
                return
            img = images[0]
            _record_image_result(getattr(self, "bot", None), image, seconds=gen_time, success=True)
            try:
                await post_generation_result(
                    image.interaction.channel,
                    image,
                    result_image=img,
                    positive=positive,
                    negative=negative,
                    gen_time=gen_time,
                    author_id=image.interaction.user.id,
                    guild_id=image.interaction.guild_id,
                    allowed_mentions=discord.AllowedMentions(
                        everyone=False,
                        roles=False,
                        users=True,
                        replied_user=True,
                    ),
                )
            except Exception as e:
                log.error(f"Error: {e}")
                await _send_generation_error(f"Some error occurred while image generation:\n{e}")
            finally:
                del img
                del output

            log.debug("Image sent to Discord")
            return

        # Multi-image path (count 2-4): run sequentially inside this single worker job.
        base_seed = random.getrandbits(64)
        succeeded_images: list[PILImage.Image] = []
        succeeded_seeds: list[int | None] = []
        total_gen_time = 0.0
        positive_text = ""
        negative_text = ""
        first_settings: dict | None = None
        failed_count = 0
        last_error_message: str | None = None

        for idx in range(count):
            target_seed = (base_seed + idx) % _SEED_MODULUS
            sub_image = _clone_image_for_seed(image, target_seed)
            started = time.perf_counter()
            try:
                output, positive, negative, gen_time = await asyncio.wait_for(
                    model.generate(sub_image), timeout=outer_timeout
                )
            except asyncio.TimeoutError:
                log.error(
                    "Image generation %s/%s timed out after %ss (llm_enhance=%s)",
                    idx + 1,
                    count,
                    budget,
                    image.llm_prompt_enhance,
                )
                minutes = budget // 60
                if image.llm_prompt_enhance:
                    last_error_message = (
                        f"Image generation timed out after {minutes} minutes. "
                        "Try again without LLM enhance or with a simpler prompt."
                    )
                else:
                    last_error_message = (
                        f"Image generation timed out after {minutes} minutes. "
                        "The image may be too large or too complex. "
                        "Try a smaller photo or a simpler prompt."
                    )
                failed_count += 1
                _record_image_result(
                    getattr(self, "bot", None),
                    sub_image,
                    seconds=time.perf_counter() - started,
                    success=False,
                )
                continue
            except discord.HTTPException:
                last_error_message = (
                    f"Error generating prompt: {_preview_prompt(image.prompt, 200)}."
                )
                failed_count += 1
                _record_image_result(
                    getattr(self, "bot", None),
                    sub_image,
                    seconds=time.perf_counter() - started,
                    success=False,
                )
                continue
            except Exception as e:
                log.error(f"Generation {idx + 1}/{count} failed: {str(e)}")
                last_error_message = f"Image generation failed: {str(e)}"
                failed_count += 1
                _record_image_result(
                    getattr(self, "bot", None),
                    sub_image,
                    seconds=time.perf_counter() - started,
                    success=False,
                )
                continue

            images = getattr(output, "images", None) or []
            if not images:
                last_error_message = "Image generation produced no images."
                failed_count += 1
                _record_image_result(
                    getattr(self, "bot", None),
                    sub_image,
                    seconds=gen_time,
                    success=False,
                )
                continue

            img = images[0]
            _record_image_result(
                getattr(self, "bot", None),
                sub_image,
                seconds=gen_time,
                success=True,
            )
            succeeded_images.append(img)
            recorded_seed = extract_real_seed(sub_image)
            succeeded_seeds.append(recorded_seed if recorded_seed is not None else target_seed)
            total_gen_time += float(gen_time or 0.0)
            if first_settings is None and isinstance(getattr(sub_image, "generation_settings", None), dict):
                first_settings = dict(sub_image.generation_settings)
            if len(succeeded_images) == 1:
                positive_text = positive
                negative_text = negative

        if not succeeded_images:
            await _send_generation_error(
                last_error_message or "Image generation produced no images."
            )
            return

        if first_settings is not None:
            image.generation_settings = first_settings

        try:
            await post_generation_result(
                image.interaction.channel,
                image,
                result_images=succeeded_images,
                seeds=succeeded_seeds,
                positive=positive_text,
                negative=negative_text,
                gen_time=total_gen_time,
                author_id=image.interaction.user.id,
                guild_id=image.interaction.guild_id,
                allowed_mentions=discord.AllowedMentions(
                    everyone=False,
                    roles=False,
                    users=True,
                    replied_user=True,
                ),
            )
            if failed_count > 0:
                await _send_generation_error(
                    f"Note: {failed_count} of {count} requested images failed to generate."
                )
        except Exception as e:
            log.error(f"Error: {e}")
            await _send_generation_error(f"Some error occurred while image generation:\n{e}")
        finally:
            succeeded_images.clear()

        log.debug("Multi-image result sent to Discord")


    async def cog_load(self) -> None:
        self.__cog_app_commands__ = app_commands_for_tree(self.__cog_app_commands__)
        self.bot.add_dynamic_items(ModelTipsButton)

    def cog_unload(self):
        remove_dynamic_items = getattr(self.bot, "remove_dynamic_items", None)
        if callable(remove_dynamic_items):
            remove_dynamic_items(ModelTipsButton)
        self.image_generation.cancel()
        self.comfy_health_watcher.cancel()
        comfy_client.shutdown_if_bot_started()
        for model in self.models.values():
            model.unload_pipeline()


async def setup(bot):
    await bot.add_cog(ImageDiffusion(bot))
