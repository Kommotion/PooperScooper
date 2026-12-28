"""Built-in anonymous confessions, polls, and reply threads for Menaces to Sobriety."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import random
import re
import time
from collections.abc import Callable, Sequence
from io import BytesIO
from pathlib import Path
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks
from PIL import Image, ImageOps, PngImagePlugin

from cogs.utils.confessions_store import (
    DEFAULT_DB_PATH,
    DEFAULT_NEXT_NUMBER,
    MTS_CONFESSIONS_CHANNEL_ID,
    MTS_GUILD_ID,
    ConfessionEntry,
    ConfessionsStore,
    PollRecord,
)
from cogs.utils.constants import DATA_DIR

log = logging.getLogger(__name__)

NO_MENTIONS = discord.AllowedMentions.none()

POLL_DURATION_SECONDS = 86400.0
THREAD_AUTO_ARCHIVE_MINUTES = 4320  # 3 days
MAX_CONFESSION_LENGTH = 3900
MAX_POLL_QUESTION_LENGTH = 256
MAX_POLL_OPTION_LENGTH = 80
MAX_BUTTON_LABEL_LENGTH = 80
MAX_IMAGE_BYTES = 25 * 1024 * 1024  # 25 MB
SYNC_HISTORY_LIMIT = 100
SYNC_ARCHIVED_THREADS_LIMIT = 50
SYNC_THREAD_HISTORY_LIMIT = 100
OLD_CONFESSIONS_BOT_ID = 712011923176030229

PREVIEW_GUILD_ID = 1045144253627637830
PREVIEW_CHANNEL_ID = 1045149015756521493
PREVIEW_REQUEST_PATH = DATA_DIR / "confessions_preview_request.json"
PREVIEW_RESULT_PATH = DATA_DIR / "confessions_preview_result.json"
PREVIEW_REQUEST_MAX_AGE_SECONDS = 600.0
PREVIEW_POLL_INTERVAL_SECONDS = 5
PREVIEW_BUTTON_MESSAGE = (
    "This is a preview message — buttons here do not post or modify live confessions."
)

ALLOWED_IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp")
_CONTENT_TYPE_TO_EXT: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}
_EXT_TO_PIL_FORMAT: dict[str, str] = {
    ".png": "PNG",
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".webp": "WEBP",
    ".gif": "GIF",
}

_EMBED_NUMBER_RE = re.compile(r"Anonymous (?:Confession|Reply) \(#(\d+)\)")

_OWNER_COMMANDS = frozenset(
    {
        "confessadmin",
        "confessadmin status",
        "confessadmin set-counter",
        "confessadmin sync-counter",
        "confessadmin preview",
    }
)

CONFESSADMIN_USAGE = (
    "Usage:\n"
    "• `!confessadmin` or `!confessadmin status` — show counter, channel, active polls, bans, and sticky ID\n"
    "• `!confessadmin set-counter <number>` — set the next confession number\n"
    "• `!confessadmin sync-counter` — scan recent history/threads in live #confessions and advance the counter\n"
    "• `!confessadmin preview` — post an isolated preview to the Pooperscooper Support test channel"
)


# ----------------------------------------------------------------------
# Pure embed / label / view builders
# ----------------------------------------------------------------------


def random_confession_colour() -> discord.Colour:
    """Return a random vibrant embed colour for anonymous posts."""
    return discord.Colour.from_hsv(random.random(), 0.72, 0.92)


def _truncate_label(text: str, limit: int = MAX_BUTTON_LABEL_LENGTH) -> str:
    cleaned = str(text).strip()
    if len(cleaned) <= limit:
        return cleaned
    if limit <= 1:
        return "…"
    return cleaned[: limit - 1].rstrip() + "…"


def _format_ended_poll_button_label(option: str, count: int) -> str:
    suffix = f" ({count})"
    max_opt_len = MAX_BUTTON_LABEL_LENGTH - len(suffix)
    return f"{_truncate_label(option, max_opt_len)}{suffix}"


def build_confession_embed(
    number: int,
    text: str | None = None,
    *,
    image_filename: str | None = None,
    colour: discord.Colour | None = None,
) -> discord.Embed:
    """Build an anonymous confession embed matching MTS #confessions formatting."""
    cleaned = (text or "").strip()
    description: str | None = f'"{cleaned}"' if cleaned else None
    embed = discord.Embed(
        title=f"Anonymous Confession (#{number})",
        description=description,
        colour=colour if colour is not None else random_confession_colour(),
    )
    if image_filename:
        embed.set_image(url=f"attachment://{image_filename}")
    return embed


def build_poll_embed(
    number: int,
    question: str,
    options: Sequence[str],
    ends_at: float,
    *,
    ended: bool = False,
    vote_counts: Sequence[int] | None = None,
    colour: discord.Colour | None = None,
) -> discord.Embed:
    """Build an anonymous poll embed for active or ended state."""
    cleaned_question = str(question).strip()
    opt_list = [str(opt).strip() for opt in options]
    counts = list(vote_counts) if vote_counts is not None else [0] * len(opt_list)
    if len(counts) < len(opt_list):
        counts.extend([0] * (len(opt_list) - len(counts)))

    end_ts = int(ends_at)
    lines: list[str] = [f'"{cleaned_question}"', ""]

    if not ended:
        for idx, opt in enumerate(opt_list, start=1):
            lines.append(f"{idx}. {opt}")
        lines.append("")
        lines.append(f"**Ends** <t:{end_ts}:R>")
    else:
        total_votes = sum(counts[: len(opt_list)])
        max_votes = max(counts[: len(opt_list)], default=0)
        for idx, (opt, count) in enumerate(zip(opt_list, counts), start=1):
            pct = round((count / total_votes) * 100) if total_votes > 0 else 0
            vote_word = "vote" if count == 1 else "votes"
            if max_votes > 0 and count == max_votes:
                lines.append(f"{idx}. ✅ **{opt}** — **{count} {vote_word} ({pct}%)**")
            else:
                lines.append(f"{idx}. {opt} — {count} {vote_word} ({pct}%)")
        total_word = "vote" if total_votes == 1 else "votes"
        lines.append("")
        lines.append(f"**Total votes:** {total_votes} {total_word}")
        lines.append(f"**Ended** <t:{end_ts}:R>")

    return discord.Embed(
        title=f"Anonymous Confession (#{number})",
        description="\n".join(lines),
        colour=colour if colour is not None else random_confession_colour(),
    )


def build_reply_embed(
    number: int,
    text: str,
    *,
    colour: discord.Colour | None = None,
) -> discord.Embed:
    """Build an anonymous reply embed posted inside a confession's reply thread."""
    cleaned = str(text).strip()
    return discord.Embed(
        title=f"Anonymous Reply (#{number})",
        description=f'"{cleaned}"',
        colour=colour if colour is not None else random_confession_colour(),
    )


# ----------------------------------------------------------------------
# Persistent DynamicItem buttons & view builders
# ----------------------------------------------------------------------


class StickyConfessButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"confess:submit",
):
    """Persistent sticky button to open the anonymous confession modal."""

    def __init__(self, *, row: int | None = None) -> None:
        super().__init__(
            discord.ui.Button(
                label="Submit a confession!",
                style=discord.ButtonStyle.primary,
                custom_id="confess:submit",
            ),
            row=row,
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> StickyConfessButton:
        return cls()

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("Confessions")
        if cog is None:
            await _safe_ephemeral(interaction, "Confessions are currently unavailable.")
            return
        await cog.handle_sticky_confess_button(interaction)


class StickyPollButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"confess:poll_open",
):
    """Persistent sticky button to open the anonymous poll modal."""

    def __init__(self, *, row: int | None = None) -> None:
        super().__init__(
            discord.ui.Button(
                label="Submit a poll!",
                style=discord.ButtonStyle.primary,
                custom_id="confess:poll_open",
            ),
            row=row,
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> StickyPollButton:
        return cls()

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("Confessions")
        if cog is None:
            await _safe_ephemeral(interaction, "Confessions are currently unavailable.")
            return
        await cog.handle_sticky_poll_button(interaction)


class ReplyButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"confess:reply:(?P<target>[0-9]+)",
):
    """Persistent button to submit an anonymous reply to a specific confession/poll."""

    def __init__(self, target_number: int, *, row: int | None = None) -> None:
        self.target_number = int(target_number)
        super().__init__(
            discord.ui.Button(
                label="Reply",
                style=discord.ButtonStyle.secondary,
                custom_id=f"confess:reply:{self.target_number}",
            ),
            row=row,
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> ReplyButton:
        return cls(int(match["target"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("Confessions")
        if cog is None:
            await _safe_ephemeral(interaction, "Confessions are currently unavailable.")
            return
        await cog.handle_reply_button(interaction, self.target_number)


class PollVoteButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"confess:poll:(?P<entry>[0-9]+):(?P<idx>[0-9]+)",
):
    """Persistent button representing one votable option on an anonymous poll."""

    def __init__(
        self,
        entry_number: int,
        option_index: int,
        *,
        label: str = "Vote",
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        disabled: bool = False,
        row: int | None = None,
    ) -> None:
        self.entry_number = int(entry_number)
        self.option_index = int(option_index)
        super().__init__(
            discord.ui.Button(
                label=_truncate_label(label, MAX_BUTTON_LABEL_LENGTH),
                style=style,
                disabled=disabled,
                custom_id=f"confess:poll:{self.entry_number}:{self.option_index}",
            ),
            row=row,
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> PollVoteButton:
        return cls(
            int(match["entry"]),
            int(match["idx"]),
            label=getattr(item, "label", None) or "Vote",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("Confessions")
        if cog is None:
            await _safe_ephemeral(interaction, "Confessions are currently unavailable.")
            return
        await cog.handle_poll_vote(interaction, self.entry_number, self.option_index)


def build_sticky_view(target_number: int) -> discord.ui.View:
    """Single-row sticky action view placed on the latest confession in #confessions."""
    view = discord.ui.View(timeout=None)
    view.add_item(StickyConfessButton(row=0))
    view.add_item(StickyPollButton(row=0))
    view.add_item(ReplyButton(target_number, row=0))
    return view


def build_poll_view(
    entry_number: int,
    options: Sequence[str],
    *,
    ended: bool = False,
    vote_counts: Sequence[int] | None = None,
    include_sticky: bool = False,
) -> discord.ui.View:
    """View for an anonymous poll (row 0 = poll vote buttons, optional row 1 = sticky buttons)."""
    opt_list = [str(opt).strip() for opt in options]
    counts = list(vote_counts) if vote_counts is not None else [0] * len(opt_list)
    if len(counts) < len(opt_list):
        counts.extend([0] * (len(opt_list) - len(counts)))
    max_votes = max(counts[: len(opt_list)], default=0)

    view = discord.ui.View(timeout=None)
    for idx, opt in enumerate(opt_list):
        if ended:
            count = counts[idx]
            label = _format_ended_poll_button_label(opt, count)
            style = (
                discord.ButtonStyle.success
                if count == max_votes and max_votes > 0
                else discord.ButtonStyle.secondary
            )
            disabled = True
        else:
            label = _truncate_label(opt, MAX_BUTTON_LABEL_LENGTH)
            style = discord.ButtonStyle.secondary
            disabled = False

        view.add_item(
            PollVoteButton(
                entry_number,
                idx,
                label=label,
                style=style,
                disabled=disabled,
                row=0,
            )
        )

    if include_sticky:
        view.add_item(StickyConfessButton(row=1))
        view.add_item(StickyPollButton(row=1))
        view.add_item(ReplyButton(entry_number, row=1))

    return view


def build_reply_view(parent_number: int) -> discord.ui.View:
    """Single-row reply view placed on replies inside a confession's reply thread."""
    view = discord.ui.View(timeout=None)
    view.add_item(ReplyButton(parent_number, row=0))
    return view


class PreviewButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"preview:(?P<tag>[a-z0-9_:-]+)",
):
    """Non-live preview button that only replies privately that this is a preview."""

    def __init__(
        self,
        tag: str,
        *,
        label: str = "Preview",
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        disabled: bool = False,
        row: int | None = None,
    ) -> None:
        self.tag = str(tag)
        super().__init__(
            discord.ui.Button(
                label=_truncate_label(label, MAX_BUTTON_LABEL_LENGTH),
                style=style,
                disabled=disabled,
                custom_id=f"preview:{self.tag}",
            ),
            row=row,
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> PreviewButton:
        return cls(
            match["tag"],
            label=getattr(item, "label", None) or "Preview",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await _safe_ephemeral(interaction, PREVIEW_BUTTON_MESSAGE)


def build_preview_view(source_view: discord.ui.View) -> discord.ui.View:
    """Clone a real confessions view replacing all live custom_ids with preview-only buttons."""
    preview_view = discord.ui.View(timeout=None)
    for idx, child in enumerate(source_view.children):
        src_btn = child.item if isinstance(child, discord.ui.DynamicItem) else child
        orig_id = str(getattr(src_btn, "custom_id", "") or "")
        if orig_id.startswith("confess:"):
            tag = orig_id[len("confess:") :]
        else:
            tag = f"btn:{idx}"
        preview_view.add_item(
            PreviewButton(
                tag,
                label=getattr(src_btn, "label", None) or "Preview",
                style=getattr(src_btn, "style", discord.ButtonStyle.secondary),
                disabled=bool(getattr(src_btn, "disabled", False)),
                row=getattr(child, "row", None),
            )
        )
    return preview_view


def _generate_preview_png() -> bytes:
    """Generate a small sample PNG and strip its metadata via strip_image_metadata."""
    img = Image.new("RGBA", (240, 120), (88, 101, 242, 255))
    img.paste((255, 255, 255, 255), (30, 40, 210, 80))
    pnginfo = PngImagePlugin.PngInfo()
    pnginfo.add_text("Comment", "preview-metadata-to-strip")
    raw_buf = BytesIO()
    img.save(raw_buf, format="PNG", pnginfo=pnginfo)
    return strip_image_metadata(raw_buf.getvalue(), ".png")


# ----------------------------------------------------------------------
# Modals
# ----------------------------------------------------------------------


class ConfessionModal(discord.ui.Modal, title="Submit a confession"):
    confession_label = discord.ui.Label(
        text="Confession",
        component=discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            placeholder="Type your anonymous confession here (optional if uploading an image)...",
            required=False,
            max_length=MAX_CONFESSION_LENGTH,
        ),
    )
    image_label = discord.ui.Label(
        text="Image or GIF (optional)",
        component=discord.ui.FileUpload(required=False, min_values=0, max_values=1),
    )

    def __init__(self, cog: Confessions) -> None:
        super().__init__()
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction) -> None:
        text_input = self.confession_label.component
        text = getattr(text_input, "value", None)
        upload = self.image_label.component
        values = list(getattr(upload, "values", None) or ())
        attachment = values[0] if values else None
        await self.cog.submit_confession(
            interaction,
            text=text,
            attachment=attachment,
        )


class PollModal(discord.ui.Modal, title="Submit an anonymous poll"):
    question = discord.ui.TextInput(
        label="Question",
        style=discord.TextStyle.short,
        placeholder="Ask your anonymous poll question...",
        required=True,
        max_length=MAX_POLL_QUESTION_LENGTH,
    )
    options_input = discord.ui.TextInput(
        label="Options (2–5, one per line)",
        style=discord.TextStyle.paragraph,
        placeholder="Option 1\nOption 2\nOption 3",
        required=True,
        max_length=500,
    )

    def __init__(self, cog: Confessions) -> None:
        super().__init__()
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw_lines = (self.options_input.value or "").splitlines()
        options = [line.strip() for line in raw_lines if line.strip()]
        await self.cog.submit_poll(
            interaction,
            question=self.question.value,
            options=options,
        )


class ReplyModal(discord.ui.Modal, title="Submit an anonymous reply"):
    target_input = discord.ui.TextInput(
        label="Confession #",
        style=discord.TextStyle.short,
        placeholder="e.g. 3418",
        required=True,
        max_length=12,
    )
    reply_text = discord.ui.TextInput(
        label="Reply",
        style=discord.TextStyle.paragraph,
        placeholder="Write your anonymous reply...",
        required=True,
        max_length=MAX_CONFESSION_LENGTH,
    )

    def __init__(self, cog: Confessions, default_target: int | None = None) -> None:
        super().__init__()
        self.cog = cog
        if default_target is not None:
            self.target_input.default = str(int(default_target))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw_target = (self.target_input.value or "").strip().lstrip("#").strip()
        try:
            target_number = int(raw_target)
        except ValueError:
            await _safe_ephemeral(
                interaction,
                "Please enter a valid confession number (e.g. `3418`).",
            )
            return
        if target_number < 1:
            await _safe_ephemeral(
                interaction,
                "Please enter a valid confession number (e.g. `3418`).",
            )
            return
        await self.cog.submit_reply(
            interaction,
            target_number=target_number,
            text=self.reply_text.value,
        )


# ----------------------------------------------------------------------
# Internal helpers
# ----------------------------------------------------------------------


async def _safe_ephemeral(interaction: discord.Interaction, content: str) -> None:
    kwargs: dict[str, Any] = {
        "content": content,
        "ephemeral": True,
        "allowed_mentions": NO_MENTIONS,
    }
    if interaction.response.is_done():
        await interaction.followup.send(**kwargs)
    else:
        await interaction.response.send_message(**kwargs)


def _extract_guild_id(interaction: discord.Interaction) -> int | None:
    guild = getattr(interaction, "guild", None)
    gid = getattr(guild, "id", None) if guild is not None else getattr(interaction, "guild_id", None)
    return int(gid) if gid is not None else None


def _has_manage_messages(interaction: discord.Interaction) -> bool:
    perms = getattr(interaction, "permissions", None)
    if perms is not None and hasattr(perms, "manage_messages"):
        return bool(perms.manage_messages)
    user = getattr(interaction, "user", None)
    guild_perms = getattr(user, "guild_permissions", None)
    if guild_perms is not None and hasattr(guild_perms, "manage_messages"):
        return bool(guild_perms.manage_messages)
    return False


def _detect_image_extension(attachment: Any) -> str | None:
    filename = str(getattr(attachment, "filename", None) or "").strip().lower()
    for ext in ALLOWED_IMAGE_EXTENSIONS:
        if filename.endswith(ext):
            return ext
    content_type = str(getattr(attachment, "content_type", None) or "").split(";")[0].strip().lower()
    return _CONTENT_TYPE_TO_EXT.get(content_type)


def strip_image_metadata(data: bytes, ext: str) -> bytes:
    """Strip EXIF/XMP/ICC/comment metadata from still images while preserving orientation.

    Animated GIF, animated WebP, and APNG images are returned unchanged.
    If Pillow cannot decode the input, the original bytes are returned unchanged.
    """
    if not data:
        return data
    norm_ext = str(ext or "").strip().lower()
    target_format = _EXT_TO_PIL_FORMAT.get(norm_ext)
    try:
        with Image.open(BytesIO(data)) as img:
            if bool(getattr(img, "is_animated", False)) or int(getattr(img, "n_frames", 1) or 1) > 1:
                return data

            fmt = target_format or (img.format or "").upper()
            if fmt not in {"PNG", "JPEG", "WEBP", "GIF"}:
                return data

            transposed = ImageOps.exif_transpose(img)
            if transposed is None:
                transposed = img

            transparency = transposed.info.get("transparency")
            transposed.info.clear()

            save_kwargs: dict[str, Any] = {}
            out_img = transposed

            if fmt == "JPEG":
                if out_img.mode in {"RGBA", "LA", "PA"}:
                    background = Image.new("RGB", out_img.size, (255, 255, 255))
                    rgba = out_img.convert("RGBA")
                    background.paste(rgba, mask=rgba.getchannel("A"))
                    out_img = background
                elif out_img.mode not in {"RGB", "L", "CMYK"}:
                    out_img = out_img.convert("RGB")
                save_kwargs["quality"] = 95
            elif fmt == "PNG":
                if out_img.mode == "P" and transparency is not None:
                    save_kwargs["transparency"] = transparency
            elif fmt == "WEBP":
                if out_img.mode == "P":
                    out_img = out_img.convert("RGBA" if transparency is not None else "RGB")
                elif out_img.mode not in {"RGB", "RGBA", "L", "LA"}:
                    out_img = out_img.convert("RGBA" if "A" in out_img.mode else "RGB")
                save_kwargs["quality"] = 95
            elif fmt == "GIF":
                if out_img.mode == "P" and transparency is not None:
                    save_kwargs["transparency"] = transparency

            out = BytesIO()
            out_img.save(out, format=fmt, **save_kwargs)
            cleaned_bytes = out.getvalue()
            if len(cleaned_bytes) > MAX_IMAGE_BYTES:
                return data
            return cleaned_bytes
    except Exception:
        return data


def _command_is_confessadmin(command: object) -> bool:
    qualified = getattr(command, "qualified_name", None)
    return isinstance(qualified, str) and qualified in _OWNER_COMMANDS


def _extract_numbers_from_text(text: Any) -> list[int]:
    if not isinstance(text, str) or not text:
        return []
    found: list[int] = []
    for match in _EMBED_NUMBER_RE.finditer(text):
        try:
            found.append(int(match.group(1)))
        except (TypeError, ValueError):
            continue
    return found


def _parse_number_from_embed(embed: Any) -> int | None:
    title = getattr(embed, "title", None)
    nums = _extract_numbers_from_text(title)
    return max(nums) if nums else None


def _extract_numbers_from_components(components: Any) -> list[int]:
    """Recursively extract confession/reply numbers from message components (including Components V2)."""
    if components is None:
        return []
    found: list[int] = []
    seen: set[int] = set()

    def _walk(node: Any) -> None:
        if node is None:
            return
        if isinstance(node, (str, bytes)):
            if isinstance(node, str):
                found.extend(_extract_numbers_from_text(node))
            return

        node_id = id(node)
        if node_id in seen:
            return
        seen.add(node_id)

        if isinstance(node, dict):
            for field in ("content", "text", "label", "title", "description"):
                val = node.get(field)
                if isinstance(val, str):
                    found.extend(_extract_numbers_from_text(val))
            for child_list_key in ("components", "children"):
                children = node.get(child_list_key)
                if isinstance(children, (list, tuple)):
                    for child in children:
                        _walk(child)
            for single_key in ("component", "accessory"):
                if single_key in node:
                    _walk(node[single_key])
            return

        if isinstance(node, (list, tuple)):
            for item in node:
                _walk(item)
            return

        for field in ("content", "text", "label", "title", "description"):
            val = getattr(node, field, None)
            if isinstance(val, str):
                found.extend(_extract_numbers_from_text(val))

        for child_list_attr in ("children", "components"):
            children = getattr(node, child_list_attr, None)
            if children is not None and not isinstance(children, (str, bytes)):
                try:
                    for child in children:
                        _walk(child)
                except TypeError:
                    pass

        for single_attr in ("component", "accessory"):
            child = getattr(node, single_attr, None)
            if child is not None:
                _walk(child)

    _walk(components)
    return found


def _message_authored_by_allowed(msg: Any, allowed_author_ids: frozenset[int]) -> bool:
    author = getattr(msg, "author", None)
    author_id = getattr(author, "id", None)
    if author_id is None:
        return False
    try:
        return int(author_id) in allowed_author_ids
    except (TypeError, ValueError):
        return False


def _parse_max_number_from_message(msg: Any, allowed_author_ids: frozenset[int]) -> int | None:
    if not _message_authored_by_allowed(msg, allowed_author_ids):
        return None
    numbers: list[int] = []
    for embed in getattr(msg, "embeds", None) or ():
        num = _parse_number_from_embed(embed)
        if num is not None:
            numbers.append(num)
    numbers.extend(_extract_numbers_from_text(getattr(msg, "content", None)))
    numbers.extend(_extract_numbers_from_components(getattr(msg, "components", None)))
    return max(numbers) if numbers else None


# ----------------------------------------------------------------------
# Main Cog
# ----------------------------------------------------------------------


class Confessions(commands.Cog):
    """Anonymous confessions, polls, and reply threads for Menaces to Sobriety."""

    def __init__(
        self,
        bot: commands.Bot,
        *,
        store: ConfessionsStore | None = None,
        db_path: str | Path | None = None,
        now_fn: Callable[[], float] | None = None,
        preview_request_path: str | Path | None = None,
        preview_result_path: str | Path | None = None,
        enable_preview_watcher: bool | None = None,
    ) -> None:
        self.bot = bot
        self._owns_store = store is None
        self.store = store if store is not None else ConfessionsStore(db_path)
        self._now_fn = now_fn
        self._post_lock = asyncio.Lock()
        self._preview_lock = asyncio.Lock()
        self._preview_request_path = Path(
            PREVIEW_REQUEST_PATH if preview_request_path is None else preview_request_path
        )
        self._preview_result_path = Path(
            PREVIEW_RESULT_PATH if preview_result_path is None else preview_result_path
        )
        self._enable_preview_watcher = (
            isinstance(bot, commands.Bot)
            if enable_preview_watcher is None
            else bool(enable_preview_watcher)
        )

        self.delete_context_menu = app_commands.ContextMenu(
            name="Delete",
            callback=self.delete_confession_context_menu,
            type=discord.AppCommandType.message,
        )
        self.delete_context_menu.default_permissions = discord.Permissions(manage_messages=True)
        app_commands.guild_only()(self.delete_context_menu)

    def _now(self) -> float:
        return float(self._now_fn() if self._now_fn is not None else time.time())

    async def cog_load(self) -> None:
        add_dyn = getattr(self.bot, "add_dynamic_items", None)
        if callable(add_dyn):
            add_dyn(
                StickyConfessButton,
                StickyPollButton,
                ReplyButton,
                PollVoteButton,
                PreviewButton,
            )

        tree = getattr(self.bot, "tree", None)
        if tree is not None:
            existing = tree.get_command(
                self.delete_context_menu.name,
                type=self.delete_context_menu.type,
            )
            if existing is None:
                tree.add_command(self.delete_context_menu)

        self._start_loops()

    async def cog_unload(self) -> None:
        if self.check_expired_polls.is_running():
            self.check_expired_polls.cancel()
        if self.check_preview_request.is_running():
            self.check_preview_request.cancel()

        rem_dyn = getattr(self.bot, "remove_dynamic_items", None)
        if callable(rem_dyn):
            rem_dyn(
                StickyConfessButton,
                StickyPollButton,
                ReplyButton,
                PollVoteButton,
                PreviewButton,
            )

        tree = getattr(self.bot, "tree", None)
        if tree is not None:
            tree.remove_command(
                self.delete_context_menu.name,
                type=self.delete_context_menu.type,
            )

        if self._owns_store:
            self.store.close()

    def _start_loops(self) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if not self.check_expired_polls.is_running():
            self.check_expired_polls.start()
        if self._enable_preview_watcher and not self.check_preview_request.is_running():
            self.check_preview_request.start()

    async def _user_is_owner(self, user: object) -> bool:
        if user is None:
            return False
        checker = getattr(self.bot, "is_owner", None)
        if not callable(checker):
            return False
        try:
            result = checker(user)
            if inspect.isawaitable(result):
                result = await result
            return bool(result)
        except Exception:
            log.exception("Confessions owner check failed")
            return False

    async def cog_command_error(self, ctx: commands.Context, error: Exception) -> None:
        if not _command_is_confessadmin(getattr(ctx, "command", None)):
            log.error("Confessions command failed", exc_info=error)
            return
        if isinstance(error, commands.CheckFailure):
            return
        log.error("Confessions admin command failed", exc_info=error)

    # ------------------------------------------------------------------
    # Channel / thread resolution
    # ------------------------------------------------------------------

    def _guild(self, guild_id: int):
        getter = getattr(self.bot, "get_guild", None)
        return getter(int(guild_id)) if callable(getter) else None

    async def _resolve_channel(
        self,
        channel_id: int,
        *,
        guild_id: int | None = MTS_GUILD_ID,
    ) -> Any | None:
        cid = int(channel_id)
        getter = getattr(self.bot, "get_channel", None)
        channel = getter(cid) if callable(getter) else None
        if channel is not None:
            return channel

        if guild_id is not None:
            guild = self._guild(guild_id)
            if guild is not None:
                guild_get = getattr(guild, "get_channel", None)
                if callable(guild_get):
                    channel = guild_get(cid)
                    if channel is not None:
                        return channel
                thread_get = getattr(guild, "get_thread", None)
                if callable(thread_get):
                    channel = thread_get(cid)
                    if channel is not None:
                        return channel

        fetcher = getattr(self.bot, "fetch_channel", None)
        if callable(fetcher):
            try:
                return await fetcher(cid)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return None
        return None

    async def _resolve_confessions_channel(self) -> Any | None:
        return await self._resolve_channel(MTS_CONFESSIONS_CHANNEL_ID, guild_id=MTS_GUILD_ID)

    # ------------------------------------------------------------------
    # Access checks & counter scan helpers
    # ------------------------------------------------------------------

    def _allowed_counter_author_ids(self) -> frozenset[int]:
        allowed = {OLD_CONFESSIONS_BOT_ID}
        bot_user = getattr(self.bot, "user", None)
        bot_id = getattr(bot_user, "id", None)
        if bot_id is not None:
            allowed.add(int(bot_id))
        return frozenset(allowed)

    def _compute_non_decreasing_next_number(self, max_found: int) -> int:
        current_next = self.store.get_next_number()
        highest_entry = self.store.get_highest_entry_number()
        highest_entry_next = (highest_entry + 1) if highest_entry is not None else 1
        return max(int(max_found) + 1, current_next, highest_entry_next)

    async def _scan_channel_for_max_number(self, channel: Any) -> int | None:
        """Scan channel history, Components V2, and attached/active/archived threads for the max number.

        Only counts messages authored by the old Confessions bot or PooperScooper itself.
        Propagates history/thread listing errors so callers can treat them as scan failures.
        """
        history_fn = getattr(channel, "history", None)
        if channel is None or not callable(history_fn):
            raise RuntimeError("Channel history is unavailable.")

        allowed_author_ids = self._allowed_counter_author_ids()
        max_found: int | None = None
        threads_by_id: dict[int, Any] = {}
        channel_id = getattr(channel, "id", None)

        def _consider(num: int | None) -> None:
            nonlocal max_found
            if num is not None and (max_found is None or num > max_found):
                max_found = num

        def _remember_thread(thread: Any) -> None:
            if thread is None:
                return
            tid = getattr(thread, "id", None)
            key = int(tid) if tid is not None else id(thread)
            threads_by_id.setdefault(key, thread)

        async for msg in history_fn(limit=SYNC_HISTORY_LIMIT):
            _consider(_parse_max_number_from_message(msg, allowed_author_ids))
            msg_thread = getattr(msg, "thread", None)
            if msg_thread is not None:
                _remember_thread(msg_thread)

        # Active threads under the scanned channel
        guild = getattr(channel, "guild", None) or self._guild(MTS_GUILD_ID)
        if guild is not None:
            active_fn = getattr(guild, "active_threads", None)
            if callable(active_fn):
                active_threads = active_fn()
                if inspect.isawaitable(active_threads):
                    active_threads = await active_threads
                for thread in active_threads or ():
                    parent_id = getattr(thread, "parent_id", None)
                    if parent_id is None:
                        parent = getattr(thread, "parent", None)
                        parent_id = getattr(parent, "id", None)
                    if (
                        channel_id is not None
                        and parent_id is not None
                        and int(parent_id) == int(channel_id)
                    ):
                        _remember_thread(thread)

        # Archived public threads under the scanned channel (bounded)
        archived_fn = getattr(channel, "archived_threads", None)
        if callable(archived_fn):
            archived_iter = archived_fn(limit=SYNC_ARCHIVED_THREADS_LIMIT)
            if inspect.isawaitable(archived_iter):
                archived_iter = await archived_iter
            archived_count = 0
            if hasattr(archived_iter, "__aiter__"):
                async for thread in archived_iter:
                    _remember_thread(thread)
                    archived_count += 1
                    if archived_count >= SYNC_ARCHIVED_THREADS_LIMIT:
                        break
            else:
                for thread in archived_iter or ():
                    _remember_thread(thread)
                    archived_count += 1
                    if archived_count >= SYNC_ARCHIVED_THREADS_LIMIT:
                        break

        # Scan recent messages inside each collected thread
        for thread in threads_by_id.values():
            t_history_fn = getattr(thread, "history", None)
            if not callable(t_history_fn):
                continue
            async for msg in t_history_fn(limit=SYNC_THREAD_HISTORY_LIMIT):
                _consider(_parse_max_number_from_message(msg, allowed_author_ids))

        return max_found

    def _check_mts_and_not_banned(self, interaction: discord.Interaction) -> str | None:
        guild_id = _extract_guild_id(interaction)
        if guild_id != MTS_GUILD_ID:
            return "Anonymous confessions are only available in Menaces to Sobriety."
        user = getattr(interaction, "user", None)
        if user is not None and self.store.is_banned(MTS_GUILD_ID, int(user.id)):
            return "You are banned from using anonymous confessions in this server."
        return None

    def _check_mod_access(self, interaction: discord.Interaction) -> str | None:
        guild_id = _extract_guild_id(interaction)
        if guild_id != MTS_GUILD_ID:
            return "Anonymous confessions moderation is only available in Menaces to Sobriety."
        if not _has_manage_messages(interaction):
            return "You need the **Manage Messages** permission to use this command."
        return None

    # ------------------------------------------------------------------
    # Sticky button rotation
    # ------------------------------------------------------------------

    async def _strip_previous_sticky(
        self,
        channel: Any,
        prev_msg_id: int | None,
        prev_entry_num: int | None,
        *,
        new_msg_id: int,
    ) -> None:
        if prev_msg_id is None or prev_msg_id == new_msg_id:
            return
        current_channel_id = int(getattr(channel, "id", MTS_CONFESSIONS_CHANNEL_ID))
        if current_channel_id != MTS_CONFESSIONS_CHANNEL_ID:
            return
        prev_entry = (
            self.store.get_entry(prev_entry_num) if prev_entry_num is not None else None
        )
        if prev_entry is None:
            prev_entry = self.store.get_entry_by_message_id(int(prev_msg_id))
        if prev_entry is not None and int(prev_entry.channel_id) != current_channel_id:
            return
        fetch_msg = getattr(channel, "fetch_message", None)
        if not callable(fetch_msg):
            return
        try:
            prev_msg = await fetch_msg(int(prev_msg_id))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return

        prev_msg_channel = getattr(prev_msg, "channel", None)
        prev_msg_channel_id = getattr(prev_msg_channel, "id", None)
        if prev_msg_channel_id is not None and int(prev_msg_channel_id) != current_channel_id:
            return

        prev_poll = self.store.get_poll(prev_entry_num) if prev_entry_num is not None else None
        try:
            if prev_poll is not None:
                counts = self.store.get_poll_vote_counts(prev_poll.entry_number)
                updated_view = build_poll_view(
                    prev_poll.entry_number,
                    prev_poll.options,
                    ended=prev_poll.ended,
                    vote_counts=counts,
                    include_sticky=False,
                )
                await prev_msg.edit(view=updated_view)
            else:
                await prev_msg.edit(view=None)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return

    # ------------------------------------------------------------------
    # Core submission handlers
    # ------------------------------------------------------------------

    async def submit_confession(
        self,
        interaction: discord.Interaction,
        *,
        text: str | None = None,
        attachment: Any | None = None,
    ) -> None:
        denied = self._check_mts_and_not_banned(interaction)
        if denied is not None:
            await _safe_ephemeral(interaction, denied)
            return

        cleaned = (text or "").strip()
        if not cleaned and attachment is None:
            await _safe_ephemeral(
                interaction,
                "Please write a confession or attach an image/GIF.",
            )
            return

        if len(cleaned) > MAX_CONFESSION_LENGTH:
            await _safe_ephemeral(
                interaction,
                f"Your confession is too long ({len(cleaned)}/{MAX_CONFESSION_LENGTH} characters).",
            )
            return

        image_bytes: bytes | None = None
        image_ext: str | None = None
        if attachment is not None:
            image_ext = _detect_image_extension(attachment)
            if image_ext is None:
                await _safe_ephemeral(
                    interaction,
                    "Only images and GIFs are supported (`.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`).",
                )
                return
            reported_size = getattr(attachment, "size", None)
            if isinstance(reported_size, int) and reported_size > MAX_IMAGE_BYTES:
                await _safe_ephemeral(
                    interaction,
                    "That image is too large. Maximum file size is 25 MB.",
                )
                return

            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True, thinking=True)

            try:
                raw = await attachment.read()
                image_bytes = bytes(raw)
            except Exception:
                log.exception("Failed reading confession image attachment")
                await _safe_ephemeral(
                    interaction,
                    "Couldn't download your image attachment. Please try again.",
                )
                return

            if not image_bytes:
                await _safe_ephemeral(interaction, "The uploaded image file was empty.")
                return
            if len(image_bytes) > MAX_IMAGE_BYTES:
                await _safe_ephemeral(
                    interaction,
                    "That image is too large. Maximum file size is 25 MB.",
                )
                return

            image_bytes = await asyncio.to_thread(strip_image_metadata, image_bytes, image_ext)

        channel = await self._resolve_confessions_channel()
        if channel is None:
            await _safe_ephemeral(
                interaction,
                "Couldn't find the #confessions channel. Please ask an admin to check the configuration.",
            )
            return

        async with self._post_lock:
            prev_msg_id, prev_entry_num = self.store.get_latest_sticky()
            number = self.store.allocate_number()

            image_filename: str | None = None
            send_kwargs: dict[str, Any] = {
                "allowed_mentions": NO_MENTIONS,
                "view": build_sticky_view(number),
            }
            if image_bytes is not None and image_ext is not None:
                image_filename = f"confession_{number}{image_ext}"
                send_kwargs["file"] = discord.File(BytesIO(image_bytes), filename=image_filename)

            embed = build_confession_embed(
                number,
                cleaned or None,
                image_filename=image_filename,
            )
            send_kwargs["embed"] = embed

            try:
                sent = await channel.send(**send_kwargs)
            except Exception:
                log.exception("Failed to post anonymous confession #%s", number)
                await _safe_ephemeral(
                    interaction,
                    "Something went wrong posting your confession. Please try again.",
                )
                return

            self.store.save_entry(
                number=number,
                kind="confession",
                guild_id=MTS_GUILD_ID,
                channel_id=MTS_CONFESSIONS_CHANNEL_ID,
                message_id=int(sent.id),
                author_id=int(interaction.user.id),
                content=cleaned,
                has_image=image_filename is not None,
                created_at=self._now(),
            )
            self.store.set_latest_sticky(int(sent.id), number)
            await self._strip_previous_sticky(
                channel,
                prev_msg_id,
                prev_entry_num,
                new_msg_id=int(sent.id),
            )

        await _safe_ephemeral(interaction, f"Your confession (#{number}) has been posted.")

    async def submit_poll(
        self,
        interaction: discord.Interaction,
        *,
        question: str,
        options: Sequence[str],
    ) -> None:
        denied = self._check_mts_and_not_banned(interaction)
        if denied is not None:
            await _safe_ephemeral(interaction, denied)
            return

        cleaned_q = (question or "").strip()
        if not cleaned_q:
            await _safe_ephemeral(interaction, "Please provide a poll question.")
            return
        if len(cleaned_q) > MAX_POLL_QUESTION_LENGTH:
            await _safe_ephemeral(
                interaction,
                f"Poll question must be {MAX_POLL_QUESTION_LENGTH} characters or fewer.",
            )
            return

        cleaned_opts = [str(opt).strip() for opt in options if str(opt).strip()]
        if not (2 <= len(cleaned_opts) <= 5):
            await _safe_ephemeral(
                interaction,
                "Please provide between 2 and 5 poll options (one per line).",
            )
            return

        too_long = [opt for opt in cleaned_opts if len(opt) > MAX_POLL_OPTION_LENGTH]
        if too_long:
            await _safe_ephemeral(
                interaction,
                f"Each poll option must be {MAX_POLL_OPTION_LENGTH} characters or fewer.",
            )
            return

        channel = await self._resolve_confessions_channel()
        if channel is None:
            await _safe_ephemeral(
                interaction,
                "Couldn't find the #confessions channel. Please ask an admin to check the configuration.",
            )
            return

        async with self._post_lock:
            prev_msg_id, prev_entry_num = self.store.get_latest_sticky()
            number = self.store.allocate_number()
            now_ts = self._now()
            ends_at = now_ts + POLL_DURATION_SECONDS

            embed = build_poll_embed(
                number,
                cleaned_q,
                cleaned_opts,
                ends_at,
                ended=False,
            )
            view = build_poll_view(
                number,
                cleaned_opts,
                ended=False,
                include_sticky=True,
            )

            try:
                sent = await channel.send(
                    embed=embed,
                    view=view,
                    allowed_mentions=NO_MENTIONS,
                )
            except Exception:
                log.exception("Failed to post anonymous poll #%s", number)
                await _safe_ephemeral(
                    interaction,
                    "Something went wrong posting your poll. Please try again.",
                )
                return

            channel_id = MTS_CONFESSIONS_CHANNEL_ID
            self.store.save_entry(
                number=number,
                kind="poll",
                guild_id=MTS_GUILD_ID,
                channel_id=channel_id,
                message_id=int(sent.id),
                author_id=int(interaction.user.id),
                content=cleaned_q,
                has_image=False,
                created_at=now_ts,
            )
            self.store.create_poll(
                entry_number=number,
                question=cleaned_q,
                options=cleaned_opts,
                ends_at=ends_at,
                message_id=int(sent.id),
                channel_id=channel_id,
            )
            self.store.set_latest_sticky(int(sent.id), number)
            await self._strip_previous_sticky(
                channel,
                prev_msg_id,
                prev_entry_num,
                new_msg_id=int(sent.id),
            )

        await _safe_ephemeral(interaction, f"Your anonymous poll (#{number}) has been posted.")

    async def submit_reply(
        self,
        interaction: discord.Interaction,
        *,
        target_number: int,
        text: str,
    ) -> None:
        denied = self._check_mts_and_not_banned(interaction)
        if denied is not None:
            await _safe_ephemeral(interaction, denied)
            return

        cleaned = (text or "").strip()
        if not cleaned:
            await _safe_ephemeral(interaction, "Please write a reply before submitting.")
            return
        if len(cleaned) > MAX_CONFESSION_LENGTH:
            await _safe_ephemeral(
                interaction,
                f"Your reply is too long ({len(cleaned)}/{MAX_CONFESSION_LENGTH} characters).",
            )
            return

        target_entry = self.store.get_entry(int(target_number))
        if target_entry is None or target_entry.is_deleted:
            await _safe_ephemeral(
                interaction,
                f"Couldn't find confession #{target_number} (or it has been deleted).",
            )
            return

        parent: ConfessionEntry | None
        if target_entry.kind == "reply":
            if target_entry.parent_number is None:
                await _safe_ephemeral(
                    interaction,
                    f"Couldn't resolve the parent confession for reply #{target_number}.",
                )
                return
            parent = self.store.get_entry(target_entry.parent_number)
            if parent is None or parent.is_deleted:
                await _safe_ephemeral(
                    interaction,
                    f"The original confession (#{target_entry.parent_number}) has been deleted.",
                )
                return
        else:
            parent = target_entry

        async with self._post_lock:
            # Refresh parent in case a concurrent reply just created its thread
            fresh_parent = self.store.get_entry(parent.number) or parent
            thread = await self._get_or_create_reply_thread(fresh_parent)
            if thread is None:
                await _safe_ephemeral(
                    interaction,
                    f"Couldn't open or create the reply thread for Confession #{fresh_parent.number}.",
                )
                return

            reply_number = self.store.allocate_number()
            embed = build_reply_embed(reply_number, cleaned)
            view = build_reply_view(fresh_parent.number)

            try:
                sent = await thread.send(
                    embed=embed,
                    view=view,
                    allowed_mentions=NO_MENTIONS,
                )
            except Exception:
                log.exception(
                    "Failed to post anonymous reply #%s to confession #%s",
                    reply_number,
                    fresh_parent.number,
                )
                await _safe_ephemeral(
                    interaction,
                    "Something went wrong posting your reply. Please try again.",
                )
                return

            self.store.save_entry(
                number=reply_number,
                kind="reply",
                guild_id=MTS_GUILD_ID,
                channel_id=int(thread.id),
                message_id=int(sent.id),
                author_id=int(interaction.user.id),
                content=cleaned,
                has_image=False,
                thread_id=int(thread.id),
                parent_number=fresh_parent.number,
                created_at=self._now(),
            )

        await _safe_ephemeral(
            interaction,
            f"Your anonymous reply (#{reply_number}) has been posted to Confession #{fresh_parent.number}.",
        )

    async def _get_or_create_reply_thread(self, parent: ConfessionEntry) -> Any | None:
        if parent.thread_id is not None:
            existing_thread = await self._resolve_channel(parent.thread_id)
            if existing_thread is not None:
                if getattr(existing_thread, "archived", False):
                    edit_fn = getattr(existing_thread, "edit", None)
                    if callable(edit_fn):
                        try:
                            await edit_fn(archived=False)
                        except (discord.Forbidden, discord.HTTPException):
                            pass
                return existing_thread

        parent_channel = await self._resolve_channel(parent.channel_id)
        if parent_channel is None:
            return None

        fetch_msg = getattr(parent_channel, "fetch_message", None)
        if not callable(fetch_msg):
            return None

        try:
            parent_msg = await fetch_msg(parent.message_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None

        existing = getattr(parent_msg, "thread", None)
        if existing is not None:
            self.store.set_entry_thread_id(parent.number, int(existing.id))
            if getattr(existing, "archived", False):
                edit_fn = getattr(existing, "edit", None)
                if callable(edit_fn):
                    try:
                        await edit_fn(archived=False)
                    except (discord.Forbidden, discord.HTTPException):
                        pass
            return existing

        try:
            thread = await parent_msg.create_thread(
                name=f"Confession Replies (#{parent.number})",
                auto_archive_duration=THREAD_AUTO_ARCHIVE_MINUTES,
            )
        except (discord.Forbidden, discord.HTTPException):
            log.exception("Failed creating reply thread for confession #%s", parent.number)
            return None

        self.store.set_entry_thread_id(parent.number, int(thread.id))
        return thread

    # ------------------------------------------------------------------
    # Button interaction handlers
    # ------------------------------------------------------------------

    async def handle_sticky_confess_button(self, interaction: discord.Interaction) -> None:
        denied = self._check_mts_and_not_banned(interaction)
        if denied is not None:
            await _safe_ephemeral(interaction, denied)
            return
        await interaction.response.send_modal(ConfessionModal(self))

    async def handle_sticky_poll_button(self, interaction: discord.Interaction) -> None:
        denied = self._check_mts_and_not_banned(interaction)
        if denied is not None:
            await _safe_ephemeral(interaction, denied)
            return
        await interaction.response.send_modal(PollModal(self))

    async def handle_reply_button(
        self,
        interaction: discord.Interaction,
        target_number: int,
    ) -> None:
        denied = self._check_mts_and_not_banned(interaction)
        if denied is not None:
            await _safe_ephemeral(interaction, denied)
            return
        await interaction.response.send_modal(ReplyModal(self, default_target=target_number))

    async def handle_poll_vote(
        self,
        interaction: discord.Interaction,
        entry_number: int,
        option_index: int,
    ) -> None:
        denied = self._check_mts_and_not_banned(interaction)
        if denied is not None:
            await _safe_ephemeral(interaction, denied)
            return

        poll = self.store.get_poll(entry_number)
        if poll is None:
            await _safe_ephemeral(interaction, "That poll could not be found.")
            return

        now_ts = self._now()
        if poll.ended or now_ts >= poll.ends_at:
            if not poll.ended:
                await self.process_due_polls(now=now_ts)
            await _safe_ephemeral(interaction, "This poll has already ended.")
            return

        if not (0 <= option_index < len(poll.options)):
            await _safe_ephemeral(interaction, "Invalid poll option.")
            return

        try:
            changed, _counts = self.store.record_vote(
                entry_number,
                int(interaction.user.id),
                option_index,
                voted_at=now_ts,
            )
        except ValueError as exc:
            await _safe_ephemeral(interaction, str(exc))
            return

        chosen = poll.options[option_index]
        if changed:
            await _safe_ephemeral(
                interaction,
                f'Your anonymous vote for **"{chosen}"** has been recorded. '
                "You can click another option to change your vote before the poll ends.",
            )
        else:
            await _safe_ephemeral(
                interaction,
                f'You already voted for **"{chosen}"**.',
            )

    # ------------------------------------------------------------------
    # Poll expiry background loop
    # ------------------------------------------------------------------

    async def process_due_polls(self, now: float | None = None) -> list[int]:
        """Finalize any polls whose ends_at has passed. Returns ended entry numbers."""
        cutoff = self._now() if now is None else float(now)
        due_polls = self.store.list_due_polls(now=cutoff)
        ended_numbers: list[int] = []

        for poll in due_polls:
            async with self._post_lock:
                if not self.store.mark_poll_ended(poll.entry_number):
                    continue
                ended_numbers.append(poll.entry_number)
                counts = self.store.get_poll_vote_counts(poll.entry_number)
                sticky_msg_id, sticky_entry_num = self.store.get_latest_sticky()
                keep_sticky = (
                    sticky_msg_id == poll.message_id
                    or sticky_entry_num == poll.entry_number
                )

                channel = await self._resolve_channel(poll.channel_id)
                if channel is None:
                    continue
                fetch_msg = getattr(channel, "fetch_message", None)
                if not callable(fetch_msg):
                    continue

                try:
                    msg = await fetch_msg(poll.message_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    continue

                existing_colour: discord.Colour | None = None
                embeds = getattr(msg, "embeds", None) or ()
                if embeds:
                    existing_colour = getattr(embeds[0], "colour", None)

                embed = build_poll_embed(
                    poll.entry_number,
                    poll.question,
                    poll.options,
                    poll.ends_at,
                    ended=True,
                    vote_counts=counts,
                    colour=existing_colour,
                )
                view = build_poll_view(
                    poll.entry_number,
                    poll.options,
                    ended=True,
                    vote_counts=counts,
                    include_sticky=keep_sticky,
                )

                try:
                    await msg.edit(embed=embed, view=view)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    log.warning("Could not edit ended poll #%s message %s", poll.entry_number, poll.message_id)

        return ended_numbers

    @tasks.loop(seconds=60)
    async def check_expired_polls(self) -> None:
        try:
            await self.process_due_polls()
        except Exception:
            log.exception("Confessions poll expiry loop failed")

    @check_expired_polls.before_loop
    async def before_check_expired_polls(self) -> None:
        waiter = getattr(self.bot, "wait_until_ready", None)
        if callable(waiter):
            await waiter()

    # ------------------------------------------------------------------
    # Moderation helpers
    # ------------------------------------------------------------------

    async def _delete_tracked_entry(
        self,
        entry: ConfessionEntry,
        *,
        message: Any | None = None,
    ) -> None:
        target_msg = message
        if target_msg is None:
            channel = await self._resolve_channel(entry.channel_id)
            fetch_msg = getattr(channel, "fetch_message", None) if channel is not None else None
            if callable(fetch_msg):
                try:
                    target_msg = await fetch_msg(entry.message_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    target_msg = None

        if target_msg is not None:
            try:
                await target_msg.delete()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

        self.store.mark_entry_deleted(entry.number, deleted_at=self._now())
        if entry.kind == "poll":
            self.store.mark_poll_ended(entry.number)

        sticky_msg_id, sticky_entry_num = self.store.get_latest_sticky()
        if sticky_msg_id == entry.message_id or sticky_entry_num == entry.number:
            self.store.set_latest_sticky(None, None)

    # ------------------------------------------------------------------
    # Slash commands & Context Menu
    # ------------------------------------------------------------------

    @app_commands.command(
        name="confess",
        description="Submit an anonymous confession to #confessions.",
    )
    @app_commands.describe(
        text="Your anonymous confession text (optional if attaching an image, or omit both to open the popup).",
        attachment="Optional image or GIF to attach anonymously.",
    )
    @app_commands.guild_only()
    async def confess(
        self,
        interaction: discord.Interaction,
        text: Optional[str] = None,
        attachment: Optional[discord.Attachment] = None,
    ) -> None:
        denied = self._check_mts_and_not_banned(interaction)
        if denied is not None:
            await _safe_ephemeral(interaction, denied)
            return

        if text is None and attachment is None:
            await interaction.response.send_modal(ConfessionModal(self))
            return

        await self.submit_confession(interaction, text=text, attachment=attachment)

    @app_commands.command(
        name="poll",
        description="Submit an anonymous 24-hour poll to #confessions.",
    )
    @app_commands.guild_only()
    async def poll(self, interaction: discord.Interaction) -> None:
        denied = self._check_mts_and_not_banned(interaction)
        if denied is not None:
            await _safe_ephemeral(interaction, denied)
            return
        await interaction.response.send_modal(PollModal(self))

    @app_commands.command(
        name="reply",
        description="Submit an anonymous reply to a confession.",
    )
    @app_commands.describe(
        confession_number="The confession number to reply to (e.g. 3418).",
        reply="Your anonymous reply text (leave empty to open the popup).",
    )
    @app_commands.guild_only()
    async def reply(
        self,
        interaction: discord.Interaction,
        confession_number: int,
        reply: Optional[str] = None,
    ) -> None:
        denied = self._check_mts_and_not_banned(interaction)
        if denied is not None:
            await _safe_ephemeral(interaction, denied)
            return

        if reply is None:
            await interaction.response.send_modal(
                ReplyModal(self, default_target=confession_number)
            )
            return

        await self.submit_reply(interaction, target_number=confession_number, text=reply)

    @app_commands.command(
        name="confess-delete",
        description="Delete an anonymous confession, poll, or reply by number.",
    )
    @app_commands.describe(number="The confession, poll, or reply number to delete.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_messages=True)
    async def confess_delete(
        self,
        interaction: discord.Interaction,
        number: int,
    ) -> None:
        denied = self._check_mod_access(interaction)
        if denied is not None:
            await _safe_ephemeral(interaction, denied)
            return

        entry = self.store.get_entry(int(number))
        if entry is None:
            await _safe_ephemeral(
                interaction,
                f"No confession, poll, or reply found with number #{number}.",
            )
            return

        await self._delete_tracked_entry(entry)
        await _safe_ephemeral(interaction, f"Deleted #{entry.number}.")

    async def delete_confession_context_menu(
        self,
        interaction: discord.Interaction,
        message: discord.Message,
    ) -> None:
        denied = self._check_mod_access(interaction)
        if denied is not None:
            await _safe_ephemeral(interaction, denied)
            return

        entry = self.store.get_entry_by_message_id(int(message.id))
        if entry is None:
            await _safe_ephemeral(
                interaction,
                "That message is not a tracked anonymous confession, poll, or reply.",
            )
            return

        await self._delete_tracked_entry(entry, message=message)
        await _safe_ephemeral(interaction, f"Deleted #{entry.number}.")

    @app_commands.command(
        name="confess-ban",
        description="Ban a user from anonymous confessions by confession number or member.",
    )
    @app_commands.describe(
        confession_number="Confession, poll, or reply number whose author should be banned.",
        user="Specific member to ban from confessions.",
        reason="Optional moderation reason.",
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_messages=True)
    async def confess_ban(
        self,
        interaction: discord.Interaction,
        confession_number: Optional[int] = None,
        user: Optional[discord.Member] = None,
        reason: Optional[str] = None,
    ) -> None:
        denied = self._check_mod_access(interaction)
        if denied is not None:
            await _safe_ephemeral(interaction, denied)
            return

        if confession_number is None and user is None:
            await _safe_ephemeral(
                interaction,
                "Please specify either a `confession_number` or a `user` to ban.",
            )
            return

        mod_id = int(interaction.user.id)
        if confession_number is not None:
            entry = self.store.get_entry(int(confession_number))
            if entry is None:
                await _safe_ephemeral(
                    interaction,
                    f"No confession, poll, or reply found with number #{confession_number}.",
                )
                return
            self.store.ban_user(
                MTS_GUILD_ID,
                entry.author_id,
                banned_by=mod_id,
                reason=reason,
                source_number=entry.number,
                banned_at=self._now(),
            )
            suffix = f" Reason: {reason.strip()}" if reason and reason.strip() else ""
            await _safe_ephemeral(
                interaction,
                f"Banned the author of #{entry.number} from anonymous confessions.{suffix}",
            )
            return

        assert user is not None
        self.store.ban_user(
            MTS_GUILD_ID,
            int(user.id),
            banned_by=mod_id,
            reason=reason,
            source_number=None,
            banned_at=self._now(),
        )
        display = getattr(user, "display_name", None) or getattr(user, "name", None) or "That user"
        suffix = f" Reason: {reason.strip()}" if reason and reason.strip() else ""
        await _safe_ephemeral(
            interaction,
            f"Banned **{display}** from anonymous confessions.{suffix}",
        )

    @app_commands.command(
        name="confess-unban",
        description="Unban a user from anonymous confessions by confession number or member.",
    )
    @app_commands.describe(
        confession_number="Confession, poll, or reply number whose author should be unbanned.",
        user="Specific member to unban from confessions.",
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_messages=True)
    async def confess_unban(
        self,
        interaction: discord.Interaction,
        confession_number: Optional[int] = None,
        user: Optional[discord.Member] = None,
    ) -> None:
        denied = self._check_mod_access(interaction)
        if denied is not None:
            await _safe_ephemeral(interaction, denied)
            return

        if confession_number is None and user is None:
            await _safe_ephemeral(
                interaction,
                "Please specify either a `confession_number` or a `user` to unban.",
            )
            return

        if confession_number is not None:
            entry = self.store.get_entry(int(confession_number))
            if entry is None:
                await _safe_ephemeral(
                    interaction,
                    f"No confession, poll, or reply found with number #{confession_number}.",
                )
                return
            removed = self.store.unban_user(MTS_GUILD_ID, entry.author_id)
            if removed:
                await _safe_ephemeral(
                    interaction,
                    f"Unbanned the author of #{entry.number} from anonymous confessions.",
                )
            else:
                await _safe_ephemeral(
                    interaction,
                    f"The author of #{entry.number} is not currently banned.",
                )
            return

        assert user is not None
        display = getattr(user, "display_name", None) or getattr(user, "name", None) or "That user"
        removed = self.store.unban_user(MTS_GUILD_ID, int(user.id))
        if removed:
            await _safe_ephemeral(
                interaction,
                f"Unbanned **{display}** from anonymous confessions.",
            )
        else:
            await _safe_ephemeral(
                interaction,
                f"**{display}** is not currently banned.",
            )

    # ------------------------------------------------------------------
    # Isolated preview (fixed Pooperscooper Support test channel only)
    # ------------------------------------------------------------------

    def _validate_preview_channel(self, channel: Any) -> str | None:
        if channel is None:
            return (
                f"Couldn't resolve the Pooperscooper Support preview channel "
                f"(`{PREVIEW_CHANNEL_ID}`)."
            )
        ch_id_raw = getattr(channel, "id", None)
        if ch_id_raw is None:
            return "Resolved preview channel has no valid ID."
        ch_id = int(ch_id_raw)
        if ch_id == MTS_CONFESSIONS_CHANNEL_ID:
            return "Refusing to run preview in live #confessions."
        if ch_id != PREVIEW_CHANNEL_ID:
            return (
                f"Refusing to run preview in channel `{ch_id}` "
                f"(expected `{PREVIEW_CHANNEL_ID}`)."
            )

        if isinstance(
            channel,
            (discord.abc.GuildChannel, discord.abc.PrivateChannel, discord.Thread),
        ):
            if not isinstance(channel, discord.TextChannel):
                return f"Preview destination `{ch_id}` is not a text channel."
        else:
            ch_type = getattr(channel, "type", None)
            if ch_type is not None and ch_type != discord.ChannelType.text:
                return f"Preview destination `{ch_id}` is not a text channel."
            if not callable(getattr(channel, "send", None)):
                return f"Preview destination `{ch_id}` cannot send messages."

        ch_guild = getattr(channel, "guild", None)
        ch_guild_id_raw = (
            getattr(ch_guild, "id", None)
            if ch_guild is not None
            else getattr(channel, "guild_id", None)
        )
        if ch_guild_id_raw is None:
            return f"Refusing to run preview: channel `{ch_id}` has no guild."
        ch_guild_id = int(ch_guild_id_raw)
        if ch_guild_id == MTS_GUILD_ID or ch_guild_id != PREVIEW_GUILD_ID:
            return (
                f"Refusing to run preview: channel `{ch_id}` belongs to guild `{ch_guild_id}`, "
                f"not Pooperscooper Support (`{PREVIEW_GUILD_ID}`)."
            )
        return None

    async def run_preview(self) -> dict[str, Any]:
        """Post an isolated preview ONLY to the fixed Pooperscooper Support test channel.

        Never reads or modifies the live confessions store.
        """
        async with self._preview_lock:
            channel = await self._resolve_channel(
                PREVIEW_CHANNEL_ID,
                guild_id=PREVIEW_GUILD_ID,
            )
            invalid_reason = self._validate_preview_channel(channel)
            if invalid_reason is not None:
                return {
                    "ok": False,
                    "guild_id": PREVIEW_GUILD_ID,
                    "channel_id": PREVIEW_CHANNEL_ID,
                    "message_ids": {},
                    "message_links": {},
                    "thread_id": None,
                    "error": invalid_reason,
                    "completed_at": self._now(),
                }

            message_ids: dict[str, int] = {}
            message_links: dict[str, str] = {}
            thread_id: int | None = None
            now_ts = self._now()

            def _link(cid: int, mid: int) -> str:
                return f"https://discord.com/channels/{PREVIEW_GUILD_ID}/{cid}/{mid}"

            try:
                # 1. Text confession (sample #1)
                text_embed = build_confession_embed(
                    1,
                    "Preview confession sample — formatting, anonymous embeds, and reply threads.",
                )
                msg_text = await channel.send(
                    content="[PREVIEW] Text confession (sample #1 — not live)",
                    embed=text_embed,
                    view=build_preview_view(build_sticky_view(1)),
                    allowed_mentions=NO_MENTIONS,
                )
                message_ids["text_confession"] = int(msg_text.id)
                message_links["text_confession"] = _link(PREVIEW_CHANNEL_ID, int(msg_text.id))

                # 2. Reply thread on sample #1 with anonymous reply (sample #3)
                thread = await msg_text.create_thread(
                    name="Confession Replies (#1)",
                    auto_archive_duration=THREAD_AUTO_ARCHIVE_MINUTES,
                )
                thread_id = int(thread.id)
                reply_embed = build_reply_embed(
                    3,
                    "Preview anonymous reply inside the confession's reply thread.",
                )
                msg_reply = await thread.send(
                    content="[PREVIEW] Anonymous reply (sample #3 — not live)",
                    embed=reply_embed,
                    view=build_preview_view(build_reply_view(1)),
                    allowed_mentions=NO_MENTIONS,
                )
                message_ids["reply"] = int(msg_reply.id)
                message_links["reply"] = _link(thread_id, int(msg_reply.id))

                # 3. Image-only confession (sample #2) with metadata-stripped PNG
                png_bytes = await asyncio.to_thread(_generate_preview_png)
                image_filename = "preview_confession_2.png"
                image_embed = build_confession_embed(
                    2,
                    None,
                    image_filename=image_filename,
                )
                msg_image = await channel.send(
                    content="[PREVIEW] Image-only confession (sample #2 — not live)",
                    embed=image_embed,
                    file=discord.File(BytesIO(png_bytes), filename=image_filename),
                    view=build_preview_view(build_sticky_view(2)),
                    allowed_mentions=NO_MENTIONS,
                )
                message_ids["image_confession"] = int(msg_image.id)
                message_links["image_confession"] = _link(PREVIEW_CHANNEL_ID, int(msg_image.id))
                await msg_text.edit(view=None)

                # 4. Active poll (sample #4)
                active_options = ("Tacos", "Pizza", "Ramen")
                active_poll_embed = build_poll_embed(
                    4,
                    "Preview active poll: best late-night food?",
                    active_options,
                    now_ts + POLL_DURATION_SECONDS,
                    ended=False,
                )
                msg_active_poll = await channel.send(
                    content="[PREVIEW] Active poll (sample #4 — not live)",
                    embed=active_poll_embed,
                    view=build_preview_view(
                        build_poll_view(4, active_options, ended=False, include_sticky=True)
                    ),
                    allowed_mentions=NO_MENTIONS,
                )
                message_ids["active_poll"] = int(msg_active_poll.id)
                message_links["active_poll"] = _link(PREVIEW_CHANNEL_ID, int(msg_active_poll.id))
                await msg_image.edit(view=None)

                # 5. Ended poll (sample #5) with vote counts, green winner, and newest sticky buttons
                ended_options = ("Cats", "Dogs", "Capybaras")
                ended_counts = (5, 2, 1)
                ended_poll_embed = build_poll_embed(
                    5,
                    "Preview ended poll: best mascot?",
                    ended_options,
                    now_ts - 3600.0,
                    ended=True,
                    vote_counts=ended_counts,
                )
                msg_ended_poll = await channel.send(
                    content="[PREVIEW] Ended poll (sample #5 — not live)",
                    embed=ended_poll_embed,
                    view=build_preview_view(
                        build_poll_view(
                            5,
                            ended_options,
                            ended=True,
                            vote_counts=ended_counts,
                            include_sticky=True,
                        )
                    ),
                    allowed_mentions=NO_MENTIONS,
                )
                message_ids["ended_poll"] = int(msg_ended_poll.id)
                message_links["ended_poll"] = _link(PREVIEW_CHANNEL_ID, int(msg_ended_poll.id))
                await msg_active_poll.edit(
                    view=build_preview_view(
                        build_poll_view(4, active_options, ended=False, include_sticky=False)
                    )
                )
            except Exception as exc:
                log.exception("Confessions preview failed")
                return {
                    "ok": False,
                    "guild_id": PREVIEW_GUILD_ID,
                    "channel_id": PREVIEW_CHANNEL_ID,
                    "message_ids": message_ids,
                    "message_links": message_links,
                    "thread_id": thread_id,
                    "error": str(exc),
                    "completed_at": self._now(),
                }

            return {
                "ok": True,
                "guild_id": PREVIEW_GUILD_ID,
                "channel_id": PREVIEW_CHANNEL_ID,
                "message_ids": message_ids,
                "message_links": message_links,
                "thread_id": thread_id,
                "error": None,
                "completed_at": self._now(),
            }

    def _write_preview_result(self, payload: dict[str, Any]) -> None:
        self._preview_result_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._preview_result_path.with_name(
            f"{self._preview_result_path.name}.tmp"
        )
        tmp_path.write_text(
            json.dumps(payload, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        tmp_path.replace(self._preview_result_path)

    async def process_preview_request(self) -> dict[str, Any] | None:
        """Check for a local preview request file, claim/remove it, run once, and write result JSON."""
        req_path = self._preview_request_path
        if not req_path.exists():
            return None

        claimed_path = req_path.with_name(f"{req_path.name}.claimed.{time.time_ns()}")
        try:
            req_path.replace(claimed_path)
        except FileNotFoundError:
            return None

        try:
            raw_text = claimed_path.read_text(encoding="utf-8")
        finally:
            try:
                claimed_path.unlink(missing_ok=True)
            except OSError:
                pass

        def _fail(reason: str) -> dict[str, Any]:
            res: dict[str, Any] = {
                "ok": False,
                "guild_id": PREVIEW_GUILD_ID,
                "channel_id": PREVIEW_CHANNEL_ID,
                "message_ids": {},
                "message_links": {},
                "thread_id": None,
                "error": reason,
                "completed_at": self._now(),
            }
            self._write_preview_result(res)
            return res

        try:
            data = json.loads(raw_text)
        except Exception as exc:
            return _fail(f"Invalid preview request JSON: {exc}")

        if not isinstance(data, dict) or data.get("action") != "preview":
            return _fail(
                "Invalid preview request: expected {'action': 'preview', 'created_at': <timestamp>}."
            )

        created_at = data.get("created_at")
        if isinstance(created_at, bool) or not isinstance(created_at, (int, float)):
            return _fail("Invalid preview request: missing or non-numeric created_at.")

        age = self._now() - float(created_at)
        if age > PREVIEW_REQUEST_MAX_AGE_SECONDS:
            return _fail(
                f"Stale preview request ignored (age {int(age)}s exceeds "
                f"{int(PREVIEW_REQUEST_MAX_AGE_SECONDS)}s limit)."
            )

        result = await self.run_preview()
        self._write_preview_result(result)
        return result

    @tasks.loop(seconds=PREVIEW_POLL_INTERVAL_SECONDS)
    async def check_preview_request(self) -> None:
        try:
            await self.process_preview_request()
        except Exception:
            log.exception("Confessions preview request watcher failed")

    @check_preview_request.before_loop
    async def before_check_preview_request(self) -> None:
        waiter = getattr(self.bot, "wait_until_ready", None)
        if callable(waiter):
            await waiter()

    # ------------------------------------------------------------------
    # Owner-only prefix admin helper (!confessadmin)
    # ------------------------------------------------------------------

    def _format_admin_status(self) -> str:
        summary = self.store.get_status_summary(MTS_GUILD_ID)
        channel_id = int(summary["confessions_channel_id"])
        sticky_msg = summary["latest_sticky_message_id"]
        sticky_num = summary["latest_sticky_entry_number"]
        sticky_label = (
            f"`{sticky_msg}` (#{sticky_num})"
            if sticky_msg is not None and sticky_num is not None
            else (f"`{sticky_msg}`" if sticky_msg is not None else "none")
        )
        lines = [
            "**Confessions System Status**",
            f"• Next counter: **#{summary['next_number']}**",
            f"• Channel ID: `{channel_id}` (<#{channel_id}> — live #confessions)",
            f"• Active polls: **{summary['active_polls']}**",
            f"• Banned users: **{summary['banned_users']}**",
            f"• Latest sticky message: {sticky_label}",
        ]
        return "\n".join(lines)

    @commands.group(
        name="confessadmin",
        hidden=True,
        invoke_without_command=True,
        case_insensitive=True,
    )
    @commands.is_owner()
    async def confessadmin(self, ctx: commands.Context, *, rest: str = "") -> None:
        """Owner-only admin controls for anonymous confessions."""
        if not await self._user_is_owner(ctx.author):
            return
        if (rest or "").strip() or getattr(ctx, "subcommand_passed", None):
            await ctx.reply(
                CONFESSADMIN_USAGE,
                mention_author=False,
                allowed_mentions=NO_MENTIONS,
            )
            return
        await ctx.reply(
            self._format_admin_status(),
            mention_author=False,
            allowed_mentions=NO_MENTIONS,
        )

    @confessadmin.command(name="status", hidden=True)
    @commands.is_owner()
    async def confessadmin_status(self, ctx: commands.Context) -> None:
        """Owner-only. Show confessions counter, channel, polls, bans, and sticky ID."""
        if not await self._user_is_owner(ctx.author):
            return
        await ctx.reply(
            self._format_admin_status(),
            mention_author=False,
            allowed_mentions=NO_MENTIONS,
        )

    @confessadmin.command(name="set-counter", hidden=True)
    @commands.is_owner()
    async def confessadmin_set_counter(self, ctx: commands.Context, number: str = "") -> None:
        """Owner-only. Set the next confession/poll/reply counter number."""
        if not await self._user_is_owner(ctx.author):
            return
        raw = str(number or "").strip().lstrip("#")
        try:
            parsed = int(raw)
            updated = self.store.set_next_number(parsed)
        except ValueError:
            await ctx.reply(
                "Usage: `!confessadmin set-counter <number>` (must be an integer >= 1).",
                mention_author=False,
                allowed_mentions=NO_MENTIONS,
            )
            return
        await ctx.reply(
            f"Next confession counter set to **#{updated}**.",
            mention_author=False,
            allowed_mentions=NO_MENTIONS,
        )

    @confessadmin.command(name="sync-counter", hidden=True)
    @commands.is_owner()
    async def confessadmin_sync_counter(self, ctx: commands.Context) -> None:
        """Owner-only. Scan recent history/threads in live #confessions and advance next_number."""
        if not await self._user_is_owner(ctx.author):
            return
        channel = await self._resolve_confessions_channel()
        history_fn = getattr(channel, "history", None) if channel is not None else None
        if channel is None or not callable(history_fn):
            await ctx.reply(
                f"Couldn't access channel `{MTS_CONFESSIONS_CHANNEL_ID}` (<#{MTS_CONFESSIONS_CHANNEL_ID}>) history.",
                mention_author=False,
                allowed_mentions=NO_MENTIONS,
            )
            return

        try:
            max_found = await self._scan_channel_for_max_number(channel)
        except Exception as exc:
            log.exception("Confessions sync-counter failed")
            await ctx.reply(
                f"Failed to scan channel `{MTS_CONFESSIONS_CHANNEL_ID}` (<#{MTS_CONFESSIONS_CHANNEL_ID}>) history: {exc}",
                mention_author=False,
                allowed_mentions=NO_MENTIONS,
            )
            return

        if max_found is None:
            await ctx.reply(
                f"No confession or reply numbers found in the last {SYNC_HISTORY_LIMIT} messages/threads of "
                f"<#{MTS_CONFESSIONS_CHANNEL_ID}> (`{MTS_CONFESSIONS_CHANNEL_ID}`). "
                f"Counter remains at **#{self.store.get_next_number()}**.",
                mention_author=False,
                allowed_mentions=NO_MENTIONS,
            )
            return

        target_next = self._compute_non_decreasing_next_number(max_found)
        new_next = self.store.set_next_number(target_next)
        await ctx.reply(
            f"Scanned <#{MTS_CONFESSIONS_CHANNEL_ID}> (`{MTS_CONFESSIONS_CHANNEL_ID}`): "
            f"found highest **#{max_found}**, next counter is **#{new_next}**.",
            mention_author=False,
            allowed_mentions=NO_MENTIONS,
        )

    @confessadmin.command(name="preview", hidden=True)
    @commands.is_owner()
    async def confessadmin_preview(self, ctx: commands.Context) -> None:
        """Owner-only. Post an isolated preview to the fixed Pooperscooper Support test channel."""
        if not await self._user_is_owner(ctx.author):
            return
        result = await self.run_preview()
        if not result.get("ok"):
            await ctx.reply(
                f"Preview failed: {result.get('error') or 'unknown error'}",
                mention_author=False,
                allowed_mentions=NO_MENTIONS,
            )
            return
        msg_ids = result["message_ids"]
        links = result["message_links"]
        lines = [
            f"Posted isolated confessions preview to <#{PREVIEW_CHANNEL_ID}> (`{PREVIEW_CHANNEL_ID}`):",
            f"• Text confession (#1): `{msg_ids['text_confession']}` — {links['text_confession']}",
            f"• Reply thread: `{result['thread_id']}` | Reply (#3): `{msg_ids['reply']}` — {links['reply']}",
            f"• Image confession (#2): `{msg_ids['image_confession']}` — {links['image_confession']}",
            f"• Active poll (#4): `{msg_ids['active_poll']}` — {links['active_poll']}",
            f"• Ended poll (#5): `{msg_ids['ended_poll']}` — {links['ended_poll']}",
        ]
        await ctx.reply(
            "\n".join(lines),
            mention_author=False,
            allowed_mentions=NO_MENTIONS,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Confessions(bot))
