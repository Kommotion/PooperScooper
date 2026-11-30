from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import secrets
import shutil
import subprocess
import sys
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import parse_qs, urlparse

import discord
import wavelink
from discord import app_commands
from discord.ext import commands, tasks
from discord.ext.commands import Cog

from cogs.utils.lavalink_server import (
    DEFAULT_LAVALINK_DIR,
    WRAPPER_NAME,
    LavalinkServerManager,
    load_lavalink_settings,
)
from cogs.utils.utils import load_credentials
from cogs.utils.voice_status import VoiceStatusManager

log = logging.getLogger(__name__)

ONE_MEMBER = 1
DEFAULT_VOLUME = 100  # Wavelink/Lavalink scale: 100 = 100%, max 1000
TRACK_END_GRACE_SECONDS = 20
MAX_QUEUE = 2000
# Same ceiling Lavalink's ytdlp playlistLoadLimit uses. Recovery never asks for more.
YOUTUBE_PLAYLIST_RECOVERY_LIMIT = 1000
YTDLP_PLAYLIST_LIST_TIMEOUT_SECONDS = 90
IDLE_STATUS_NAME = "for a missed pile of 💩"
_YOUTUBE_VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YOUTUBE_PLAYLIST_ID = re.compile(r"^[A-Za-z0-9_-]{10,80}$")
_SKIP_PLAYLIST_ENTRY = object()
_ENCODE_FAILURE = "Lavalink couldn't encode that playlist (HTTP 500)"
PRESENCE_NAME_LIMIT = 128
# Free-text sources for !play and /play. Wavelink's default (ytmsearch) is not enabled.
PLAY_SEARCH_SOURCES = ("spsearch", "ytsearch")
# /play autocomplete. Discord drops an autocomplete reply after 3 seconds.
AUTOCOMPLETE_DEBOUNCE_SECONDS = 0.4
AUTOCOMPLETE_BUDGET_SECONDS = 2.5
AUTOCOMPLETE_MIN_CHARS = 2
AUTOCOMPLETE_MAX_CHOICES = 5
AUTOCOMPLETE_CACHE_TTL_SECONDS = 15 * 60
AUTOCOMPLETE_CACHE_MAX = 500
AUTOCOMPLETE_PICK_PREFIX = "pick:"
CHOICE_LIMIT = 100  # Discord caps Choice name and value at 100 characters.
_AUTOCOMPLETE_PICK_KEY = re.compile(r"^pick:[0-9a-f]{16}$")
# /radio. One live stream per server, no queue.
RADIO_IDLE_MINUTES_DEFAULT = 2
RADIO_MAX_RETRIES = 5
RADIO_BACKOFF_BASE_SECONDS = 1.5
RADIO_BACKOFF_MAX_SECONDS = 30.0
# A stream that stayed up this long counts as a good connection and resets the retries.
RADIO_HEALTHY_SECONDS = 30.0
# How often a quiet stream is checked for a dead link or silent player.
RADIO_WATCH_SECONDS = 10.0
CONFIRM_TIMEOUT_SECONDS = 30.0
# /lyrics. Fetched from LavaLyrics REST on demand and paginated under Discord's embed limit.
LYRICS_NOT_FOUND_MESSAGE = "No lyrics found for this one"
LYRICS_PAGE_CHAR_LIMIT = 2400
LYRICS_VIEW_TIMEOUT_SECONDS = 180.0
EMBED_TITLE_LIMIT = 256


@dataclass(frozen=True)
class RadioStation:
    name: str
    url: str

    @property
    def key(self) -> str:
        """Autocomplete value. The station name, cut to Discord's 100-character limit."""
        return self.name[:CHOICE_LIMIT]


DEFAULT_RADIO_STATIONS: tuple[RadioStation, ...] = (
    RadioStation("SomaFM Christmas Lounge", "https://ice5.somafm.com/christmas-128-mp3"),
    RadioStation("SomaFM Christmas Rocks!", "https://ice5.somafm.com/xmasrocks-128-mp3"),
    RadioStation("Lofi Girl Christmas", "https://www.youtube.com/watch?v=4t4AQ15yj1M"),
    RadioStation("SomaFM Groove Salad", "https://ice5.somafm.com/groovesalad-128-mp3"),
    RadioStation("SomaFM Drone Zone", "https://ice5.somafm.com/dronezone-128-mp3"),
)


def _guild_config(guild_id: int):
    from cogs.utils.server_config import get_guild_config

    return get_guild_config(guild_id)


def radio_stations_for(config) -> list[RadioStation]:
    """The server's music.radio_stations, or the built-in five when it has none."""
    rows = getattr(config, "music_radio_stations", None) if config is not None else None
    if not rows:
        return list(DEFAULT_RADIO_STATIONS)
    return [RadioStation(name, url) for name, url in rows]


def radio_idle_seconds_for(config) -> float:
    minutes = getattr(config, "music_radio_idle_minutes", None) if config is not None else None
    if not minutes:
        minutes = RADIO_IDLE_MINUTES_DEFAULT
    return float(minutes) * 60.0


def find_radio_station(stations: list[RadioStation], value: str | None) -> RadioStation | None:
    """Match an autocomplete value or a typed name, ignoring case and spacing."""
    wanted = " ".join(str(value or "").split()).casefold()
    if not wanted:
        return None
    for station in stations:
        if station.key.casefold() == wanted or station.name.casefold() == wanted:
            return station
    return None


def radio_station_choices(stations: list[RadioStation], current: str | None) -> list[app_commands.Choice[str]]:
    typed = " ".join(str(current or "").split()).casefold()
    matches = [s for s in stations if not typed or typed in s.name.casefold()]
    return [
        app_commands.Choice(name=station.name[:CHOICE_LIMIT], value=station.key)
        for station in matches[:25]
    ]


def radio_backoff(attempt: int) -> float:
    """Seconds before reconnect attempt `attempt` (1-based): 1.5, 3, 6, 12, 24, capped at 30."""
    if attempt < 1:
        attempt = 1
    return min(RADIO_BACKOFF_MAX_SECONDS, RADIO_BACKOFF_BASE_SECONDS * (2 ** (attempt - 1)))


def same_radio_track(ended, playing) -> bool:
    """True when an end event is for the radio track. Any shared id is enough."""
    if ended is None or playing is None:
        return False
    if ended is playing:
        return True
    for attr in ("encoded", "identifier", "uri"):
        left = getattr(ended, attr, None)
        right = getattr(playing, attr, None)
        if left and right and left == right:
            return True
    return False


class RadioState:
    """A running /radio stream for one server."""

    def __init__(self, station: RadioStation, ctx, *, idle_seconds: float) -> None:
        self.station = station
        self.ctx = ctx
        self.idle_seconds = idle_seconds
        self.task: asyncio.Task | None = None
        self.track = None
        self.retries = 0
        self.stopping = False
        self.alone_since: float | None = None
        self.card_shown = False
        self.started = False
        self.stream_ended = asyncio.Event()
        self.stop_event = asyncio.Event()
        self.disconnect_on_exit = True
        self.idle_notified = False


@dataclass(frozen=True)
class _RadioStatusTrack:
    title: str
    author: str | None = None


class ModeConflictView(discord.ui.View):
    """Yes / Cancel prompt before one playback mode stops the other."""

    def __init__(self, invoker_id: int | None, *, timeout: float = CONFIRM_TIMEOUT_SECONDS) -> None:
        super().__init__(timeout=timeout)
        self.invoker_id = invoker_id
        self.confirmed: bool | None = None
        self.message: discord.Message | None = None
        self._done = asyncio.Event()

    def _disable_all(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        user_id = getattr(getattr(interaction, "user", None), "id", None)
        if self.invoker_id is not None and user_id != self.invoker_id:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "Only the person who ran this command can choose.",
                    ephemeral=True,
                )
            return False
        return True

    async def _finish(self, interaction: discord.Interaction, *, confirmed: bool) -> None:
        if not await self.interaction_check(interaction):
            return
        if self.confirmed is not None:
            if not interaction.response.is_done():
                await interaction.response.defer()
            return
        self.confirmed = confirmed
        self._disable_all()
        self.stop()
        self._done.set()
        if not interaction.response.is_done():
            await interaction.response.edit_message(view=self)
        elif self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    @discord.ui.button(label="Yes", style=discord.ButtonStyle.danger)
    async def yes_button(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self._finish(interaction, confirmed=True)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_button(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self._finish(interaction, confirmed=False)

    async def on_timeout(self) -> None:
        if self._done.is_set():
            return
        self._disable_all()
        self.stop()
        self._done.set()
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    async def wait_for_choice(self) -> bool:
        if not self._done.is_set():
            if self.timeout is None:
                await self._done.wait()
            else:
                try:
                    await asyncio.wait_for(self._done.wait(), timeout=self.timeout)
                except asyncio.TimeoutError:
                    await self.on_timeout()
        return self.confirmed is True


def voice_client_is_stale(
    *,
    claimed_connected: bool,
    player_channel_id: int | None,
    actual_channel_id: int | None,
) -> bool:
    """A voice link that finished connecting but no longer matches Discord.

    A client that has not finished its handshake (claimed_connected False) is not
    stale; the gateway reconnect case leaves claimed_connected True while the
    bot is absent from every channel.
    """
    if not claimed_connected:
        return False
    if player_channel_id is None or actual_channel_id is None:
        return True
    return player_channel_id != actual_channel_id


class ScooperPlayer(wavelink.Player):
    """Wavelink player that joins unmuted and survives either voice-event order.

    Discord does not guarantee VOICE_STATE_UPDATE before VOICE_SERVER_UPDATE.
    Stock Wavelink only forwards the voice credentials when the server update
    arrives, so a server-update-first handshake never reaches Lavalink and
    connect() times out. Dispatch again from the state update once both halves
    exist.
    """

    async def on_voice_state_update(self, data, /) -> None:
        await super().on_voice_state_update(data)
        if data.get("channel_id"):
            await self._dispatch_voice_update()

    async def connect(
        self,
        *,
        timeout: float = 10.0,
        reconnect: bool,
        self_deaf: bool = False,
        self_mute: bool = False,
    ) -> None:
        # Wait for this attempt's voice update. A reused player can still have
        # the previous connection event set, which makes connect() return
        # before Lavalink has the new token.
        self._connection_event.clear()
        await super().connect(
            timeout=timeout,
            reconnect=reconnect,
            self_deaf=self_deaf,
            self_mute=self_mute,
        )

ASSETS_DIR = Path(__file__).resolve().parent / "assets" / "music"
SPINNING_DISC_FILE = "spinning_disc.gif"
STATIC_DISC_FILE = "vinyl_record.png"
PLAYING_ACCENT = discord.Colour(0x1DB954)
PAUSED_ACCENT = discord.Colour(0xE8A838)
ENDED_ACCENT = discord.Colour(0x4E5058)
NO_MENTIONS = discord.AllowedMentions.none()


def _plain(text: str | None) -> str:
    if not text:
        return ""
    cleaned = " ".join(str(text).split())
    return discord.utils.escape_mentions(discord.utils.escape_markdown(cleaned))


@dataclass(frozen=True)
class LyricsResult:
    text: str
    source: str | None = None


def lyrics_rest_path(session_id: str, guild_id: int) -> str:
    """LavaLyrics REST path for wavelink.Node.send (no leading slash; Node.send prepends '/')."""
    return f"v4/sessions/{session_id}/players/{guild_id}/track/lyrics"


def _strip_empty_edge_lines(lines: list[str]) -> list[str]:
    trimmed = [line.rstrip() for line in lines]
    while trimmed and not trimmed[-1]:
        trimmed.pop()
    while trimmed and not trimmed[0]:
        trimmed.pop(0)
    return trimmed


def _lyrics_source_label(payload: dict) -> str | None:
    raw_provider = payload.get("provider")
    raw_source = payload.get("sourceName")
    provider = " ".join(raw_provider.split()) if isinstance(raw_provider, str) else ""
    source_name = " ".join(raw_source.split()) if isinstance(raw_source, str) else ""
    if provider and source_name:
        if provider.casefold() == source_name.casefold():
            return provider
        return f"{provider} ({source_name})"
    return provider or source_name or None


def parse_lyrics_payload(payload: object) -> LyricsResult | None:
    """Extract cleaned lyrics text and optional source/provider from a LavaLyrics REST body."""
    if not isinstance(payload, dict):
        return None

    raw_text = payload.get("text")
    lines: list[str] = []
    if isinstance(raw_text, str) and raw_text.strip():
        lines = raw_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    else:
        raw_lines = payload.get("lines")
        if isinstance(raw_lines, list):
            for entry in raw_lines:
                if isinstance(entry, dict):
                    line = entry.get("line")
                    if isinstance(line, str):
                        lines.extend(line.replace("\r\n", "\n").replace("\r", "\n").split("\n"))

    cleaned_lines = _strip_empty_edge_lines(lines)
    if not cleaned_lines:
        return None

    return LyricsResult(
        text="\n".join(cleaned_lines),
        source=_lyrics_source_label(payload),
    )


def _split_oversized_line(line: str, max_chars: int) -> list[str]:
    parts: list[str] = []
    remaining = line
    while len(remaining) > max_chars:
        split_at = remaining.rfind(" ", max_chars // 2, max_chars + 1)
        if split_at <= 0:
            split_at = max_chars
        chunk = remaining[:split_at].rstrip()
        if chunk:
            parts.append(chunk)
        remaining = remaining[split_at:].lstrip()
    if remaining:
        parts.append(remaining)
    return parts


def paginate_lyrics(text: str, *, max_chars: int = LYRICS_PAGE_CHAR_LIMIT) -> list[str]:
    """Split lyrics into pages <= max_chars on line boundaries."""
    if max_chars < 1:
        raise ValueError("max_chars must be positive")
    lines = _strip_empty_edge_lines(text.replace("\r\n", "\n").replace("\r", "\n").split("\n"))
    if not lines:
        return []

    pages: list[str] = []
    current: list[str] = []
    current_len = 0

    def flush() -> None:
        nonlocal current, current_len
        while current and not current[-1]:
            current.pop()
        if current:
            pages.append("\n".join(current))
        current = []
        current_len = 0

    for line in lines:
        if len(line) > max_chars:
            flush()
            for chunk in _split_oversized_line(line, max_chars):
                pages.append(chunk)
            continue

        if not current:
            if not line:
                continue
            current.append(line)
            current_len = len(line)
            continue

        added = 1 + len(line)
        if current_len + added > max_chars:
            flush()
            if line:
                current.append(line)
                current_len = len(line)
            continue

        current.append(line)
        current_len += added

    flush()
    return pages


def lyrics_embed_title(title: str | None, author: str | None = None) -> str:
    clean_title = " ".join(str(title or "").split())
    clean_author = " ".join(str(author or "").split())
    if clean_title and clean_author:
        full = f"{clean_title} — {clean_author}"
    elif clean_title:
        full = clean_title
    elif clean_author:
        full = clean_author
    else:
        full = "Lyrics"
    if len(full) > EMBED_TITLE_LIMIT:
        return full[: EMBED_TITLE_LIMIT - 1].rstrip() + "…"
    return full


def build_lyrics_embed(
    *,
    title: str,
    page_text: str,
    page_index: int,
    total_pages: int,
    source: str | None = None,
) -> discord.Embed:
    embed = discord.Embed(
        title=title,
        description=page_text,
        colour=PLAYING_ACCENT,
    )
    footer_parts: list[str] = []
    if total_pages > 1:
        footer_parts.append(f"Page {page_index + 1}/{total_pages}")
    if source:
        footer_parts.append(f"Lyrics via {source}")
    if footer_parts:
        embed.set_footer(text=" • ".join(footer_parts)[:2048])
    return embed


class LyricsPaginationView(discord.ui.View):
    """Invoker-only Previous / Page x/y / Next pagination for long lyrics."""

    def __init__(
        self,
        pages: list[str],
        *,
        title: str,
        invoker_id: int | None,
        source: str | None = None,
        timeout: float = LYRICS_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(timeout=timeout)
        self.pages = list(pages)
        self.title = title
        self.invoker_id = invoker_id
        self.source = source
        self.page_index = 0
        self.message: discord.Message | None = None
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        total = max(1, len(self.pages))
        self.previous_button.disabled = self.page_index <= 0
        self.page_indicator.label = f"Page {self.page_index + 1}/{total}"
        self.page_indicator.disabled = True
        self.next_button.disabled = self.page_index >= total - 1

    def _disable_all(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

    def build_embed(self) -> discord.Embed:
        return build_lyrics_embed(
            title=self.title,
            page_text=self.pages[self.page_index],
            page_index=self.page_index,
            total_pages=len(self.pages),
            source=self.source,
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        user_id = getattr(getattr(interaction, "user", None), "id", None)
        if self.invoker_id is not None and user_id != self.invoker_id:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "Only the person who ran `/lyrics` can use these buttons.",
                    ephemeral=True,
                )
            return False
        return True

    async def _turn_page(self, interaction: discord.Interaction, delta: int) -> None:
        if not await self.interaction_check(interaction):
            return
        self.page_index = max(0, min(len(self.pages) - 1, self.page_index + delta))
        self._sync_buttons()
        embed = self.build_embed()
        if not interaction.response.is_done():
            await interaction.response.edit_message(embed=embed, view=self)
        elif self.message is not None:
            try:
                await self.message.edit(embed=embed, view=self)
            except discord.HTTPException:
                pass

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def previous_button(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self._turn_page(interaction, -1)

    @discord.ui.button(label="Page 1/1", style=discord.ButtonStyle.secondary, disabled=True)
    async def page_indicator(self, _interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        return

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next_button(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self._turn_page(interaction, 1)

    async def on_timeout(self) -> None:
        self._disable_all()
        self.stop()
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


def canonical_youtube_url(query: str) -> str:
    """A YouTube link with the tracking and radio-mix query removed.

    Share links look like youtu.be/id?si=... or watch?v=id&list=RD....
    The Windows loader is cmd.exe, which splits on "&" and can mangle "=".
    The video id, or a real playlist id, is enough to load the track.
    """
    raw = query.strip()
    if not raw.lower().startswith(("http://", "https://")):
        return raw
    parsed = urlparse(raw)
    host = parsed.netloc.lower().removeprefix("www.")
    if host not in {"youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}:
        return raw
    params = parse_qs(parsed.query, keep_blank_values=False)
    video_id = ""
    if host == "youtu.be":
        video_id = parsed.path.strip("/").split("/", 1)[0]
    elif parsed.path.strip("/").startswith("shorts/"):
        video_id = parsed.path.strip("/").split("/", 1)[1].split("/", 1)[0]
    else:
        video_id = (params.get("v") or [""])[0]
    playlist_id = (params.get("list") or [""])[0]
    if playlist_id.startswith("RD"):
        playlist_id = ""
    if playlist_id:
        return f"https://www.youtube.com/playlist?list={playlist_id}"
    if video_id:
        return f"https://www.youtube.com/watch?v={video_id}"
    return raw


def youtube_playlist_id(query: str) -> str | None:
    """The id of a YouTube /playlist URL, when it is safe to hand to yt-dlp.

    Radio mixes (list=RD...) are not included. A watch URL is not included
    either; canonical_youtube_url turns a real playlist share into /playlist first.
    """
    raw = query.strip()
    if not raw.lower().startswith(("http://", "https://")):
        return None
    parsed = urlparse(raw)
    host = parsed.netloc.lower().removeprefix("www.")
    if host not in {"youtube.com", "m.youtube.com", "music.youtube.com"}:
        return None
    if parsed.path.strip("/") != "playlist":
        return None
    playlist_id = (parse_qs(parsed.query).get("list") or [""])[0]
    if _YOUTUBE_PLAYLIST_ID.fullmatch(playlist_id) is None:
        return None
    if playlist_id.startswith("RD"):
        return None
    return playlist_id


def youtube_watch_url(video_id: str) -> str:
    """One video, with no playlist parameter, so Lavalink does not reload the whole list."""
    if _YOUTUBE_VIDEO_ID.fullmatch(video_id) is None:
        raise ValueError("not a YouTube video id")
    return f"https://www.youtube.com/watch?v={video_id}"


def loadtracks_http_500(exc: BaseException) -> bool:
    """True for the HTTP 500 that aborts an entire /v4/loadtracks response.

    lavaplayer 2.2.6 encodeTrack line 226 is writeUTF(trackInfo.title). A null
    title raises NullPointerException while Lavalink is still writing the
    playlist it already loaded, and the client only receives this 500.
    loadType=error bodies are LavalinkLoadException and are not this case.
    """
    if not isinstance(exc, wavelink.LavalinkException):
        return False
    if getattr(exc, "status", None) != 500:
        return False
    path = getattr(exc, "path", None)
    if not isinstance(path, str):
        return False
    return path.split("?", 1)[0].rstrip("/") == "/v4/loadtracks"


class PlaylistListingError(Exception):
    """yt-dlp could not produce a playlist entry list. Nothing was queued."""


def executable_from_ytdlp_wrapper(text: str) -> str | None:
    """The quoted executable on a Lavalink yt-dlp wrapper line.

    The wrapper is a command the Lavalink setup writes. It is not the
    credentials file. The path is returned only as text; the caller checks
    that it is a file before starting it.
    """
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith('"'):
            continue
        end = stripped.find('"', 1)
        if end <= 1:
            continue
        return stripped[1:end]
    return None


def locate_ytdlp_executable() -> str | None:
    """Find yt-dlp without reading Lavalink or bot credentials."""
    found = shutil.which("yt-dlp")
    if found:
        return found
    wrapper = DEFAULT_LAVALINK_DIR / WRAPPER_NAME
    try:
        text = wrapper.read_text(encoding="utf-8")
    except OSError:
        return None
    path = executable_from_ytdlp_wrapper(text)
    if path and Path(path).is_file():
        return str(Path(path))
    return None


def _classify_playlist_entry(entry: object) -> str | None | object:
    """A video id LavaSrc would try to encode, None if that entry is unusable, or skip.

    Non-YouTube rows are ignored, matching YtdlpAudioSourceManager.parsePlaylist.
    A YouTube row with no 11-character id cannot be loaded on its own.
    Title is not consulted: a missing flat-playlist title is still loaded as a video.
    """
    if not isinstance(entry, dict):
        return _SKIP_PLAYLIST_ENTRY
    ie_key = entry.get("ie_key")
    if not isinstance(ie_key, str) or ie_key.lower() != "youtube":
        return _SKIP_PLAYLIST_ENTRY
    video_id = entry.get("id")
    if not isinstance(video_id, str) or _YOUTUBE_VIDEO_ID.fullmatch(video_id) is None:
        return None
    return video_id


def parse_ytdlp_playlist(payload: object, *, limit: int) -> tuple[list[str], int, int]:
    """Video ids in playlist order, plus unusable rows and rows past `limit`.

    `playlist_count` is trusted only when it is a real int larger than the
    entry list yt-dlp actually returned. A truncated count is left alone
    rather than inventing a remainder.
    """
    if not isinstance(payload, dict):
        raise PlaylistListingError("yt-dlp did not return a playlist object")
    entries = payload.get("entries")
    if not isinstance(entries, list):
        raise PlaylistListingError("yt-dlp did not return a playlist entry list")
    ids: list[str] = []
    malformed = 0
    not_attempted = 0
    for entry in entries:
        classified = _classify_playlist_entry(entry)
        if classified is _SKIP_PLAYLIST_ENTRY:
            continue
        if classified is None:
            if len(ids) < limit:
                malformed += 1
            else:
                not_attempted += 1
            continue
        if len(ids) >= limit:
            not_attempted += 1
            continue
        ids.append(classified)
    playlist_count = payload.get("playlist_count")
    if type(playlist_count) is int and playlist_count > len(entries):
        not_attempted += playlist_count - len(entries)
    return ids, malformed, not_attempted


def _hidden_process_flag() -> int:
    return subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


def _run_ytdlp(argv: list[str]) -> str:
    """Run yt-dlp from an argument list. The playlist URL is one argument, never a shell line."""
    if not isinstance(argv, list) or not argv or not all(isinstance(part, str) for part in argv):
        raise PlaylistListingError("yt-dlp arguments must be a list of strings")
    if any("\n" in part or "\r" in part for part in argv):
        raise PlaylistListingError("yt-dlp arguments must be single-line")
    try:
        completed = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=YTDLP_PLAYLIST_LIST_TIMEOUT_SECONDS,
            shell=False,
            check=False,
            creationflags=_hidden_process_flag(),
        )
    except subprocess.TimeoutExpired as exc:
        raise PlaylistListingError("yt-dlp timed out listing the playlist") from exc
    except OSError as exc:
        raise PlaylistListingError("yt-dlp could not be started") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip().replace("\n", " ")
        if len(detail) > 180:
            detail = detail[:180]
        raise PlaylistListingError(detail or "yt-dlp failed to list the playlist")
    if not completed.stdout:
        raise PlaylistListingError("yt-dlp returned no playlist text")
    return completed.stdout


def list_youtube_playlist_video_ids(
    playlist_id: str,
    *,
    limit: int = YOUTUBE_PLAYLIST_RECOVERY_LIMIT,
    executable: str | None = None,
    runner: Callable[[list[str]], str] | None = None,
) -> tuple[list[str], int, int]:
    """List up to `limit` video ids for a playlist id this process built.

    The id must already match a YouTube playlist id. It is placed in one argv
    element. Callers pass `runner` in tests so this never reaches the network.
    """
    if _YOUTUBE_PLAYLIST_ID.fullmatch(playlist_id) is None or playlist_id.startswith("RD"):
        raise PlaylistListingError("Refusing to list a playlist id that is not a plain YouTube id")
    if type(limit) is not int or limit < 1 or limit > YOUTUBE_PLAYLIST_RECOVERY_LIMIT:
        raise PlaylistListingError("Playlist recovery limit is out of bounds")
    if executable is not None and not executable.strip():
        raise PlaylistListingError("yt-dlp is not available")
    exe = executable or locate_ytdlp_executable()
    if not exe:
        raise PlaylistListingError("yt-dlp is not available")
    argv = [
        exe,
        "-q",
        "--no-warnings",
        "--flat-playlist",
        "--skip-download",
        "--playlist-items",
        f"1:{limit}",
        "-J",
        "--",
        f"https://www.youtube.com/playlist?list={playlist_id}",
    ]
    stdout = (runner or _run_ytdlp)(argv)
    if not isinstance(stdout, str) or not stdout.strip():
        raise PlaylistListingError("yt-dlp returned no playlist text")
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise PlaylistListingError("yt-dlp did not return playlist JSON") from exc
    return parse_ytdlp_playlist(payload, limit=limit)


def first_loaded_track(result) -> wavelink.Playable | None:
    """The one video a single watch URL resolved to.

    A watch URL is one playlist row. Extra rows in that response are not
    additional playlist entries, so they are not queued.
    """
    if isinstance(result, wavelink.Playlist):
        tracks = list(result.tracks)
    elif isinstance(result, list):
        tracks = result
    else:
        return None
    return tracks[0] if tracks else None


@dataclass
class TrackResolve:
    tracks: list
    unplayable: int = 0
    not_attempted: int = 0
    listing_failed: bool = False
    empty_listing: bool = False
    stopped_early: bool = False
    recovered: bool = False


@dataclass(frozen=True)
class QueueNotice:
    title: str
    description: str
    error: bool


def _classic_queue_notice(url: str, queued: int, queue_skipped: int) -> QueueNotice:
    if queued == 0 and queue_skipped == 0:
        return QueueNotice(
            "Error",
            "Could not find any playable tracks for that query.",
            True,
        )
    if queued == 0:
        return QueueNotice(
            "Queued up",
            f"The queue is full ({MAX_QUEUE} tracks). Nothing new was added.",
            False,
        )
    shown = url if queued == 1 else f"{queued} songs"
    if queue_skipped:
        return QueueNotice(
            "Queued up",
            f"{shown}. {queue_skipped} didn't fit because the queue is capped at {MAX_QUEUE}.",
            False,
        )
    return QueueNotice("Queued up", shown, False)


def _untried_sentence(count: int, *, stopped_early: bool) -> str:
    if stopped_early:
        return f"{count} more weren't tried because Lavalink stopped accepting track loads."
    return (
        f"{count} more weren't tried because playlist recovery stops at "
        f"{YOUTUBE_PLAYLIST_RECOVERY_LIMIT}."
    )


def queue_result_copy(
    url: str,
    queued: int,
    queue_skipped: int,
    outcome: TrackResolve,
) -> QueueNotice:
    """What !play tells the user.

    A normal load keeps the previous sentences. A playlist whose encode step
    returned HTTP 500 says how many tracks were actually queued, how many
    could not be loaded, and how many were never tried.
    """
    involved = bool(
        outcome.recovered
        or outcome.listing_failed
        or outcome.empty_listing
        or outcome.stopped_early
        or outcome.unplayable
        or outcome.not_attempted
    )
    if not involved:
        return _classic_queue_notice(url, queued, queue_skipped)
    if queued == 0 and queue_skipped > 0:
        return _classic_queue_notice(url, queued, queue_skipped)
    if queued == 0 and outcome.listing_failed:
        return QueueNotice(
            "Error",
            f"{_ENCODE_FAILURE}, and the video list could not be read. Nothing was queued.",
            True,
        )
    if queued == 0 and outcome.empty_listing:
        return QueueNotice(
            "Error",
            f"{_ENCODE_FAILURE}. The playlist didn't include any videos. Nothing was queued.",
            True,
        )
    if queued == 0 and outcome.stopped_early and outcome.unplayable == 0:
        return QueueNotice(
            "Error",
            f"{_ENCODE_FAILURE}, then stopped accepting individual track loads. Nothing was queued.",
            True,
        )
    if queued == 0 and outcome.unplayable:
        if outcome.unplayable == 1:
            sentence = f"{_ENCODE_FAILURE}. The track I checked couldn't be loaded."
        else:
            sentence = (
                f"{_ENCODE_FAILURE}. None of the {outcome.unplayable} "
                "tracks I checked could be loaded."
            )
        if outcome.not_attempted:
            sentence += " " + _untried_sentence(
                outcome.not_attempted,
                stopped_early=outcome.stopped_early,
            )
        elif outcome.stopped_early:
            sentence += " Lavalink then stopped accepting track loads."
        return QueueNotice("Error", sentence, True)
    if queued == 0:
        sentence = f"{_ENCODE_FAILURE}. Nothing was queued."
        if outcome.not_attempted:
            sentence += " " + _untried_sentence(
                outcome.not_attempted,
                stopped_early=outcome.stopped_early,
            )
        return QueueNotice("Error", sentence, True)

    notes: list[str] = []
    if outcome.unplayable == 1:
        notes.append("1 track couldn't be loaded and was skipped.")
    elif outcome.unplayable:
        notes.append(f"{outcome.unplayable} tracks couldn't be loaded and were skipped.")
    if outcome.not_attempted:
        notes.append(
            _untried_sentence(outcome.not_attempted, stopped_early=outcome.stopped_early)
        )
    elif outcome.stopped_early:
        notes.append("Lavalink stopped accepting track loads before the rest of the playlist.")
    if queue_skipped:
        notes.append(
            f"{queue_skipped} didn't fit because the queue is capped at {MAX_QUEUE}."
        )
    shown = url if queued == 1 else f"{queued} songs"
    if not notes:
        return QueueNotice("Queued up", shown, False)
    return QueueNotice("Queued up", f"{shown}. " + " ".join(notes), False)


def music_presence(titles: list[str]) -> tuple[discord.ActivityType, str]:
    """The bot status for whatever is playing.

    One song is shown by name. Several servers at once do not name a single
    track, because that title would be wrong for the other servers. Nothing
    playing keeps the idle line.
    """
    names = [" ".join(str(title).split()) for title in titles]
    names = [name for name in names if name]
    if not names:
        return discord.ActivityType.watching, IDLE_STATUS_NAME
    if len(names) == 1:
        return discord.ActivityType.listening, names[0][:PRESENCE_NAME_LIMIT]
    return discord.ActivityType.listening, f"music in {len(names)} servers"


def format_track_length(length_ms: int | None) -> str | None:
    if not length_ms or length_ms <= 0:
        return None
    total_seconds = int(length_ms) // 1000
    minutes, seconds = divmod(total_seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def autocomplete_label(title: str | None, length_ms: int | None) -> str:
    """'Song Name, 3:45' for a /play suggestion, cut to Discord's 100-character limit."""
    name = " ".join(str(title or "").split()) or "Unknown track"
    length = format_track_length(length_ms)
    suffix = f", {length}" if length else ""
    room = CHOICE_LIMIT - len(suffix)
    if len(name) > room:
        name = name[: room - 1].rstrip() + "…"
    return f"{name}{suffix}"


class ChannelContext:
    """Context for tracks queued by /play.

    The interaction webhook expires after 15 minutes, but a queued track can start
    much later. Its now playing card and notices post to the channel like !play.
    Everything else (guild, author, message) comes from the interaction context.
    """

    def __init__(self, ctx: commands.Context) -> None:
        self._ctx = ctx

    def __getattr__(self, name):
        return getattr(self._ctx, name)

    async def send(self, *args, **kwargs):
        return await self._ctx.channel.send(*args, **kwargs)


def linked_track_title(title: str | None, uri: str | None) -> str:
    label = _plain(title or "Unknown track").replace("[", "\\[").replace("]", "\\]")
    if not uri or not uri.startswith(("http://", "https://")):
        return label
    if any(char in uri for char in " \n()<>"):
        return label
    return f"[{label}]({uri})"


def track_subtitle(author: str | None, length_ms: int | None) -> str | None:
    parts: list[str] = []
    if author:
        parts.append(_plain(author))
    length = format_track_length(length_ms)
    if length:
        parts.append(length)
    if not parts:
        return None
    return " · ".join(parts)


def requester_label(entry: "MusicEntry") -> str:
    author = entry.ctx.message.author
    name = getattr(author, "display_name", None) or getattr(author, "name", None) or "someone"
    return _plain(str(name)) or "someone"


def mode_line(*, repeat: bool, loop: bool, shuffle: bool) -> str | None:
    parts = []
    if repeat:
        parts.append("🔂 Repeat")
    if loop:
        parts.append("🔁 Loop")
    if shuffle:
        parts.append("🔀 Shuffle")
    if not parts:
        return None
    return " · ".join(parts)


def message_is_latest(*, candidate_id: int | None, newest_id: int | None) -> bool:
    if candidate_id is None or newest_id is None:
        return False
    return candidate_id == newest_id


def should_reuse_now_playing(*, same_channel: bool, is_latest: bool) -> bool:
    """Edit the player only when that card is still the newest message in its channel."""
    return same_channel and is_latest


def playback_will_continue(
    *,
    stopping: bool,
    repeat_enabled: bool,
    has_repeated_entry: bool,
    queue_empty: bool,
) -> bool:
    """True when another track will start without waiting for a new !play."""
    if stopping:
        return False
    if repeat_enabled and has_repeated_entry:
        return True
    return not queue_empty


def track_wait_timeout(length_ms: int | None, *, grace_seconds: float = TRACK_END_GRACE_SECONDS) -> float | None:
    """Seconds to allow a known-length track. None when the length is unknown."""
    if not length_ms or length_ms <= 0:
        return None
    return (length_ms / 1000) + grace_seconds


def track_identity(track) -> tuple[str, str] | None:
    """A stable id for one Lavalink track. None when the track cannot be told apart."""
    if track is None:
        return None
    encoded = getattr(track, "encoded", None)
    if encoded:
        return ("encoded", encoded)
    identifier = getattr(track, "identifier", None)
    if identifier:
        return ("identifier", identifier)
    uri = getattr(track, "uri", None)
    if uri:
        return ("uri", uri)
    return None


def tracks_match(left, right) -> bool:
    if left is None or right is None:
        return False
    if left is right:
        return True
    left_id = track_identity(left)
    right_id = track_identity(right)
    if left_id is None or right_id is None:
        return False
    return left_id == right_id


def track_end_should_advance(reason: str | None) -> bool:
    """``replaced`` is play() cutting the previous track, not this track finishing."""
    return reason != "replaced"


def end_event_applies(reason: str | None) -> bool:
    """A finished, stopped, or failed track advances the queue. A replace does not.

    The ended track is not compared with the queued one. Lavalink reports the
    mirrored audio track here, which is a different encoding than the Spotify
    track that was queued. Comparing them drops a real skip or finish, and the
    queue then sits silent until the skipped song's original time runs out.
    """
    return track_end_should_advance(reason)


def started_track_is_playing(player, track) -> bool:
    """True when `track` is the player's current track and audio is up or paused."""
    if player is None or track is None:
        return False
    current = getattr(player, "current", None)
    if not tracks_match(current, track):
        return False
    return bool(getattr(player, "playing", False) or getattr(player, "paused", False))


def stale_end_during_startup(*, event_is_set: bool, started_track_is_playing: bool) -> bool:
    """A signal that arrived as play() started is stale when that track is actually up.

    A track that never started keeps the signal, so one failure advances once.
    """
    return event_is_set and started_track_is_playing


def track_should_give_up(
    *,
    length_ms: int | None,
    elapsed_seconds: float,
    playing: bool,
    paused: bool,
    voice_dead: bool,
    grace_seconds: float = TRACK_END_GRACE_SECONDS,
) -> bool:
    """Move on when the voice link is dead, the track never started, or it ran long.

    A livestream (no length) that is actually playing keeps going. A known-length
    track is cut at its duration plus the grace period.
    """
    if voice_dead:
        return True
    timeout = track_wait_timeout(length_ms, grace_seconds=grace_seconds)
    if timeout is None:
        return elapsed_seconds >= grace_seconds and not (playing or paused)
    return elapsed_seconds >= timeout


def take_for_queue(current: int, incoming: int, limit: int = MAX_QUEUE) -> int:
    """How many of `incoming` tracks still fit under `limit`."""
    if incoming <= 0 or limit <= 0:
        return 0
    room = limit - max(0, current)
    if room <= 0:
        return 0
    return min(incoming, room)


def drain_queue(queue: asyncio.Queue) -> int:
    removed = 0
    while True:
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            return removed
        removed += 1


def discard_queued(queue: asyncio.Queue, entry) -> bool:
    """Remove one queued instance of `entry`. Other tracks stay in order."""
    kept = []
    removed = False
    while True:
        try:
            item = queue.get_nowait()
        except asyncio.QueueEmpty:
            break
        if not removed and item is entry:
            removed = True
            continue
        kept.append(item)
    for item in kept:
        queue.put_nowait(item)
    return removed


def _discard_queued(session: "GuildSession", entry) -> bool:
    return discard_queued(session.music_queue, entry)


def repeat_target(*, enabled: bool, repeated_entry, current_entry):
    """The track repeat should hold. Turning it on mid-song keeps the current one."""
    if not enabled:
        return None
    if repeated_entry is not None:
        return repeated_entry
    return current_entry


class MusicEntry:
    def __init__(
        self,
        track: wavelink.Playable,
        ctx: commands.Context,
        *,
        radio_station: RadioStation | None = None,
    ):
        self.track = track
        self.ctx = ctx
        self.started_at: datetime | None = None
        self.radio_station = radio_station


class GuildSession:
    """Playback state for one Discord server.

    Queue, repeat, loop, shuffle, and the player task are per server. A second
    server's !play must not sit behind the first server's playlist, and !stop
    in one server must not silence the other.
    """

    def __init__(self, guild_id: int) -> None:
        self.guild_id = guild_id
        self.music_queue: asyncio.Queue = asyncio.Queue()
        self.lock = asyncio.Lock()
        self.repeat_enabled = False
        self.repeated_entry: MusicEntry | None = None
        self.loop_enabled = False
        self.shuffle_mode = False
        self.next_song = asyncio.Event()
        self.queue_ready = asyncio.Event()
        self.halt = False
        self.current_entry: MusicEntry | None = None
        self.task: asyncio.Task | None = None
        self.running = False
        self.volume = DEFAULT_VOLUME
        self.alone_notice_sent = False
        self.radio: RadioState | None = None

    def reset_modes(self) -> None:
        self.repeat_enabled = False
        self.repeated_entry = None
        self.loop_enabled = False
        self.shuffle_mode = False

    def drain(self) -> int:
        return drain_queue(self.music_queue)

    def put(self, entry) -> None:
        """Queue a track and wake the player. Caller holds the session lock."""
        self.music_queue.put_nowait(entry)
        self.queue_ready.set()


class NowPlayingView(discord.ui.LayoutView):
    """Player card. Buttons live in the container, and the disc is a title thumbnail.

    A classic embed cannot contain buttons, so the card is a components-v2
    container. The spinning disc is the section thumbnail beside the title,
    which is the small size Discord renders there.
    """

    def __init__(
        self,
        cog: "Music",
        entry: MusicEntry,
        message: discord.Message = None,
        *,
        is_paused: bool = False,
        ended: bool = False,
        controls: bool = True,
        timeout: float = 3600,
        session: GuildSession | None = None,
    ):
        interactive = controls and not ended
        super().__init__(timeout=timeout if interactive else None)
        self.cog = cog
        self.entry = entry
        self.message = message
        self.session = session
        self.add_item(self._build_container(is_paused=is_paused, ended=ended, controls=interactive))

    def _playback(self):
        """Queue size and modes come from the guild session when the cog has one."""
        if self.session is not None:
            return self.session
        return self.cog

    @property
    def _radio_station(self) -> RadioStation | None:
        return getattr(self.entry, "radio_station", None)

    def _build_container(self, *, is_paused: bool, ended: bool, controls: bool) -> discord.ui.Container:
        track = self.entry.track
        station = self._radio_station
        spinning = not is_paused and not ended
        if station is not None:
            if ended:
                accent = ENDED_ACCENT
                eyebrow = "-# RADIO ENDED"
            elif is_paused:
                accent = PAUSED_ACCENT
                eyebrow = "-# RADIO PAUSED"
            else:
                accent = PLAYING_ACCENT
                eyebrow = "-# LIVE RADIO"
            header = [eyebrow, f"### {linked_track_title(station.name, station.url)}"]
        else:
            if ended:
                accent = ENDED_ACCENT
                eyebrow = "-# PLAYBACK ENDED"
            elif is_paused:
                accent = PAUSED_ACCENT
                eyebrow = "-# PAUSED"
            else:
                accent = PLAYING_ACCENT
                eyebrow = "-# NOW PLAYING"

            header = [eyebrow, f"### {linked_track_title(track.title, getattr(track, 'uri', None))}"]
            subtitle = track_subtitle(getattr(track, "author", None), getattr(track, "length", None))
            if subtitle:
                header.append(subtitle)

        disc_url = Music.disc_attachment_url(is_playing=spinning)
        container = discord.ui.Container(accent_colour=accent)
        container.add_item(
            discord.ui.Section(
                *header,
                accessory=discord.ui.Thumbnail(
                    disc_url,
                    description="Spinning disc" if spinning else "Vinyl",
                ),
            )
        )
        container.add_item(discord.ui.Separator())
        container.add_item(self._details_block(is_paused=is_paused, ended=ended))
        if controls:
            container.add_item(discord.ui.Separator())
            if station is not None:
                container.add_item(self._button_row(self._radio_buttons()))
            else:
                container.add_item(self._button_row(self._transport_buttons()))
                container.add_item(self._button_row(self._mode_buttons()))
        return container

    def _details_block(self, *, is_paused: bool, ended: bool) -> discord.ui.Item:
        name = requester_label(self.entry)
        station = self._radio_station
        if station is not None:
            if ended:
                text = f"Started by **{name}**\n-# Use `/radio start` to tune back in"
            else:
                status = "⏸️ **Paused**" if is_paused else "📻 **Live radio**"
                lines = [status, f"Started by **{name}**"]
                started = getattr(self.entry, "started_at", None)
                if started is not None:
                    lines.append(f"-# <t:{int(started.timestamp())}:R>")
                text = "\n".join(lines)
        elif ended:
            text = f"Requested by **{name}**\n-# Queue another track to keep it going"
        else:
            status = "⏸️ **Paused**" if is_paused else "▶️ **Playing**"
            state = self._playback()
            waiting = state.music_queue.qsize()
            queue = "Queue clear" if waiting == 0 else f"**{waiting}** in queue"
            lines = [f"{status} · {queue}", f"Requested by **{name}**"]
            modes = mode_line(
                repeat=state.repeat_enabled,
                loop=state.loop_enabled,
                shuffle=state.shuffle_mode,
            )
            if modes:
                lines.append(modes)
            started = getattr(self.entry, "started_at", None)
            if started is not None:
                lines.append(f"-# <t:{int(started.timestamp())}:R>")
            text = "\n".join(lines)

        artwork = getattr(self.entry.track, "artwork", None)
        if isinstance(artwork, str) and artwork.startswith(("http://", "https://")):
            alt = (getattr(self.entry.track, "title", None) or "Album art")[:256]
            return discord.ui.Section(
                text,
                accessory=discord.ui.Thumbnail(artwork, description=str(alt)),
            )
        return discord.ui.TextDisplay(text)

    def _button_row(self, buttons: list[discord.ui.Button]) -> discord.ui.ActionRow:
        row = discord.ui.ActionRow()
        for button in buttons:
            row.add_item(button)
        return row

    def _control(
        self,
        *,
        custom_id: str,
        emoji: str,
        label: str,
        style: discord.ButtonStyle,
        callback,
    ) -> discord.ui.Button:
        button = discord.ui.Button(custom_id=custom_id, emoji=emoji, label=label, style=style)
        button.callback = callback
        return button

    def _toggle_style(self, enabled: bool) -> discord.ButtonStyle:
        if enabled:
            return discord.ButtonStyle.primary
        return discord.ButtonStyle.secondary

    def _radio_buttons(self) -> list[discord.ui.Button]:
        return [
            self._control(custom_id="np_stop", emoji="⏹️", label="Stop", style=discord.ButtonStyle.danger, callback=self.stop_button),
            self._control(custom_id="np_pause", emoji="⏸️", label="Pause", style=discord.ButtonStyle.secondary, callback=self.pause_button),
            self._control(custom_id="np_resume", emoji="▶️", label="Resume", style=discord.ButtonStyle.success, callback=self.resume_button),
        ]

    def _transport_buttons(self) -> list[discord.ui.Button]:
        return [
            self._control(custom_id="np_skip", emoji="⏭️", label="Skip", style=discord.ButtonStyle.secondary, callback=self.skip_button),
            self._control(custom_id="np_stop", emoji="⏹️", label="Stop", style=discord.ButtonStyle.danger, callback=self.stop_button),
            self._control(custom_id="np_pause", emoji="⏸️", label="Pause", style=discord.ButtonStyle.secondary, callback=self.pause_button),
            self._control(custom_id="np_resume", emoji="▶️", label="Resume", style=discord.ButtonStyle.success, callback=self.resume_button),
        ]

    def _mode_buttons(self) -> list[discord.ui.Button]:
        return [
            self._control(
                custom_id="np_repeat",
                emoji="🔂",
                label="Repeat",
                style=self._toggle_style(self._playback().repeat_enabled),
                callback=self.repeat_button,
            ),
            self._control(
                custom_id="np_loop",
                emoji="🔁",
                label="Loop",
                style=self._toggle_style(self._playback().loop_enabled),
                callback=self.loop_button,
            ),
            self._control(
                custom_id="np_shuffle",
                emoji="🔀",
                label="Shuffle",
                style=self._toggle_style(self._playback().shuffle_mode),
                callback=self.shuffle_button,
            ),
        ]

    def _check_voice(self, interaction: discord.Interaction) -> bool:
        return self.cog._same_voice_check(interaction)

    def _is_current_np(self, interaction: discord.Interaction) -> bool:
        if interaction.guild is None or self.message is None:
            return False
        current = self.cog.current_np_message.get(interaction.guild.id)
        return current is not None and current.id == self.message.id

    async def _reject(self, interaction: discord.Interaction, message: str) -> None:
        if interaction.response.is_done():
            return
        await interaction.response.send_message(message, ephemeral=True)

    async def _guard(self, interaction: discord.Interaction) -> bool:
        if not self._check_voice(interaction):
            await self._reject(interaction, "You must be in the same voice channel to control playback.")
            return False
        if not self._is_current_np(interaction):
            await self._reject(interaction, "This player is no longer active.")
            return False
        return True

    async def _refresh_card(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or not self.message or not self._is_current_np(interaction):
            return
        player = interaction.guild.voice_client
        is_paused = bool(player.paused) if isinstance(player, wavelink.Player) else False
        view = NowPlayingView(
            self.cog,
            self.entry,
            self.message,
            is_paused=is_paused,
            session=self.session,
        )
        self.cog._release_np_view(interaction.guild.id)
        try:
            edited = await self.message.edit(
                view=view,
                attachments=self.cog.disc_files(is_playing=not is_paused),
                allowed_mentions=NO_MENTIONS,
            )
        except (discord.NotFound, discord.HTTPException):
            return
        self.cog._remember_np(interaction.guild.id, edited, self.entry, view)

    async def on_timeout(self) -> None:
        message = self.message
        guild = message.guild if message is not None else None
        if guild is None or self.cog.current_np_view.get(guild.id) is not self:
            return
        self.cog.current_np_view.pop(guild.id, None)
        player = guild.voice_client
        is_paused = isinstance(player, wavelink.Player) and bool(player.paused)
        frozen = NowPlayingView(
            self.cog,
            self.entry,
            message,
            is_paused=is_paused,
            controls=False,
            session=self.session,
        )
        try:
            await message.edit(
                view=frozen,
                attachments=self.cog.disc_files(is_playing=not is_paused),
                allowed_mentions=NO_MENTIONS,
            )
        except discord.NotFound:
            self.cog.current_np_message.pop(guild.id, None)
            self.cog.current_np_entry.pop(guild.id, None)
        except discord.HTTPException:
            pass

    async def skip_button(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        await self.cog._button_skip(interaction)

    async def stop_button(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        await self.cog._button_stop(interaction)

    async def pause_button(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        await self.cog._button_pause(interaction)
        await self._refresh_card(interaction)

    async def resume_button(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        await self.cog._button_resume(interaction)
        await self._refresh_card(interaction)

    async def repeat_button(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        await self.cog._button_repeat(interaction)
        await self._refresh_card(interaction)

    async def loop_button(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        await self.cog._button_loop(interaction)
        await self._refresh_card(interaction)

    async def shuffle_button(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        await self.cog._button_shuffle(interaction)
        await self._refresh_card(interaction)


class Music(Cog):
    """Commands for playing music in voice chat."""

    def __init__(self, bot):
        self.bot = bot
        self._verify_disc_assets()
        self._sessions: dict[int, GuildSession] = {}
        self.current_np_message = {}
        self.current_np_entry = {}
        self.current_np_view = {}
        self.voice_status = VoiceStatusManager(bot, is_playing=self._voice_channel_is_playing)
        self._voice_status_tasks: set[asyncio.Task] = set()
        self._voice_status_cleanup_task: asyncio.Task | None = None
        self.idle_timeout.start()
        self._lavalink_bootstrap_task: asyncio.Task | None = None
        self._lavalink_shutdown_done = False
        self._autocomplete_state()

    # Patched in tests so autocomplete timing does not depend on the wall clock.
    _clock = staticmethod(time.monotonic)
    _sleep = staticmethod(asyncio.sleep)

    def _autocomplete_state(self) -> None:
        if getattr(self, "_ac_cache", None) is None:
            self._ac_cache: OrderedDict[str, tuple[float, wavelink.Playable]] = OrderedDict()
            self._ac_latest: dict[tuple[int, int], int] = {}
            self._ac_seq = 0

    def _session(self, guild_id: int) -> GuildSession:
        session = self._sessions.get(guild_id)
        if session is None:
            session = GuildSession(guild_id)
            self._sessions[guild_id] = session
        return session

    @staticmethod
    def _verify_disc_assets() -> None:
        for name in (SPINNING_DISC_FILE, STATIC_DISC_FILE):
            path = ASSETS_DIR / name
            if not path.is_file():
                raise FileNotFoundError(
                    f"Missing music asset {path}. Run agent-tools/generate_disc_assets.py once."
                )

    @staticmethod
    def disc_asset_name(*, is_playing: bool) -> str:
        return SPINNING_DISC_FILE if is_playing else STATIC_DISC_FILE

    @classmethod
    def disc_attachment_url(cls, *, is_playing: bool) -> str:
        return f"attachment://{cls.disc_asset_name(is_playing=is_playing)}"

    @classmethod
    def disc_files(cls, *, is_playing: bool) -> list[discord.File]:
        name = cls.disc_asset_name(is_playing=is_playing)
        return [discord.File(ASSETS_DIR / name, filename=name)]

    async def reset_player_controls(self, guild_id: int):
        session = self._session(guild_id)
        async with session.lock:
            session.reset_modes()

    def _now_playing_titles(self) -> list[str]:
        """Song titles whose playback has not been stopped."""
        titles = []
        for session in self._sessions.values():
            radio = session.radio
            if radio is not None and not radio.stopping and radio.started:
                titles.append(radio.station.name)
                continue
            entry = session.current_entry
            if entry is None or session.halt:
                continue
            titles.append(getattr(entry.track, "title", None) or "")
        return titles

    async def refresh_music_presence(self, *, idle: bool = False) -> None:
        """Show the current song, or the idle line when nothing is playing."""
        bot = getattr(self, "bot", None)
        if bot is None:
            return
        activity_type, name = music_presence([] if idle else self._now_playing_titles())
        try:
            await bot.change_presence(
                activity=discord.Activity(type=activity_type, name=name),
            )
        except discord.HTTPException:
            log.warning("Could not update the bot status")
            return
        log.info("Bot status is now %s %s", activity_type.name, name)

    def _schedule_voice_status(self, channel, track) -> None:
        """Update a voice-channel status without blocking playback.

        The generation is taken here, before this task can yield, so a later
        track, stop, or disconnect is not overwritten by this one.
        """
        epoch = self.voice_status.begin_track(channel)
        coro = self.voice_status.set_now_playing(channel, track, epoch=epoch)
        task = asyncio.create_task(self._guard_voice_status(coro), name="voice-status")
        self._voice_status_tasks.add(task)
        task.add_done_callback(self._voice_status_tasks.discard)

    async def _guard_voice_status(self, coro) -> None:
        try:
            await coro
        except Exception:
            log.warning("Voice channel status update failed", exc_info=True)

    async def _clear_voice_status(self, channel) -> None:
        if channel is None:
            return
        voice_status = getattr(self, "voice_status", None)
        if voice_status is None:
            return
        try:
            await voice_status.clear(channel)
        except Exception:
            log.warning(
                "Could not clear the voice channel status for channel %s",
                getattr(channel, "id", "?"),
                exc_info=True,
            )

    def _voice_channel_is_playing(self, channel_id: int) -> bool:
        """True when a track is playing or paused in this voice channel."""
        for guild in list(getattr(self.bot, "guilds", ())):
            player = self._get_player(guild)
            if player is None:
                continue
            if not (getattr(player, "playing", False) or getattr(player, "paused", False)):
                continue
            if getattr(getattr(player, "channel", None), "id", None) == channel_id:
                return True
        return False

    def _lavalink_ready(self) -> bool:
        from cogs.utils.lavalink_client import lavalink_is_ready

        return lavalink_is_ready()

    def _get_player(self, guild: discord.Guild) -> wavelink.Player | None:
        vc = guild.voice_client
        if isinstance(vc, wavelink.Player):
            return vc
        return None

    @staticmethod
    def _actual_channel_id(guild: discord.Guild) -> int | None:
        me = guild.me
        if me is None or me.voice is None or me.voice.channel is None:
            return None
        return me.voice.channel.id

    def _player_is_stale(self, guild: discord.Guild, player: wavelink.Player) -> bool:
        channel = player.channel
        return voice_client_is_stale(
            claimed_connected=bool(player.connected),
            player_channel_id=getattr(channel, "id", None),
            actual_channel_id=self._actual_channel_id(guild),
        )

    def _needs_reconnect(self, guild: discord.Guild, player: wavelink.Player) -> bool:
        """Replace a client that will not produce audio.

        A handshake that Discord has already accepted (the bot is in a channel)
        is left alone even if wavelink has not flipped ``connected`` yet.
        """
        if self._player_is_stale(guild, player):
            return True
        if not player.connected and self._actual_channel_id(guild) is None:
            return True
        return False

    async def _drop_voice_client(self, guild: discord.Guild) -> None:
        """Remove a voice client Discord is no longer honoring.

        A gateway reconnect does not clear wavelink's player. channel.connect
        then raises "already connected" or, worse, !play sees the old client
        and never sends a new voice token to Lavalink.
        """
        vc = guild.voice_client
        if vc is None:
            return
        await self._clear_voice_status(getattr(vc, "channel", None))
        try:
            await vc.disconnect(force=True)
        except TypeError:
            try:
                await vc.disconnect()
            except Exception:
                log.exception("Failed to disconnect voice client in guild %s", guild.id)
        except Exception:
            log.exception("Failed to disconnect voice client in guild %s", guild.id)
        leftover = guild.voice_client
        if leftover is not None:
            try:
                leftover.cleanup()
            except Exception:
                log.exception("Failed to cleanup voice client in guild %s", guild.id)

    async def _connect_to_author(self, ctx: commands.Context) -> wavelink.Player | None:
        """Join the command author's voice channel if not already connected."""
        player = self._get_player(ctx.guild)
        if player and not self._needs_reconnect(ctx.guild, player):
            return player
        if player or ctx.guild.voice_client is not None:
            log.warning(
                "Replacing stale voice client in %s before joining",
                ctx.guild.name,
            )
            await self._drop_voice_client(ctx.guild)

        if not ctx.author.voice or not ctx.author.voice.channel:
            return None

        channel = ctx.author.voice.channel
        try:
            # self_deaf avoids receiving audio. self_mute must stay False or
            # Discord will not transmit the Lavalink audio.
            player = await channel.connect(
                cls=ScooperPlayer,
                self_deaf=True,
                self_mute=False,
            )
            log.info("Joined voice channel %s in %s", channel.name, ctx.guild.name)
            return player
        except Exception as e:
            log.error("Failed to join voice channel %s: %s", channel.name, e)
            await self._drop_voice_client(ctx.guild)
            return None

    async def _apply_volume(self, player: wavelink.Player, session: GuildSession) -> None:
        """Restore this server's volume. play() is called without a volume so it sticks."""
        if session.volume == DEFAULT_VOLUME:
            return
        try:
            await player.set_volume(session.volume)
        except Exception:
            log.exception("Failed to apply volume in guild %s", session.guild_id)

    async def _ensure_connected_for_entry(self, session: GuildSession, entry: MusicEntry) -> bool:
        """Stay in the channel the bot already joined.

        !play moves the bot into the author's channel. Starting the next queued track must not
        follow the requester into another channel and pull the listening party apart.
        """
        ctx = entry.ctx
        guild = ctx.guild
        player = self._get_player(guild)
        if player and self._needs_reconnect(guild, player):
            log.warning(
                "Voice client in %s is not actually connected; reconnecting for %r",
                guild.name,
                entry.track.title,
            )
            await self._drop_voice_client(guild)
            player = None

        if player and self._actual_channel_id(guild) is not None:
            await self._apply_volume(player, session)
            return True

        if player:
            log.warning("Player for %s has no Discord voice state; reconnecting", guild.name)
            await self._drop_voice_client(guild)

        player = await self._connect_to_author(ctx)
        if player and self._actual_channel_id(guild) is not None:
            await self._apply_volume(player, session)
            return True

        log.warning(
            "Could not join a voice channel for %r in %s",
            entry.track.title,
            getattr(guild, "name", session.guild_id),
        )
        return False

    def _voice_is_dead(self, guild: discord.Guild, player: wavelink.Player | None) -> bool:
        if guild is None or player is None:
            return True
        return self._needs_reconnect(guild, player)

    async def _wait_for_track_end(
        self,
        session: GuildSession,
        entry: MusicEntry,
        player: wavelink.Player,
    ) -> None:
        """Wait until Lavalink finishes the track, but do not wedge the queue.

        Known-length tracks are capped at their duration plus a grace period.
        A livestream with no length keeps going while audio is actually up.
        A dead voice link is abandoned after one grace period instead of
        playing out the rest of the song to nobody.
        """
        length_ms = getattr(entry.track, "length", None)
        started = time.monotonic()
        while True:
            timeout = track_wait_timeout(length_ms)
            if timeout is None:
                wait_for = TRACK_END_GRACE_SECONDS
            else:
                remaining = timeout - (time.monotonic() - started)
                if remaining <= 0:
                    wait_for = 0.1
                else:
                    wait_for = min(TRACK_END_GRACE_SECONDS, remaining)
            try:
                await asyncio.wait_for(session.next_song.wait(), timeout=wait_for)
                return
            except asyncio.TimeoutError:
                elapsed = time.monotonic() - started
                playing = bool(getattr(player, "playing", False))
                paused = bool(getattr(player, "paused", False))
                if not track_should_give_up(
                    length_ms=length_ms,
                    elapsed_seconds=elapsed,
                    playing=playing,
                    paused=paused,
                    voice_dead=self._voice_is_dead(entry.ctx.guild, player),
                ):
                    continue
                log.warning(
                    "No track-end event for %r after %.0fs; advancing the queue",
                    entry.track.title,
                    elapsed,
                )
                try:
                    await player.stop()
                except Exception:
                    log.exception("Failed to stop %r after a missing track-end event", entry.track.title)
                return

    def _playback_will_continue(self, session: GuildSession) -> bool:
        return playback_will_continue(
            stopping=session.halt,
            repeat_enabled=session.repeat_enabled,
            has_repeated_entry=session.repeated_entry is not None,
            queue_empty=session.music_queue.empty(),
        )

    def _ensure_np_state(self) -> None:
        if getattr(self, "current_np_message", None) is None:
            self.current_np_message = {}
        if getattr(self, "current_np_entry", None) is None:
            self.current_np_entry = {}
        if getattr(self, "current_np_view", None) is None:
            self.current_np_view = {}

    def _release_np_view(self, guild_id: int) -> None:
        self._ensure_np_state()
        view = self.current_np_view.pop(guild_id, None)
        if view is not None and not view.is_finished():
            view.stop()

    def _remember_np(
        self,
        guild_id: int,
        message: discord.Message,
        entry: MusicEntry,
        view: NowPlayingView,
    ) -> None:
        self._ensure_np_state()
        view.message = message
        self.current_np_message[guild_id] = message
        self.current_np_entry[guild_id] = entry
        self.current_np_view[guild_id] = view

    def _forget_np(self, guild_id: int) -> None:
        self._ensure_np_state()
        self._release_np_view(guild_id)
        self.current_np_message.pop(guild_id, None)
        self.current_np_entry.pop(guild_id, None)

    async def _newest_message_id(self, channel) -> int | None:
        try:
            async for recent in channel.history(limit=1):
                return recent.id
        except (discord.Forbidden, discord.HTTPException, AttributeError) as exc:
            log.warning("Could not read channel history while updating now playing: %s", exc)
            return None
        return None

    async def _message_is_latest(self, message: discord.Message) -> bool:
        newest_id = await self._newest_message_id(message.channel)
        return message_is_latest(candidate_id=message.id, newest_id=newest_id)

    async def invalidate_current_np(self, guild_id: int, entry: MusicEntry = None):
        """Turn the live card into a finished one, but keep it so the next track can reuse it."""
        self._ensure_np_state()
        message = self.current_np_message.get(guild_id)
        if message is None:
            return
        shown = entry or self.current_np_entry.get(guild_id)
        self._release_np_view(guild_id)
        if shown is None:
            return
        ended = NowPlayingView(self, shown, message, ended=True, session=self._sessions.get(guild_id))
        try:
            await message.edit(
                view=ended,
                attachments=self.disc_files(is_playing=False),
                allowed_mentions=NO_MENTIONS,
            )
        except discord.NotFound:
            self._forget_np(guild_id)
        except discord.HTTPException:
            log.warning("Could not mark the now playing card ended in guild %s", guild_id)

    async def present_now_playing(
        self,
        entry: MusicEntry,
        *,
        is_paused: bool = False,
        session: GuildSession | None = None,
    ) -> discord.Message | None:
        """Edit the current card when it is still the newest message. Otherwise post a new one."""
        self._ensure_np_state()
        guild_id = entry.ctx.guild.id
        if session is None:
            session = self._sessions.get(guild_id)
        entry.started_at = discord.utils.utcnow()
        view = NowPlayingView(self, entry, is_paused=is_paused, session=session)
        previous = self.current_np_message.get(guild_id)
        same_channel = False
        if previous is not None:
            previous_channel = getattr(previous, "channel", None)
            ctx_channel = getattr(entry.ctx, "channel", None)
            same_channel = (
                previous_channel is not None
                and ctx_channel is not None
                and previous_channel.id == ctx_channel.id
            )
        is_latest = False
        if same_channel and previous is not None:
            is_latest = await self._message_is_latest(previous)
        reuse = should_reuse_now_playing(same_channel=same_channel, is_latest=is_latest)

        if reuse and previous is not None:
            self._release_np_view(guild_id)
            try:
                edited = await previous.edit(
                    view=view,
                    attachments=self.disc_files(is_playing=not is_paused),
                    allowed_mentions=NO_MENTIONS,
                )
            except discord.NotFound:
                self._forget_np(guild_id)
            except discord.HTTPException:
                log.warning("Could not edit the now playing card for %r", entry.track.title)
            else:
                self._remember_np(guild_id, edited, entry, view)
                log.info("Edited now playing card for %r", entry.track.title)
                return edited

        await self.invalidate_current_np(guild_id)
        try:
            message = await entry.ctx.send(
                view=view,
                files=self.disc_files(is_playing=not is_paused),
                allowed_mentions=NO_MENTIONS,
            )
        except discord.HTTPException:
            log.exception("Could not post a now playing card for %r", entry.track.title)
            return None
        self._remember_np(guild_id, message, entry, view)
        log.info("Posted a new now playing card for %r", entry.track.title)
        return message

    async def _get_entry(self, session: GuildSession) -> MusicEntry:
        """Take the next track. The wait itself does not hold the session lock."""
        while True:
            async with session.lock:
                if session.repeat_enabled and session.repeated_entry is not None:
                    return session.repeated_entry
                if not session.music_queue.empty():
                    if session.shuffle_mode:
                        items = []
                        while True:
                            try:
                                items.append(session.music_queue.get_nowait())
                            except asyncio.QueueEmpty:
                                break
                        entry = random.choice(items)
                        items.remove(entry)
                        for queued in items:
                            session.put(queued)
                    else:
                        entry = session.music_queue.get_nowait()
                    if session.repeat_enabled and session.repeated_entry is None:
                        session.repeated_entry = entry
                    return entry
                session.queue_ready.clear()
            await session.queue_ready.wait()

    def _signal_guild(self, guild_id: int | None) -> None:
        if guild_id is None:
            return
        session = self._sessions.get(guild_id)
        if session is None:
            return
        session.next_song.set()

    @staticmethod
    def _guild_id_from_player(player) -> int | None:
        guild = getattr(player, "guild", None)
        if guild is None:
            return None
        return guild.id

    def _radio_active(self, guild_id: int | None) -> bool:
        if guild_id is None:
            return False
        session = self._sessions.get(guild_id)
        return session is not None and session.radio is not None and not session.radio.stopping

    def _queue_active(self, guild: discord.Guild | None) -> bool:
        if guild is None:
            return False
        session = self._sessions.get(guild.id)
        if session is not None and session.radio is not None and not session.radio.stopping:
            return False
        if session is not None:
            if not session.halt and session.current_entry is not None:
                return True
            if not session.music_queue.empty():
                return True
            if session.repeat_enabled and session.repeated_entry is not None:
                return True
            if not session.halt and session.running:
                return True
        player = self._get_player(guild)
        if player is not None and (getattr(player, "playing", False) or getattr(player, "paused", False)):
            if session is None or not session.halt:
                return True
        return False

    def _signal_radio(self, guild_id: int | None, track=None, *, check_track: bool = False) -> bool:
        if guild_id is None:
            return False
        session = self._sessions.get(guild_id)
        if session is None or session.radio is None:
            return False
        radio = session.radio
        if radio.stopping:
            radio.stream_ended.set()
            return True
        if check_track and track is not None and radio.track is not None:
            if not same_radio_track(track, radio.track):
                return True
        radio.stream_ended.set()
        return True

    @staticmethod
    def _is_alone_in_voice(channel) -> bool:
        if channel is None:
            return False
        voice_states = getattr(channel, "voice_states", None)
        if voice_states is not None:
            return len(voice_states) <= ONE_MEMBER
        members = getattr(channel, "members", None)
        if members is not None:
            return len(members) <= ONE_MEMBER
        return False

    def _radio_idle_expired(self, radio: RadioState, channel) -> bool:
        """Update alone_since and return True once idle_seconds have elapsed alone."""
        if not self._is_alone_in_voice(channel):
            radio.alone_since = None
            return False
        now = self._clock()
        if radio.alone_since is None:
            radio.alone_since = now
            return False
        return (now - radio.alone_since) >= radio.idle_seconds

    async def _wait_event_or_watch(self, event: asyncio.Event, seconds: float) -> bool:
        """Wait for `event` or `seconds` using `self._sleep` so tests control time."""
        if event.is_set():
            return True
        waiter = asyncio.create_task(event.wait())
        sleeper = asyncio.create_task(self._sleep(seconds))
        try:
            done, pending = await asyncio.wait(
                {waiter, sleeper},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            return waiter in done and not waiter.cancelled()
        except asyncio.CancelledError:
            waiter.cancel()
            sleeper.cancel()
            await asyncio.gather(waiter, sleeper, return_exceptions=True)
            raise

    async def _resolve_radio_track(self, url: str) -> wavelink.Playable | None:
        """Resolve a radio stream URL with Playable.search and no search source prefix."""
        try:
            result = await self._search(url)
        except Exception as exc:
            log.warning("Could not load radio stream %s: %s", url, exc)
            return None
        if isinstance(result, wavelink.Playable):
            return result
        return first_loaded_track(result)

    async def _notify_radio_idle(self, radio: RadioState) -> None:
        if radio.idle_notified:
            return
        radio.idle_notified = True
        minutes = radio.idle_seconds / 60.0
        if minutes.is_integer():
            mins = int(minutes)
            span = f"{mins} minute" if mins == 1 else f"{mins} minutes"
        else:
            span = f"{minutes:g} minutes"
        embed = discord.Embed(
            title="Radio stopped",
            description=f"Left voice after {span} with nobody listening.",
            colour=ENDED_ACCENT,
        )
        try:
            await radio.ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)
        except discord.HTTPException:
            log.warning("Could not send radio idle notice")

    async def _notify_radio_failed(self, radio: RadioState) -> None:
        embed = discord.Embed(
            title="Radio stopped",
            description=(
                f"Lost connection to **{_plain(radio.station.name)}** after "
                f"{RADIO_MAX_RETRIES} reconnect attempts."
            ),
            colour=discord.Colour.red(),
        )
        try:
            await radio.ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)
        except discord.HTTPException:
            log.warning("Could not send radio failure notice")

    async def _disconnect_radio_voice(self, guild: discord.Guild) -> None:
        player = self._get_player(guild)
        vc = player or getattr(guild, "voice_client", None)
        channel = getattr(vc, "channel", None) if vc is not None else None
        await self._clear_voice_status(channel)
        if vc is None:
            return
        queue = getattr(vc, "queue", None)
        if queue is not None and hasattr(queue, "clear"):
            try:
                queue.clear()
            except Exception:
                log.exception("Failed to clear the Lavalink queue in guild %s", guild.id)
        try:
            await vc.disconnect()
        except Exception:
            log.exception("Failed to disconnect radio player in guild %s", guild.id)

    async def _cleanup_radio(self, session: GuildSession, radio: RadioState) -> None:
        disconnect = False
        async with session.lock:
            if session.radio is radio:
                session.radio = None
                disconnect = radio.disconnect_on_exit
            radio.stopping = True
            radio.stop_event.set()
            radio.stream_ended.set()
            radio.task = None
        if disconnect:
            guild = getattr(radio.ctx, "guild", None)
            if guild is not None:
                await self._disconnect_radio_voice(guild)
                await self.invalidate_current_np(guild.id)
                await self.refresh_music_presence()

    async def _stop_radio(self, guild: discord.Guild, *, disconnect: bool = True) -> bool:
        """Stop an active radio stream in `guild`. Leaves voice when `disconnect` is True."""
        session = self._sessions.get(guild.id)
        if session is None or session.radio is None:
            return False
        async with session.lock:
            radio = session.radio
            if radio is None:
                return False
            radio.disconnect_on_exit = False
            radio.stopping = True
            radio.stop_event.set()
            radio.stream_ended.set()
            task = radio.task
            session.radio = None

        current = asyncio.current_task()
        if task is not None and task is not current and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("Radio task failed while stopping in guild %s", guild.id)

        if disconnect:
            await self._disconnect_radio_voice(guild)
        else:
            player = self._get_player(guild)
            channel = getattr(player, "channel", None) if player is not None else None
            await self._clear_voice_status(channel)
            if player is not None and (getattr(player, "playing", False) or getattr(player, "paused", False)):
                try:
                    await player.stop()
                except Exception:
                    log.exception("Failed to stop radio playback in guild %s", guild.id)

        await self.invalidate_current_np(guild.id)
        await self.refresh_music_presence()
        return True

    async def _stop_radio_idle(self, guild: discord.Guild, radio: RadioState) -> None:
        if radio.stopping:
            return
        radio.stopping = True
        await self._notify_radio_idle(radio)
        await self._stop_radio(guild, disconnect=True)

    async def _stop_queue_for_radio(self, guild: discord.Guild) -> None:
        """Clear queue mode and halt any in-flight track without dropping voice."""
        session = self._session(guild.id)
        async with session.lock:
            session.reset_modes()
            session.drain()
            session.alone_notice_sent = False
            in_flight = session.current_entry is not None
            session.halt = in_flight
            session.queue_ready.set()
            task = session.task
        session.next_song.set()

        player = self._get_player(guild)
        if player is not None:
            queue = getattr(player, "queue", None)
            if queue is not None and hasattr(queue, "clear"):
                try:
                    queue.clear()
                except Exception:
                    log.exception("Failed to clear the Lavalink queue in guild %s", guild.id)
            if getattr(player, "playing", False) or getattr(player, "paused", False):
                try:
                    await player.stop()
                except Exception:
                    log.exception("Failed to stop queued track in guild %s", guild.id)

        current = asyncio.current_task()
        if task is not None and task is not current and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
            except asyncio.TimeoutError:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            except Exception:
                log.exception("Music player task failed while switching to radio in guild %s", guild.id)

        async with session.lock:
            session.current_entry = None
            session.halt = False
            session.running = False
        await self.invalidate_current_np(guild.id)
        await self.refresh_music_presence()

    async def _confirm_mode_switch(self, ctx, prompt: str) -> bool:
        """Ask the invoker to confirm stopping the other playback mode."""
        invoker_id = getattr(getattr(ctx, "author", None), "id", None)
        view = ModeConflictView(invoker_id, timeout=CONFIRM_TIMEOUT_SECONDS)
        message = await ctx.send(prompt, view=view, allowed_mentions=NO_MENTIONS)
        view.message = message
        return await view.wait_for_choice()

    async def _ensure_voice_after_mode_switch(self, ctx) -> bool:
        """Finish voice join/move after stopping radio for !play or /play."""
        author = getattr(ctx, "author", None)
        if author is None or not hasattr(author, "voice"):
            return True
        try:
            await self._join_author_voice(ctx)
        except commands.CommandError:
            return False
        return True

    async def _radio_retry_or_give_up(
        self,
        session: GuildSession,
        radio: RadioState,
        *,
        reason: str,
    ) -> bool:
        """Back off and retry up to RADIO_MAX_RETRIES times, or post a notice and stop."""
        if radio.stopping or session.radio is not radio:
            return False
        if radio.retries >= RADIO_MAX_RETRIES:
            log.warning(
                "Radio %r in guild %s hit max retries (%s); stopping",
                radio.station.name,
                session.guild_id,
                RADIO_MAX_RETRIES,
            )
            await self._notify_radio_failed(radio)
            return False
        radio.retries += 1
        delay = radio_backoff(radio.retries)
        log.warning(
            "Radio %r in guild %s (%s); reconnecting in %.1fs (attempt %s/%s)",
            radio.station.name,
            session.guild_id,
            reason,
            delay,
            radio.retries,
            RADIO_MAX_RETRIES,
        )
        stopped = await self._wait_event_or_watch(radio.stop_event, delay)
        if stopped or radio.stopping or session.radio is not radio:
            return False
        return True

    async def _wait_radio_stream(
        self,
        session: GuildSession,
        radio: RadioState,
        started_at: float,
    ) -> bool:
        """Wait while the radio stream plays.

        Returns True when radio should stop (stopping, voice dead, or idle expired),
        or False when the stream ended/errored and should attempt to reconnect.
        """
        guild = radio.ctx.guild
        while not radio.stopping and session.radio is radio:
            if radio.retries > 0 and (self._clock() - started_at) >= RADIO_HEALTHY_SECONDS:
                radio.retries = 0

            player = self._get_player(guild)
            if player is None or self._voice_is_dead(guild, player):
                return True

            channel = getattr(player, "channel", None)
            if self._radio_idle_expired(radio, channel):
                await self._notify_radio_idle(radio)
                return True

            if radio.stream_ended.is_set():
                return False

            ended = await self._wait_event_or_watch(radio.stream_ended, RADIO_WATCH_SECONDS)
            if radio.stopping or session.radio is not radio:
                return True
            if ended:
                return False

            player = self._get_player(guild)
            if player is None or self._voice_is_dead(guild, player):
                return True
            playing = bool(getattr(player, "playing", False))
            paused = bool(getattr(player, "paused", False))
            if not playing and not paused:
                return False
        return True

    async def _run_radio(
        self,
        session: GuildSession,
        radio: RadioState,
        *,
        already_playing: bool = False,
        started_at: float | None = None,
    ) -> None:
        """Keep one live radio stream playing, reconnecting on drop or stopping when idle."""
        guild = radio.ctx.guild
        first_wait = already_playing
        current_started_at = started_at if started_at is not None else self._clock()
        try:
            while not radio.stopping and session.radio is radio:
                if not first_wait:
                    player = self._get_player(guild)
                    if player is None or self._voice_is_dead(guild, player):
                        log.warning("Voice connection lost during radio in guild %s", session.guild_id)
                        break

                    channel = getattr(player, "channel", None)
                    if self._radio_idle_expired(radio, channel):
                        await self._notify_radio_idle(radio)
                        break

                    track = await self._resolve_radio_track(radio.station.url)
                    if radio.stopping or session.radio is not radio:
                        break
                    if track is None:
                        if not await self._radio_retry_or_give_up(
                            session, radio, reason="Could not load stream"
                        ):
                            break
                        continue

                    radio.track = track
                    radio.stream_ended.clear()
                    try:
                        await self._apply_volume(player, session)
                        await player.play(track)
                    except Exception as exc:
                        log.warning(
                            "Radio play failed for %r in guild %s: %s",
                            radio.station.name,
                            session.guild_id,
                            exc,
                        )
                        radio.track = None
                        if radio.stopping or session.radio is not radio:
                            break
                        if not await self._radio_retry_or_give_up(
                            session, radio, reason="Stream playback failed"
                        ):
                            break
                        continue

                    current_started_at = self._clock()
                    radio.started = True
                    if not radio.card_shown:
                        entry = MusicEntry(track, radio.ctx, radio_station=radio.station)
                        await self.present_now_playing(entry, session=session)
                        radio.card_shown = True
                    await self.refresh_music_presence()
                    channel = getattr(player, "channel", None)
                    if (
                        channel is not None
                        and getattr(self, "voice_status", None) is not None
                        and not radio.stopping
                    ):
                        self._schedule_voice_status(channel, _RadioStatusTrack(radio.station.name))
                else:
                    first_wait = False

                stop_now = await self._wait_radio_stream(session, radio, current_started_at)
                if stop_now or radio.stopping or session.radio is not radio:
                    break

                uptime = self._clock() - current_started_at
                if uptime >= RADIO_HEALTHY_SECONDS:
                    radio.retries = 0

                if not await self._radio_retry_or_give_up(
                    session, radio, reason="Stream disconnected"
                ):
                    break
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Radio loop for guild %s stopped on an unexpected error", session.guild_id)
        finally:
            await self._cleanup_radio(session, radio)

    async def _start_radio(
        self,
        ctx,
        station: RadioStation,
        *,
        entry_ctx=None,
    ) -> bool:
        """Start a nonstop radio stream in `ctx.guild` without touching the music queue."""
        guild = ctx.guild
        session = self._session(guild.id)
        player = self._get_player(guild)
        if player is None:
            embed = discord.Embed(
                title="Error",
                description="Could not connect to your voice channel.",
                colour=discord.Colour.red(),
            )
            await ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)
            return False

        track = await self._resolve_radio_track(station.url)
        if track is None:
            embed = discord.Embed(
                title="Error",
                description=f"Couldn't load **{_plain(station.name)}**. Try again in a moment.",
                colour=discord.Colour.red(),
            )
            await ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)
            if not self._queue_active(guild) and not self._radio_active(guild.id):
                await self._disconnect_radio_voice(guild)
            return False

        idle_seconds = radio_idle_seconds_for(_guild_config(guild.id))
        owner = entry_ctx if entry_ctx is not None else ChannelContext(ctx)
        radio = RadioState(station, owner, idle_seconds=idle_seconds)
        radio.track = track
        radio.stream_ended.clear()

        try:
            await self._apply_volume(player, session)
            await player.play(track)
        except Exception as exc:
            log.warning("Could not start radio %r in guild %s: %s", station.name, guild.id, exc)
            embed = discord.Embed(
                title="Error",
                description=f"Couldn't play **{_plain(station.name)}** right now.",
                colour=discord.Colour.red(),
            )
            await ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)
            if not self._queue_active(guild) and not self._radio_active(guild.id):
                await self._disconnect_radio_voice(guild)
            return False

        started_at = self._clock()
        radio.started = True
        async with session.lock:
            session.radio = radio

        entry = MusicEntry(track, owner, radio_station=station)
        await self.present_now_playing(entry, session=session)
        radio.card_shown = True
        await self.refresh_music_presence()
        channel = getattr(player, "channel", None)
        if channel is not None and getattr(self, "voice_status", None) is not None and not radio.stopping:
            self._schedule_voice_status(channel, _RadioStatusTrack(station.name))

        radio.task = asyncio.create_task(
            self._run_radio(session, radio, already_playing=True, started_at=started_at),
            name=f"pooperscooper-radio-{session.guild_id}",
        )
        return True

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        guild = getattr(member, "guild", None)
        if guild is None:
            return
        session = self._sessions.get(guild.id)
        if session is None or session.radio is None or session.radio.stopping:
            return
        player = self._get_player(guild)
        channel = getattr(player, "channel", None) if player is not None else None
        if channel is None:
            return
        if getattr(before, "channel", None) != channel and getattr(after, "channel", None) != channel:
            return
        if self._is_alone_in_voice(channel):
            if session.radio.alone_since is None:
                session.radio.alone_since = self._clock()
        else:
            session.radio.alone_since = None

    @commands.Cog.listener()
    async def on_wavelink_track_end(self, payload: wavelink.TrackEndEventPayload):
        if not end_event_applies(payload.reason):
            return
        guild_id = self._guild_id_from_player(payload.player)
        if self._signal_radio(guild_id, getattr(payload, "track", None), check_track=True):
            return
        self._signal_guild(guild_id)

    @commands.Cog.listener()
    async def on_wavelink_track_exception(self, payload: wavelink.TrackExceptionEventPayload):
        log.error("Track exception: %s", payload.exception)
        guild_id = self._guild_id_from_player(payload.player)
        if self._signal_radio(guild_id, getattr(payload, "track", None), check_track=True):
            return
        self._signal_guild(guild_id)

    @commands.Cog.listener()
    async def on_wavelink_track_stuck(self, payload: wavelink.TrackStuckEventPayload):
        log.warning(
            "Track stuck after %sms: %s",
            payload.threshold,
            getattr(payload.track, "title", payload.track),
        )
        guild_id = self._guild_id_from_player(payload.player)
        if self._signal_radio(guild_id, getattr(payload, "track", None), check_track=True):
            return
        self._signal_guild(guild_id)

    @commands.Cog.listener()
    async def on_wavelink_websocket_closed(self, payload: wavelink.WebsocketClosedEventPayload):
        code = getattr(payload.code, "value", payload.code)
        log.warning(
            "Voice websocket closed (code=%s, by_remote=%s, reason=%s)",
            code,
            payload.by_remote,
            payload.reason,
        )
        # 4014 is Discord asking for a new voice session (a move or a brief
        # reconnect). Wavelink already waits for that. Other codes mean the
        # link is gone, so don't play the rest of the track into it.
        if code == 4014:
            return
        guild_id = self._guild_id_from_player(payload.player)
        if self._signal_radio(guild_id):
            return
        self._signal_guild(guild_id)

    def _ensure_player_task(self, session: GuildSession) -> None:
        """Start this server's player. Caller holds session.lock."""
        task = session.task
        if task is not None and not task.done():
            return
        session.running = True
        session.task = asyncio.create_task(
            self._run_guild_player(session),
            name=f"pooperscooper-music-{session.guild_id}",
        )

    async def _finish_player_task(self, session: GuildSession) -> None:
        """Clear a finished player, and start another if work arrived while it was exiting."""
        current = asyncio.current_task()
        async with session.lock:
            if session.task is not current:
                return
            session.running = False
            session.halt = False
            session.current_entry = None
            session.task = None
            pending = not session.music_queue.empty() or (
                session.repeat_enabled and session.repeated_entry is not None
            )
            cancelling = current is not None and current.cancelling()
            if pending and not cancelling:
                self._ensure_player_task(session)
            elif not cancelling:
                log.info("Music queue empty in guild %s", session.guild_id)
            went_idle = not pending and not cancelling
        if went_idle:
            await self.refresh_music_presence()

    async def _run_guild_player(self, session: GuildSession) -> None:
        """Play this server's queue until it is idle or the cog is unloaded."""
        try:
            while True:
                async with session.lock:
                    repeating = session.repeat_enabled and session.repeated_entry is not None
                    if session.music_queue.empty() and not repeating:
                        return

                entry = await self._get_entry(session)
                async with session.lock:
                    if session.halt:
                        session.halt = False
                        session.current_entry = None
                        abandoned = True
                    else:
                        session.current_entry = entry
                        abandoned = False
                if abandoned:
                    await self.invalidate_current_np(session.guild_id, entry)
                    continue

                if not await self._ensure_connected_for_entry(session, entry):
                    await self._give_up_session(session, entry, "I couldn't join a voice channel, so I cleared the queue.")
                    continue

                if await self._alone_in_channel(session, entry):
                    await self.invalidate_current_np(session.guild_id, entry)
                    continue

                player = self._get_player(entry.ctx.guild)
                if not player:
                    log.error("No Wavelink player for guild %s", session.guild_id)
                    await self._give_up_session(session, entry, "Playback stopped because the voice connection dropped.")
                    continue

                async with session.lock:
                    if session.halt:
                        session.halt = False
                        session.current_entry = None
                        stopped = True
                    else:
                        stopped = False
                if stopped:
                    await self.invalidate_current_np(session.guild_id, entry)
                    continue

                requeued = False
                try:
                    async with session.lock:
                        if session.halt:
                            session.halt = False
                            session.current_entry = None
                            stopped = True
                        else:
                            stopped = False
                            if session.loop_enabled and not session.repeat_enabled:
                                session.put(entry)
                                requeued = True
                    if stopped:
                        await self.invalidate_current_np(session.guild_id, entry)
                        continue
                    await self.present_now_playing(entry, session=session)
                    # Drop a stale end, then read halt. Stop sets next_song and
                    # halt together, so a stop during the card edit is still
                    # visible on the lock below.
                    session.next_song.clear()
                    async with session.lock:
                        if session.halt:
                            session.halt = False
                            session.current_entry = None
                            stopped = True
                        else:
                            stopped = False
                    if stopped:
                        if requeued:
                            async with session.lock:
                                _discard_queued(session, entry)
                        await self.invalidate_current_np(session.guild_id, entry)
                        continue
                    await self._apply_volume(player, session)
                    # Omit volume. Passing it resets a !volume the listener just set.
                    await player.play(entry.track)
                    async with session.lock:
                        # A late end from the track we just replaced can land
                        # during play(). Drop it when this track is actually up.
                        # Halt stays latched so stop still wakes the wait.
                        if not session.halt and stale_end_during_startup(
                            event_is_set=session.next_song.is_set(),
                            started_track_is_playing=started_track_is_playing(player, entry.track),
                        ):
                            session.next_song.clear()
                        if session.repeat_enabled:
                            session.repeated_entry = entry
                            if requeued:
                                _discard_queued(session, entry)
                    await self.refresh_music_presence()
                    async with session.lock:
                        # halt is set before the status is cleared. This read
                        # and the schedule below do not await, so stop cannot
                        # land between them.
                        publish_status = not session.halt
                    channel = getattr(player, "channel", None)
                    if publish_status and channel is not None:
                        self._schedule_voice_status(channel, entry.track)
                except Exception as e:
                    async with session.lock:
                        stopped = session.halt
                        if stopped:
                            session.halt = False
                        session.repeated_entry = None
                        session.current_entry = None
                        if requeued:
                            _discard_queued(session, entry)
                    if stopped:
                        await self.invalidate_current_np(session.guild_id, entry)
                        await self.refresh_music_presence()
                        continue
                    log.error("Unexpected error while playing %s: %s", entry.track.uri, e)
                    await self.error_playing_embed(entry)
                    if not self._playback_will_continue(session):
                        await self.invalidate_current_np(session.guild_id, entry)
                        await self.refresh_music_presence()
                    continue

                await self._wait_for_track_end(session, entry, player)
                async with session.lock:
                    stopped = session.halt
                    if stopped:
                        session.halt = False
                    session.current_entry = None
                if stopped or not self._playback_will_continue(session):
                    await self.invalidate_current_np(session.guild_id, entry)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Music player for guild %s stopped on an unexpected error", session.guild_id)
        finally:
            await self._finish_player_task(session)

    async def _give_up_session(self, session: GuildSession, entry: MusicEntry, notice: str) -> None:
        """Drop this server's queue once. A failed join must not spin the playlist."""
        async with session.lock:
            session.reset_modes()
            session.drain()
            session.halt = False
            session.current_entry = None
            session.alone_notice_sent = False
            session.queue_ready.set()
        session.next_song.set()
        await self.invalidate_current_np(session.guild_id, entry)
        await self.refresh_music_presence()
        try:
            await entry.ctx.send(notice)
        except discord.HTTPException:
            log.warning("Could not send playback notice in guild %s", session.guild_id)

    async def _alone_in_channel(self, session: GuildSession, entry: MusicEntry) -> bool:
        if session.radio is not None and not session.radio.stopping:
            return False
        ctx = entry.ctx
        voice_client = ctx.voice_client
        if voice_client is None or voice_client.channel is None:
            return False
        members = len(voice_client.channel.voice_states)
        if members > ONE_MEMBER:
            session.alone_notice_sent = False
            return False
        async with session.lock:
            session.reset_modes()
            session.drain()
            session.halt = False
            session.current_entry = None
            already_sent = session.alone_notice_sent
            session.alone_notice_sent = True
            session.queue_ready.set()
        if not already_sent:
            embed = discord.Embed(
                title='Disconnecting to save my owner some bandwidth',
                description='{} other(s) detected as connected to this channel'.format(members - 1),
                colour=discord.Colour.blue(),
            )
            try:
                await ctx.send(embed=embed)
            except discord.HTTPException:
                log.warning("Could not send the alone notice in guild %s", session.guild_id)
        await self._clear_voice_status(voice_client.channel)
        try:
            await voice_client.disconnect()
        except Exception:
            log.exception("Failed to disconnect while alone in guild %s", session.guild_id)
        await self.refresh_music_presence()
        return True

    async def _stop_session(self, guild: discord.Guild) -> None:
        """Stop one server: clear its queue/radio and modes, and leave voice if audio is up."""
        session = self._session(guild.id)
        if session.radio is not None:
            async with session.lock:
                session.reset_modes()
                session.drain()
                session.alone_notice_sent = False
            await self._stop_radio(guild, disconnect=True)
            return
        async with session.lock:
            session.reset_modes()
            session.drain()
            session.alone_notice_sent = False
            in_flight = session.current_entry is not None
            session.halt = in_flight
            session.queue_ready.set()
        session.next_song.set()
        player = self._get_player(guild)
        channel = getattr(player, "channel", None) if player is not None else None
        if channel is None:
            voice_client = getattr(guild, "voice_client", None)
            channel = getattr(voice_client, "channel", None)
        await self._clear_voice_status(channel)
        if player is not None and (in_flight or player.playing or player.paused):
            try:
                player.queue.clear()
            except Exception:
                log.exception("Failed to clear the Lavalink queue in guild %s", guild.id)
            try:
                await player.disconnect()
            except Exception:
                log.exception("Failed to disconnect player in guild %s", guild.id)
        await self.invalidate_current_np(guild.id)
        await self.refresh_music_presence()

    async def _abandon_voice(self, guild: discord.Guild) -> None:
        """The channel is empty or Discord dropped the session. Stop this server only."""
        session = self._sessions.get(guild.id)
        if session is not None and session.radio is not None:
            await self._stop_radio(guild, disconnect=False)
        if session is not None:
            async with session.lock:
                session.reset_modes()
                session.drain()
                session.alone_notice_sent = False
                session.halt = session.current_entry is not None
                session.queue_ready.set()
            session.next_song.set()
        await self._drop_voice_client(guild)
        await self.invalidate_current_np(guild.id)
        await self.refresh_music_presence()

    async def _refresh_live_card(self, guild: discord.Guild) -> None:
        message = self.current_np_message.get(guild.id)
        entry = self.current_np_entry.get(guild.id)
        if message is None or entry is None:
            return
        player = self._get_player(guild)
        is_paused = bool(player.paused) if player else False
        view = NowPlayingView(
            self,
            entry,
            message,
            is_paused=is_paused,
            session=self._sessions.get(guild.id),
        )
        self._release_np_view(guild.id)
        try:
            edited = await message.edit(
                view=view,
                attachments=self.disc_files(is_playing=not is_paused),
                allowed_mentions=NO_MENTIONS,
            )
        except (discord.NotFound, discord.HTTPException):
            return
        self._remember_np(guild.id, edited, entry, view)

    async def _set_repeat(self, guild_id: int, enabled: bool | None = None) -> bool:
        session = self._session(guild_id)
        async with session.lock:
            if enabled is None:
                enabled = not session.repeat_enabled
            current = session.current_entry or self.current_np_entry.get(guild_id)
            session.repeated_entry = repeat_target(
                enabled=enabled,
                repeated_entry=session.repeated_entry if enabled else None,
                current_entry=current,
            )
            session.repeat_enabled = enabled
            return enabled

    async def _enqueue(self, ctx: commands.Context, tracks: list, *, entry_ctx=None) -> tuple[int, int]:
        session = self._session(ctx.guild.id)
        owner = ctx if entry_ctx is None else entry_ctx
        async with session.lock:
            room = take_for_queue(session.music_queue.qsize(), len(tracks))
            for track in tracks[:room]:
                session.put(MusicEntry(track, owner))
            if room:
                session.alone_notice_sent = False
                self._ensure_player_task(session)
        return room, len(tracks) - room

    @tasks.loop(seconds=30)
    async def idle_timeout(self):
        for voice_client in list(self.bot.voice_clients):
            channel = getattr(voice_client, "channel", None)
            guild = getattr(voice_client, "guild", None)
            if channel is None or guild is None:
                continue
            stale = isinstance(voice_client, wavelink.Player) and self._player_is_stale(guild, voice_client)
            if stale:
                log.warning(
                    "Dropping stale voice client in %s (Discord no longer has the bot in %s)",
                    guild.name,
                    getattr(channel, "name", channel.id),
                )
                await self._abandon_voice(guild)
                continue
            session = self._sessions.get(guild.id)
            radio = session.radio if session is not None else None
            if radio is not None and not radio.stopping:
                if self._radio_idle_expired(radio, channel):
                    await self._stop_radio_idle(guild, radio)
                continue
            if len(channel.voice_states) <= ONE_MEMBER:
                await self._abandon_voice(guild)

    @idle_timeout.before_loop
    async def before_timeout(self):
        await self.bot.wait_until_ready()

    async def error_playing_embed(self, entry: MusicEntry):
        embed = discord.Embed(
            title='Error While Playing:',
            description=entry.track.uri or str(entry.track),
            colour=discord.Colour.blue(),
        )
        await entry.ctx.send(embed=embed)

    def _same_voice_check(self, interaction):
        from cogs.utils.server_config import get_guild_config

        config = get_guild_config(interaction.guild.id)
        if config and config.music_dj_role_id:
            if any(role.id == config.music_dj_role_id for role in interaction.user.roles):
                return True

        voice_client = interaction.guild.voice_client
        if not voice_client or not voice_client.channel:
            return False
        if not interaction.user.voice or not interaction.user.voice.channel:
            return False
        return interaction.user.voice.channel == voice_client.channel

    async def _skip_playing(self, guild: discord.Guild) -> None:
        """Stop the current audio and wake the queue.

        The queue also listens for the stopped event. Setting the signal here
        means a skip does not sit silent until that song's original time runs out.
        """
        player = self._get_player(guild)
        if player and (player.playing or player.paused):
            await player.skip(force=True)
        self._signal_guild(guild.id)

    async def _button_skip(self, interaction):
        if self._radio_active(interaction.guild.id):
            await interaction.response.send_message(
                "Skip isn't available while radio is on.",
                ephemeral=True,
            )
            return
        session = self._session(interaction.guild.id)
        if session.repeat_enabled:
            await interaction.response.send_message("Can't skip while Repeat is enabled!", ephemeral=True)
            return
        await interaction.response.defer()
        await self._skip_playing(interaction.guild)

    async def _button_stop(self, interaction):
        await interaction.response.defer()
        await self._stop_session(interaction.guild)

    async def _button_pause(self, interaction):
        player = self._get_player(interaction.guild)
        if player and player.playing:
            await player.pause(True)
            await interaction.response.defer()
        else:
            await interaction.response.send_message("Nothing is playing.", ephemeral=True)

    async def _button_resume(self, interaction):
        player = self._get_player(interaction.guild)
        if player and player.paused:
            await player.pause(False)
            await interaction.response.defer()
        else:
            await interaction.response.send_message("Player is not paused.", ephemeral=True)

    async def _button_repeat(self, interaction):
        if self._radio_active(interaction.guild.id):
            await interaction.response.send_message(
                "Repeat isn't available while radio is on.",
                ephemeral=True,
            )
            return
        await self._set_repeat(interaction.guild.id)
        await interaction.response.defer()

    async def _button_loop(self, interaction):
        if self._radio_active(interaction.guild.id):
            await interaction.response.send_message(
                "Loop isn't available while radio is on.",
                ephemeral=True,
            )
            return
        session = self._session(interaction.guild.id)
        async with session.lock:
            session.loop_enabled = not session.loop_enabled
        await interaction.response.defer()

    async def _button_shuffle(self, interaction):
        if self._radio_active(interaction.guild.id):
            await interaction.response.send_message(
                "Shuffle isn't available while radio is on.",
                ephemeral=True,
            )
            return
        session = self._session(interaction.guild.id)
        async with session.lock:
            if session.repeat_enabled:
                blocked = True
            else:
                session.shuffle_mode = not session.shuffle_mode
                blocked = False
        if blocked:
            await interaction.response.send_message(
                "Can't use shuffle mode while repeat is enabled!",
                ephemeral=True,
            )
            return
        await interaction.response.defer()

    @commands.group(invoke_without_command=True)
    async def play(self, ctx, *, url):
        """Plays a URL or search query (YouTube, Spotify, SoundCloud, etc.)."""
        await self._play(ctx, url)

    @play.command(name="shuffle")
    async def play_shuffle(self, ctx, *, url):
        """Plays and shuffles a playlist or album before queuing."""
        await self._play(ctx, url, shuffle=True, expand_collection=True)

    @play.command(name="playlist")
    async def play_playlist(self, ctx, *, url):
        """Plays a playlist or album from YouTube or Spotify."""
        await self._play(ctx, url, expand_collection=True)

    @app_commands.command(
        name="play",
        description="Play a URL or search query (YouTube, Spotify, SoundCloud, etc.).",
    )
    @app_commands.describe(
        query="A link, or words to search for. Pick a suggestion to queue that exact track.",
    )
    @app_commands.guild_only()
    async def play_slash(self, interaction: discord.Interaction, query: str):
        """Slash twin of !play. Same voice join, same queue, same notices."""
        ctx = await commands.Context.from_interaction(interaction)
        if not interaction.response.is_done():
            # Joining voice and searching can take longer than the 3 second reply window.
            await interaction.response.defer(thinking=True)
        try:
            await self._join_author_voice(ctx)
        except commands.CommandError:
            return

        entry_ctx = ChannelContext(ctx)
        is_pick, picked = self._autocomplete_pick(query)
        if is_pick and picked is None:
            await ctx.send(
                embed=discord.Embed(
                    title="Error",
                    description="That suggestion expired. Run /play again, or type the song name.",
                    colour=discord.Colour.red(),
                )
            )
            return
        if picked is not None:
            shown = linked_track_title(picked.title, picked.uri)
            await self._play(ctx, shown, entry_ctx=entry_ctx, picked=picked)
            return
        await self._play(ctx, query, entry_ctx=entry_ctx)

    @play_slash.autocomplete("query")
    async def play_slash_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return await self._play_query_autocomplete(interaction, current)

    radio_group = app_commands.Group(
        name="radio",
        description="Play a nonstop live radio stream in voice chat.",
        guild_only=True,
    )

    @radio_group.command(
        name="start",
        description="Start a nonstop radio station in your voice channel.",
    )
    @app_commands.describe(station="Choose a radio station to play.")
    async def radio_start(self, interaction: discord.Interaction, station: str) -> None:
        """Start a configured radio station as a nonstop live stream with no queue."""
        ctx = await commands.Context.from_interaction(interaction)
        if not interaction.response.is_done():
            await interaction.response.defer(thinking=True)

        stations = radio_stations_for(_guild_config(ctx.guild.id))
        chosen = find_radio_station(stations, station)
        if chosen is None:
            await ctx.send(
                embed=discord.Embed(
                    title="Unknown radio station",
                    description="Pick a station from the `/radio start` list.",
                    colour=discord.Colour.red(),
                ),
                allowed_mentions=NO_MENTIONS,
            )
            return

        if self._queue_active(ctx.guild):
            if not self._lavalink_ready():
                await ctx.send("Lavalink is not connected. Bot owner: `!lavalink start`")
                return
            if hasattr(ctx.author, "voice") and (not ctx.author.voice or not ctx.author.voice.channel):
                await ctx.send("You are not connected to a voice channel.")
                return
            confirmed = await self._confirm_mode_switch(
                ctx,
                "A queue is playing. Clear it and start radio?",
            )
            if not confirmed:
                return
            await self._stop_queue_for_radio(ctx.guild)
        elif self._radio_active(ctx.guild.id):
            if not self._lavalink_ready():
                await ctx.send("Lavalink is not connected. Bot owner: `!lavalink start`")
                return
            if hasattr(ctx.author, "voice") and (not ctx.author.voice or not ctx.author.voice.channel):
                await ctx.send("You are not connected to a voice channel.")
                return
            await self._stop_radio(ctx.guild, disconnect=False)

        try:
            await self._join_author_voice(ctx)
        except commands.CommandError:
            return

        entry_ctx = ChannelContext(ctx)
        started = await self._start_radio(ctx, chosen, entry_ctx=entry_ctx)
        if not started:
            return
        embed = discord.Embed(
            title="Radio started",
            description=f"Now streaming **{_plain(chosen.name)}**.",
            colour=PLAYING_ACCENT,
        )
        await ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)

    @radio_start.autocomplete("station")
    async def radio_start_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        guild_id = getattr(interaction, "guild_id", None)
        config = _guild_config(guild_id) if guild_id is not None else None
        stations = radio_stations_for(config)
        return radio_station_choices(stations, current)

    @radio_group.command(
        name="stop",
        description="Stop the radio and leave voice chat.",
    )
    async def radio_stop(self, interaction: discord.Interaction) -> None:
        """Stop an active radio stream and disconnect from voice."""
        guild = getattr(interaction, "guild", None)
        guild_id = guild.id if guild is not None else getattr(interaction, "guild_id", None)
        if guild_id is None or not self._radio_active(guild_id):
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "Radio is not on.",
                    ephemeral=True,
                    allowed_mentions=NO_MENTIONS,
                )
            return
        if guild is None and getattr(self, "bot", None) is not None:
            guild = self.bot.get_guild(guild_id)
        station = self._session(guild_id).radio.station
        if not interaction.response.is_done():
            await interaction.response.defer()
        if guild is not None:
            await self._stop_radio(guild, disconnect=True)
        embed = discord.Embed(
            title="Radio stopped",
            description=f"Stopped **{_plain(station.name)}**.",
            colour=ENDED_ACCENT,
        )
        await interaction.followup.send(embed=embed, allowed_mentions=NO_MENTIONS)

    async def _fetch_current_lyrics(
        self,
        player: wavelink.Player,
        guild_id: int,
    ) -> LyricsResult | None:
        node = getattr(player, "node", None)
        if node is None:
            try:
                node = wavelink.Pool.get_node()
            except Exception:
                node = None
        session_id = getattr(node, "session_id", None) if node is not None else None
        send = getattr(node, "send", None) if node is not None else None
        if not session_id or not callable(send):
            log.warning("Cannot fetch lyrics in guild %s: no connected Lavalink session", guild_id)
            return None

        path = lyrics_rest_path(str(session_id), guild_id)
        try:
            payload = await send(
                method="GET",
                path=path,
                params={"skipTrackSource": "true"},
            )
        except (wavelink.LavalinkException, wavelink.NodeException) as exc:
            log.info("LavaLyrics request failed for guild %s: %s", guild_id, exc)
            return None
        except Exception as exc:
            log.warning("Unexpected error fetching lyrics for guild %s: %s", guild_id, exc)
            return None

        return parse_lyrics_payload(payload)

    @app_commands.command(
        name="lyrics",
        description="Show lyrics for the currently playing track.",
    )
    @app_commands.guild_only()
    async def lyrics(self, interaction: discord.Interaction) -> None:
        """Fetch and display lyrics for the guild's currently playing track."""
        guild = getattr(interaction, "guild", None)
        guild_id = guild.id if guild is not None else getattr(interaction, "guild_id", None)
        if guild is None and guild_id is not None and getattr(self, "bot", None) is not None:
            guild = self.bot.get_guild(guild_id)
        if guild is None or guild_id is None:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "Nothing is playing right now.",
                    ephemeral=True,
                    allowed_mentions=NO_MENTIONS,
                )
            return

        if self._radio_active(guild_id):
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    LYRICS_NOT_FOUND_MESSAGE,
                    ephemeral=True,
                    allowed_mentions=NO_MENTIONS,
                )
            return

        player = self._get_player(guild)
        track = getattr(player, "current", None) if player is not None else None
        if player is None or track is None:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "Nothing is playing right now.",
                    ephemeral=True,
                    allowed_mentions=NO_MENTIONS,
                )
            return

        if not interaction.response.is_done():
            await interaction.response.defer(thinking=True)

        result = await self._fetch_current_lyrics(player, guild_id)
        pages = paginate_lyrics(result.text) if result is not None else []
        if not pages:
            await interaction.followup.send(
                LYRICS_NOT_FOUND_MESSAGE,
                allowed_mentions=NO_MENTIONS,
            )
            return

        title = lyrics_embed_title(
            getattr(track, "title", None),
            getattr(track, "author", None),
        )
        if len(pages) == 1:
            embed = build_lyrics_embed(
                title=title,
                page_text=pages[0],
                page_index=0,
                total_pages=1,
                source=result.source,
            )
            await interaction.followup.send(embed=embed, allowed_mentions=NO_MENTIONS)
            return

        invoker_id = getattr(getattr(interaction, "user", None), "id", None)
        view = LyricsPaginationView(
            pages,
            title=title,
            invoker_id=invoker_id,
            source=result.source,
        )
        message = await interaction.followup.send(
            embed=view.build_embed(),
            view=view,
            allowed_mentions=NO_MENTIONS,
            wait=True,
        )
        view.message = message

    def _prune_autocomplete_cache(self) -> None:
        self._autocomplete_state()
        now = self._clock()
        for key in [k for k, (expires, _track) in self._ac_cache.items() if expires <= now]:
            del self._ac_cache[key]
        while len(self._ac_cache) > AUTOCOMPLETE_CACHE_MAX:
            self._ac_cache.popitem(last=False)

    def _cache_autocomplete_track(self, track: wavelink.Playable) -> str:
        """Remember a suggestion under a short key. Choice values cannot hold a full URL."""
        self._autocomplete_state()
        key = AUTOCOMPLETE_PICK_PREFIX + secrets.token_hex(8)
        self._ac_cache[key] = (self._clock() + AUTOCOMPLETE_CACHE_TTL_SECONDS, track)
        self._prune_autocomplete_cache()
        return key

    def _autocomplete_pick(self, value: str) -> tuple[bool, wavelink.Playable | None]:
        """(looks like a suggestion key, cached track or None when expired/unknown)."""
        value = (value or "").strip()
        if _AUTOCOMPLETE_PICK_KEY.fullmatch(value) is None:
            return False, None
        self._prune_autocomplete_cache()
        cached = self._ac_cache.get(value)
        return True, (cached[1] if cached else None)

    async def _autocomplete_search(self, query: str) -> list[wavelink.Playable]:
        result = None
        for source in PLAY_SEARCH_SOURCES:
            result = await self._search(query, source=source)
            if result:
                break
        if not result:
            return []
        tracks = list(result.tracks) if isinstance(result, wavelink.Playlist) else list(result)
        return tracks[:AUTOCOMPLETE_MAX_CHOICES]

    async def _play_query_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        started = self._clock()
        query = (current or "").strip()
        if (
            len(query) < AUTOCOMPLETE_MIN_CHARS
            or self._is_url(query)
            or _AUTOCOMPLETE_PICK_KEY.fullmatch(query)
        ):
            # Links play as typed; a picked key is already resolved.
            return []

        self._autocomplete_state()
        user_key = (getattr(interaction, "guild_id", None) or 0, interaction.user.id)
        self._ac_seq += 1
        token = self._ac_seq
        self._ac_latest[user_key] = token
        try:
            await self._sleep(AUTOCOMPLETE_DEBOUNCE_SECONDS)
            if self._ac_latest.get(user_key) != token:
                return []  # A newer keystroke took over.
            if not self._lavalink_ready():
                return []
            remaining = AUTOCOMPLETE_BUDGET_SECONDS - (self._clock() - started)
            if remaining <= 0:
                return []
            try:
                tracks = await asyncio.wait_for(self._autocomplete_search(query), timeout=remaining)
            except asyncio.TimeoutError:
                return []
            except Exception as exc:
                log.warning("Autocomplete search failed for %r: %s", query, exc)
                return []
            return [
                app_commands.Choice(
                    name=autocomplete_label(track.title, track.length),
                    value=self._cache_autocomplete_track(track),
                )
                for track in tracks[:AUTOCOMPLETE_MAX_CHOICES]
            ]
        finally:
            if self._ac_latest.get(user_key) == token:
                del self._ac_latest[user_key]

    @staticmethod
    def _is_url(query: str) -> bool:
        q = query.strip().lower()
        return q.startswith(("http://", "https://"))

    async def _search(self, query: str, source: Optional[str] = None):
        try:
            if source is None:
                result = await wavelink.Playable.search(query)
            else:
                result = await wavelink.Playable.search(query, source=source)
        except wavelink.LavalinkLoadException as e:
            log.warning("Lavalink could not load %r via %s: %s", query, source or "url", e)
            return None
        return result if result else None

    @staticmethod
    def _pick_best_track(query: str, tracks: list[wavelink.Playable]) -> wavelink.Playable | None:
        if not tracks:
            return None
        query_lower = query.lower()
        query_words = {word for word in query_lower.split() if len(word) > 2}

        def score(track: wavelink.Playable) -> int:
            title = (track.title or "").lower()
            if title in query_lower or query_lower in title:
                return 1000
            title_words = {word for word in title.split() if len(word) > 2}
            return len(query_words & title_words)

        return max(tracks, key=score)

    def _tracks_from_result(self, query: str, result, *, single_track: bool) -> TrackResolve:
        if not result:
            return TrackResolve([])
        if isinstance(result, wavelink.Playlist):
            tracks = list(result.tracks)
        else:
            tracks = list(result)
        if single_track:
            best = self._pick_best_track(query, tracks)
            return TrackResolve([best] if best else [])
        return TrackResolve(tracks)

    async def _recover_youtube_playlist(self, playlist_url: str) -> TrackResolve:
        """Load a playlist one video at a time after /v4/loadtracks returned HTTP 500.

        The playlist request is not repeated. Each watch URL is loaded once.
        A 500 on one video is that video; any other Lavalink failure stops the walk.
        """
        playlist_id = youtube_playlist_id(playlist_url)
        if playlist_id is None:
            return TrackResolve([], recovered=True, listing_failed=True)
        log.warning(
            "Lavalink HTTP 500 on /v4/loadtracks for %s; loading videos individually",
            playlist_url,
        )
        try:
            video_ids, malformed, not_attempted = await asyncio.to_thread(
                list_youtube_playlist_video_ids,
                playlist_id,
                limit=YOUTUBE_PLAYLIST_RECOVERY_LIMIT,
            )
        except PlaylistListingError as exc:
            log.warning("Could not list videos for playlist %s: %s", playlist_id, exc)
            return TrackResolve([], recovered=True, listing_failed=True)

        if not video_ids and malformed == 0 and not_attempted == 0:
            return TrackResolve([], recovered=True, empty_listing=True)

        tracks = []
        unplayable = malformed
        stopped_early = False
        for index, video_id in enumerate(video_ids):
            if _YOUTUBE_VIDEO_ID.fullmatch(video_id) is None:
                unplayable += 1
                continue
            watch = youtube_watch_url(video_id)
            try:
                result = await self._search(watch)
            except wavelink.LavalinkLoadException:
                unplayable += 1
                continue
            except wavelink.LavalinkException as exc:
                if loadtracks_http_500(exc):
                    unplayable += 1
                    continue
                stopped_early = True
                not_attempted += len(video_ids) - index
                log.warning(
                    "Stopped playlist recovery for %s at %s: %s",
                    playlist_id,
                    video_id,
                    exc,
                )
                break
            except (wavelink.NodeException, wavelink.InvalidNodeException) as exc:
                stopped_early = True
                not_attempted += len(video_ids) - index
                log.warning(
                    "Stopped playlist recovery for %s at %s: %s",
                    playlist_id,
                    video_id,
                    exc,
                )
                break
            track = first_loaded_track(result)
            if track is None:
                unplayable += 1
                continue
            tracks.append(track)

        log.warning(
            "Playlist %s individual load kept %s, skipped %s, left %s untried",
            playlist_id,
            len(tracks),
            unplayable,
            not_attempted,
        )
        return TrackResolve(
            tracks,
            unplayable=unplayable,
            not_attempted=not_attempted,
            stopped_early=stopped_early,
            recovered=True,
        )

    async def _resolve_tracks(
        self,
        query: str,
        *,
        expand_collection: bool = False,
    ) -> TrackResolve:
        query = canonical_youtube_url(query.strip())
        result = None
        is_url = self._is_url(query)
        single_track = not is_url and not expand_collection

        if is_url:
            try:
                result = await self._search(query)
            except wavelink.LavalinkException as exc:
                if loadtracks_http_500(exc) and youtube_playlist_id(query):
                    return await self._recover_youtube_playlist(query)
                raise
        else:
            # Wavelink defaults to ytmsearch, which we do not have enabled.
            # Try Spotify first (albums/playlists), then YouTube via LavaSrc ytdlp.
            for source in PLAY_SEARCH_SOURCES:
                result = await self._search(query, source=source)
                if result:
                    log.info("Resolved %r via %s", query, source)
                    break

        return self._tracks_from_result(query, result, single_track=single_track)

    async def _play(
        self,
        ctx,
        url,
        shuffle=False,
        expand_collection=False,
        *,
        entry_ctx=None,
        picked: wavelink.Playable | None = None,
    ):
        if not self._lavalink_ready():
            embed = discord.Embed(
                title='Music unavailable',
                description='Lavalink is not connected. Bot owner: `!lavalink start`',
                colour=discord.Colour.red(),
            )
            await ctx.send(embed=embed)
            return

        if self._radio_active(ctx.guild.id):
            confirmed = await self._confirm_mode_switch(
                ctx,
                "Radio is on, stop it and play this?",
            )
            if not confirmed:
                return
            if self._radio_active(ctx.guild.id):
                await self._stop_radio(ctx.guild, disconnect=False)
            if not await self._ensure_voice_after_mode_switch(ctx):
                return

        async with ctx.typing():
            if picked is not None:
                # /play autocomplete choice: queue that exact track, no fresh search.
                outcome = TrackResolve([picked])
            else:
                try:
                    outcome = await self._resolve_tracks(url, expand_collection=expand_collection)
                except Exception as e:
                    log.warning("Failed to resolve tracks for %s: %s", url, e)
                    outcome = TrackResolve([])

            queued = 0
            skipped = 0
            if outcome.tracks:
                if shuffle:
                    random.shuffle(outcome.tracks)
                if entry_ctx is None:
                    queued, skipped = await self._enqueue(ctx, outcome.tracks)
                else:
                    queued, skipped = await self._enqueue(ctx, outcome.tracks, entry_ctx=entry_ctx)
            notice = queue_result_copy(url, queued, skipped, outcome)
            colour = discord.Colour.red() if notice.error else discord.Colour.blue()
            embed = discord.Embed(
                title=notice.title,
                description=notice.description,
                colour=colour,
            )
            if notice.error:
                await ctx.send(embed=embed)
                return

        await ctx.send(embed=embed)

    @commands.command()
    async def shuffle(self, ctx):
        """Shuffles the current music queue."""
        if self._radio_active(ctx.guild.id):
            await ctx.send("Shuffle isn't available while radio is on.")
            return
        session = self._session(ctx.guild.id)
        async with session.lock:
            if session.repeat_enabled:
                blocked = True
            else:
                blocked = False
                items = []
                while True:
                    try:
                        items.append(session.music_queue.get_nowait())
                    except asyncio.QueueEmpty:
                        break
                random.shuffle(items)
                for item in items:
                    session.put(item)
        if blocked:
            await ctx.send("Can't shuffle while repeat is enabled!")
            return

        await self._refresh_live_card(ctx.guild)
        await ctx.message.add_reaction('👍')

    @commands.command()
    async def volume(self, ctx, volume: int):
        """Adjust the bot's voice volume (0-100, default 100)."""
        player = self._get_player(ctx.guild)
        if not player:
            await ctx.send("Not connected to a voice channel.")
            return

        session = self._session(ctx.guild.id)
        original = session.volume
        clamped = max(0, min(100, volume))
        session.volume = clamped
        await player.set_volume(clamped)

        description = '{}% -> {}%'.format(str(original), str(clamped))
        embed = discord.Embed(
            title='Player Volume 🔊',
            description=description,
            colour=discord.Colour.blue(),
        )
        await ctx.send(embed=embed)

    @commands.command()
    async def skip(self, ctx):
        """Skip the current song."""
        if self._radio_active(ctx.guild.id):
            await ctx.send("Skip isn't available while radio is on.")
            return
        session = self._session(ctx.guild.id)
        if session.repeat_enabled:
            await ctx.send("Can't skip while Repeat is enabled!")
            return

        await self._skip_playing(ctx.guild)

    @commands.command()
    async def stop(self, ctx):
        """Stops what's playing and clears this server's queue."""
        await self._stop_session(ctx.guild)

    @commands.command()
    async def pause(self, ctx):
        """Pauses the current song."""
        player = self._get_player(ctx.guild)
        if player and player.playing:
            await player.pause(True)
            await self._refresh_live_card(ctx.guild)

    @commands.command()
    async def resume(self, ctx):
        """Resumes the current song."""
        player = self._get_player(ctx.guild)
        if player and player.paused:
            await player.pause(False)
            await self._refresh_live_card(ctx.guild)

    @commands.command()
    async def repeat(self, ctx):
        """Enable/Disable repeat the current playing song."""
        if self._radio_active(ctx.guild.id):
            await ctx.send("Repeat isn't available while radio is on.")
            return
        enabled = await self._set_repeat(ctx.guild.id)
        state = "enabled" if enabled else "disabled"
        await ctx.send(f"Current/Next Song Repeat is now {state}.")
        await self._refresh_live_card(ctx.guild)

    @commands.command()
    async def loop(self, ctx):
        """Enable/Disable looping the current music queue."""
        if self._radio_active(ctx.guild.id):
            await ctx.send("Loop isn't available while radio is on.")
            return
        session = self._session(ctx.guild.id)
        async with session.lock:
            session.loop_enabled = not session.loop_enabled
            enabled = session.loop_enabled
        state = "enabled" if enabled else "disabled"
        await ctx.send(f"Music Looping is now {state}.")
        await self._refresh_live_card(ctx.guild)

    async def cog_load(self) -> None:
        self.voice_status.install()
        self._voice_status_cleanup_task = asyncio.create_task(
            self.voice_status.clear_stale_after_restart(),
            name="voice-status-cleanup",
        )
        settings = getattr(self.bot, "lavalink_settings", None)
        if settings and settings.enabled:
            self._lavalink_bootstrap_task = asyncio.create_task(self._bootstrap_lavalink())
            log.info("Lavalink bootstrap deferred until Discord is ready (music cog only).")

    async def shutdown_lavalink(self) -> None:
        if self._lavalink_shutdown_done:
            return
        self._lavalink_shutdown_done = True

        task = self._lavalink_bootstrap_task
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        server = getattr(self.bot, "lavalink_server", None)
        if server is not None:
            await server.stop()

    async def _bootstrap_lavalink(self) -> None:
        from cogs.utils.lavalink_client import connect_lavalink_with_retry

        await self.bot.wait_until_ready()

        settings = getattr(self.bot, "lavalink_settings", None)
        if settings is None or not settings.enabled:
            return

        server = getattr(self.bot, "lavalink_server", None)
        if server is None:
            log.warning("Lavalink manager missing; skipping music bootstrap.")
            return

        if settings.auto_start:
            try:
                started = await server.start(wait=False)
                if not started:
                    log.warning(
                        "Lavalink auto-start did not spawn a process; "
                        "will still try connecting in case another instance is running."
                    )
            except Exception as e:
                log.exception("Failed to start Lavalink: %s", e)

        connected = await connect_lavalink_with_retry(self.bot, load_credentials())
        if connected:
            log.info("Lavalink bootstrap finished; music is available.")
        else:
            log.warning("Lavalink bootstrap finished without a Wavelink connection; music is unavailable.")

    async def cog_unload(self):
        self.idle_timeout.cancel()
        cleanup = self._voice_status_cleanup_task
        if cleanup is not None and not cleanup.done():
            cleanup.cancel()
            try:
                await cleanup
            except asyncio.CancelledError:
                pass
        pending = []
        for session in list(self._sessions.values()):
            if session.task is not None and not session.task.done():
                session.task.cancel()
                pending.append(session.task)
            radio = session.radio
            if radio is not None:
                radio.disconnect_on_exit = False
                radio.stopping = True
                radio.stop_event.set()
                radio.stream_ended.set()
                if radio.task is not None and not radio.task.done():
                    radio.task.cancel()
                    pending.append(radio.task)
                session.radio = None
        for task in pending:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("Music player task failed during unload")

        await self.shutdown_lavalink()

        pending_status = [task for task in list(self._voice_status_tasks) if not task.done()]
        if pending_status:
            await asyncio.gather(*pending_status, return_exceptions=True)

        for voice_client in list(self.bot.voice_clients):
            channel = getattr(voice_client, "channel", None)
            if channel is not None:
                await self._clear_voice_status(channel)
            try:
                await voice_client.disconnect()
            except Exception:
                pass
        self.voice_status.uninstall()
        await self.refresh_music_presence(idle=True)

    @play.before_invoke
    @play_shuffle.before_invoke
    @play_playlist.before_invoke
    async def ensure_voice(self, ctx):
        await self._join_author_voice(ctx)

    async def _join_author_voice(self, ctx):
        """Voice join shared by !play (before_invoke) and /play. Raises CommandError after telling the user."""
        if not self._lavalink_ready():
            await ctx.send("Lavalink is not connected. Bot owner: `!lavalink start`")
            raise commands.CommandError("Lavalink not connected.")

        if not ctx.author.voice or not ctx.author.voice.channel:
            await ctx.send("You are not connected to a voice channel.")
            raise commands.CommandError("Author not connected to a voice channel.")

        if self._radio_active(ctx.guild.id):
            # Defer any voice move/control reset until _play confirms stopping radio.
            return

        player = self._get_player(ctx.guild)
        author_channel = ctx.author.voice.channel
        if player is not None and self._needs_reconnect(ctx.guild, player):
            log.warning(
                "Ignoring stale voice client in %s; joining %s",
                ctx.guild.name,
                author_channel.name,
            )
            await self._drop_voice_client(ctx.guild)
            player = None
        elif ctx.guild.voice_client is not None and player is None:
            await self._drop_voice_client(ctx.guild)

        session = self._session(ctx.guild.id)
        if player is None:
            player = await self._connect_to_author(ctx)
            if not player:
                await ctx.send("Failed to join your voice channel.")
                raise commands.CommandError("Failed to join voice channel.")
            await self.reset_player_controls(ctx.guild.id)
            await self._apply_volume(player, session)
        elif author_channel != player.channel:
            await player.move_to(author_channel, self_deaf=True, self_mute=False)
            await self.reset_player_controls(ctx.guild.id)
            await self._apply_volume(player, session)

    @resume.before_invoke
    @pause.before_invoke
    @stop.before_invoke
    @skip.before_invoke
    @volume.before_invoke
    async def ensure_voice_connected(self, ctx):
        if ctx.voice_client is None:
            await ctx.send("Not connected to a voice channel.")
            raise commands.CommandError("Bot is not connected to a voice channel")

    @stop.after_invoke
    @skip.after_invoke
    @resume.after_invoke
    @pause.after_invoke
    @volume.after_invoke
    @repeat.after_invoke
    @loop.after_invoke
    async def thumbs_up(self, ctx):
        await ctx.message.add_reaction('👍')

async def setup(bot):
    credentials = load_credentials()
    bot.lavalink_settings = load_lavalink_settings(credentials)
    bot.lavalink_server = LavalinkServerManager(bot.lavalink_settings, credentials)
    await bot.add_cog(Music(bot))