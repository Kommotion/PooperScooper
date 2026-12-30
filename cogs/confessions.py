"""Built-in anonymous confessions, polls, and reply threads."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import os
import random
import re
import subprocess
import tempfile
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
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
    MTS_CONFIG,
    MTS_GUILD_ID,
    SUPPORT_CONFIG,
    SUPPORT_DB_PATH,
    SUPPORT_DEFAULT_NEXT_NUMBER,
    SUPPORT_GUILD_ID,
    SUPPORT_TEST_CHANNEL_ID,
    SUPPORTED_GUILDS,
    ConfessionEntry,
    ConfessionsStore,
    GuildConfessionsConfig,
    PollRecord,
)
from cogs.utils.confessions_video import (
    ALLOWED_VIDEO_EXTENSIONS,
    FFMPEG_TIMEOUT_SECONDS,
    MAX_CONCURRENT_VIDEO_JOBS,
    MAX_VIDEO_BYTES,
    VIDEO_CONTENT_TYPE_TO_EXT,
    VideoProcessingError,
    VideoTooLargeError,
    _cleanup_temp_dir,
    _subprocess_window_kwargs,
    clean_video_bytes_async,
    find_ffmpeg_binary,
    format_size_limit,
    sniff_video_container,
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

TEST_REQUEST_PATH = DATA_DIR / "confessions_test_request.json"
TEST_RESULT_PATH = DATA_DIR / "confessions_test_result.json"
TEST_REQUEST_MAX_AGE_SECONDS = 600.0
TEST_POLL_INTERVAL_SECONDS = 5
TEST_SAMPLE_VIDEO_TITLE = "Sample Private Video Title"
TEST_SAMPLE_VIDEO_AUTHOR = "Sample Private Author"
TEST_SAMPLE_VIDEO_LOCATION = "+37.7749-122.4194/"
TEST_SAMPLE_VIDEO_FILENAME = "sample_private_upload.mp4"

ALLOWED_IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp")
ALLOWED_MEDIA_EXTENSIONS = ALLOWED_IMAGE_EXTENSIONS + ALLOWED_VIDEO_EXTENSIONS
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
_PIL_FORMAT_TO_EXT: dict[str, str] = {
    "PNG": ".png",
    "JPEG": ".jpg",
    "GIF": ".gif",
    "WEBP": ".webp",
}

_EMBED_NUMBER_RE = re.compile(r"Anonymous (?:Confession|Reply) \(#(\d+)\)")

_OWNER_COMMANDS = frozenset(
    {
        "confessadmin",
        "confessadmin status",
        "confessadmin set-counter",
        "confessadmin sync-counter",
    }
)

CONFESSADMIN_USAGE = (
    "Usage:\n"
    "• `!confessadmin` or `!confessadmin status` — show counter, channel, active polls, and sticky ID\n"
    "• `!confessadmin set-counter <number>` — set the next confession number\n"
    "• `!confessadmin sync-counter` — scan recent history/threads in this server's confessions channel and advance the counter"
)

UNSUPPORTED_GUILD_MESSAGE = "Anonymous confessions aren't available in this server."
UNSUPPORTED_ADMIN_GUILD_MESSAGE = (
    "`!confessadmin` only works in Menaces to Sobriety or Pooperscooper Support."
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


# ----------------------------------------------------------------------
# Modals
# ----------------------------------------------------------------------


class ConfessionModal(discord.ui.Modal, title="Submit a confession"):
    confession_label = discord.ui.Label(
        text="Confession",
        component=discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            placeholder="Type your anonymous confession (optional if attaching an image/video)...",
            required=False,
            max_length=MAX_CONFESSION_LENGTH,
        ),
    )
    image_label = discord.ui.Label(
        text="Image, GIF, or video (optional)",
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


class InvalidImageError(ValueError):
    """Raised when an uploaded image fails content validation or re-encoding."""

    def __init__(self, user_message: str) -> None:
        super().__init__(user_message)
        self.user_message = user_message


class ImageTooLargeError(InvalidImageError):
    """Raised when an image exceeds the allowed byte limit before or after cleaning."""


def _detect_image_extension(attachment: Any) -> str | None:
    filename = str(getattr(attachment, "filename", None) or "").strip().lower()
    for ext in ALLOWED_IMAGE_EXTENSIONS:
        if filename.endswith(ext):
            return ext
    content_type = str(getattr(attachment, "content_type", None) or "").split(";")[0].strip().lower()
    return _CONTENT_TYPE_TO_EXT.get(content_type)


def _detect_video_extension(attachment: Any) -> str | None:
    filename = str(getattr(attachment, "filename", None) or "").strip().lower()
    for ext in ALLOWED_VIDEO_EXTENSIONS:
        if filename.endswith(ext):
            return ext
    content_type = str(getattr(attachment, "content_type", None) or "").split(";")[0].strip().lower()
    return VIDEO_CONTENT_TYPE_TO_EXT.get(content_type)


def _detect_attachment_hint(attachment: Any) -> str | None:
    """Return 'video', 'image', or None from untrusted metadata for early sizing & error phrasing."""
    if _detect_video_extension(attachment) is not None:
        return "video"
    if _detect_image_extension(attachment) is not None:
        return "image"
    return None


def _sniff_image_format(data: bytes) -> str | None:
    """Identify supported image format strictly from file header magic bytes."""
    if len(data) < 12:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if data.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "GIF"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "WEBP"
    return None


def validate_and_clean_image(
    data: bytes,
    *,
    max_bytes: int = MAX_IMAGE_BYTES,
) -> tuple[bytes, str]:
    """Validate image bytes by content and strip metadata from still images.

    Raises InvalidImageError (or ImageTooLargeError) on invalid, corrupt, disguised,
    unsupported, or oversized input/output. Valid animated GIF/WebP/APNG images are
    frame-verified and returned unchanged. Multi-picture JPEG (MPO) images have only
    their primary frame re-encoded as a still JPEG.
    """
    invalid_msg = (
        "That file isn't a valid image or GIF. "
        "Supported formats: `.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`."
    )
    if not data:
        raise InvalidImageError("The uploaded image file was empty.")
    if len(data) > max_bytes:
        raise ImageTooLargeError(
            f"That image is too large. Maximum file size is {format_size_limit(max_bytes)}."
        )

    sniffed_fmt = _sniff_image_format(data)
    if sniffed_fmt is None:
        raise InvalidImageError(invalid_msg)

    try:
        with Image.open(BytesIO(data)) as img:
            actual_fmt = (img.format or "").upper()
            is_mpo = actual_fmt == "MPO" and sniffed_fmt == "JPEG"
            target_fmt = "JPEG" if is_mpo else actual_fmt
            if target_fmt not in _PIL_FORMAT_TO_EXT or target_fmt != sniffed_fmt:
                raise InvalidImageError(invalid_msg)

            canonical_ext = _PIL_FORMAT_TO_EXT[target_fmt]
            n_frames = int(getattr(img, "n_frames", 1) or 1)
            is_animated = (not is_mpo) and (
                bool(getattr(img, "is_animated", False)) or n_frames > 1
            )

            if is_animated:
                if target_fmt not in {"GIF", "WEBP", "PNG"}:
                    raise InvalidImageError(invalid_msg)
                for frame_idx in range(n_frames):
                    img.seek(frame_idx)
                    img.load()
                return data, canonical_ext

            if is_mpo:
                img.seek(0)
            img.load()
            transposed = ImageOps.exif_transpose(img)
            if transposed is None:
                transposed = img

            transparency = transposed.info.get("transparency")
            transposed.info.clear()

            save_kwargs: dict[str, Any] = {}
            out_img = transposed

            if target_fmt == "JPEG":
                if out_img.mode in {"RGBA", "LA", "PA"}:
                    background = Image.new("RGB", out_img.size, (255, 255, 255))
                    rgba = out_img.convert("RGBA")
                    background.paste(rgba, mask=rgba.getchannel("A"))
                    out_img = background
                elif out_img.mode not in {"RGB", "L", "CMYK"}:
                    out_img = out_img.convert("RGB")
                save_kwargs["quality"] = 95
            elif target_fmt == "PNG":
                if out_img.mode == "P" and transparency is not None:
                    save_kwargs["transparency"] = transparency
            elif target_fmt == "WEBP":
                if out_img.mode == "P":
                    out_img = out_img.convert("RGBA" if transparency is not None else "RGB")
                elif out_img.mode not in {"RGB", "RGBA", "L", "LA"}:
                    out_img = out_img.convert("RGBA" if "A" in out_img.mode else "RGB")
                save_kwargs["quality"] = 95
            elif target_fmt == "GIF":
                if out_img.mode == "P" and transparency is not None:
                    save_kwargs["transparency"] = transparency

            out = BytesIO()
            out_img.save(out, format=target_fmt, **save_kwargs)
            cleaned_bytes = out.getvalue()
            if not cleaned_bytes:
                raise InvalidImageError(invalid_msg)
            if len(cleaned_bytes) > max_bytes:
                raise ImageTooLargeError(
                    f"That image is too large after processing. "
                    f"Maximum file size is {format_size_limit(max_bytes)}."
                )
            return cleaned_bytes, canonical_ext
    except InvalidImageError:
        raise
    except Exception as exc:
        raise InvalidImageError(invalid_msg) from exc


def strip_image_metadata(data: bytes, ext: str = "") -> bytes:
    """Validate an image by content and strip EXIF/XMP/ICC/comment metadata from still images.

    Animated GIF, animated WebP, and APNG images are frame-verified and returned unchanged.
    Raises InvalidImageError (ValueError) if the input is invalid, unsupported, corrupt,
    or exceeds the 25 MB limit before or after re-encoding.
    """
    _ = ext
    cleaned_bytes, _canonical_ext = validate_and_clean_image(data, max_bytes=MAX_IMAGE_BYTES)
    return cleaned_bytes


class _InMemoryAttachment:
    """Minimal attachment adapter for routing generated sample bytes through the real upload path."""

    def __init__(self, data: bytes, *, filename: str, content_type: str) -> None:
        self._data = bytes(data)
        self.filename = filename
        self.content_type = content_type
        self.size = len(self._data)

    async def read(self) -> bytes:
        return self._data


def _generate_sample_png_with_metadata() -> bytes:
    """Generate a small PNG containing text metadata so the real metadata-stripping path exercises it."""
    img = Image.new("RGBA", (240, 120), (88, 101, 242, 255))
    img.paste((255, 255, 255, 255), (30, 40, 210, 80))
    pnginfo = PngImagePlugin.PngInfo()
    pnginfo.add_text("Comment", "sample-metadata-to-strip")
    raw_buf = BytesIO()
    img.save(raw_buf, format="PNG", pnginfo=pnginfo)
    return raw_buf.getvalue()


def _generate_sample_video_with_metadata() -> bytes:
    """Generate a tiny playable H.264 MP4 carrying identifying metadata for test verification."""
    ffmpeg_bin = find_ffmpeg_binary("ffmpeg")
    if not ffmpeg_bin:
        raise VideoProcessingError(
            "ffmpeg is not available to generate the sample video.",
            code="ffmpeg_unavailable",
        )

    metadata_pairs = (
        ("title", TEST_SAMPLE_VIDEO_TITLE),
        ("artist", TEST_SAMPLE_VIDEO_AUTHOR),
        ("location", TEST_SAMPLE_VIDEO_LOCATION),
    )
    window_kwargs = _subprocess_window_kwargs()
    tmpdir = Path(tempfile.mkdtemp(prefix="pooperscooper_sample_vid_"))
    try:
        try:
            os.chmod(tmpdir, 0o700)
        except OSError:
            pass

        out_path = tmpdir / "sample.mp4"
        cmd: list[str] = [
            ffmpeg_bin,
            "-nostdin",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=0x5865F2:s=160x120:d=2:r=15",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart+use_metadata_tags",
        ]
        for key, val in metadata_pairs:
            cmd.extend(["-metadata", f"{key}={val}"])
        cmd.extend(["-f", "mp4", str(out_path)])

        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=FFMPEG_TIMEOUT_SECONDS,
                shell=False,
                check=False,
                **window_kwargs,
            )
        except subprocess.TimeoutExpired as exc:
            raise VideoProcessingError(
                "Generating the sample video timed out.",
                code="sample_video_timeout",
            ) from exc
        except OSError as exc:
            raise VideoProcessingError(
                f"Could not start ffmpeg to generate the sample video: {type(exc).__name__}",
                code="sample_video_start_failed",
            ) from exc

        if proc.returncode != 0 or not out_path.is_file():
            stderr_text = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
            detail = f": {stderr_text}" if stderr_text else ""
            raise VideoProcessingError(
                f"ffmpeg failed to generate the sample video (rc={proc.returncode}){detail}",
                code="sample_video_failed",
            )

        data = out_path.read_bytes()
        if not data:
            raise VideoProcessingError(
                "Generated sample video file was empty.",
                code="sample_video_empty",
            )
        for key, val in metadata_pairs:
            if val.encode("utf-8") not in data:
                raise VideoProcessingError(
                    f"Generated sample video is missing expected {key} metadata.",
                    code="sample_video_missing_metadata",
                )
        return data
    finally:
        _cleanup_temp_dir(tmpdir)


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
    """Anonymous confessions, polls, and reply threads for supported servers."""

    def __init__(
        self,
        bot: commands.Bot | commands.AutoShardedBot,
        *,
        store: ConfessionsStore | None = None,
        db_path: str | Path | None = None,
        support_store: ConfessionsStore | None = None,
        support_db_path: str | Path | None = None,
        stores: Mapping[int, ConfessionsStore] | None = None,
        now_fn: Callable[[], float] | None = None,
        test_request_path: str | Path | None = None,
        test_result_path: str | Path | None = None,
        enable_test_watcher: bool | None = None,
    ) -> None:
        self.bot = bot
        self._stores: dict[int, ConfessionsStore] = {}
        self._owned_stores: list[ConfessionsStore] = []

        custom_store_supplied = any(
            arg is not None
            for arg in (store, db_path, support_store, support_db_path, stores)
        )

        if stores is not None:
            for gid, injected in stores.items():
                self._stores[int(gid)] = injected

        if store is not None:
            self._stores[MTS_GUILD_ID] = store
        elif db_path is not None:
            mts_store = ConfessionsStore(
                db_path,
                default_next_number=MTS_CONFIG.default_next_number,
                confessions_channel_id=MTS_CONFIG.channel_id,
            )
            self._stores[MTS_GUILD_ID] = mts_store
            self._owned_stores.append(mts_store)
        elif not custom_store_supplied:
            mts_store = ConfessionsStore(
                MTS_CONFIG.default_db_path,
                default_next_number=MTS_CONFIG.default_next_number,
                confessions_channel_id=MTS_CONFIG.channel_id,
            )
            self._stores[MTS_GUILD_ID] = mts_store
            self._owned_stores.append(mts_store)

        if support_store is not None:
            self._stores[SUPPORT_GUILD_ID] = support_store
        elif support_db_path is not None:
            sup_store = ConfessionsStore(
                support_db_path,
                default_next_number=SUPPORT_CONFIG.default_next_number,
                confessions_channel_id=SUPPORT_CONFIG.channel_id,
            )
            self._stores[SUPPORT_GUILD_ID] = sup_store
            self._owned_stores.append(sup_store)
        elif not custom_store_supplied:
            sup_store = ConfessionsStore(
                SUPPORT_CONFIG.default_db_path,
                default_next_number=SUPPORT_CONFIG.default_next_number,
                confessions_channel_id=SUPPORT_CONFIG.channel_id,
            )
            self._stores[SUPPORT_GUILD_ID] = sup_store
            self._owned_stores.append(sup_store)

        self.store: ConfessionsStore | None = self._stores.get(MTS_GUILD_ID)
        self.support_store: ConfessionsStore | None = self._stores.get(SUPPORT_GUILD_ID)
        self._now_fn = now_fn
        self._post_locks: dict[int, asyncio.Lock] = {
            gid: asyncio.Lock() for gid in SUPPORTED_GUILDS
        }
        self._video_semaphore = asyncio.Semaphore(MAX_CONCURRENT_VIDEO_JOBS)
        self._test_sample_lock = asyncio.Lock()
        self._test_request_path = Path(
            TEST_REQUEST_PATH if test_request_path is None else test_request_path
        )
        self._test_result_path = Path(
            TEST_RESULT_PATH if test_result_path is None else test_result_path
        )
        self._enable_test_watcher = (
            isinstance(bot, (commands.Bot, commands.AutoShardedBot))
            if enable_test_watcher is None
            else bool(enable_test_watcher)
        )

    def _now(self) -> float:
        return float(self._now_fn() if self._now_fn is not None else time.time())

    def _post_lock_for(self, guild_id: int) -> asyncio.Lock:
        gid = int(guild_id)
        lock = self._post_locks.get(gid)
        if lock is None:
            lock = asyncio.Lock()
            self._post_locks[gid] = lock
        return lock

    def _get_guild_context(
        self,
        guild_id: int | None,
    ) -> tuple[GuildConfessionsConfig, ConfessionsStore] | None:
        if guild_id is None:
            return None
        gid = int(guild_id)
        cfg = SUPPORTED_GUILDS.get(gid)
        if cfg is None:
            return None
        store = self._stores.get(gid)
        if store is None:
            return None
        return cfg, store

    async def cog_load(self) -> None:
        add_dyn = getattr(self.bot, "add_dynamic_items", None)
        if callable(add_dyn):
            add_dyn(
                StickyConfessButton,
                StickyPollButton,
                ReplyButton,
                PollVoteButton,
            )

        self._start_loops()

    async def cog_unload(self) -> None:
        if self.check_expired_polls.is_running():
            self.check_expired_polls.cancel()
        if self.check_test_request.is_running():
            self.check_test_request.cancel()

        rem_dyn = getattr(self.bot, "remove_dynamic_items", None)
        if callable(rem_dyn):
            rem_dyn(
                StickyConfessButton,
                StickyPollButton,
                ReplyButton,
                PollVoteButton,
            )

        for owned in self._owned_stores:
            owned.close()

    def _start_loops(self) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if not self.check_expired_polls.is_running():
            self.check_expired_polls.start()
        if self._enable_test_watcher and not self.check_test_request.is_running():
            self.check_test_request.start()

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

    @staticmethod
    def _channel_guild_id(channel: Any) -> int | None:
        ch_guild = getattr(channel, "guild", None)
        gid = (
            getattr(ch_guild, "id", None)
            if ch_guild is not None
            else getattr(channel, "guild_id", None)
        )
        return int(gid) if gid is not None else None

    def _guild(self, guild_id: int):
        getter = getattr(self.bot, "get_guild", None)
        return getter(int(guild_id)) if callable(getter) else None

    async def _resolve_channel(
        self,
        channel_id: int,
        *,
        guild_id: int | None = None,
    ) -> Any | None:
        cid = int(channel_id)
        expected_gid = int(guild_id) if guild_id is not None else None

        def _matches_guild(ch: Any) -> bool:
            if ch is None:
                return False
            if expected_gid is None:
                return True
            ch_gid = self._channel_guild_id(ch)
            return ch_gid is None or ch_gid == expected_gid

        if expected_gid is not None:
            guild = self._guild(expected_gid)
            if guild is not None:
                guild_get = getattr(guild, "get_channel", None)
                if callable(guild_get):
                    channel = guild_get(cid)
                    if _matches_guild(channel):
                        return channel
                thread_get = getattr(guild, "get_thread", None)
                if callable(thread_get):
                    channel = thread_get(cid)
                    if _matches_guild(channel):
                        return channel

        getter = getattr(self.bot, "get_channel", None)
        channel = getter(cid) if callable(getter) else None
        if _matches_guild(channel):
            return channel

        fetcher = getattr(self.bot, "fetch_channel", None)
        if callable(fetcher):
            try:
                fetched = await fetcher(cid)
                if _matches_guild(fetched):
                    return fetched
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return None
        return None

    async def _resolve_confessions_channel(self, cfg: GuildConfessionsConfig) -> Any | None:
        return await self._resolve_channel(cfg.channel_id, guild_id=cfg.guild_id)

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

    def _compute_non_decreasing_next_number(
        self,
        store: ConfessionsStore,
        max_found: int,
    ) -> int:
        current_next = store.get_next_number()
        highest_entry = store.get_highest_entry_number()
        highest_entry_next = (highest_entry + 1) if highest_entry is not None else 1
        return max(int(max_found) + 1, current_next, highest_entry_next)

    async def _scan_channel_for_max_number(
        self,
        channel: Any,
        *,
        guild_id: int | None = None,
    ) -> int | None:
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
        guild = getattr(channel, "guild", None)
        if guild is None and guild_id is not None:
            guild = self._guild(guild_id)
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

    def _resolve_user_context(
        self,
        interaction: discord.Interaction,
    ) -> tuple[GuildConfessionsConfig | None, ConfessionsStore | None, str | None]:
        guild_id = _extract_guild_id(interaction)
        ctx = self._get_guild_context(guild_id)
        if ctx is None:
            return None, None, UNSUPPORTED_GUILD_MESSAGE
        cfg, store = ctx
        return cfg, store, None

    def _resolve_admin_context(
        self,
        ctx: commands.Context,
    ) -> tuple[GuildConfessionsConfig, ConfessionsStore] | None:
        guild = getattr(ctx, "guild", None)
        guild_id = getattr(guild, "id", None) if guild is not None else None
        return self._get_guild_context(guild_id)

    # ------------------------------------------------------------------
    # Sticky button rotation
    # ------------------------------------------------------------------

    async def _strip_previous_sticky(
        self,
        cfg: GuildConfessionsConfig,
        store: ConfessionsStore,
        channel: Any,
        prev_msg_id: int | None,
        prev_entry_num: int | None,
        *,
        new_msg_id: int,
    ) -> None:
        if prev_msg_id is None or prev_msg_id == new_msg_id:
            return
        current_channel_id = int(getattr(channel, "id", cfg.channel_id))
        if current_channel_id != cfg.channel_id:
            return
        prev_entry = (
            store.get_entry(prev_entry_num) if prev_entry_num is not None else None
        )
        if prev_entry is None:
            prev_entry = store.get_entry_by_message_id(int(prev_msg_id))
        if prev_entry is not None and (
            int(prev_entry.channel_id) != current_channel_id
            or int(prev_entry.guild_id) != cfg.guild_id
        ):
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

        prev_poll = store.get_poll(prev_entry_num) if prev_entry_num is not None else None
        try:
            if prev_poll is not None:
                counts = store.get_poll_vote_counts(prev_poll.entry_number)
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

    def _effective_video_max_bytes(
        self,
        cfg: GuildConfessionsConfig,
        channel: Any | None = None,
    ) -> int:
        candidates: list[Any] = []
        if channel is not None:
            ch_guild = getattr(channel, "guild", None)
            if ch_guild is not None:
                candidates.append(ch_guild)
        bot_guild = self._guild(cfg.guild_id)
        if bot_guild is not None:
            candidates.append(bot_guild)
        for guild in candidates:
            limit = getattr(guild, "filesize_limit", None)
            if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
                return min(MAX_VIDEO_BYTES, limit)
        return MAX_VIDEO_BYTES

    @staticmethod
    def _video_size_error(effective_limit: int, *, after_processing: bool = False) -> str:
        limit_label = format_size_limit(effective_limit)
        if after_processing:
            return f"That video is too large after processing. Maximum file size is {limit_label}."
        if effective_limit < MAX_VIDEO_BYTES:
            return f"That video is too large for this server. Maximum file size is {limit_label}."
        return f"That video is too large. Maximum file size is {limit_label}."

    async def _post_confession_core(
        self,
        cfg: GuildConfessionsConfig,
        store: ConfessionsStore,
        *,
        text: str | None = None,
        attachment: Any | None = None,
        channel: Any | None = None,
        on_before_attachment_read: Callable[[], Awaitable[None]] | None = None,
    ) -> tuple[ConfessionEntry | None, str | None]:
        cleaned = (text or "").strip()
        if not cleaned and attachment is None:
            return None, "Please write a confession or attach an image, GIF, or video."

        if len(cleaned) > MAX_CONFESSION_LENGTH:
            return (
                None,
                f"Your confession is too long ({len(cleaned)}/{MAX_CONFESSION_LENGTH} characters).",
            )

        target_channel: Any | None = channel
        media_bytes: bytes | None = None
        media_ext: str | None = None
        media_kind: str | None = None  # "image" or "video"

        if attachment is not None:
            hint = _detect_attachment_hint(attachment)
            if target_channel is None and self._guild(cfg.guild_id) is None:
                target_channel = await self._resolve_confessions_channel(cfg)
            video_max_bytes = self._effective_video_max_bytes(cfg, target_channel)

            reported_size = getattr(attachment, "size", None)
            if isinstance(reported_size, int) and not isinstance(reported_size, bool):
                if hint == "video" and reported_size > video_max_bytes:
                    return None, self._video_size_error(video_max_bytes)
                if hint == "image" and reported_size > MAX_IMAGE_BYTES:
                    return None, "That image is too large. Maximum file size is 25 MB."
                if reported_size > MAX_IMAGE_BYTES:
                    return None, "That file is too large. Maximum file size is 25 MB."

            if on_before_attachment_read is not None:
                await on_before_attachment_read()

            try:
                raw = await attachment.read()
                raw_bytes = bytes(raw)
            except Exception:
                log.exception("Failed reading confession media attachment")
                return None, "Couldn't download your attachment. Please try again."

            if not raw_bytes:
                if hint == "video":
                    return None, "The uploaded video file was empty."
                if hint == "image":
                    return None, "The uploaded image file was empty."
                return None, "The uploaded file was empty."

            if _sniff_image_format(raw_bytes) is not None:
                if len(raw_bytes) > MAX_IMAGE_BYTES:
                    return None, "That image is too large. Maximum file size is 25 MB."
                try:
                    media_bytes, media_ext = await asyncio.to_thread(
                        validate_and_clean_image,
                        raw_bytes,
                        max_bytes=MAX_IMAGE_BYTES,
                    )
                except InvalidImageError as exc:
                    return None, exc.user_message
                media_kind = "image"
            elif sniff_video_container(raw_bytes) is not None:
                if len(raw_bytes) > video_max_bytes:
                    return None, self._video_size_error(video_max_bytes)
                try:
                    cleaned_video = await clean_video_bytes_async(
                        raw_bytes,
                        max_bytes=video_max_bytes,
                        semaphore=self._video_semaphore,
                    )
                except VideoTooLargeError:
                    return None, self._video_size_error(video_max_bytes, after_processing=True)
                except VideoProcessingError as exc:
                    return None, exc.user_message
                if len(cleaned_video.data) > video_max_bytes:
                    return None, self._video_size_error(video_max_bytes, after_processing=True)
                media_bytes = cleaned_video.data
                media_ext = cleaned_video.ext
                media_kind = "video"
            else:
                if hint == "image":
                    return (
                        None,
                        "That file isn't a valid image or GIF. "
                        "Supported formats: `.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`.",
                    )
                if hint == "video":
                    return (
                        None,
                        "That file isn't a valid video. "
                        "Supported formats: `.mp4`, `.mov`, `.webm`.",
                    )
                return (
                    None,
                    "Only images, GIFs, and videos are supported "
                    "(`.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, `.mp4`, `.mov`, `.webm`).",
                )

        if target_channel is None:
            target_channel = await self._resolve_confessions_channel(cfg)
        if target_channel is None:
            return (
                None,
                f"Couldn't find the {cfg.channel_label} channel. Please ask an admin to check the configuration.",
            )

        async with self._post_lock_for(cfg.guild_id):
            prev_msg_id, prev_entry_num = store.get_latest_sticky()
            number = store.allocate_number()

            media_filename: str | None = None
            send_kwargs: dict[str, Any] = {
                "allowed_mentions": NO_MENTIONS,
                "view": build_sticky_view(number),
            }
            if media_bytes is not None and media_ext is not None:
                media_filename = f"confession_{number}{media_ext}"
                send_kwargs["file"] = discord.File(BytesIO(media_bytes), filename=media_filename)

            embed = build_confession_embed(
                number,
                cleaned or None,
                image_filename=media_filename if media_kind == "image" else None,
            )
            send_kwargs["embed"] = embed

            try:
                sent = await target_channel.send(**send_kwargs)
            except Exception:
                log.exception("Failed to post anonymous confession #%s", number)
                return None, "Something went wrong posting your confession. Please try again."

            entry = store.save_entry(
                number=number,
                kind="confession",
                guild_id=cfg.guild_id,
                channel_id=cfg.channel_id,
                message_id=int(sent.id),
                content=cleaned,
                has_image=media_filename is not None,
                created_at=self._now(),
            )
            store.set_latest_sticky(int(sent.id), number)
            await self._strip_previous_sticky(
                cfg,
                store,
                target_channel,
                prev_msg_id,
                prev_entry_num,
                new_msg_id=int(sent.id),
            )

        return entry, None

    async def submit_confession(
        self,
        interaction: discord.Interaction,
        *,
        text: str | None = None,
        attachment: Any | None = None,
    ) -> None:
        cfg, store, denied = self._resolve_user_context(interaction)
        if denied is not None or cfg is None or store is None:
            await _safe_ephemeral(interaction, denied or UNSUPPORTED_GUILD_MESSAGE)
            return

        async def _defer_if_needed() -> None:
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True, thinking=True)

        entry, error = await self._post_confession_core(
            cfg,
            store,
            text=text,
            attachment=attachment,
            on_before_attachment_read=_defer_if_needed,
        )
        if error is not None or entry is None:
            await _safe_ephemeral(
                interaction,
                error or "Something went wrong posting your confession. Please try again.",
            )
            return

        await _safe_ephemeral(interaction, f"Your confession (#{entry.number}) has been posted.")

    async def _post_poll_core(
        self,
        cfg: GuildConfessionsConfig,
        store: ConfessionsStore,
        *,
        question: str,
        options: Sequence[str],
        channel: Any | None = None,
    ) -> tuple[ConfessionEntry | None, str | None]:
        cleaned_q = (question or "").strip()
        if not cleaned_q:
            return None, "Please provide a poll question."
        if len(cleaned_q) > MAX_POLL_QUESTION_LENGTH:
            return (
                None,
                f"Poll question must be {MAX_POLL_QUESTION_LENGTH} characters or fewer.",
            )

        cleaned_opts = [str(opt).strip() for opt in options if str(opt).strip()]
        if not (2 <= len(cleaned_opts) <= 5):
            return None, "Please provide between 2 and 5 poll options (one per line)."

        too_long = [opt for opt in cleaned_opts if len(opt) > MAX_POLL_OPTION_LENGTH]
        if too_long:
            return (
                None,
                f"Each poll option must be {MAX_POLL_OPTION_LENGTH} characters or fewer.",
            )

        target_channel = (
            channel if channel is not None else await self._resolve_confessions_channel(cfg)
        )
        if target_channel is None:
            return (
                None,
                f"Couldn't find the {cfg.channel_label} channel. Please ask an admin to check the configuration.",
            )

        async with self._post_lock_for(cfg.guild_id):
            prev_msg_id, prev_entry_num = store.get_latest_sticky()
            number = store.allocate_number()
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
                sent = await target_channel.send(
                    embed=embed,
                    view=view,
                    allowed_mentions=NO_MENTIONS,
                )
            except Exception:
                log.exception("Failed to post anonymous poll #%s", number)
                return None, "Something went wrong posting your poll. Please try again."

            channel_id = cfg.channel_id
            entry = store.save_entry(
                number=number,
                kind="poll",
                guild_id=cfg.guild_id,
                channel_id=channel_id,
                message_id=int(sent.id),
                content=cleaned_q,
                has_image=False,
                created_at=now_ts,
            )
            store.create_poll(
                entry_number=number,
                question=cleaned_q,
                options=cleaned_opts,
                ends_at=ends_at,
                message_id=int(sent.id),
                channel_id=channel_id,
            )
            store.set_latest_sticky(int(sent.id), number)
            await self._strip_previous_sticky(
                cfg,
                store,
                target_channel,
                prev_msg_id,
                prev_entry_num,
                new_msg_id=int(sent.id),
            )

        return entry, None

    async def submit_poll(
        self,
        interaction: discord.Interaction,
        *,
        question: str,
        options: Sequence[str],
    ) -> None:
        cfg, store, denied = self._resolve_user_context(interaction)
        if denied is not None or cfg is None or store is None:
            await _safe_ephemeral(interaction, denied or UNSUPPORTED_GUILD_MESSAGE)
            return

        entry, error = await self._post_poll_core(
            cfg,
            store,
            question=question,
            options=options,
        )
        if error is not None or entry is None:
            await _safe_ephemeral(
                interaction,
                error or "Something went wrong posting your poll. Please try again.",
            )
            return

        await _safe_ephemeral(
            interaction,
            f"Your anonymous poll (#{entry.number}) has been posted.",
        )

    async def _post_reply_core(
        self,
        cfg: GuildConfessionsConfig,
        store: ConfessionsStore,
        *,
        target_number: int,
        text: str,
        parent_channel: Any | None = None,
    ) -> tuple[ConfessionEntry | None, str | None]:
        cleaned = (text or "").strip()
        if not cleaned:
            return None, "Please write a reply before submitting."
        if len(cleaned) > MAX_CONFESSION_LENGTH:
            return (
                None,
                f"Your reply is too long ({len(cleaned)}/{MAX_CONFESSION_LENGTH} characters).",
            )

        target_entry = store.get_entry(int(target_number))
        if (
            target_entry is None
            or target_entry.is_deleted
            or target_entry.guild_id != cfg.guild_id
        ):
            return (
                None,
                f"Couldn't find confession #{target_number} (or it has been removed).",
            )

        parent: ConfessionEntry | None
        if target_entry.kind == "reply":
            if target_entry.parent_number is None:
                return (
                    None,
                    f"Couldn't resolve the parent confession for reply #{target_number}.",
                )
            parent = store.get_entry(target_entry.parent_number)
            if parent is None or parent.is_deleted or parent.guild_id != cfg.guild_id:
                return (
                    None,
                    f"The original confession (#{target_entry.parent_number}) has been removed.",
                )
        else:
            parent = target_entry

        async with self._post_lock_for(cfg.guild_id):
            # Refresh parent in case a concurrent reply or deletion just updated it
            fresh_parent = store.get_entry(parent.number) or parent
            if fresh_parent.is_deleted:
                return (
                    None,
                    f"Confession #{fresh_parent.number} has been removed and can no longer be replied to.",
                )

            thread, thread_error = await self._get_or_create_reply_thread(
                cfg,
                store,
                fresh_parent,
                parent_channel=parent_channel,
            )
            if thread is None:
                return (
                    None,
                    thread_error
                    or f"Couldn't open or create the reply thread for Confession #{fresh_parent.number}.",
                )

            reply_number = store.allocate_number()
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
                return None, "Something went wrong posting your reply. Please try again."

            entry = store.save_entry(
                number=reply_number,
                kind="reply",
                guild_id=cfg.guild_id,
                channel_id=int(thread.id),
                message_id=int(sent.id),
                content=cleaned,
                has_image=False,
                thread_id=int(thread.id),
                parent_number=fresh_parent.number,
                created_at=self._now(),
            )

        return entry, None

    async def submit_reply(
        self,
        interaction: discord.Interaction,
        *,
        target_number: int,
        text: str,
    ) -> None:
        cfg, store, denied = self._resolve_user_context(interaction)
        if denied is not None or cfg is None or store is None:
            await _safe_ephemeral(interaction, denied or UNSUPPORTED_GUILD_MESSAGE)
            return

        entry, error = await self._post_reply_core(
            cfg,
            store,
            target_number=target_number,
            text=text,
        )
        if error is not None or entry is None:
            await _safe_ephemeral(
                interaction,
                error or "Something went wrong posting your reply. Please try again.",
            )
            return

        await _safe_ephemeral(
            interaction,
            f"Your anonymous reply (#{entry.number}) has been posted to Confession #{entry.parent_number}.",
        )

    @staticmethod
    def _mark_entry_deleted_state(
        store: ConfessionsStore,
        entry: ConfessionEntry,
        *,
        deleted_at: float,
    ) -> None:
        store.mark_entry_deleted(entry.number, deleted_at=deleted_at)
        if entry.kind == "poll":
            store.mark_poll_ended(entry.number)
        sticky_msg_id, sticky_entry_num = store.get_latest_sticky()
        if sticky_msg_id == entry.message_id or sticky_entry_num == entry.number:
            store.set_latest_sticky(None, None)

    async def _get_or_create_reply_thread(
        self,
        cfg: GuildConfessionsConfig,
        store: ConfessionsStore,
        parent: ConfessionEntry,
        *,
        parent_channel: Any | None = None,
    ) -> tuple[Any | None, str | None]:
        resolved_parent_channel = (
            parent_channel
            if parent_channel is not None
            and getattr(parent_channel, "id", None) is not None
            and int(getattr(parent_channel, "id")) == int(parent.channel_id)
            else await self._resolve_channel(
                parent.channel_id,
                guild_id=cfg.guild_id,
            )
        )
        if resolved_parent_channel is None:
            return (
                None,
                f"Couldn't verify Confession #{parent.number} right now. Please try again.",
            )

        fetch_msg = getattr(resolved_parent_channel, "fetch_message", None)
        if not callable(fetch_msg):
            return (
                None,
                f"Couldn't verify Confession #{parent.number} right now. Please try again.",
            )

        try:
            parent_msg = await fetch_msg(parent.message_id)
        except discord.NotFound:
            self._mark_entry_deleted_state(store, parent, deleted_at=self._now())
            return (
                None,
                f"Confession #{parent.number} has been removed and can no longer be replied to.",
            )
        except (discord.Forbidden, discord.HTTPException):
            return (
                None,
                f"Couldn't verify Confession #{parent.number} right now. Please try again.",
            )
        except Exception:
            log.warning(
                "Transient error verifying parent confession #%s before reply",
                parent.number,
            )
            return (
                None,
                f"Couldn't verify Confession #{parent.number} right now. Please try again.",
            )

        if parent.thread_id is not None:
            existing_thread = await self._resolve_channel(
                parent.thread_id,
                guild_id=cfg.guild_id,
            )
            if existing_thread is not None:
                if getattr(existing_thread, "archived", False):
                    edit_fn = getattr(existing_thread, "edit", None)
                    if callable(edit_fn):
                        try:
                            await edit_fn(archived=False)
                        except (discord.Forbidden, discord.HTTPException):
                            pass
                return existing_thread, None

        existing = getattr(parent_msg, "thread", None)
        if existing is not None:
            store.set_entry_thread_id(parent.number, int(existing.id))
            if getattr(existing, "archived", False):
                edit_fn = getattr(existing, "edit", None)
                if callable(edit_fn):
                    try:
                        await edit_fn(archived=False)
                    except (discord.Forbidden, discord.HTTPException):
                        pass
            return existing, None

        try:
            thread = await parent_msg.create_thread(
                name=f"Confession Replies (#{parent.number})",
                auto_archive_duration=THREAD_AUTO_ARCHIVE_MINUTES,
            )
        except discord.NotFound:
            self._mark_entry_deleted_state(store, parent, deleted_at=self._now())
            return (
                None,
                f"Confession #{parent.number} has been removed and can no longer be replied to.",
            )
        except (discord.Forbidden, discord.HTTPException):
            log.exception("Failed creating reply thread for confession #%s", parent.number)
            return (
                None,
                f"Couldn't open or create the reply thread for Confession #{parent.number}.",
            )

        store.set_entry_thread_id(parent.number, int(thread.id))
        return thread, None

    # ------------------------------------------------------------------
    # Button interaction handlers
    # ------------------------------------------------------------------

    async def handle_sticky_confess_button(self, interaction: discord.Interaction) -> None:
        _cfg, _store, denied = self._resolve_user_context(interaction)
        if denied is not None:
            await _safe_ephemeral(interaction, denied)
            return
        await interaction.response.send_modal(ConfessionModal(self))

    async def handle_sticky_poll_button(self, interaction: discord.Interaction) -> None:
        _cfg, _store, denied = self._resolve_user_context(interaction)
        if denied is not None:
            await _safe_ephemeral(interaction, denied)
            return
        await interaction.response.send_modal(PollModal(self))

    async def handle_reply_button(
        self,
        interaction: discord.Interaction,
        target_number: int,
    ) -> None:
        _cfg, _store, denied = self._resolve_user_context(interaction)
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
        cfg, store, denied = self._resolve_user_context(interaction)
        if denied is not None or cfg is None or store is None:
            await _safe_ephemeral(interaction, denied or UNSUPPORTED_GUILD_MESSAGE)
            return

        poll = store.get_poll(entry_number)
        if poll is None or int(poll.channel_id) != cfg.channel_id:
            await _safe_ephemeral(interaction, "That poll could not be found.")
            return

        entry = store.get_entry(entry_number)
        if entry is not None:
            if entry.guild_id != cfg.guild_id:
                await _safe_ephemeral(interaction, "That poll could not be found.")
                return
            if entry.is_deleted:
                store.mark_poll_ended(entry_number)
                await _safe_ephemeral(interaction, "This poll has been removed.")
                return

        now_ts = self._now()
        if poll.ended or now_ts >= poll.ends_at:
            if not poll.ended:
                await self.process_due_polls(now=now_ts, guild_id=cfg.guild_id)
            refreshed = store.get_entry(entry_number)
            if refreshed is not None and refreshed.is_deleted:
                await _safe_ephemeral(interaction, "This poll has been removed.")
            else:
                await _safe_ephemeral(interaction, "This poll has already ended.")
            return

        if not (0 <= option_index < len(poll.options)):
            await _safe_ephemeral(interaction, "Invalid poll option.")
            return

        try:
            changed, _counts = store.record_vote(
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

    async def process_due_polls(
        self,
        now: float | None = None,
        *,
        guild_id: int | None = None,
    ) -> list[int]:
        """Finalize any polls whose ends_at has passed. Returns ended entry numbers."""
        cutoff = self._now() if now is None else float(now)
        if guild_id is not None:
            ctx = self._get_guild_context(guild_id)
            targets = [ctx] if ctx is not None else []
        else:
            targets = [
                (SUPPORTED_GUILDS[gid], st)
                for gid, st in self._stores.items()
                if gid in SUPPORTED_GUILDS
            ]

        ended_numbers: list[int] = []

        for cfg, store in targets:
            due_polls = store.list_due_polls(now=cutoff)
            for poll in due_polls:
                async with self._post_lock_for(cfg.guild_id):
                    if not store.mark_poll_ended(poll.entry_number):
                        continue
                    ended_numbers.append(poll.entry_number)
                    if int(poll.channel_id) != cfg.channel_id:
                        continue
                    sticky_msg_id, sticky_entry_num = store.get_latest_sticky()
                    keep_sticky = (
                        sticky_msg_id == poll.message_id
                        or sticky_entry_num == poll.entry_number
                    )

                    poll_entry = store.get_entry(poll.entry_number)
                    if poll_entry is not None and poll_entry.is_deleted:
                        if keep_sticky:
                            store.set_latest_sticky(None, None)
                        continue

                    counts = store.get_poll_vote_counts(poll.entry_number)
                    channel = await self._resolve_confessions_channel(cfg)
                    if channel is None:
                        continue
                    fetch_msg = getattr(channel, "fetch_message", None)
                    if not callable(fetch_msg):
                        continue

                    try:
                        msg = await fetch_msg(poll.message_id)
                    except discord.NotFound:
                        store.mark_entry_deleted(poll.entry_number, deleted_at=cutoff)
                        if keep_sticky:
                            store.set_latest_sticky(None, None)
                        continue
                    except (discord.Forbidden, discord.HTTPException):
                        continue

                    msg_channel = getattr(msg, "channel", None)
                    msg_channel_id = getattr(msg_channel, "id", None)
                    if msg_channel_id is not None and int(msg_channel_id) != cfg.channel_id:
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
                    except discord.NotFound:
                        store.mark_entry_deleted(poll.entry_number, deleted_at=cutoff)
                        if keep_sticky:
                            store.set_latest_sticky(None, None)
                    except (discord.Forbidden, discord.HTTPException):
                        log.warning(
                            "Could not edit ended poll #%s message %s",
                            poll.entry_number,
                            poll.message_id,
                        )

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
    # Local test-channel verification trigger (Pooperscooper Support only)
    # ------------------------------------------------------------------

    def _validate_support_test_store(self) -> tuple[ConfessionsStore | None, str | None]:
        support_store = self._stores.get(SUPPORT_GUILD_ID)
        if support_store is None:
            return None, "Pooperscooper Support confessions store is not configured."
        mts_store = self._stores.get(MTS_GUILD_ID)
        if mts_store is not None and (
            support_store is mts_store
            or support_store.path.resolve() == mts_store.path.resolve()
        ):
            return None, "Refusing to run test samples: Support store aliases the MTS store."
        if support_store.path.resolve() == DEFAULT_DB_PATH.resolve():
            return None, "Refusing to run test samples against the live MTS confessions database."
        if support_store.confessions_channel_id != SUPPORT_TEST_CHANNEL_ID:
            return None, (
                f"Refusing to run test samples: Support store channel "
                f"`{support_store.confessions_channel_id}` is not #test-channel "
                f"(`{SUPPORT_TEST_CHANNEL_ID}`)."
            )
        return support_store, None

    def _validate_support_test_channel(self, channel: Any) -> str | None:
        if channel is None:
            return (
                f"Couldn't resolve the Pooperscooper Support #test-channel "
                f"(`{SUPPORT_TEST_CHANNEL_ID}`)."
            )
        ch_id_raw = getattr(channel, "id", None)
        if ch_id_raw is None:
            return "Resolved test channel has no valid ID."
        ch_id = int(ch_id_raw)
        if ch_id == MTS_CONFESSIONS_CHANNEL_ID:
            return "Refusing to post test samples in MTS #confessions."
        if ch_id != SUPPORT_TEST_CHANNEL_ID:
            return (
                f"Refusing to post test samples in channel `{ch_id}` "
                f"(expected `{SUPPORT_TEST_CHANNEL_ID}`)."
            )

        if isinstance(
            channel,
            (discord.abc.GuildChannel, discord.abc.PrivateChannel, discord.Thread),
        ):
            if not isinstance(channel, discord.TextChannel):
                return f"Test destination `{ch_id}` is not a text channel."
        else:
            ch_type = getattr(channel, "type", None)
            if ch_type is not None and ch_type != discord.ChannelType.text:
                return f"Test destination `{ch_id}` is not a text channel."
            if not callable(getattr(channel, "send", None)):
                return f"Test destination `{ch_id}` cannot send messages."

        ch_guild_id_raw = self._channel_guild_id(channel)
        if ch_guild_id_raw is None:
            return f"Refusing to post test samples: channel `{ch_id}` has no guild."
        ch_guild_id = int(ch_guild_id_raw)
        if ch_guild_id == MTS_GUILD_ID or ch_guild_id != SUPPORT_GUILD_ID:
            return (
                f"Refusing to post test samples: channel `{ch_id}` belongs to guild "
                f"`{ch_guild_id}`, not Pooperscooper Support (`{SUPPORT_GUILD_ID}`)."
            )
        return None

    async def _run_test_action(self, action: str) -> dict[str, Any]:
        """Run an isolated test-sample action in Support #test-channel under the test sample lock."""
        async with self._test_sample_lock:
            message_ids: dict[str, int] = {}
            message_links: dict[str, str] = {}
            confession_numbers: dict[str, int] = {}
            thread_id: int | None = None

            def _result(*, ok: bool, error: str | None = None) -> dict[str, Any]:
                return {
                    "ok": ok,
                    "guild_id": SUPPORT_GUILD_ID,
                    "channel_id": SUPPORT_TEST_CHANNEL_ID,
                    "message_ids": message_ids,
                    "message_links": message_links,
                    "thread_id": thread_id,
                    "confession_numbers": confession_numbers,
                    "error": error,
                    "completed_at": self._now(),
                }

            support_store, store_err = self._validate_support_test_store()
            if store_err is not None or support_store is None:
                return _result(
                    ok=False,
                    error=store_err or "Pooperscooper Support confessions store is unavailable.",
                )

            channel = await self._resolve_confessions_channel(SUPPORT_CONFIG)
            channel_err = self._validate_support_test_channel(channel)
            if channel_err is not None:
                return _result(ok=False, error=channel_err)

            def _link(cid: int, mid: int) -> str:
                return f"https://discord.com/channels/{SUPPORT_GUILD_ID}/{cid}/{mid}"

            try:
                if action == "video_sample":
                    try:
                        raw_mp4 = await asyncio.to_thread(_generate_sample_video_with_metadata)
                    except VideoProcessingError as exc:
                        log.warning("Confessions sample video generation failed: %s", exc.code)
                        return _result(ok=False, error=exc.user_message)
                    video_attachment = _InMemoryAttachment(
                        raw_mp4,
                        filename=TEST_SAMPLE_VIDEO_FILENAME,
                        content_type="video/mp4",
                    )
                    video_entry, err = await self._post_confession_core(
                        SUPPORT_CONFIG,
                        support_store,
                        text="Test video confession sample — verifying playback, metadata stripping, and sticky buttons.",
                        attachment=video_attachment,
                        channel=channel,
                    )
                    if err is not None or video_entry is None:
                        return _result(
                            ok=False,
                            error=err or "Failed posting sample video confession.",
                        )
                    message_ids["video_confession"] = video_entry.message_id
                    message_links["video_confession"] = _link(
                        SUPPORT_TEST_CHANNEL_ID, video_entry.message_id
                    )
                    confession_numbers["video_confession"] = video_entry.number
                    return _result(ok=True)

                # 1. Text confession
                text_entry, err = await self._post_confession_core(
                    SUPPORT_CONFIG,
                    support_store,
                    text="Test confession sample — verifying embeds, counter, and sticky buttons.",
                    attachment=None,
                    channel=channel,
                )
                if err is not None or text_entry is None:
                    return _result(ok=False, error=err or "Failed posting sample text confession.")
                message_ids["text_confession"] = text_entry.message_id
                message_links["text_confession"] = _link(
                    SUPPORT_TEST_CHANNEL_ID, text_entry.message_id
                )
                confession_numbers["text_confession"] = text_entry.number

                # 2. Image-only confession (generated PNG, metadata stripped by real upload pipeline)
                raw_png = await asyncio.to_thread(_generate_sample_png_with_metadata)
                sample_attachment = _InMemoryAttachment(
                    raw_png,
                    filename="sample_upload.png",
                    content_type="image/png",
                )
                image_entry, err = await self._post_confession_core(
                    SUPPORT_CONFIG,
                    support_store,
                    text=None,
                    attachment=sample_attachment,
                    channel=channel,
                )
                if err is not None or image_entry is None:
                    return _result(
                        ok=False,
                        error=err or "Failed posting sample image-only confession.",
                    )
                message_ids["image_confession"] = image_entry.message_id
                message_links["image_confession"] = _link(
                    SUPPORT_TEST_CHANNEL_ID, image_entry.message_id
                )
                confession_numbers["image_confession"] = image_entry.number

                # 3. Anonymous reply creating public thread "Confession Replies (#N)" (3-day archive)
                reply_entry, err = await self._post_reply_core(
                    SUPPORT_CONFIG,
                    support_store,
                    target_number=text_entry.number,
                    text="Test anonymous reply inside the public confession reply thread.",
                    parent_channel=channel,
                )
                if err is not None or reply_entry is None:
                    return _result(ok=False, error=err or "Failed posting sample anonymous reply.")
                thread_id = reply_entry.thread_id
                message_ids["reply"] = reply_entry.message_id
                if thread_id is not None:
                    message_links["reply"] = _link(thread_id, reply_entry.message_id)
                confession_numbers["reply"] = reply_entry.number

                # 4. Anonymous poll with real vote buttons and sticky buttons (newest keeps sticky)
                poll_entry, err = await self._post_poll_core(
                    SUPPORT_CONFIG,
                    support_store,
                    question="Test anonymous poll — does everything look good?",
                    options=["Looks great", "Needs tweaks", "Testing votes"],
                    channel=channel,
                )
                if err is not None or poll_entry is None:
                    return _result(ok=False, error=err or "Failed posting sample anonymous poll.")
                message_ids["poll"] = poll_entry.message_id
                message_links["poll"] = _link(SUPPORT_TEST_CHANNEL_ID, poll_entry.message_id)
                confession_numbers["poll"] = poll_entry.number
            except Exception as exc:
                log.exception("Confessions test sample run failed")
                return _result(ok=False, error=f"Test sample run failed: {exc}")

            return _result(ok=True)

    async def run_test_samples(self) -> dict[str, Any]:
        """Post real sample confession, image confession, reply thread, and poll to Support #test-channel.

        Uses only the Support test store and Support #test-channel; never touches the MTS store or channel.
        """
        return await self._run_test_action("sample")

    async def run_test_video_sample(self) -> dict[str, Any]:
        """Post one sample video confession to Support #test-channel through the real upload pipeline.

        Uses only the Support test store and Support #test-channel; never touches the MTS store or channel.
        """
        return await self._run_test_action("video_sample")

    def _write_test_result(self, payload: dict[str, Any]) -> None:
        self._test_result_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._test_result_path.with_name(f"{self._test_result_path.name}.tmp")
        tmp_path.write_text(
            json.dumps(payload, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        tmp_path.replace(self._test_result_path)

    async def process_test_request(self) -> dict[str, Any] | None:
        """Check for a local test request file, claim/remove it, run once, and write result JSON."""
        req_path = self._test_request_path
        if not req_path.exists():
            return None

        claimed_path = req_path.with_name(f"{req_path.name}.claimed.{time.time_ns()}")
        try:
            req_path.replace(claimed_path)
        except FileNotFoundError:
            return None

        def _fail(reason: str) -> dict[str, Any]:
            res: dict[str, Any] = {
                "ok": False,
                "guild_id": SUPPORT_GUILD_ID,
                "channel_id": SUPPORT_TEST_CHANNEL_ID,
                "message_ids": {},
                "message_links": {},
                "thread_id": None,
                "confession_numbers": {},
                "error": reason,
                "completed_at": self._now(),
            }
            self._write_test_result(res)
            return res

        try:
            raw_text = claimed_path.read_text(encoding="utf-8")
        except Exception as exc:
            return _fail(f"Could not read test request file: {exc}")
        finally:
            try:
                claimed_path.unlink(missing_ok=True)
            except OSError:
                pass

        try:
            data = json.loads(raw_text)
        except Exception as exc:
            return _fail(f"Invalid test request JSON: {exc}")

        action = data.get("action") if isinstance(data, dict) else None
        if not isinstance(data, dict) or action not in {"sample", "video_sample"}:
            return _fail(
                "Invalid test request: expected {'action': 'sample'|'video_sample', 'created_at': <timestamp>}."
            )

        created_at = data.get("created_at")
        if (
            isinstance(created_at, bool)
            or not isinstance(created_at, (int, float))
            or not math.isfinite(float(created_at))
        ):
            return _fail("Invalid test request: missing or non-numeric created_at.")

        age = self._now() - float(created_at)
        if age > TEST_REQUEST_MAX_AGE_SECONDS:
            return _fail(
                f"Stale test request ignored (age {int(age)}s exceeds "
                f"{int(TEST_REQUEST_MAX_AGE_SECONDS)}s limit)."
            )

        if action == "video_sample":
            result = await self.run_test_video_sample()
        else:
            result = await self.run_test_samples()
        self._write_test_result(result)
        return result

    @tasks.loop(seconds=TEST_POLL_INTERVAL_SECONDS)
    async def check_test_request(self) -> None:
        try:
            await self.process_test_request()
        except Exception:
            log.exception("Confessions test request watcher failed")

    @check_test_request.before_loop
    async def before_check_test_request(self) -> None:
        waiter = getattr(self.bot, "wait_until_ready", None)
        if callable(waiter):
            await waiter()

    # ------------------------------------------------------------------
    # Discord-native deletion listeners
    # ------------------------------------------------------------------

    def _is_confessions_or_reply_thread_channel(
        self,
        cfg: GuildConfessionsConfig,
        store: ConfessionsStore,
        channel_id: int,
    ) -> bool:
        cid = int(channel_id)
        if cid == cfg.channel_id:
            return True

        if store.is_reply_thread_for_channel(cfg.guild_id, cfg.channel_id, cid):
            return True

        channel: Any | None = None
        guild = self._guild(cfg.guild_id)
        if guild is not None:
            thread_get = getattr(guild, "get_thread", None)
            if callable(thread_get):
                channel = thread_get(cid)
            if channel is None:
                ch_get = getattr(guild, "get_channel", None)
                if callable(ch_get):
                    channel = ch_get(cid)
        if channel is None:
            bot_get = getattr(self.bot, "get_channel", None)
            if callable(bot_get):
                channel = bot_get(cid)
        if channel is None:
            return False

        ch_gid = self._channel_guild_id(channel)
        if ch_gid is not None and ch_gid != cfg.guild_id:
            return False

        parent_id = getattr(channel, "parent_id", None)
        if parent_id is None:
            parent = getattr(channel, "parent", None)
            parent_id = getattr(parent, "id", None)
        return parent_id is not None and int(parent_id) == cfg.channel_id

    async def _handle_raw_message_deletions(
        self,
        guild_id: int | None,
        channel_id: int,
        message_ids: Sequence[int] | set[int],
    ) -> None:
        ctx = self._get_guild_context(guild_id)
        if ctx is None:
            return
        cfg, store = ctx
        cid = int(channel_id)
        if not self._is_confessions_or_reply_thread_channel(cfg, store, cid):
            return

        normalized_ids = [int(mid) for mid in message_ids]
        if not normalized_ids:
            return

        now_ts = self._now()
        async with self._post_lock_for(cfg.guild_id):
            for mid in normalized_ids:
                entry = store.get_entry_by_message_id(mid)
                if (
                    entry is not None
                    and entry.guild_id == cfg.guild_id
                    and entry.channel_id == cid
                ):
                    self._mark_entry_deleted_state(store, entry, deleted_at=now_ts)
                    continue

                if cid == cfg.channel_id:
                    poll = store.get_poll_by_message_id(mid)
                    if poll is not None and int(poll.channel_id) == cfg.channel_id:
                        store.mark_poll_ended(poll.entry_number)
                        poll_entry = store.get_entry(poll.entry_number)
                        if poll_entry is not None and poll_entry.guild_id == cfg.guild_id:
                            store.mark_entry_deleted(poll_entry.number, deleted_at=now_ts)

                    sticky_msg_id, _sticky_entry_num = store.get_latest_sticky()
                    if sticky_msg_id == mid:
                        store.set_latest_sticky(None, None)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        await self._handle_raw_message_deletions(
            getattr(payload, "guild_id", None),
            int(payload.channel_id),
            (int(payload.message_id),),
        )

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(
        self,
        payload: discord.RawBulkMessageDeleteEvent,
    ) -> None:
        await self._handle_raw_message_deletions(
            getattr(payload, "guild_id", None),
            int(payload.channel_id),
            getattr(payload, "message_ids", ()) or (),
        )

    # ------------------------------------------------------------------
    # Slash command
    # ------------------------------------------------------------------

    @app_commands.command(
        name="confess",
        description="Submit an anonymous confession.",
    )
    @app_commands.describe(
        text="Your anonymous confession text.",
        attachment="Optional image, GIF, or video (MP4, MOV, WebM) to attach anonymously.",
    )
    @app_commands.guild_only()
    async def confess(
        self,
        interaction: discord.Interaction,
        text: app_commands.Range[str, 1, 3900],
        attachment: Optional[discord.Attachment] = None,
    ) -> None:
        _cfg, _store, denied = self._resolve_user_context(interaction)
        if denied is not None:
            await _safe_ephemeral(interaction, denied)
            return

        cleaned = text.strip() if isinstance(text, str) else ""
        if not cleaned:
            await _safe_ephemeral(interaction, "Please write a confession before submitting.")
            return

        if len(text) > MAX_CONFESSION_LENGTH:
            await _safe_ephemeral(
                interaction,
                f"Your confession is too long ({len(text)}/{MAX_CONFESSION_LENGTH} characters).",
            )
            return

        await self.submit_confession(interaction, text=text, attachment=attachment)

    # ------------------------------------------------------------------
    # Owner-only prefix admin helper (!confessadmin)
    # ------------------------------------------------------------------

    def _format_admin_status(
        self,
        cfg: GuildConfessionsConfig,
        store: ConfessionsStore,
    ) -> str:
        summary = store.get_status_summary(cfg.guild_id, channel_id=cfg.channel_id)
        channel_id = cfg.channel_id
        sticky_msg = summary["latest_sticky_message_id"]
        sticky_num = summary["latest_sticky_entry_number"]
        sticky_label = (
            f"`{sticky_msg}` (#{sticky_num})"
            if sticky_msg is not None and sticky_num is not None
            else (f"`{sticky_msg}`" if sticky_msg is not None else "none")
        )
        lines = [
            f"**Confessions System Status — {cfg.guild_name}**",
            f"• Server: **{cfg.guild_name}** (`{cfg.guild_id}`)",
            f"• Next counter: **#{summary['next_number']}**",
            f"• Channel ID: `{channel_id}` (<#{channel_id}> — {cfg.channel_label})",
            f"• Active polls: **{summary['active_polls']}**",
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
        admin_ctx = self._resolve_admin_context(ctx)
        if admin_ctx is None:
            await ctx.reply(
                UNSUPPORTED_ADMIN_GUILD_MESSAGE,
                mention_author=False,
                allowed_mentions=NO_MENTIONS,
            )
            return
        cfg, store = admin_ctx
        if (rest or "").strip() or getattr(ctx, "subcommand_passed", None):
            await ctx.reply(
                CONFESSADMIN_USAGE,
                mention_author=False,
                allowed_mentions=NO_MENTIONS,
            )
            return
        await ctx.reply(
            self._format_admin_status(cfg, store),
            mention_author=False,
            allowed_mentions=NO_MENTIONS,
        )

    @confessadmin.command(name="status", hidden=True)
    @commands.is_owner()
    async def confessadmin_status(self, ctx: commands.Context) -> None:
        """Owner-only. Show confessions counter, channel, active polls, and sticky ID."""
        if not await self._user_is_owner(ctx.author):
            return
        admin_ctx = self._resolve_admin_context(ctx)
        if admin_ctx is None:
            await ctx.reply(
                UNSUPPORTED_ADMIN_GUILD_MESSAGE,
                mention_author=False,
                allowed_mentions=NO_MENTIONS,
            )
            return
        cfg, store = admin_ctx
        await ctx.reply(
            self._format_admin_status(cfg, store),
            mention_author=False,
            allowed_mentions=NO_MENTIONS,
        )

    @confessadmin.command(name="set-counter", hidden=True)
    @commands.is_owner()
    async def confessadmin_set_counter(self, ctx: commands.Context, number: str = "") -> None:
        """Owner-only. Set the next confession/poll/reply counter number."""
        if not await self._user_is_owner(ctx.author):
            return
        admin_ctx = self._resolve_admin_context(ctx)
        if admin_ctx is None:
            await ctx.reply(
                UNSUPPORTED_ADMIN_GUILD_MESSAGE,
                mention_author=False,
                allowed_mentions=NO_MENTIONS,
            )
            return
        cfg, store = admin_ctx
        raw = str(number or "").strip().lstrip("#")
        try:
            parsed = int(raw)
            updated = store.set_next_number(parsed)
        except ValueError:
            await ctx.reply(
                "Usage: `!confessadmin set-counter <number>` (must be an integer >= 1).",
                mention_author=False,
                allowed_mentions=NO_MENTIONS,
            )
            return
        await ctx.reply(
            f"Next confession counter for **{cfg.guild_name}** set to **#{updated}**.",
            mention_author=False,
            allowed_mentions=NO_MENTIONS,
        )

    @confessadmin.command(name="sync-counter", hidden=True)
    @commands.is_owner()
    async def confessadmin_sync_counter(self, ctx: commands.Context) -> None:
        """Owner-only. Scan recent history/threads in this server's confessions channel and advance next_number."""
        if not await self._user_is_owner(ctx.author):
            return
        admin_ctx = self._resolve_admin_context(ctx)
        if admin_ctx is None:
            await ctx.reply(
                UNSUPPORTED_ADMIN_GUILD_MESSAGE,
                mention_author=False,
                allowed_mentions=NO_MENTIONS,
            )
            return
        cfg, store = admin_ctx
        channel = await self._resolve_confessions_channel(cfg)
        history_fn = getattr(channel, "history", None) if channel is not None else None
        if channel is None or not callable(history_fn):
            await ctx.reply(
                f"Couldn't access channel `{cfg.channel_id}` (<#{cfg.channel_id}>) history.",
                mention_author=False,
                allowed_mentions=NO_MENTIONS,
            )
            return

        try:
            max_found = await self._scan_channel_for_max_number(
                channel,
                guild_id=cfg.guild_id,
            )
        except Exception as exc:
            log.exception("Confessions sync-counter failed")
            await ctx.reply(
                f"Failed to scan channel `{cfg.channel_id}` (<#{cfg.channel_id}>) history: {exc}",
                mention_author=False,
                allowed_mentions=NO_MENTIONS,
            )
            return

        if max_found is None:
            await ctx.reply(
                f"No confession or reply numbers found in the last {SYNC_HISTORY_LIMIT} messages/threads of "
                f"<#{cfg.channel_id}> (`{cfg.channel_id}`). "
                f"Counter remains at **#{store.get_next_number()}**.",
                mention_author=False,
                allowed_mentions=NO_MENTIONS,
            )
            return

        target_next = self._compute_non_decreasing_next_number(store, max_found)
        new_next = store.set_next_number(target_next)
        await ctx.reply(
            f"Scanned <#{cfg.channel_id}> (`{cfg.channel_id}`): "
            f"found highest **#{max_found}**, next counter is **#{new_next}**.",
            mention_author=False,
            allowed_mentions=NO_MENTIONS,
        )


async def setup(bot: commands.Bot | commands.AutoShardedBot) -> None:
    await bot.add_cog(Confessions(bot))
