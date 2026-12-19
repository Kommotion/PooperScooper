"""Message context menu to save memorable messages to the server's quotes channel."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from io import BytesIO
import logging
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands

from cogs.utils.constants import DATA_DIR
from cogs.utils.json_store import LockedJsonFile
from cogs.utils.quote_card import render_quote_card
from cogs.utils.server_config import get_guild_config

log = logging.getLogger(__name__)

ADD_TO_QUOTES_NAME = "Add to Quotes"
MTS_GUILD_ID = 932057681307512922
MTS_DEFAULT_QUOTES_CHANNEL_ID = 1095886505509126225
QUOTES_DEDUP_PATH = DATA_DIR / "quotes_dedup.json"
LA_TZ = ZoneInfo("America/Los_Angeles")
NO_MENTIONS = discord.AllowedMentions(everyone=False, roles=False, users=False)

QUOTE_EMBED_COLOR = discord.Colour(0x2B2D31)
MAX_EMBED_QUOTE_CHARS = 3900
MAX_FIELD_CHARS = 1024
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp")

_QUOTABLE_MESSAGE_TYPES = frozenset(
    {
        discord.MessageType.default,
        discord.MessageType.reply,
        discord.MessageType.thread_starter_message,
        discord.MessageType.chat_input_command,
        discord.MessageType.context_menu_command,
    }
)
_UNSENDABLE_CHANNEL_TYPES = frozenset(
    {
        discord.ChannelType.category,
        discord.ChannelType.forum,
        discord.ChannelType.voice,
        discord.ChannelType.stage_voice,
    }
)


def resolve_quotes_channel_id(guild_id: int | None) -> int | None:
    """Resolve the destination quotes channel ID for a guild."""
    if guild_id is None:
        return None
    gid = int(guild_id)
    cfg = get_guild_config(gid)
    if cfg is not None and cfg.quotes_channel_id is not None:
        return cfg.quotes_channel_id
    if gid == MTS_GUILD_ID:
        return MTS_DEFAULT_QUOTES_CHANNEL_ID
    return None


def _is_image_attachment(attachment: Any) -> bool:
    url = getattr(attachment, "url", None)
    if not url:
        return False
    content_type = str(getattr(attachment, "content_type", None) or "").lower()
    if content_type.startswith("image/"):
        return True
    filename = str(getattr(attachment, "filename", None) or "").lower()
    return any(filename.endswith(ext) for ext in IMAGE_EXTENSIONS)


def extract_quotable_content(message: Any) -> tuple[str, list[Any]]:
    """Extract stripped clean text and image attachments from a message (or forward snapshot)."""
    if message is None:
        return "", []

    msg_type = getattr(message, "type", None)
    if isinstance(msg_type, discord.MessageType) and msg_type not in _QUOTABLE_MESSAGE_TYPES:
        return "", []

    raw_text = getattr(message, "clean_content", None)
    if not raw_text:
        raw_text = getattr(message, "content", None) or ""
    text = str(raw_text).strip()

    attachments = list(getattr(message, "attachments", None) or ())
    images = [att for att in attachments if _is_image_attachment(att)]

    if not text and not images:
        snapshots = getattr(message, "message_snapshots", None) or ()
        for snapshot in snapshots:
            snap_text = getattr(snapshot, "clean_content", None)
            if not snap_text:
                snap_text = getattr(snapshot, "content", None) or ""
            snap_text = str(snap_text).strip()
            snap_attachments = list(getattr(snapshot, "attachments", None) or ())
            snap_images = [att for att in snap_attachments if _is_image_attachment(att)]
            if snap_text or snap_images:
                text = snap_text
                images = snap_images
                break

    return text, images


def format_quote_timestamp(dt: datetime | None) -> str:
    """Format a message timestamp in America/Los_Angeles like 'Dec 18, 2026 at 4:52 PM'."""
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(LA_TZ)
    hour = local.hour % 12 or 12
    ampm = "AM" if local.hour < 12 else "PM"
    return f"{local.strftime('%b')} {local.day}, {local.year} at {hour}:{local.minute:02d} {ampm}"


def _truncate_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 1:
        return "…"
    return text[: limit - 1].rstrip() + "…"


def _format_image_links(images: list[Any]) -> str:
    lines: list[str] = []
    for idx, att in enumerate(images, start=1):
        label = "Attached image" if len(images) == 1 else f"Attached image {idx}"
        entry = f"[{label}]({att.url})"
        candidate = "\n".join([*lines, entry])
        if len(candidate) > MAX_FIELD_CHARS:
            break
        lines.append(entry)
    return "\n".join(lines)


def build_quote_embed(
    *,
    quote_text: str,
    image_attachments: list[Any],
    has_card: bool,
    author_display_name: str,
    author_avatar_url: str | None,
    jump_url: str | None,
    quoter_display_name: str,
    created_at: datetime | None,
) -> discord.Embed:
    """Build the Discord embed posted to the quotes channel."""
    description: str | None = None
    if quote_text:
        truncated = _truncate_text(quote_text, MAX_EMBED_QUOTE_CHARS)
        description = f">>> {truncated}"

    embed = discord.Embed(description=description, colour=QUOTE_EMBED_COLOR)
    author_kwargs: dict[str, Any] = {"name": _truncate_text(author_display_name or "Unknown", 256)}
    if author_avatar_url:
        author_kwargs["icon_url"] = author_avatar_url
    embed.set_author(**author_kwargs)

    if has_card:
        embed.set_image(url="attachment://quote_card.png")
        if image_attachments:
            links = _format_image_links(image_attachments)
            if links:
                field_name = "Attached Image" if len(image_attachments) == 1 else "Attached Images"
                embed.add_field(name=field_name, value=links, inline=False)
    elif image_attachments:
        embed.set_image(url=str(image_attachments[0].url))
        if len(image_attachments) > 1:
            extra_links = _format_image_links(image_attachments[1:])
            if extra_links:
                embed.add_field(name="More Images", value=extra_links, inline=False)

    if jump_url:
        embed.add_field(name="Source", value=f"[Jump to message]({jump_url})", inline=False)

    formatted_ts = format_quote_timestamp(created_at)
    quoter = quoter_display_name or "Unknown"
    footer_text = f"Quoted by {quoter} • {formatted_ts}" if formatted_ts else f"Quoted by {quoter}"
    embed.set_footer(text=_truncate_text(footer_text, 2048))
    return embed


def _is_sendable_quotes_channel(channel: Any, guild_id: int) -> bool:
    if channel is None:
        return False
    channel_guild = getattr(channel, "guild", None)
    channel_guild_id = getattr(channel_guild, "id", None)
    if channel_guild_id is not None and int(channel_guild_id) != int(guild_id):
        return False
    if isinstance(channel, (discord.CategoryChannel, discord.ForumChannel, discord.VoiceChannel, discord.StageChannel)):
        return False
    if isinstance(channel, (discord.TextChannel, discord.Thread)):
        return True
    ch_type = getattr(channel, "type", None)
    if isinstance(ch_type, discord.ChannelType) and ch_type in _UNSENDABLE_CHANNEL_TYPES:
        return False
    return callable(getattr(channel, "send", None))


def _has_quote_permissions(channel: Any, guild: Any) -> bool:
    me = getattr(guild, "me", None) if guild is not None else None
    perms_for = getattr(channel, "permissions_for", None)
    if me is None or not callable(perms_for):
        return True
    try:
        perms = perms_for(me)
    except Exception:
        return True

    if isinstance(channel, discord.Thread):
        can_send = getattr(perms, "send_messages_in_threads", getattr(perms, "send_messages", True))
    else:
        can_send = getattr(perms, "send_messages", True)
    can_embed = getattr(perms, "embed_links", True)
    can_attach = getattr(perms, "attach_files", True)
    return bool(can_send and can_embed and can_attach)


def _discord_message_url(guild_id: int, channel_id: int, message_id: int) -> str:
    return f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}"


class Quotes(commands.Cog):
    """Save quoted messages as stylized cards in the server's quotes channel."""

    def __init__(self, bot: commands.Bot, *, dedup_path: Path | None = None):
        self.bot = bot
        self._dedup_path = dedup_path
        self._store: LockedJsonFile | None = None
        self._lock = asyncio.Lock()
        self.add_to_quotes_menu = app_commands.ContextMenu(
            name=ADD_TO_QUOTES_NAME,
            callback=self.add_to_quotes,
            type=discord.AppCommandType.message,
        )
        app_commands.guild_only()(self.add_to_quotes_menu)
        tree = getattr(bot, "tree", None) if bot is not None else None
        if tree is not None:
            tree.add_command(self.add_to_quotes_menu)

    async def cog_unload(self) -> None:
        menu = getattr(self, "add_to_quotes_menu", None)
        bot = getattr(self, "bot", None)
        tree = getattr(bot, "tree", None) if bot is not None else None
        if menu is not None and tree is not None:
            tree.remove_command(menu.name, type=menu.type)

    def _dedup_store(self) -> LockedJsonFile:
        target = self._dedup_path if self._dedup_path is not None else QUOTES_DEDUP_PATH
        if self._store is None or self._store.path != target:
            self._store = LockedJsonFile(target, default=dict, indent=2)
        return self._store

    async def _lookup_dedup(self, guild_id: int, message_id: int) -> dict[str, Any] | None:
        store = self._dedup_store()
        if not store.path.is_file():
            return None
        data = await store.aread()
        if not isinstance(data, dict):
            return None
        guild_entries = data.get(str(guild_id))
        if not isinstance(guild_entries, dict):
            return None
        entry = guild_entries.get(str(message_id))
        return entry if isinstance(entry, dict) else None

    async def _record_dedup(
        self,
        guild_id: int,
        message_id: int,
        channel_id: int,
        quote_message_id: int,
    ) -> None:
        store = self._dedup_store()
        await asyncio.to_thread(store.path.parent.mkdir, parents=True, exist_ok=True)

        def _mutate(data: Any) -> dict[str, Any]:
            if not isinstance(data, dict):
                data = {}
            guild_key = str(guild_id)
            guild_entries = data.get(guild_key)
            if not isinstance(guild_entries, dict):
                guild_entries = {}
                data[guild_key] = guild_entries
            guild_entries[str(message_id)] = {
                "channel_id": int(channel_id),
                "quote_message_id": int(quote_message_id),
            }
            return data

        await store.aupdate(_mutate)

    async def _resolve_target_channel(self, guild: Any, channel_id: int) -> Any | None:
        channel = None
        bot_get = getattr(self.bot, "get_channel", None)
        if callable(bot_get):
            channel = bot_get(channel_id)
        if channel is None and guild is not None:
            guild_get = getattr(guild, "get_channel", None)
            if callable(guild_get):
                channel = guild_get(channel_id)
        if channel is None and guild is not None:
            thread_get = getattr(guild, "get_thread", None)
            if callable(thread_get):
                channel = thread_get(channel_id)
        if channel is None:
            bot_fetch = getattr(self.bot, "fetch_channel", None)
            if callable(bot_fetch):
                try:
                    channel = await bot_fetch(channel_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    channel = None
        return channel

    async def _fetch_avatar_bytes(self, asset: Any) -> bytes | None:
        if asset is None:
            return None
        try:
            sized = asset.with_size(256).with_format("png")
            data = await sized.read()
            return bytes(data) if data else None
        except Exception:
            return None

    async def _reply_ephemeral(self, interaction: discord.Interaction, content: str) -> None:
        await interaction.followup.send(
            content,
            ephemeral=True,
            allowed_mentions=NO_MENTIONS,
        )

    @app_commands.guild_only()
    async def add_to_quotes(
        self,
        interaction: discord.Interaction,
        message: discord.Message,
    ) -> None:
        """Message context menu: render a quote card and post it to the quotes channel."""
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)

        try:
            guild = getattr(interaction, "guild", None)
            guild_id = getattr(guild, "id", None) if guild is not None else getattr(interaction, "guild_id", None)
            if guild_id is None:
                await self._reply_ephemeral(interaction, "Quotes only work inside a server.")
                return

            target_channel_id = resolve_quotes_channel_id(guild_id)
            if target_channel_id is None:
                await self._reply_ephemeral(interaction, "No quotes channel is set up for this server.")
                return

            target_channel = await self._resolve_target_channel(guild, target_channel_id)
            if not _is_sendable_quotes_channel(target_channel, guild_id):
                await self._reply_ephemeral(
                    interaction,
                    "I couldn't find a valid quotes channel to post to.",
                )
                return

            if not _has_quote_permissions(target_channel, guild):
                await self._reply_ephemeral(
                    interaction,
                    "I don't have permission to post quotes in the quotes channel "
                    "(need Send Messages, Embed Links, and Attach Files).",
                )
                return

            quote_text, image_attachments = extract_quotable_content(message)
            if not quote_text and not image_attachments:
                await self._reply_ephemeral(interaction, "That message has nothing to quote.")
                return

            message_id = getattr(message, "id", None)
            author = getattr(message, "author", None)
            author_display_name = (
                getattr(author, "display_name", None)
                or getattr(author, "global_name", None)
                or getattr(author, "name", None)
                or "Unknown"
            )
            author_handle = getattr(author, "name", None) or "unknown"
            source_channel = getattr(message, "channel", None) or getattr(interaction, "channel", None)
            source_channel_name = getattr(source_channel, "name", None) or "unknown"
            avatar_asset = getattr(author, "guild_avatar", None) or getattr(author, "display_avatar", None)
            author_avatar_url = str(avatar_asset.url) if avatar_asset is not None and getattr(avatar_asset, "url", None) else None

            quoter = getattr(interaction, "user", None)
            quoter_display_name = (
                getattr(quoter, "display_name", None)
                or getattr(quoter, "global_name", None)
                or getattr(quoter, "name", None)
                or "Unknown"
            )

            async with self._lock:
                if message_id is not None:
                    existing = await self._lookup_dedup(int(guild_id), int(message_id))
                    if existing is not None:
                        existing_ch = existing.get("channel_id", target_channel_id)
                        existing_msg = existing.get("quote_message_id")
                        if existing_msg is not None:
                            existing_url = _discord_message_url(
                                int(guild_id),
                                int(existing_ch),
                                int(existing_msg),
                            )
                            await self._reply_ephemeral(
                                interaction,
                                f"That message is already in quotes. [View quote]({existing_url})",
                            )
                        else:
                            await self._reply_ephemeral(interaction, "That message is already in quotes.")
                        return

                card_file: discord.File | None = None
                if quote_text:
                    avatar_bytes = await self._fetch_avatar_bytes(avatar_asset)
                    png_bytes = await asyncio.to_thread(
                        render_quote_card,
                        quote_text,
                        str(author_display_name),
                        str(author_handle),
                        str(source_channel_name),
                        avatar_bytes,
                    )
                    card_file = discord.File(BytesIO(png_bytes), filename="quote_card.png")

                embed = build_quote_embed(
                    quote_text=quote_text,
                    image_attachments=image_attachments,
                    has_card=card_file is not None,
                    author_display_name=str(author_display_name),
                    author_avatar_url=author_avatar_url,
                    jump_url=getattr(message, "jump_url", None),
                    quoter_display_name=str(quoter_display_name),
                    created_at=getattr(message, "created_at", None),
                )

                send_kwargs: dict[str, Any] = {
                    "embed": embed,
                    "allowed_mentions": NO_MENTIONS,
                }
                if card_file is not None:
                    send_kwargs["file"] = card_file

                try:
                    posted = await target_channel.send(**send_kwargs)
                except Exception:
                    log.exception(
                        "Failed to post quote to channel %s in guild %s",
                        target_channel_id,
                        guild_id,
                    )
                    await self._reply_ephemeral(
                        interaction,
                        "Something went wrong posting that quote to the quotes channel.",
                    )
                    return

                posted_id = getattr(posted, "id", None)
                if message_id is not None and posted_id is not None:
                    await self._record_dedup(
                        int(guild_id),
                        int(message_id),
                        int(getattr(target_channel, "id", target_channel_id)),
                        int(posted_id),
                    )

            posted_url = getattr(posted, "jump_url", None)
            actual_channel_id = int(getattr(target_channel, "id", target_channel_id))
            if not posted_url and posted_id is not None:
                posted_url = _discord_message_url(int(guild_id), actual_channel_id, int(posted_id))

            if posted_url:
                await self._reply_ephemeral(
                    interaction,
                    f"Added to <#{actual_channel_id}>! [View quote]({posted_url})",
                )
            else:
                await self._reply_ephemeral(interaction, f"Added to <#{actual_channel_id}>!")
        except Exception:
            log.exception("Failed to handle Add to Quotes context menu")
            try:
                await self._reply_ephemeral(
                    interaction,
                    "Something went wrong trying to quote that message.",
                )
            except Exception:
                pass


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Quotes(bot))
