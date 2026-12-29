from __future__ import annotations

import asyncio
import copy
import json
import logging
import random
import re
import secrets
import shutil
import subprocess
import sys
import time
from collections import OrderedDict, deque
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

from cogs.utils.constants import PROJECT_ROOT
from cogs.utils.flow_music import (
    FlowResolveResult,
    FlowSongMetadata,
    apply_flow_metadata,
    classify_flow_url,
    flow_display,
    flow_metadata_for,
    resolve_flow_url,
)
from cogs.utils.lavalink_server import (
    DEFAULT_LAVALINK_DIR,
    WRAPPER_NAME,
    LavalinkServerManager,
    load_lavalink_settings,
)
from cogs.utils.radio_metadata import fetch_radio_song_title, station_supports_live_titles
from cogs.utils.somafm_relay import rewrite_somafm_stream_url
from cogs.utils.utils import load_credentials
from cogs.utils.voice_status import VoiceStatusManager

log = logging.getLogger(__name__)

ONE_MEMBER = 1
DEFAULT_VOLUME = 100  # Wavelink/Lavalink scale: 100 = 100%, max 1000
TRACK_END_GRACE_SECONDS = 20
TRACK_RAPID_FAILURE_SECONDS = 5.0
TRACK_SHORT_BUFFER_SECONDS = 3.0
TRACK_FINISHED_MIN_LENGTH_SECONDS = 15.0
TRACK_FINISHED_SHORT_RATIO = 0.25
TRACK_CONSECUTIVE_FAILURE_CAP = 3
TRACK_FAILURE_BACKOFF_SECONDS = 1.5
TRACK_HTTP_403_MAX_RETRIES = 2
TRACK_HTTP_403_EXCEPTION_WAIT_SECONDS = 0.5
TRACK_HTTP_403_LATE_CANDIDATE_TTL_SECONDS = 5.0
_TRACK_HTTP_403_CAUSE_MARKER = "Not success status code: 403"
MAX_QUEUE = 2000
FLOW_PLAYLIST_LOAD_CONCURRENCY = 4
# Same ceiling Lavalink's ytdlp playlistLoadLimit uses. Recovery never asks for more.
YOUTUBE_PLAYLIST_RECOVERY_LIMIT = 1000
YTDLP_PLAYLIST_LIST_TIMEOUT_SECONDS = 90
IDLE_STATUS_NAME = "Learning the Slytherin ropes with Malfoid 🐍"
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
RADIO_TUNING_SOUND_REL_PATH = Path("assets") / "sounds" / "radio_tuning.mp3"
RADIO_TUNING_TIMEOUT_SECONDS = 4.0
RADIO_TITLE_POLL_SECONDS = 30.0
RADIO_TITLE_MIN_EDIT_INTERVAL_SECONDS = 5.0
CONFIRM_TIMEOUT_SECONDS = 30.0
PLAY_IN_VOICE_NAME = "Play in voice"
MTS_GUILD_ID = 932057681307512922
BOT_SPAM_CHANNEL_NAME = "bot-spam"
_MESSAGE_URL_RE = re.compile(r"<?(https?://[^\s<>]+)>?")
_URL_TRAILING_PUNCTUATION = ".,;:!?)]}"
_EXACT_MUSIC_HOSTS = frozenset({
    "youtu.be",
    "open.spotify.com",
    "spotify.link",
    "on.soundcloud.com",
})
_SUBDOMAIN_MUSIC_HOSTS = ("youtube.com", "soundcloud.com")
_AUDIO_EXTENSIONS = frozenset({"mp3", "wav", "ogg", "oga", "opus", "flac", "m4a", "aac", "wma"})


@dataclass(frozen=True)
class PlayableTarget:
    url: str
    label: str | None = None


def _is_supported_music_host(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if host in _EXACT_MUSIC_HOSTS:
        return True
    if any(host == domain or host.endswith(f".{domain}") for domain in _SUBDOMAIN_MUSIC_HOSTS):
        return True
    flow_match = classify_flow_url(url)
    return flow_match is not None and flow_match.kind in ("song", "playlist")


def first_playable_from_message(message) -> PlayableTarget | None:
    """Return the first supported music URL or audio attachment from a message."""
    if message is None:
        return None
    content = getattr(message, "content", None)
    if content:
        for match in _MESSAGE_URL_RE.finditer(content):
            candidate = match.group(1).rstrip(_URL_TRAILING_PUNCTUATION)
            if candidate and _is_supported_music_host(candidate):
                return PlayableTarget(url=candidate, label=None)

    for attachment in getattr(message, "attachments", None) or ():
        url = getattr(attachment, "url", None)
        if not url:
            continue
        content_type = (getattr(attachment, "content_type", None) or "").split(";", 1)[0].strip().lower()
        filename = getattr(attachment, "filename", None) or ""
        ext = Path(filename).suffix.lstrip(".").lower() if filename else ""
        if content_type.startswith("audio/") or ext in _AUDIO_EXTENSIONS:
            return PlayableTarget(url=url, label=filename or None)
    return None


def play_in_voice_card_channel(guild, invoking_channel):
    """Return the channel where Play in voice should post its now-playing card."""
    if guild is None or getattr(guild, "id", None) != MTS_GUILD_ID:
        return invoking_channel
    for channel in getattr(guild, "text_channels", None) or ():
        raw_name = (getattr(channel, "name", None) or "").lower()
        cleaned = "".join(ch for ch in raw_name if ch.isalnum() or ch == "-")
        if cleaned == BOT_SPAM_CHANNEL_NAME or BOT_SPAM_CHANNEL_NAME in cleaned or "botspam" in cleaned:
            return channel
    return None


def _radio_tuning_sound_path() -> Path:
    """Resolve the absolute path to the local radio-tuning static clip."""
    return (PROJECT_ROOT / RADIO_TUNING_SOUND_REL_PATH).resolve()


RADIO_CATEGORIES: tuple[str, ...] = (
    "Hip Hop & R&B",
    "Pop & Top 40",
    "Rock & Metal",
    "Indie/Alternative",
    "Electronic & Dance",
    "Progressive House",
    "Progressive Rock & Metal",
    "Chill & Lo-fi",
    "Lounge",
    "Relaxation",
    "Country",
    "Classical",
    "Anime",
    "K-pop",
    "Latino",
    "Phonk",
    "Eclectic",
)


@dataclass(frozen=True)
class RadioStation:
    name: str
    url: str
    category: str | None = None

    @property
    def key(self) -> str:
        """Autocomplete value. The station name, cut to Discord's 100-character limit."""
        return self.name[:CHOICE_LIMIT]


DEFAULT_RADIO_STATIONS: tuple[RadioStation, ...] = (
    RadioStation("SomaFM Christmas Lounge", "https://ice5.somafm.com/christmas-128-mp3", "Chill & Lo-fi"),
    RadioStation("SomaFM Christmas Rocks!", "https://ice5.somafm.com/xmasrocks-128-mp3", "Rock & Metal"),
    RadioStation("Lofi Girl Christmas", "https://www.youtube.com/watch?v=4t4AQ15yj1M", "Chill & Lo-fi"),
    RadioStation("SomaFM Groove Salad", "https://ice5.somafm.com/groovesalad-128-mp3", "Chill & Lo-fi"),
    RadioStation("SomaFM Drone Zone", "https://ice5.somafm.com/dronezone-128-mp3", "Chill & Lo-fi"),
)


def _guild_config(guild_id: int):
    from cogs.utils.server_config import get_guild_config

    return get_guild_config(guild_id)


def radio_stations_for(config) -> list[RadioStation]:
    """The server's music.radio_stations, or the built-in five when it has none."""
    rows = getattr(config, "music_radio_stations", None) if config is not None else None
    if not rows:
        return list(DEFAULT_RADIO_STATIONS)
    stations: list[RadioStation] = []
    for row in rows:
        if len(row) == 2:
            name, url = row
            category = None
        else:
            name, url, category = row
        stations.append(RadioStation(name, url, category))
    return stations


def radio_idle_seconds_for(config) -> float:
    minutes = getattr(config, "music_radio_idle_minutes", None) if config is not None else None
    if not minutes:
        minutes = RADIO_IDLE_MINUTES_DEFAULT
    return float(minutes) * 60.0


def _normalize_radio_text(value: str | None) -> str:
    """Fold case and strip spaces, hyphens, and punctuation for station matching."""
    return "".join(ch for ch in str(value or "").casefold() if ch.isalnum())


def find_radio_station(stations: list[RadioStation], value: str | None) -> RadioStation | None:
    """Match an autocomplete value or a typed name, ignoring case, spacing, hyphens, and punctuation."""
    wanted = " ".join(str(value or "").split()).casefold()
    if not wanted:
        return None
    for station in stations:
        if station.key.casefold() == wanted or station.name.casefold() == wanted:
            return station
    norm_wanted = _normalize_radio_text(value)
    if norm_wanted:
        for station in stations:
            if _normalize_radio_text(station.key) == norm_wanted or _normalize_radio_text(station.name) == norm_wanted:
                return station
    return None


def radio_station_choices(
    stations: list[RadioStation],
    current: str | None,
    category: str | None = None,
) -> list[app_commands.Choice[str]]:
    selected_category = " ".join(str(category or "").split()) or None
    if selected_category is not None:
        pool = [s for s in stations if s.category == selected_category]
    else:
        pool = list(stations)
    raw_typed = " ".join(str(current or "").split()).casefold()
    norm_typed = _normalize_radio_text(current)
    if not raw_typed:
        matches = pool
    elif norm_typed:
        matches = [
            s
            for s in pool
            if raw_typed in s.name.casefold() or norm_typed in _normalize_radio_text(s.name)
        ]
    else:
        matches = [s for s in pool if raw_typed in s.name.casefold()]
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
        self.title_task: asyncio.Task | None = None
        self.track = None
        self.in_tuning = False
        self.pending_station_track = None
        self.now_playing: str | None = None
        self.retries = 0
        self.stopping = False
        self.alone_since: float | None = None
        self.card_shown = False
        self.started = False
        self.stream_ended = asyncio.Event()
        self.stop_event = asyncio.Event()
        self.resume_event = asyncio.Event()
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


_PLAY_COMMAND_PREFIX = re.compile(r"^(?:!play|/play)(?=\s|$)", re.IGNORECASE)
_URL_COMMAND_PREFIX = re.compile(r"^[!/]\s*(?=https?://)", re.IGNORECASE)


def strip_play_command_prefix(query: str | None) -> str:
    """Remove a pasted !play or /play command prefix, or a stray ! / before a URL."""
    text = (query or "").strip()
    text = _PLAY_COMMAND_PREFIX.sub("", text, count=1).strip()
    text = _URL_COMMAND_PREFIX.sub("", text, count=1).strip()
    return text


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
    playlist_name: str | None = None
    unavailable_skipped: int = 0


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


def _named_playlist_queue_notice(
    url: str,
    queued: int,
    queue_skipped: int,
    outcome: TrackResolve,
) -> QueueNotice:
    if queued == 0 and queue_skipped > 0:
        return _classic_queue_notice(url, queued, queue_skipped)
    name = _plain(outcome.playlist_name or "playlist")
    if queued == 0:
        if outcome.unplayable == 1:
            sentence = f"Could not load the song from **{name}**."
        elif outcome.unplayable > 1:
            sentence = f"None of the {outcome.unplayable} songs from **{name}** could be loaded."
        else:
            sentence = f"Could not find any playable tracks in **{name}**."
        if outcome.unavailable_skipped == 1:
            sentence += " 1 private or deleted song was skipped."
        elif outcome.unavailable_skipped:
            sentence += f" {outcome.unavailable_skipped} private or deleted songs were skipped."
        return QueueNotice("Error", sentence, True)

    count_label = "1 song" if queued == 1 else f"{queued} songs"
    shown = f"{count_label} from **{name}**"
    notes: list[str] = []
    if outcome.unavailable_skipped == 1:
        notes.append("1 private or deleted song was skipped.")
    elif outcome.unavailable_skipped:
        notes.append(f"{outcome.unavailable_skipped} private or deleted songs were skipped.")
    if outcome.unplayable == 1:
        notes.append("1 track couldn't be loaded and was skipped.")
    elif outcome.unplayable:
        notes.append(f"{outcome.unplayable} tracks couldn't be loaded and were skipped.")
    if queue_skipped:
        notes.append(
            f"{queue_skipped} didn't fit because the queue is capped at {MAX_QUEUE}."
        )
    if not notes:
        return QueueNotice("Queued up", shown, False)
    return QueueNotice("Queued up", f"{shown}. " + " ".join(notes), False)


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
    if outcome.playlist_name and not outcome.recovered:
        return _named_playlist_queue_notice(url, queued, queue_skipped, outcome)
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
        return discord.ActivityType.custom, IDLE_STATUS_NAME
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


_TOPIC_SUFFIX = re.compile(r"(?:^|\s+)-\s*topic$", re.IGNORECASE)
_TITLE_ARTIST_SEP = re.compile(
    r"^(?:\s*[-–—:|]|\s+(?:feat\.?|ft\.?|x|&|,)\b.*[-–—])",
    re.IGNORECASE,
)


def _title_starts_with_author(title: str, author: str) -> bool:
    if not author:
        return False
    t_fold = title.casefold()
    a_fold = author.casefold()
    if not t_fold.startswith(a_fold):
        return False
    return bool(_TITLE_ARTIST_SEP.match(t_fold[len(a_fold) :]))


def autocomplete_label(
    author: str | None,
    title: str | None,
    length_ms: int | None = None,
) -> str:
    """'Artist – Song Title, 3:45' for a /play suggestion, cut to Discord's 100-character limit."""
    clean_author = " ".join(str(author or "").split())
    clean_author = _TOPIC_SUFFIX.sub("", clean_author).strip()
    clean_title = " ".join(str(title or "").split()) or "Unknown track"

    if clean_author and not _title_starts_with_author(clean_title, clean_author):
        base = f"{clean_author} \u2013 {clean_title}"
    else:
        base = clean_title

    length = format_track_length(length_ms)
    suffix = f", {length}" if length else ""
    if suffix and len(base) + len(suffix) <= CHOICE_LIMIT:
        return f"{base}{suffix}"
    if len(base) > CHOICE_LIMIT:
        return base[: CHOICE_LIMIT - 1].rstrip() + "…"
    return base


class ChannelContext:
    """Context for tracks queued by /play.

    The interaction webhook expires after 15 minutes, but a queued track can start
    much later. Its now playing card and notices post to the channel like !play.
    Everything else (guild, author, message) comes from the interaction context.
    """

    def __init__(self, ctx: commands.Context, channel=None) -> None:
        self._ctx = ctx
        self._channel = channel

    @property
    def channel(self):
        return self._channel if self._channel is not None else self._ctx.channel

    def __getattr__(self, name):
        return getattr(self._ctx, name)

    async def send(self, *args, **kwargs):
        return await self.channel.send(*args, **kwargs)


class EphemeralContext:
    """Context wrapper that routes replies through an ephemeral interaction followup."""

    _UNSUPPORTED_FOLLOWUP_KWARGS = frozenset(
        {"delete_after", "reference", "mention_author", "nonce", "stickers"}
    )

    def __init__(self, ctx: commands.Context) -> None:
        self._ctx = ctx

    def __getattr__(self, name):
        return getattr(self._ctx, name)

    async def send(self, *args, **kwargs):
        kwargs["ephemeral"] = True
        for key in self._UNSUPPORTED_FOLLOWUP_KWARGS:
            kwargs.pop(key, None)
        return await self._ctx.interaction.followup.send(*args, **kwargs)


class _RadioInteractionContext:
    """Lightweight context for a radio retune interaction."""

    def __init__(self, interaction: discord.Interaction, *, channel) -> None:
        self.guild = interaction.guild
        self.channel = channel
        self.author = interaction.user
        self.message = type("_Msg", (), {"author": interaction.user})()

    async def send(self, *args, **kwargs):
        if self.channel is None:
            return None
        return await self.channel.send(*args, **kwargs)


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


def _track_source(track) -> str | None:
    return getattr(track, "source", None) or getattr(track, "sourceName", None) or None


def tracks_match(left, right) -> bool:
    """True when two tracks share encoded, (source, identifier), or uri.

    Lavalink re-encodes tracks with the current playback position on TrackEnd,
    so the same track arrives with a different encoded string at natural end.
    """
    if left is None or right is None:
        return False
    if left is right:
        return True
    left_encoded = getattr(left, "encoded", None)
    right_encoded = getattr(right, "encoded", None)
    if left_encoded and right_encoded and left_encoded == right_encoded:
        return True
    left_identifier = getattr(left, "identifier", None)
    right_identifier = getattr(right, "identifier", None)
    if left_identifier and right_identifier and left_identifier == right_identifier:
        left_source = _track_source(left)
        right_source = _track_source(right)
        if not left_source or not right_source or left_source == right_source:
            return True
    left_uri = getattr(left, "uri", None)
    right_uri = getattr(right, "uri", None)
    if left_uri and right_uri and left_uri == right_uri:
        return True
    return False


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
    track is cut at its duration plus the grace period. Time while paused does
    not count toward the timeout unless the voice link is dead.
    """
    if voice_dead:
        return True
    if paused:
        return False
    timeout = track_wait_timeout(length_ms, grace_seconds=grace_seconds)
    if timeout is None:
        return elapsed_seconds >= grace_seconds and not (playing or paused)
    return elapsed_seconds >= timeout


def is_rapid_track_failure(
    *,
    end_reason: str | None,
    played_for: float,
    length_ms: int | None,
    user_skipped: bool,
) -> bool:
    """True when a track ended abnormally fast enough to count as a rapid failure.

    Normal `finished` ends are only treated as rapid failures when the track has a
    known length that is clearly much longer than the time it actually played.
    Tracks at or below ``TRACK_RAPID_FAILURE_SECONDS + TRACK_SHORT_BUFFER_SECONDS``
    are exempt so short clips and startup-await overhead never false-positive.
    """
    if user_skipped or end_reason == "stopped":
        return False
    length_s = (length_ms / 1000.0) if (length_ms and length_ms > 0) else None
    if length_s is not None and length_s <= (TRACK_RAPID_FAILURE_SECONDS + TRACK_SHORT_BUFFER_SECONDS):
        return False
    if played_for >= TRACK_RAPID_FAILURE_SECONDS:
        return False
    if end_reason == "finished":
        if length_s is None:
            return False
        return (
            length_s >= TRACK_FINISHED_MIN_LENGTH_SECONDS
            and played_for < (length_s * TRACK_FINISHED_SHORT_RATIO)
        )
    return True


def looks_like_possible_early_failure(
    *,
    end_reason: str | None,
    played_for: float,
    length_ms: int | None,
    user_skipped: bool,
    resumed_track: bool = False,
    resumed_from_pause: bool = False,
) -> bool:
    """True when a track end may be an early failure whose HTTP 403 exception is still in flight."""
    if user_skipped:
        return False
    if end_reason == "loadFailed":
        return True
    if end_reason == "finished":
        if resumed_track or resumed_from_pause:
            return False
        return is_rapid_track_failure(
            end_reason=end_reason,
            played_for=played_for,
            length_ms=length_ms,
            user_skipped=user_skipped,
        )
    return False


def is_http_403_track_exception(exception: object) -> bool:
    """True when a Lavalink TrackException was caused by an upstream HTTP 403."""
    if exception is None:
        return False
    if isinstance(exception, dict):
        raw_cause = exception.get("cause")
        text = (
            raw_cause
            if isinstance(raw_cause, str) and raw_cause.strip()
            else exception.get("causeStackTrace")
        )
    else:
        raw_cause = getattr(exception, "cause", None)
        text = (
            raw_cause
            if isinstance(raw_cause, str) and raw_cause.strip()
            else getattr(exception, "causeStackTrace", None)
        )
    return isinstance(text, str) and _TRACK_HTTP_403_CAUSE_MARKER in text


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
        radio_tuned: bool = False,
        radio_now_playing: str | None = None,
    ):
        self.track = track
        self.ctx = ctx
        self.started_at: datetime | None = None
        self.radio_station = radio_station
        self.radio_tuned = radio_tuned
        self.radio_now_playing = radio_now_playing


@dataclass
class _NodeRecovery:
    """Snapshot of a guild's playback state captured when a Lavalink node drops."""

    guild: discord.Guild
    channel: object
    mode: str  # "radio", "queue", or "idle"
    generation: int
    radio_station: RadioStation | None = None
    radio_ctx: object = None
    radio_track: object = None
    current_entry: MusicEntry | None = None
    active_lavalink_track: object = None


@dataclass
class _Late403RetryCandidate:
    """Snapshot of the track that just ended without retrying, in case a late 403 arrives."""

    entry: MusicEntry
    lavalink_track: object
    token: int
    retry_count: int
    requeued: bool
    mode_generation: int
    end_reason: str | None
    created_at: float
    failure_count_key: object = None
    prev_failure_count: int | None = None
    had_failure_count_incremented: bool = False


@dataclass
class _PendingLate403Retry:
    """Retry scheduled by a late HTTP 403 after the track-end decision already ran."""

    entry: MusicEntry
    retry_count: int
    requeued: bool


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
        self.mode_lock = asyncio.Lock()
        self.mode_generation = 0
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
        self.radio_title_task: asyncio.Task | None = None
        # F1: Node disconnect / recovery state
        self.node_disconnected = False
        self.pending_node_recovery: _NodeRecovery | None = None
        self.resume_entry: MusicEntry | None = None
        self.resume_lavalink_track = None
        # F2: Per-track consecutive rapid failure tracking
        self.track_failure_counts: dict[tuple[str, str] | int, int] = {}
        self.last_end_reason: str | None = None
        self.had_track_exception = False
        self.had_http_403_exception = False
        self.user_skipped = False
        self.last_play_elapsed = 0.0
        self.resumed_from_pause = False
        # F7: Single-advance playback token & late-event suppression
        self.playback_token = 0
        self.active_playback_token = 0
        self.signaled_playback_token = 0
        self.active_lavalink_track = None
        self.retired_tracks: deque = deque(maxlen=10)
        self.suppressed_load_failed_track = None
        self.suppressed_load_failed_token = 0
        self.carried_load_failed_tracks: deque = deque(maxlen=TRACK_HTTP_403_MAX_RETRIES)
        self.suppressed_stopped_tracks: tuple = ()
        self.suppressed_stopped_token = 0
        self.http_403_wait_event = asyncio.Event()
        self.late_403_retry_event = asyncio.Event()
        self.late_403_candidate: _Late403RetryCandidate | None = None
        self.pending_late_403_retry: _PendingLate403Retry | None = None

    @property
    def consecutive_failures(self) -> int:
        return max(self.track_failure_counts.values(), default=0)

    def clear_late_403_state(self) -> None:
        self.late_403_candidate = None
        self.pending_late_403_retry = None

    def reset_modes(self) -> None:
        self.repeat_enabled = False
        self.repeated_entry = None
        self.loop_enabled = False
        self.shuffle_mode = False
        self.track_failure_counts.clear()

    def drain(self) -> int:
        return drain_queue(self.music_queue)

    def put(self, entry) -> None:
        """Queue a track and wake the player. Caller holds the session lock."""
        self.late_403_candidate = None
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
        browse_category: str | None = None,
    ):
        interactive = controls and not ended
        super().__init__(timeout=timeout if interactive else None)
        self.cog = cog
        self.entry = entry
        self.message = message
        self.session = session
        station = getattr(entry, "radio_station", None)
        if browse_category in RADIO_CATEGORIES:
            self.browse_category: str | None = browse_category
        elif browse_category is None and station is not None and getattr(station, "category", None) in RADIO_CATEGORIES:
            self.browse_category = station.category
        else:
            self.browse_category = None
        self._category_select_item: discord.ui.Select | None = None
        self._station_select_item: discord.ui.Select | None = None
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

            title, author, _artwork = flow_display(track)
            flow_meta = flow_metadata_for(track)
            track_uri = (flow_meta.get("page_url") if flow_meta else None) or getattr(track, "uri", None)
            header = [eyebrow, f"### {linked_track_title(title, track_uri)}"]
            subtitle = track_subtitle(author, getattr(track, "length", None))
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
                container.add_item(self._select_row(self._radio_category_select()))
                container.add_item(self._select_row(self._radio_station_select()))
            else:
                container.add_item(self._button_row(self._transport_buttons()))
                container.add_item(self._button_row(self._mode_buttons()))
        return container

    def _details_block(self, *, is_paused: bool, ended: bool) -> discord.ui.Item:
        name = requester_label(self.entry)
        station = self._radio_station
        if station is not None:
            by_label = "Tuned by" if getattr(self.entry, "radio_tuned", False) else "Started by"
            if ended:
                text = f"{by_label} **{name}**\n-# Use `/radio` to tune back in"
            else:
                status = "⏸️ **Paused**" if is_paused else "📻 **Live radio**"
                lines = [status, f"{by_label} **{name}**"]
                now_playing = getattr(self.entry, "radio_now_playing", None)
                if now_playing:
                    lines.append(f"🎵 {_plain(now_playing)}")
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

        title, _author, artwork = flow_display(self.entry.track)
        if isinstance(artwork, str) and artwork.startswith(("http://", "https://")):
            alt = (title or "Album art")[:256]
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

    def _select_row(self, select: discord.ui.Select) -> discord.ui.ActionRow:
        row = discord.ui.ActionRow()
        row.add_item(select)
        return row

    def _stations_for_view(self) -> list[RadioStation]:
        guild_id = None
        if self.session is not None:
            guild_id = self.session.guild_id
        else:
            ctx = getattr(self.entry, "ctx", None)
            guild = getattr(ctx, "guild", None)
            if guild is not None:
                guild_id = guild.id
            elif self.message is not None and getattr(self.message, "guild", None) is not None:
                guild_id = self.message.guild.id
        cfg = _guild_config(guild_id) if guild_id is not None else None
        return radio_stations_for(cfg)

    def _radio_category_select(self) -> discord.ui.Select:
        options = [
            discord.SelectOption(label=cat, value=cat, default=(cat == self.browse_category))
            for cat in RADIO_CATEGORIES
        ]
        select = discord.ui.Select(
            custom_id="np_radio_category",
            placeholder="Browse category…",
            options=options,
        )
        select.callback = self.category_select
        self._category_select_item = select
        return select

    def _radio_station_select(self) -> discord.ui.Select:
        stations = self._stations_for_view()
        current_station = self._radio_station
        if self.browse_category is not None:
            pool = [s for s in stations if s.category == self.browse_category]
        else:
            pool = [s for s in stations if s.category is None or s.category not in RADIO_CATEGORIES]
        current_key = current_station.key if current_station is not None else None
        filtered = [s for s in pool if s.key != current_key]
        if filtered:
            options = [
                discord.SelectOption(label=s.name[:CHOICE_LIMIT], value=s.key)
                for s in filtered[:25]
            ]
            disabled = False
        elif current_station is not None and any(s.key == current_key for s in pool):
            options = [
                discord.SelectOption(
                    label=f"{current_station.name[:89]} (Playing)",
                    value=current_station.key,
                    default=True,
                )
            ]
            disabled = True
        else:
            options = [discord.SelectOption(label="No stations in this category", value="__none__")]
            disabled = True
        select = discord.ui.Select(
            custom_id="np_radio_station",
            placeholder="📻 Tune to another station…",
            options=options,
            disabled=disabled,
        )
        select.callback = self.station_select
        self._station_select_item = select
        return select

    @staticmethod
    def _selected_values(select: discord.ui.Select | None, interaction: discord.Interaction) -> list[str]:
        values = list(getattr(select, "values", []) or []) if select is not None else []
        if not values:
            data = getattr(interaction, "data", None)
            if isinstance(data, dict):
                values = list(data.get("values") or [])
        return values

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

    def _log_radio_interaction(self, interaction: discord.Interaction, custom_id: str) -> None:
        if self._radio_station is None:
            return
        guild_id = getattr(getattr(interaction, "guild", None), "id", None)
        user_id = getattr(getattr(interaction, "user", None), "id", None)
        log.info(
            "Radio card interaction received: custom_id=%s guild=%s user=%s",
            custom_id,
            guild_id,
            user_id,
        )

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
            browse_category=self.browse_category,
        )
        try:
            await self.cog._edit_np_card(
                interaction.guild.id,
                self.message,
                self.entry,
                view,
                attachments=self.cog.disc_files(is_playing=not is_paused),
                fallback_is_paused=is_paused,
                fallback_session=self.session,
                fallback_browse_category=self.browse_category,
            )
        except (discord.NotFound, discord.HTTPException):
            return

    async def on_timeout(self) -> None:
        message = self.message
        guild = message.guild if message is not None else None
        if guild is None or self.cog.current_np_view.get(guild.id) is not self:
            return
        self.cog._release_np_view(guild.id)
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
        self._log_radio_interaction(interaction, "np_stop")
        if not await self._guard(interaction):
            return
        await self.cog._button_stop(interaction)

    async def pause_button(self, interaction: discord.Interaction) -> None:
        self._log_radio_interaction(interaction, "np_pause")
        if not await self._guard(interaction):
            return
        await self.cog._button_pause(interaction)
        await self._refresh_card(interaction)

    async def resume_button(self, interaction: discord.Interaction) -> None:
        self._log_radio_interaction(interaction, "np_resume")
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

    async def category_select(self, interaction: discord.Interaction) -> None:
        self._log_radio_interaction(interaction, "np_radio_category")
        if not await self._guard(interaction):
            return
        values = self._selected_values(self._category_select_item, interaction)
        if values and values[0] in RADIO_CATEGORIES:
            self.browse_category = values[0]
        if not interaction.response.is_done():
            await interaction.response.defer()
        await self._refresh_card(interaction)

    async def station_select(self, interaction: discord.Interaction) -> None:
        self._log_radio_interaction(interaction, "np_radio_station")
        if not await self._guard(interaction):
            return
        values = self._selected_values(self._station_select_item, interaction)
        station = find_radio_station(self._stations_for_view(), values[0]) if values else None
        if station is None:
            await self._reject(interaction, "That station is no longer available.")
            return
        if not interaction.response.is_done():
            await interaction.response.defer()
        await self.cog._retune_radio(interaction, station)


def _stop_superseded_view(view: discord.ui.BaseView | None) -> None:
    """Stop a view without letting ViewStore.remove_view wipe a newer view's keys."""
    if view is None:
        return
    if hasattr(view, "_BaseView__cancel_callback"):
        view._BaseView__cancel_callback = None
    if hasattr(view, "_cache_key"):
        view._cache_key = None
    if not view.is_finished():
        view.stop()


def entry_display_title(entry: MusicEntry) -> str:
    """Human-facing title for logs: station name for radio, track title otherwise."""
    station = getattr(entry, "radio_station", None)
    if station is not None and getattr(station, "name", None):
        return station.name
    track = getattr(entry, "track", None)
    return flow_display(track)[0] or "Unknown track"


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
        self._unloading = False
        self._autocomplete_state()
        self.play_in_voice_menu = app_commands.ContextMenu(
            name=PLAY_IN_VOICE_NAME,
            callback=self.play_in_voice,
            type=discord.AppCommandType.message,
        )
        app_commands.guild_only()(self.play_in_voice_menu)
        tree = getattr(bot, "tree", None) if bot is not None else None
        if tree is not None:
            tree.add_command(self.play_in_voice_menu)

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
            titles.append(flow_display(entry.track)[0] or "")
        return titles

    async def refresh_music_presence(self, *, idle: bool = False) -> None:
        """Show the current song, or the idle line when nothing is playing."""
        bot = getattr(self, "bot", None)
        if bot is None:
            return
        activity_type, name = music_presence([] if idle else self._now_playing_titles())
        if activity_type is discord.ActivityType.custom:
            activity = discord.CustomActivity(name=name)
        else:
            activity = discord.Activity(type=activity_type, name=name)
        try:
            await bot.change_presence(activity=activity)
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
        if flow_metadata_for(track) is not None:
            title, author, _artwork = flow_display(track)
            track = _RadioStatusTrack(title=title or "", author=author)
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
        vc = getattr(guild, "voice_client", None)
        if isinstance(vc, wavelink.Player):
            return vc
        return None

    @staticmethod
    def _player_node_disconnected(player: wavelink.Player | None) -> bool:
        """True when the player's Lavalink node is known and not CONNECTED."""
        node = getattr(player, "node", None)
        if node is None:
            return False
        status = getattr(node, "status", None)
        if status is None:
            return False
        return status != wavelink.NodeStatus.CONNECTED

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
        if self._player_node_disconnected(player):
            return True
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
        if self._player_node_disconnected(player):
            return True
        return self._needs_reconnect(guild, player)

    async def _wait_for_track_end(
        self,
        session: GuildSession,
        entry: MusicEntry,
        player: wavelink.Player,
        *,
        play_started_at: float | None = None,
    ) -> None:
        """Wait until Lavalink finishes the track, but do not wedge the queue.

        Known-length tracks are capped at their duration plus a grace period.
        Time spent paused does not count toward the timeout.
        A livestream with no length keeps going while audio is actually up.
        A dead voice link is abandoned after one grace period instead of
        playing out the rest of the song to nobody.
        """
        length_ms = getattr(entry.track, "length", None)
        now0 = self._clock()
        active_elapsed = (
            max(0.0, now0 - play_started_at)
            if play_started_at is not None and not bool(getattr(player, "paused", False))
            else 0.0
        )
        session.last_play_elapsed = active_elapsed
        last_tick = now0
        while True:
            timeout = track_wait_timeout(length_ms)
            was_paused = bool(getattr(player, "paused", False))
            if timeout is None or was_paused:
                wait_for = TRACK_END_GRACE_SECONDS
            else:
                remaining = timeout - active_elapsed
                if remaining <= 0:
                    wait_for = 0.1
                else:
                    wait_for = min(TRACK_END_GRACE_SECONDS, remaining)
            woke = await self._wait_event_or_watch(session.next_song, wait_for)
            now = self._clock()
            delta = max(0.0, now - last_tick)
            last_tick = now
            playing = bool(getattr(player, "playing", False))
            paused = bool(getattr(player, "paused", False))
            if not paused and (not was_paused or woke):
                active_elapsed += delta
            elif was_paused and not paused and not woke:
                session.resumed_from_pause = True
            session.last_play_elapsed = active_elapsed
            if woke:
                return
            if not track_should_give_up(
                length_ms=length_ms,
                elapsed_seconds=active_elapsed,
                playing=playing,
                paused=paused,
                voice_dead=self._voice_is_dead(entry.ctx.guild, player),
            ):
                continue
            log.warning(
                "No track-end event for %r after %.0fs; advancing the queue",
                entry.track.title,
                active_elapsed,
            )
            self._suppress_stopped_track(
                session,
                extra_track=getattr(player, "current", None),
                token=session.active_playback_token or None,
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

    def _restore_np_view_on_edit_failure(
        self,
        guild_id: int,
        message: discord.Message,
        entry: MusicEntry,
        *,
        is_paused: bool = False,
        session: GuildSession | None = None,
        browse_category: str | None = None,
    ) -> None:
        """Re-register a live view if an edit failed after releasing the previous view."""
        self._ensure_np_state()
        if self.current_np_message.get(guild_id) is not message:
            return
        if self.current_np_view.get(guild_id) is not None:
            return
        fallback = NowPlayingView(
            self,
            entry,
            message,
            is_paused=is_paused,
            session=session if session is not None else self._sessions.get(guild_id),
            browse_category=browse_category,
        )
        conn = getattr(getattr(self, "bot", None), "_connection", None)
        store_view = getattr(conn, "store_view", None)
        if callable(store_view):
            try:
                store_view(fallback, message.id)
            except Exception:
                pass
        self._remember_np(guild_id, message, entry, fallback)

    async def _edit_np_card(
        self,
        guild_id: int,
        message: discord.Message,
        entry: MusicEntry,
        view: NowPlayingView,
        *,
        attachments: list[discord.File] | None = None,
        remember: bool = True,
        restore_on_http_error: bool = True,
        stop_view_on_error: bool = True,
        fallback_entry: MusicEntry | None = None,
        fallback_is_paused: bool = False,
        fallback_session: GuildSession | None = None,
        fallback_browse_category: str | None = None,
    ) -> discord.Message:
        """Release the superseded view, edit the card, and remember the new view on success."""
        self._release_np_view(guild_id)
        kwargs: dict[str, Any] = {
            "view": view,
            "allowed_mentions": NO_MENTIONS,
        }
        if attachments is not None:
            kwargs["attachments"] = attachments
        try:
            edited = await message.edit(**kwargs)
        except asyncio.CancelledError:
            if stop_view_on_error:
                _stop_superseded_view(view)
            if restore_on_http_error:
                self._restore_np_view_on_edit_failure(
                    guild_id,
                    message,
                    fallback_entry or entry,
                    is_paused=fallback_is_paused,
                    session=fallback_session,
                    browse_category=fallback_browse_category,
                )
            raise
        except discord.NotFound:
            if stop_view_on_error:
                _stop_superseded_view(view)
            self._forget_np(guild_id)
            raise
        except discord.HTTPException:
            if stop_view_on_error:
                _stop_superseded_view(view)
            if restore_on_http_error:
                self._restore_np_view_on_edit_failure(
                    guild_id,
                    message,
                    fallback_entry or entry,
                    is_paused=fallback_is_paused,
                    session=fallback_session,
                    browse_category=fallback_browse_category,
                )
            raise
        if remember:
            self._remember_np(guild_id, edited, entry, view)
        return edited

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

        display_title = entry_display_title(entry)
        if reuse and previous is not None:
            try:
                edited = await self._edit_np_card(
                    guild_id,
                    previous,
                    entry,
                    view,
                    attachments=self.disc_files(is_playing=not is_paused),
                    restore_on_http_error=False,
                    stop_view_on_error=False,
                )
            except discord.NotFound:
                pass
            except discord.HTTPException:
                log.warning("Could not edit the now playing card for %r", display_title)
            else:
                log.info("Edited now playing card for %r", display_title)
                return edited

        await self.invalidate_current_np(guild_id)
        try:
            message = await entry.ctx.send(
                view=view,
                files=self.disc_files(is_playing=not is_paused),
                allowed_mentions=NO_MENTIONS,
            )
        except discord.HTTPException:
            _stop_superseded_view(view)
            log.exception("Could not post a now playing card for %r", display_title)
            return None
        self._remember_np(guild_id, message, entry, view)
        log.info("Posted a new now playing card for %r", display_title)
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

    def _signal_guild(self, guild_id: int | None, *, token: int | None = None) -> bool:
        if guild_id is None:
            return False
        session = self._sessions.get(guild_id)
        if session is None:
            return False
        active = session.active_playback_token
        if active > 0:
            if token is not None and token != active:
                return False
            if session.signaled_playback_token == active:
                return False
            session.signaled_playback_token = active
        session.next_song.set()
        return True

    @staticmethod
    def _is_late_end_for_old_track(
        session: GuildSession,
        ended_track,
        original_track=None,
    ) -> bool:
        current_entry = session.current_entry
        if current_entry is None:
            return False
        current_track = current_entry.track
        lavalink_track = session.active_lavalink_track
        if ended_track is not None:
            if tracks_match(ended_track, current_track):
                return False
            if lavalink_track is not None and tracks_match(ended_track, lavalink_track):
                return False
            # Check active_lavalink_track mismatch and retired_tracks BEFORE trusting
            # payload.original: Wavelink sets payload.original = player._previous,
            # which player.play(next_track) has already overwritten with next_track.
            if lavalink_track is not None:
                return True
            if any(tracks_match(ended_track, old) for old in session.retired_tracks):
                return True
        if original_track is not None:
            if tracks_match(original_track, current_track):
                return False
            return True
        return False

    @staticmethod
    def _suppress_stopped_track(
        session: GuildSession,
        *,
        extra_track=None,
        token: int | None = None,
    ) -> None:
        """Record tracks whose imminent TrackEnd(stopped) should be ignored for this token."""
        tracks = []
        for candidate in (
            extra_track,
            session.current_entry.track if session.current_entry is not None else None,
            session.active_lavalink_track,
        ):
            if candidate is not None and not any(tracks_match(candidate, existing) for existing in tracks):
                tracks.append(candidate)
        if tracks:
            session.suppressed_stopped_tracks = tuple(tracks)
            session.suppressed_stopped_token = (
                token if token is not None else session.active_playback_token
            )

    @staticmethod
    def _matches_suppressed_stopped(track, original, suppressed_tracks: tuple) -> bool:
        if not suppressed_tracks:
            return False
        if track is None:
            return True
        if any(tracks_match(track, candidate) for candidate in suppressed_tracks):
            return True
        if original is not None and any(tracks_match(original, candidate) for candidate in suppressed_tracks):
            return True
        return False

    @staticmethod
    def _consume_carried_load_failed(session: GuildSession, track) -> bool:
        """Consume one delayed loadFailed carried over from an earlier 403 attempt."""
        if not session.carried_load_failed_tracks:
            return False
        for idx, candidate in enumerate(session.carried_load_failed_tracks):
            if track is None or tracks_match(track, candidate):
                del session.carried_load_failed_tracks[idx]
                return True
        return False

    @staticmethod
    def _clear_carried_load_failed_locked(session: GuildSession, *, retire: bool = True) -> None:
        """Clear carried 403 loadFailed suppressions, optionally retiring them for later tracks."""
        if retire:
            for carried in session.carried_load_failed_tracks:
                session.retired_tracks.append(carried)
        session.carried_load_failed_tracks.clear()

    @staticmethod
    def _retire_active_track_locked(session: GuildSession, entry: MusicEntry | None = None) -> None:
        """Record the ending track so late events after the next track starts are ignored."""
        if entry is not None and entry.track is not None:
            session.retired_tracks.append(entry.track)
        if session.active_lavalink_track is not None:
            session.retired_tracks.append(session.active_lavalink_track)
        session.active_playback_token = 0
        session.active_lavalink_track = None

    @staticmethod
    def _unretire_candidate_tracks_locked(
        session: GuildSession,
        candidate: _Late403RetryCandidate,
    ) -> None:
        """Remove a candidate's track(s) from retired_tracks before replaying it as a retry."""
        kept = [
            old
            for old in session.retired_tracks
            if not tracks_match(old, candidate.entry.track)
            and (
                candidate.lavalink_track is None
                or not tracks_match(old, candidate.lavalink_track)
            )
        ]
        session.retired_tracks.clear()
        session.retired_tracks.extend(kept)

    async def _try_schedule_late_403_retry(
        self,
        session: GuildSession,
        player,
        track,
    ) -> bool:
        """Schedule a retry when a matching HTTP 403 arrives after the track-end decision ran."""
        if track is None or getattr(self, "_unloading", False):
            return False
        async with session.lock:
            if session.current_entry is not None:
                return False
            candidate = session.late_403_candidate
            if candidate is None:
                return False
            if (self._clock() - candidate.created_at) >= TRACK_HTTP_403_LATE_CANDIDATE_TTL_SECONDS:
                session.late_403_candidate = None
                return False
            matched = tracks_match(track, candidate.entry.track) or (
                candidate.lavalink_track is not None
                and tracks_match(track, candidate.lavalink_track)
            )
            if not matched:
                return False

            guild = getattr(candidate.entry.ctx, "guild", None)
            active_player = self._get_player(guild) if guild is not None else None
            if active_player is None:
                active_player = player
            radio_active = session.radio is not None and not session.radio.stopping
            paused = bool(getattr(active_player, "paused", False)) if active_player is not None else False
            playing = bool(getattr(active_player, "playing", False)) if active_player is not None else False
            voice_dead = (
                self._voice_is_dead(guild, active_player)
                if guild is not None
                else active_player is None
            )
            blocked = (
                session.halt
                or session.node_disconnected
                or session.user_skipped
                or session.resume_entry is not None
                or session.pending_late_403_retry is not None
                or radio_active
                or paused
                or playing
                or voice_dead
                or session.mode_generation != candidate.mode_generation
            )
            if blocked:
                session.late_403_candidate = None
                log.info(
                    "Skipping late HTTP 403 retry for %r in guild %s "
                    "(halt=%s, node_lost=%s, skipped=%s, radio=%s, paused=%s, playing=%s, voice_dead=%s)",
                    entry_display_title(candidate.entry),
                    session.guild_id,
                    session.halt,
                    session.node_disconnected,
                    session.user_skipped,
                    radio_active,
                    paused,
                    playing,
                    voice_dead,
                )
                return True

            if candidate.retry_count >= TRACK_HTTP_403_MAX_RETRIES:
                session.late_403_candidate = None
                log.warning(
                    "HTTP 403 retries exhausted (%d/%d) for %r in guild %s; not replaying late 403",
                    candidate.retry_count,
                    TRACK_HTTP_403_MAX_RETRIES,
                    entry_display_title(candidate.entry),
                    session.guild_id,
                )
                return True

            session.late_403_candidate = None
            if candidate.had_failure_count_incremented and candidate.failure_count_key is not None:
                if candidate.prev_failure_count:
                    session.track_failure_counts[candidate.failure_count_key] = candidate.prev_failure_count
                else:
                    session.track_failure_counts.pop(candidate.failure_count_key, None)
            self._unretire_candidate_tracks_locked(session, candidate)
            next_retry_count = candidate.retry_count + 1
            session.pending_late_403_retry = _PendingLate403Retry(
                entry=candidate.entry,
                retry_count=next_retry_count,
                requeued=candidate.requeued,
            )
            session.late_403_retry_event.set()
            log.info(
                "Retrying %r after late HTTP 403 (retry %d/%d) in guild %s (end_reason=%s)",
                entry_display_title(candidate.entry),
                next_retry_count,
                TRACK_HTTP_403_MAX_RETRIES,
                session.guild_id,
                candidate.end_reason,
            )
            self._ensure_player_task(session)
            return True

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

    async def _resolve_tuning_track(self) -> wavelink.Playable | None:
        """Resolve the local radio-tuning static clip as a raw Lavalink identifier."""
        path = _radio_tuning_sound_path()
        if not path.is_file():
            log.warning("Radio tuning sound file missing: %s", path)
            return None
        try:
            result = await wavelink.Playable.search(str(path), source=None)
        except Exception as exc:
            log.warning("Could not load radio tuning sound %s: %s", path, exc)
            return None
        track = result if isinstance(result, wavelink.Playable) else first_loaded_track(result)
        if track is None:
            log.warning("Radio tuning sound %s returned no playable tracks", path)
        return track

    async def _fetch_radio_title(self, station: RadioStation) -> str | None:
        """Fetch the current song title for a radio station (silent None on failure)."""
        return await fetch_radio_song_title(station.url)

    async def _wait_radio_title_poll(self, event: asyncio.Event, seconds: float) -> bool:
        """Wait for `event` or `seconds` using `_title_sleep` so title polls stay isolated."""
        if event.is_set():
            return True
        sleep_fn = getattr(self, "_title_sleep", asyncio.sleep)
        waiter = asyncio.create_task(event.wait())
        sleeper = asyncio.create_task(sleep_fn(seconds))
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

    @staticmethod
    def _cancel_radio_title_task_nowait(
        session: GuildSession | None,
        radio: RadioState | None = None,
    ) -> list[asyncio.Task]:
        """Cancel any active radio title-updater task(s) and return tasks safe to await."""
        current = asyncio.current_task()
        to_await: list[asyncio.Task] = []
        seen: set[int] = set()
        candidates = []
        if session is not None and getattr(session, "radio_title_task", None) is not None:
            candidates.append(session.radio_title_task)
            session.radio_title_task = None
        if radio is not None and getattr(radio, "title_task", None) is not None:
            candidates.append(radio.title_task)
            radio.title_task = None
        for task in candidates:
            if id(task) in seen:
                continue
            seen.add(id(task))
            if task is current:
                continue
            if not task.done():
                task.cancel()
                to_await.append(task)
        return to_await

    async def _cancel_radio_title_task(
        self,
        session: GuildSession | None,
        radio: RadioState | None = None,
    ) -> None:
        tasks_to_await = self._cancel_radio_title_task_nowait(session, radio)
        for task in tasks_to_await:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                log.debug("Radio title updater task ended with error during cancel", exc_info=True)

    def _start_radio_title_updater(
        self,
        session: GuildSession,
        radio: RadioState,
        expected_generation: int,
    ) -> asyncio.Task | None:
        """Ensure at most one title-updater task per guild is running for `radio`."""
        self._cancel_radio_title_task_nowait(session, radio)
        if not station_supports_live_titles(radio.station.url):
            return None
        task = asyncio.create_task(
            self._run_radio_title_updater(session, radio, expected_generation),
            name=f"pooperscooper-radio-title-{session.guild_id}",
        )
        radio.title_task = task
        session.radio_title_task = task
        return task

    def _radio_title_fetch_lock(self, guild_id: int) -> asyncio.Lock:
        locks = getattr(self, "_radio_title_fetch_locks", None)
        if locks is None:
            locks = {}
            self._radio_title_fetch_locks = locks
        lock = locks.get(guild_id)
        if lock is None:
            lock = asyncio.Lock()
            locks[guild_id] = lock
        return lock

    async def _apply_radio_title_update(
        self,
        session: GuildSession,
        radio: RadioState,
        expected_generation: int,
        title: str | None,
    ) -> bool:
        guild_id = session.guild_id
        async with session.mode_lock:
            if (
                radio.stopping
                or session.radio is not radio
                or session.mode_generation != expected_generation
                or session.node_disconnected
            ):
                return False
            if title == radio.now_playing:
                return False
            self._ensure_np_state()
            message = self.current_np_message.get(guild_id)
            entry = self.current_np_entry.get(guild_id)
            current_view = self.current_np_view.get(guild_id)
            if message is None or entry is None or current_view is None:
                return False
            if getattr(entry, "radio_station", None) != radio.station:
                return False

            guild = getattr(radio.ctx, "guild", None) or getattr(message, "guild", None)
            player = self._get_player(guild) if guild is not None else None
            if player is None or (guild is not None and self._voice_is_dead(guild, player)):
                return False

            is_paused = bool(getattr(player, "paused", False))
            browse_category = getattr(current_view, "browse_category", None)
            candidate_entry = copy.copy(entry)
            candidate_entry.radio_now_playing = title
            view = NowPlayingView(
                self,
                candidate_entry,
                message,
                is_paused=is_paused,
                session=session,
                browse_category=browse_category,
            )
            self._release_np_view(guild_id)

        try:
            edited = await self._edit_np_card(
                guild_id,
                message,
                entry,
                view,
                remember=False,
                restore_on_http_error=True,
                fallback_entry=entry,
                fallback_is_paused=is_paused,
                fallback_session=session,
                fallback_browse_category=browse_category,
            )
        except asyncio.CancelledError:
            raise
        except discord.NotFound:
            return False
        except discord.HTTPException as exc:
            log.warning("Could not update radio song title on card in guild %s: %s", guild_id, exc)
            return False
        except Exception:
            _stop_superseded_view(view)
            self._restore_np_view_on_edit_failure(
                guild_id,
                message,
                entry,
                is_paused=is_paused,
                session=session,
                browse_category=browse_category,
            )
            log.exception("Unexpected error updating radio song title on card in guild %s", guild_id)
            return False

        async with session.mode_lock:
            still_valid = (
                not radio.stopping
                and session.radio is radio
                and session.mode_generation == expected_generation
                and not session.node_disconnected
                and self.current_np_message.get(guild_id) is message
                and self.current_np_entry.get(guild_id) is entry
                and self.current_np_view.get(guild_id) is None
            )
            if not still_valid:
                _stop_superseded_view(view)
                return False
            entry.radio_now_playing = title
            view.entry = entry
            radio.now_playing = title
            self._remember_np(guild_id, edited, entry, view)
            log.info(
                "Updated radio card title in guild %s for %r: %r",
                guild_id,
                radio.station.name,
                title,
            )
            return True

    async def _run_radio_title_updater(
        self,
        session: GuildSession,
        radio: RadioState,
        expected_generation: int,
    ) -> None:
        """Poll live station metadata every ~30s and update the radio card when changed."""
        current_task = asyncio.current_task()
        last_edit_at: float | None = None
        fetch_lock = self._radio_title_fetch_lock(session.guild_id)
        try:
            while not radio.stopping and not radio.stop_event.is_set():
                if (
                    session.radio is not radio
                    or session.mode_generation != expected_generation
                    or session.node_disconnected
                ):
                    break

                async with fetch_lock:
                    if (
                        radio.stopping
                        or radio.stop_event.is_set()
                        or session.radio is not radio
                        or session.mode_generation != expected_generation
                        or session.node_disconnected
                    ):
                        break
                    try:
                        title = await self._fetch_radio_title(radio.station)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        log.warning(
                            "Radio title fetch failed for %r in guild %s: %s",
                            radio.station.name,
                            session.guild_id,
                            exc,
                        )
                        title = None

                if (
                    radio.stopping
                    or radio.stop_event.is_set()
                    or session.radio is not radio
                    or session.mode_generation != expected_generation
                    or session.node_disconnected
                ):
                    break

                if title != radio.now_playing:
                    now = self._clock()
                    if last_edit_at is None or (now - last_edit_at) >= RADIO_TITLE_MIN_EDIT_INTERVAL_SECONDS:
                        edited = await self._apply_radio_title_update(
                            session,
                            radio,
                            expected_generation,
                            title,
                        )
                        if edited:
                            last_edit_at = self._clock()

                stopped = await self._wait_radio_title_poll(radio.stop_event, RADIO_TITLE_POLL_SECONDS)
                if stopped:
                    break
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Radio title updater stopped unexpectedly in guild %s", session.guild_id)
        finally:
            if radio.title_task is current_task:
                radio.title_task = None
            if getattr(session, "radio_title_task", None) is current_task:
                session.radio_title_task = None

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
        session = self._sessions.get(guild.id)
        if session is not None:
            await self._cancel_radio_title_task(session, session.radio)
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
        if player is not None and (getattr(player, "playing", False) or getattr(player, "paused", False)):
            try:
                await player.stop()
            except Exception:
                log.exception("Failed to stop radio playback in guild %s", guild.id)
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
            radio.resume_event.set()
            radio.task = None
        await self._cancel_radio_title_task(session, radio)
        if disconnect:
            guild = getattr(radio.ctx, "guild", None)
            if guild is not None:
                await self._disconnect_radio_voice(guild)
                await self.invalidate_current_np(guild.id)
                await self.refresh_music_presence()

    async def _stop_radio(
        self,
        guild: discord.Guild,
        *,
        disconnect: bool = True,
        radio: RadioState | None = None,
    ) -> bool:
        """Stop an active radio stream in `guild`. Leaves voice when `disconnect` is True.

        When `radio` is provided, only stops that specific RadioState instance and
        does nothing if a newer radio has replaced it.
        """
        session = self._sessions.get(guild.id)
        if session is None or session.radio is None:
            return False
        async with session.lock:
            current_radio = session.radio
            if current_radio is None:
                return False
            if radio is not None and current_radio is not radio:
                return False
            target = current_radio
            target.disconnect_on_exit = False
            target.stopping = True
            target.stop_event.set()
            target.stream_ended.set()
            target.resume_event.set()
            task = target.task
            session.radio = None
            session.mode_generation += 1

        await self._cancel_radio_title_task(session, target)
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
        session = self._sessions.get(guild.id)
        if session is None or session.radio is not radio or radio.stopping:
            return
        radio.stopping = True
        await self._notify_radio_idle(radio)
        async with session.mode_lock:
            await self._stop_radio(guild, disconnect=True, radio=radio)

    async def _stop_queue_for_radio(self, guild: discord.Guild) -> None:
        """Clear queue mode and halt any in-flight track without dropping voice."""
        session = self._session(guild.id)
        async with session.lock:
            session.reset_modes()
            session.drain()
            session.alone_notice_sent = False
            in_flight = session.current_entry is not None
            session.halt = in_flight
            session.mode_generation += 1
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
            session.resume_entry = None
            session.resume_lavalink_track = None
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

    async def _wait_radio_tuning(
        self,
        session: GuildSession,
        radio: RadioState,
    ) -> bool:
        """Wait for the radio tuning static clip to finish, with a safety timeout.

        Returns True when radio should stop (stopping, superseded, node lost,
        voice dead, or idle), or False when it is time to start the station.
        """
        guild = radio.ctx.guild
        remaining = RADIO_TUNING_TIMEOUT_SECONDS
        while not radio.stopping and session.radio is radio and not session.node_disconnected:
            player = self._get_player(guild)
            if player is None or self._voice_is_dead(guild, player):
                return True

            channel = getattr(player, "channel", None)
            if self._radio_idle_expired(radio, channel):
                await self._notify_radio_idle(radio)
                return True

            if radio.stream_ended.is_set():
                return False

            if getattr(player, "paused", False):
                if await self._wait_radio_unpaused(session, radio):
                    return True
                continue

            if remaining <= 0:
                log.warning(
                    "Radio tuning clip timed out after %.1fs for %r in guild %s; starting station",
                    RADIO_TUNING_TIMEOUT_SECONDS,
                    radio.station.name,
                    session.guild_id,
                )
                return False

            before = self._clock()
            ended = await self._wait_event_or_watch(radio.stream_ended, remaining)
            if radio.stopping or session.radio is not radio or session.node_disconnected:
                return True
            if ended:
                return False

            player = self._get_player(guild)
            if player is None or self._voice_is_dead(guild, player):
                return True
            if getattr(player, "paused", False):
                continue

            elapsed = max(0.0, self._clock() - before)
            remaining -= elapsed if elapsed > 0 else remaining
            if remaining <= 0:
                log.warning(
                    "Radio tuning clip timed out after %.1fs for %r in guild %s; starting station",
                    RADIO_TUNING_TIMEOUT_SECONDS,
                    radio.station.name,
                    session.guild_id,
                )
                return False

            if not getattr(player, "playing", False):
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
            if radio.stopping or session.radio is not radio or session.node_disconnected:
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

    async def _finish_aborted_interaction(
        self,
        ctx,
        *,
        interaction: discord.Interaction | None = None,
        notice: str = "Playback changed before this could start.",
    ) -> None:
        """Resolve a deferred slash command that aborted before starting playback."""
        if interaction is None and isinstance(ctx, ChannelContext):
            return
        inter = interaction if interaction is not None else getattr(ctx, "interaction", None)
        if inter is None:
            return
        response = getattr(inter, "response", None)
        is_done = getattr(response, "is_done", None)
        if callable(is_done) and not is_done():
            return
        try:
            await ctx.send(notice, allowed_mentions=NO_MENTIONS)
        except discord.HTTPException:
            delete_orig = getattr(inter, "delete_original_response", None)
            if callable(delete_orig):
                try:
                    await delete_orig()
                except discord.HTTPException:
                    pass

    async def _wait_radio_unpaused(
        self,
        session: GuildSession,
        radio: RadioState,
    ) -> bool:
        """Wait while radio player is paused before reconnecting.

        Returns True when radio should stop (stopping, node lost, voice dead, or idle).
        """
        guild = radio.ctx.guild
        while not radio.stopping and session.radio is radio and not session.node_disconnected:
            player = self._get_player(guild)
            if player is None or self._voice_is_dead(guild, player):
                return True
            channel = getattr(player, "channel", None)
            if self._radio_idle_expired(radio, channel):
                await self._notify_radio_idle(radio)
                return True
            if not getattr(player, "paused", False):
                return False
            radio.resume_event.clear()
            if not getattr(player, "paused", False):
                return False
            await self._wait_event_or_watch(radio.resume_event, RADIO_WATCH_SECONDS)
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

                    if getattr(player, "paused", False):
                        if await self._wait_radio_unpaused(session, radio):
                            break
                        player = self._get_player(guild)
                        if player is None or self._voice_is_dead(guild, player):
                            log.warning("Voice connection lost during radio in guild %s", session.guild_id)
                            break

                    channel = getattr(player, "channel", None)
                    if self._radio_idle_expired(radio, channel):
                        await self._notify_radio_idle(radio)
                        break

                    if radio.pending_station_track is not None:
                        track = radio.pending_station_track
                        radio.pending_station_track = None
                    else:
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
                        entry = MusicEntry(
                            track,
                            radio.ctx,
                            radio_station=radio.station,
                            radio_now_playing=radio.now_playing,
                        )
                        card = await self.present_now_playing(entry, session=session)
                        radio.card_shown = card is not None
                        if radio.card_shown and radio.title_task is None and not radio.stopping:
                            self._start_radio_title_updater(session, radio, session.mode_generation)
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

                if radio.in_tuning:
                    stop_now = await self._wait_radio_tuning(session, radio)
                else:
                    stop_now = await self._wait_radio_stream(session, radio, current_started_at)
                if stop_now or radio.stopping or session.radio is not radio:
                    break

                if radio.in_tuning:
                    radio.in_tuning = False
                    continue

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

    async def _play_radio_with_tuning(
        self,
        player,
        session: GuildSession,
        radio: RadioState,
        station_track: wavelink.Playable,
        tuning_track: wavelink.Playable | None,
    ) -> None:
        """Play the tuning static clip before `station_track`, falling back on error."""
        await self._apply_volume(player, session)
        if getattr(player, "paused", False):
            await player.pause(False)
        if tuning_track is not None:
            try:
                await player.play(tuning_track)
            except Exception as exc:
                log.warning(
                    "Could not play radio tuning sound for %r in guild %s; falling back to station: %s",
                    radio.station.name,
                    session.guild_id,
                    exc,
                )
            else:
                radio.track = tuning_track
                radio.pending_station_track = station_track
                radio.in_tuning = True
                radio.stream_ended.clear()
                return
        await player.play(station_track)
        radio.track = station_track
        radio.pending_station_track = None
        radio.in_tuning = False
        radio.stream_ended.clear()

    async def _start_radio(
        self,
        ctx,
        station: RadioStation,
        *,
        entry_ctx=None,
        expected_generation: int | None = None,
        interaction: discord.Interaction | None = None,
    ) -> bool:
        """Start a nonstop radio stream in `ctx.guild` without touching the music queue."""
        guild = ctx.guild
        session = self._session(guild.id)
        gen = session.mode_generation if expected_generation is None else expected_generation
        player = self._get_player(guild)
        if player is None:
            embed = discord.Embed(
                title="Error",
                description="Could not connect to your voice channel.",
                colour=discord.Colour.red(),
            )
            await ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)
            return False

        track, tuning_track = await asyncio.gather(
            self._resolve_radio_track(station.url),
            self._resolve_tuning_track(),
        )

        aborted_before_play = False
        async with session.mode_lock:
            if (
                session.mode_generation != gen
                or self._queue_active(guild)
                or self._radio_active(guild.id)
            ):
                log.info(
                    "Aborting radio start for %r in guild %s; mode changed or stopped during resolve",
                    station.name,
                    guild.id,
                )
                aborted_before_play = True
            else:
                player = self._get_player(guild)
                if player is None or self._voice_is_dead(guild, player):
                    log.info(
                        "Aborting radio start for %r in guild %s; voice connection no longer valid",
                        station.name,
                        guild.id,
                    )
                    aborted_before_play = True
                elif track is None:
                    embed = discord.Embed(
                        title="Error",
                        description=f"Couldn't load **{_plain(station.name)}**. Try again in a moment.",
                        colour=discord.Colour.red(),
                    )
                    try:
                        await ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)
                    except discord.HTTPException:
                        log.warning("Could not send radio load error in guild %s", guild.id)
                    if not self._queue_active(guild) and not self._radio_active(guild.id):
                        await self._disconnect_radio_voice(guild)
                    return False
                else:
                    idle_seconds = radio_idle_seconds_for(_guild_config(guild.id))
                    owner = entry_ctx if entry_ctx is not None else ChannelContext(ctx)
                    radio = RadioState(station, owner, idle_seconds=idle_seconds)

                    try:
                        await self._play_radio_with_tuning(player, session, radio, track, tuning_track)
                    except Exception as exc:
                        log.warning("Could not start radio %r in guild %s: %s", station.name, guild.id, exc)
                        embed = discord.Embed(
                            title="Error",
                            description=f"Couldn't play **{_plain(station.name)}** right now.",
                            colour=discord.Colour.red(),
                        )
                        try:
                            await ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)
                        except discord.HTTPException:
                            log.warning("Could not send radio play error in guild %s", guild.id)
                        if not self._queue_active(guild) and not self._radio_active(guild.id):
                            await self._disconnect_radio_voice(guild)
                        return False

                    started_at = self._clock()
                    radio.started = True
                    async with session.lock:
                        session.mode_generation += 1
                        radio_gen = session.mode_generation
                        session.radio = radio
                        session.clear_late_403_state()
                    session.http_403_wait_event.set()
                    session.late_403_retry_event.set()

        if aborted_before_play:
            await self._finish_aborted_interaction(ctx, interaction=interaction)
            return False

        entry = MusicEntry(track, owner, radio_station=station)
        card = await self.present_now_playing(entry, session=session)

        aborted_after_card = False
        async with session.mode_lock:
            current_player = self._get_player(guild)
            if (
                session.mode_generation != radio_gen
                or session.radio is not radio
                or radio.stopping
                or current_player is None
                or self._voice_is_dead(guild, current_player)
            ):
                log.info(
                    "Aborting radio start for %r in guild %s; stopped during now-playing card",
                    station.name,
                    guild.id,
                )
                async with session.lock:
                    if session.radio is radio:
                        session.radio = None
                    radio.stopping = True
                    radio.stop_event.set()
                    radio.stream_ended.set()
                    radio.resume_event.set()
                if card is not None and self.current_np_message.get(guild.id) is card:
                    await self.invalidate_current_np(guild.id, entry)
                aborted_after_card = True
            else:
                radio.card_shown = card is not None
                await self.refresh_music_presence()
                channel = getattr(current_player, "channel", None)
                if channel is not None and getattr(self, "voice_status", None) is not None and not radio.stopping:
                    self._schedule_voice_status(channel, _RadioStatusTrack(station.name))

                radio.task = asyncio.create_task(
                    self._run_radio(session, radio, already_playing=True, started_at=started_at),
                    name=f"pooperscooper-radio-{session.guild_id}",
                )
                if radio.card_shown:
                    self._start_radio_title_updater(session, radio, radio_gen)
                return True

        if aborted_after_card:
            await self._finish_aborted_interaction(ctx, interaction=interaction)
        return False

    async def _send_ephemeral(self, interaction: discord.Interaction, message: str) -> None:
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            log.warning("Could not send ephemeral radio notice")

    async def _retune_radio(
        self,
        interaction: discord.Interaction,
        station: RadioStation,
    ) -> bool:
        """Switch an active radio stream to `station` in place without leaving voice."""
        guild = interaction.guild
        if guild is None:
            return False
        if not interaction.response.is_done():
            await interaction.response.defer()
        session = self._sessions.get(guild.id)
        if session is None:
            await self._send_ephemeral(interaction, "Radio is no longer active.")
            return False

        error_msg: str | None = None
        async with session.mode_lock:
            if session.radio is None or session.radio.stopping or not self._radio_active(guild.id):
                error_msg = "Radio is no longer active."
            else:
                player = self._get_player(guild)
                if player is None or self._voice_is_dead(guild, player):
                    error_msg = "Voice connection is no longer active."
                else:
                    gen = session.mode_generation
                    old_radio = session.radio
        if error_msg is not None:
            await self._send_ephemeral(interaction, error_msg)
            return False

        track, tuning_track = await asyncio.gather(
            self._resolve_radio_track(station.url),
            self._resolve_tuning_track(),
        )
        if track is None:
            await self._send_ephemeral(
                interaction,
                f"Couldn't load **{_plain(station.name)}**. Keeping the current station playing.",
            )
            return False

        old_task: asyncio.Task | None = None
        error_msg = None
        async with session.mode_lock:
            if (
                session.mode_generation != gen
                or session.radio is not old_radio
                or old_radio.stopping
                or not self._radio_active(guild.id)
            ):
                log.info(
                    "Aborting radio retune to %r in guild %s; mode changed or stopped during resolve",
                    station.name,
                    guild.id,
                )
                error_msg = "Playback changed before the station could switch."
            else:
                player = self._get_player(guild)
                if player is None or self._voice_is_dead(guild, player):
                    error_msg = "Voice connection is no longer active."
                else:
                    tuner_ctx = _RadioInteractionContext(
                        interaction,
                        channel=getattr(interaction, "channel", None) or getattr(old_radio.ctx, "channel", None),
                    )
                    idle_seconds = radio_idle_seconds_for(_guild_config(guild.id))
                    new_radio = RadioState(station, tuner_ctx, idle_seconds=idle_seconds)
                    new_radio.card_shown = True

                    try:
                        await self._play_radio_with_tuning(player, session, new_radio, track, tuning_track)
                    except Exception as exc:
                        log.warning("Could not retune radio to %r in guild %s: %s", station.name, guild.id, exc)
                        error_msg = (
                            f"Couldn't play **{_plain(station.name)}** right now. "
                            "Keeping the current station playing."
                        )
                    else:
                        started_at = self._clock()
                        new_radio.started = True
                        async with session.lock:
                            session.mode_generation += 1
                            retune_gen = session.mode_generation
                            old_radio.disconnect_on_exit = False
                            old_radio.stopping = True
                            old_radio.stop_event.set()
                            old_radio.stream_ended.set()
                            old_radio.resume_event.set()
                            old_task = old_radio.task
                            session.radio = new_radio

        if error_msg is not None:
            await self._send_ephemeral(interaction, error_msg)
            return False

        await self._cancel_radio_title_task(session, old_radio)
        current_task = asyncio.current_task()
        if old_task is not None and old_task is not current_task and not old_task.done():
            old_task.cancel()
            try:
                await old_task
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("Old radio task failed while retuning in guild %s", guild.id)

        entry = MusicEntry(track, tuner_ctx, radio_station=station, radio_tuned=True)
        card = await self.present_now_playing(entry, session=session)

        aborted_after_card = False
        need_invalidate = False
        async with session.mode_lock:
            current_player = self._get_player(guild)
            if (
                session.mode_generation != retune_gen
                or session.radio is not new_radio
                or new_radio.stopping
                or current_player is None
                or self._voice_is_dead(guild, current_player)
            ):
                log.info(
                    "Aborting radio retune to %r in guild %s; stopped during now-playing card",
                    station.name,
                    guild.id,
                )
                async with session.lock:
                    if session.radio is new_radio:
                        session.radio = None
                    new_radio.stopping = True
                    new_radio.stop_event.set()
                    new_radio.stream_ended.set()
                    new_radio.resume_event.set()
                need_invalidate = card is not None and self.current_np_message.get(guild.id) is card
                aborted_after_card = True
            else:
                new_radio.card_shown = card is not None
                channel = getattr(current_player, "channel", None)
                if channel is not None and getattr(self, "voice_status", None) is not None and not new_radio.stopping:
                    self._schedule_voice_status(channel, _RadioStatusTrack(station.name))
                new_radio.task = asyncio.create_task(
                    self._run_radio(session, new_radio, already_playing=True, started_at=started_at),
                    name=f"pooperscooper-radio-{session.guild_id}",
                )
                if new_radio.card_shown:
                    self._start_radio_title_updater(session, new_radio, retune_gen)

        if aborted_after_card:
            if need_invalidate:
                await self.invalidate_current_np(guild.id, entry)
            return False

        await self.refresh_music_presence()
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
    async def on_wavelink_track_start(self, payload: wavelink.TrackStartEventPayload):
        guild_id = self._guild_id_from_player(payload.player)
        if guild_id is None:
            return
        session = self._sessions.get(guild_id)
        if session is None or session.active_playback_token == 0:
            return
        track = getattr(payload, "track", None)
        if track is not None:
            session.active_lavalink_track = track

    @commands.Cog.listener()
    async def on_wavelink_track_end(self, payload: wavelink.TrackEndEventPayload):
        if not end_event_applies(payload.reason):
            return
        guild_id = self._guild_id_from_player(payload.player)
        track = getattr(payload, "track", None)
        if self._signal_radio(guild_id, track, check_track=True):
            return
        session = self._sessions.get(guild_id) if guild_id is not None else None
        if session is not None:
            reason = getattr(payload, "reason", None)
            original = getattr(payload, "original", None)
            if (
                reason == "loadFailed"
                and session.suppressed_load_failed_track is not None
                and session.suppressed_load_failed_token > 0
                and session.active_playback_token == session.suppressed_load_failed_token
                and (track is None or tracks_match(track, session.suppressed_load_failed_track))
            ):
                session.last_end_reason = reason
                session.suppressed_load_failed_track = None
                session.suppressed_load_failed_token = 0
                return
            if (
                reason == "loadFailed"
                and session.carried_load_failed_tracks
                and self._consume_carried_load_failed(session, track)
            ):
                return
            if (
                reason == "stopped"
                and session.suppressed_stopped_tracks
                and session.suppressed_stopped_token > 0
                and session.active_playback_token == session.suppressed_stopped_token
                and self._matches_suppressed_stopped(track, original, session.suppressed_stopped_tracks)
            ):
                session.suppressed_stopped_tracks = ()
                session.suppressed_stopped_token = 0
                return
            if self._is_late_end_for_old_track(
                session,
                track,
                original,
            ):
                current_track = (
                    session.current_entry.track if session.current_entry is not None else None
                )
                log.info(
                    "Ignoring late track end in guild %s (reason=%s, ended=%r [%s], current=%r)",
                    guild_id,
                    reason,
                    getattr(track, "title", None),
                    getattr(track, "identifier", None),
                    getattr(current_track, "title", None),
                )
                return
            if session.active_playback_token > 0 and session.signaled_playback_token == session.active_playback_token:
                if reason == "loadFailed":
                    session.last_end_reason = reason
                return
            session.last_end_reason = reason
        self._signal_guild(guild_id)

    @commands.Cog.listener()
    async def on_wavelink_track_exception(self, payload: wavelink.TrackExceptionEventPayload):
        log.error("Track exception: %s", payload.exception)
        guild_id = self._guild_id_from_player(payload.player)
        track = getattr(payload, "track", None)
        if self._signal_radio(guild_id, track, check_track=True):
            return
        session = self._sessions.get(guild_id) if guild_id is not None else None
        is_403 = is_http_403_track_exception(getattr(payload, "exception", None))
        token: int | None = None
        if session is not None:
            if session.current_entry is not None:
                if self._is_late_end_for_old_track(session, track):
                    current_track = session.current_entry.track
                    log.info(
                        "Ignoring late track exception for old track in guild %s "
                        "(exception=%r [%s], current=%r [%s])",
                        guild_id,
                        getattr(track, "title", None),
                        getattr(track, "identifier", None),
                        getattr(current_track, "title", None),
                        getattr(current_track, "identifier", None),
                    )
                    return
                token = session.active_playback_token or None
                session.had_track_exception = True
                if is_403:
                    session.had_http_403_exception = True
                session.http_403_wait_event.set()
                if (
                    track is not None
                    and session.active_playback_token > 0
                    and session.last_end_reason is None
                ):
                    session.suppressed_load_failed_track = track
                    session.suppressed_load_failed_token = session.active_playback_token
                self._signal_guild(guild_id, token=token)
                return

            if is_403 and await self._try_schedule_late_403_retry(session, payload.player, track):
                return

            current_track = (
                session.current_entry.track if session.current_entry is not None else None
            )
            log.info(
                "Ignoring late track exception for old track in guild %s "
                "(exception=%r [%s], current=%r [%s])",
                guild_id,
                getattr(track, "title", None),
                getattr(track, "identifier", None),
                getattr(current_track, "title", None),
                getattr(current_track, "identifier", None),
            )
            return
        self._signal_guild(guild_id, token=token)

    @commands.Cog.listener()
    async def on_wavelink_track_stuck(self, payload: wavelink.TrackStuckEventPayload):
        log.warning(
            "Track stuck after %sms: %s",
            payload.threshold,
            getattr(payload.track, "title", payload.track),
        )
        player = payload.player
        guild_id = self._guild_id_from_player(player)
        track = getattr(payload, "track", None)
        session = self._sessions.get(guild_id) if guild_id is not None else None
        if session is not None and session.radio is not None and not session.radio.stopping:
            if player is not None:
                try:
                    await player.stop()
                except Exception:
                    log.exception("Failed to stop stuck radio player in guild %s", guild_id)
            self._signal_radio(guild_id, track, check_track=True)
            return
        if session is not None and self._is_late_end_for_old_track(session, track):
            log.debug("Ignoring late track stuck event for old track in guild %s", guild_id)
            return
        token: int | None = None
        if session is not None:
            token = session.active_playback_token or None
            session.last_end_reason = "stuck"
            self._suppress_stopped_track(session, extra_track=track, token=token)
        if player is not None:
            try:
                await player.stop()
            except Exception:
                log.exception("Failed to stop stuck player in guild %s", guild_id)
        self._signal_guild(guild_id, token=token)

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

    def _affected_guilds_for_node(
        self,
        node,
        *,
        extra_players=(),
    ) -> dict[int, tuple[discord.Guild | None, wavelink.Player | None]]:
        """Map guild_id -> (guild, player) for players attached to `node`."""
        affected: dict[int, tuple[discord.Guild | None, wavelink.Player | None]] = {}
        node_id = getattr(node, "identifier", None)

        def _matches_node(player) -> bool:
            if node is None:
                return True
            pnode = getattr(player, "node", None)
            if pnode is None:
                return True
            if pnode is node:
                return True
            if node_id is not None and getattr(pnode, "identifier", None) == node_id:
                return True
            return False

        def _add_player(player, fallback_gid: int | None = None) -> None:
            guild = getattr(player, "guild", None)
            gid = getattr(guild, "id", None) if guild is not None else fallback_gid
            if gid is None:
                return
            if guild is None:
                bot = getattr(self, "bot", None)
                get_guild = getattr(bot, "get_guild", None)
                if callable(get_guild):
                    guild = get_guild(gid)
            affected[gid] = (guild, player)

        for player in extra_players or ():
            _add_player(player)

        node_players = getattr(node, "players", None) or {}
        if isinstance(node_players, dict):
            for gid, player in list(node_players.items()):
                _add_player(player, fallback_gid=gid)

        bot = getattr(self, "bot", None)
        for vc in list(getattr(bot, "voice_clients", ()) or ()):
            if isinstance(vc, wavelink.Player) and _matches_node(vc):
                _add_player(vc)

        for gid, session in list(self._sessions.items()):
            if gid in affected:
                continue
            active = (
                (session.radio is not None and not session.radio.stopping)
                or session.current_entry is not None
                or session.resume_entry is not None
                or session.running
                or not session.music_queue.empty()
                or (session.repeat_enabled and session.repeated_entry is not None)
            )
            if not active:
                continue
            guild = None
            get_guild = getattr(bot, "get_guild", None) if bot is not None else None
            if callable(get_guild):
                guild = get_guild(gid)
            if guild is None and session.radio is not None:
                guild = getattr(session.radio.ctx, "guild", None)
            if guild is None:
                active_entry = session.current_entry or session.resume_entry
                if active_entry is not None:
                    guild = getattr(active_entry.ctx, "guild", None)
            player = self._get_player(guild) if guild is not None else None
            if player is not None and not _matches_node(player):
                continue
            affected[gid] = (guild, player)

        return affected

    def _snapshot_guild_recovery(
        self,
        guild_id: int,
        guild: discord.Guild | None,
        player: wavelink.Player | None,
    ) -> _NodeRecovery | None:
        session = self._sessions.get(guild_id)
        channel = getattr(player, "channel", None) if player is not None else None
        if channel is None and guild is not None:
            me = getattr(guild, "me", None)
            channel = getattr(getattr(me, "voice", None), "channel", None)

        if session is not None and session.radio is not None and not session.radio.stopping:
            radio = session.radio
            resolved_guild = guild or getattr(radio.ctx, "guild", None)
            if resolved_guild is not None and channel is not None:
                return _NodeRecovery(
                    guild=resolved_guild,
                    channel=channel,
                    mode="radio",
                    generation=session.mode_generation,
                    radio_station=radio.station,
                    radio_ctx=radio.ctx,
                    radio_track=radio.track,
                )
            return None

        if session is not None:
            active_entry = session.current_entry or session.resume_entry
            if (
                active_entry is not None
                or session.running
                or not session.music_queue.empty()
                or (session.repeat_enabled and session.repeated_entry is not None)
            ):
                resolved_guild = guild or (
                    getattr(active_entry.ctx, "guild", None)
                    if active_entry is not None
                    else None
                )
                if resolved_guild is not None and channel is not None:
                    return _NodeRecovery(
                        guild=resolved_guild,
                        channel=channel,
                        mode="queue",
                        generation=session.mode_generation,
                        current_entry=active_entry,
                        active_lavalink_track=(
                            session.active_lavalink_track or session.resume_lavalink_track
                        ),
                    )
                return None

        if guild is not None and channel is not None:
            gen = session.mode_generation if session is not None else 0
            return _NodeRecovery(
                guild=guild,
                channel=channel,
                mode="idle",
                generation=gen,
            )
        return None

    def _handle_node_lost(self, node, *, extra_players=()) -> None:
        """Record affected guilds and wake any waiting radio/queue tasks."""
        affected = self._affected_guilds_for_node(node, extra_players=extra_players)
        for gid, (guild, player) in affected.items():
            try:
                session = self._session(gid)
                if session.pending_node_recovery is None:
                    session.pending_node_recovery = self._snapshot_guild_recovery(gid, guild, player)
                session.node_disconnected = True
                session.clear_late_403_state()
                radio = session.radio
                if radio is not None:
                    radio.disconnect_on_exit = False
                    radio.stream_ended.set()
                    radio.stop_event.set()
                    radio.resume_event.set()
                self._cancel_radio_title_task_nowait(session, radio)
                session.next_song.set()
                session.http_403_wait_event.set()
                session.late_403_retry_event.set()
                session.queue_ready.set()
            except Exception:
                log.exception("Failed handling node loss for guild %s", gid)

    async def _cancel_and_await_player_task(self, session: GuildSession) -> None:
        """Ensure any exiting queue task has stopped before node recovery proceeds."""
        async with session.lock:
            task = session.task
        current = asyncio.current_task()
        if task is None or task is current or task.done():
            return
        session.next_song.set()
        session.queue_ready.set()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("Old music player task failed during recovery in guild %s", session.guild_id)

    async def _cancel_and_await_radio_task(self, session: GuildSession) -> None:
        """Ensure any exiting radio task has stopped without bumping mode_generation."""
        async with session.lock:
            radio = session.radio
            if radio is None:
                return
            radio.disconnect_on_exit = False
            radio.stopping = True
            radio.stop_event.set()
            radio.stream_ended.set()
            radio.resume_event.set()
            task = radio.task
            session.radio = None
        await self._cancel_radio_title_task(session, radio)
        current = asyncio.current_task()
        if task is not None and task is not current and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("Old radio task failed during recovery in guild %s", session.guild_id)

    async def _resume_guild_player(self, guild_id: int, recovery: _NodeRecovery) -> bool:
        """Re-attach queue or radio after on_wavelink_node_ready(resumed=True).

        Returns True when handled without dropping voice, or False to fall through
        to `_recover_guild_player`.
        """
        session = self._session(guild_id)
        guild = recovery.guild
        if guild is None:
            session.node_disconnected = False
            return True

        invalidate_idle_entry: MusicEntry | None = None
        async with session.mode_lock:
            if session.mode_generation != recovery.generation:
                session.node_disconnected = False
                log.info("Skipping node resume for guild %s; mode changed", guild_id)
                return True

            if recovery.mode == "idle":
                session.node_disconnected = False
                return True

            if recovery.mode == "queue":
                await self._cancel_and_await_player_task(session)
                player = self._get_player(guild)
                if player is None or self._needs_reconnect(guild, player):
                    return False
                still_playing = bool(
                    getattr(player, "playing", False) or getattr(player, "paused", False)
                )
                async with session.lock:
                    session.node_disconnected = False
                    if not session.halt:
                        if still_playing and recovery.current_entry is not None:
                            session.resume_entry = recovery.current_entry
                            session.resume_lavalink_track = recovery.active_lavalink_track
                            self._ensure_player_task(session)
                        else:
                            session.resume_entry = None
                            session.resume_lavalink_track = None
                            has_work = not session.music_queue.empty() or (
                                session.repeat_enabled and session.repeated_entry is not None
                            )
                            if has_work:
                                self._ensure_player_task(session)
                            elif recovery.current_entry is not None:
                                invalidate_idle_entry = recovery.current_entry
                if invalidate_idle_entry is not None:
                    await self.invalidate_current_np(guild_id, invalidate_idle_entry)
                    await self.refresh_music_presence()
                return True

            if recovery.mode == "radio":
                await self._cancel_and_await_radio_task(session)
                player = self._get_player(guild)
                still_playing = (
                    player is not None
                    and not self._needs_reconnect(guild, player)
                    and bool(getattr(player, "playing", False) or getattr(player, "paused", False))
                )
                if (
                    still_playing
                    and recovery.radio_station is not None
                    and recovery.radio_ctx is not None
                ):
                    idle_seconds = radio_idle_seconds_for(_guild_config(guild.id))
                    radio = RadioState(
                        recovery.radio_station,
                        recovery.radio_ctx,
                        idle_seconds=idle_seconds,
                    )
                    radio.track = recovery.radio_track or getattr(player, "current", None)
                    radio.started = True
                    radio.card_shown = True
                    radio.stream_ended.clear()
                    async with session.lock:
                        session.node_disconnected = False
                        session.radio = radio
                    radio.task = asyncio.create_task(
                        self._run_radio(session, radio, already_playing=True),
                        name=f"pooperscooper-radio-{session.guild_id}",
                    )
                    self._start_radio_title_updater(session, radio, session.mode_generation)
                    return True
                return False

            session.node_disconnected = False
            return True

    async def _resume_after_node_ready(self, node) -> None:
        pending: dict[int, _NodeRecovery] = {}
        for gid, session in list(self._sessions.items()):
            if session.pending_node_recovery is not None:
                pending[gid] = session.pending_node_recovery
                session.pending_node_recovery = None
            else:
                session.node_disconnected = False

        for gid, recovery in pending.items():
            try:
                handled = await self._resume_guild_player(gid, recovery)
                if not handled:
                    await self._recover_guild_player(gid, recovery)
            except Exception:
                session = self._sessions.get(gid)
                if session is not None:
                    session.node_disconnected = False
                log.exception("Failed resuming player for guild %s after node ready", gid)

    async def _recover_guild_player(self, guild_id: int, recovery: _NodeRecovery) -> None:
        """Drop stale voice client, reconnect to the same channel, and resume playback."""
        session = self._session(guild_id)
        guild = recovery.guild
        channel = recovery.channel
        if guild is None or channel is None:
            session.node_disconnected = False
            return

        radio_station: RadioStation | None = None
        radio_ctx = None
        recovery_gen = recovery.generation

        async with session.mode_lock:
            if session.mode_generation != recovery.generation:
                session.node_disconnected = False
                log.info("Skipping node recovery for guild %s; mode changed", guild_id)
                return

            if session.radio is not None:
                await self._stop_radio(guild, disconnect=False)
                recovery_gen = session.mode_generation

            await self._cancel_and_await_player_task(session)

            await self._drop_voice_client(guild)
            try:
                player = await channel.connect(
                    cls=ScooperPlayer,
                    self_deaf=True,
                    self_mute=False,
                )
            except Exception:
                session.node_disconnected = False
                log.exception(
                    "Failed to reconnect voice channel in guild %s after Lavalink node ready",
                    guild_id,
                )
                return

            if player is None:
                session.node_disconnected = False
                return
            await self._apply_volume(player, session)

            if recovery.mode == "queue":
                async with session.lock:
                    session.node_disconnected = False
                    if not session.halt:
                        has_work = not session.music_queue.empty() or (
                            session.repeat_enabled and session.repeated_entry is not None
                        )
                        if not has_work and recovery.current_entry is not None:
                            session.put(recovery.current_entry)
                            has_work = True
                        if has_work:
                            self._ensure_player_task(session)
                return

            session.node_disconnected = False
            if recovery.mode == "radio":
                radio_station = recovery.radio_station
                radio_ctx = recovery.radio_ctx

        if radio_station is not None and radio_ctx is not None:
            await self._start_radio(
                radio_ctx,
                radio_station,
                entry_ctx=radio_ctx,
                expected_generation=recovery_gen,
            )

    async def _recover_after_node_ready(self, node) -> None:
        to_recover: dict[int, _NodeRecovery] = {}
        for gid, session in list(self._sessions.items()):
            if session.pending_node_recovery is not None:
                to_recover[gid] = session.pending_node_recovery
                session.pending_node_recovery = None

        for gid, (guild, player) in self._affected_guilds_for_node(node).items():
            if gid in to_recover:
                continue
            snapshot = self._snapshot_guild_recovery(gid, guild, player)
            if snapshot is not None:
                to_recover[gid] = snapshot

        for gid, session in list(self._sessions.items()):
            if gid not in to_recover:
                session.node_disconnected = False

        for gid, recovery in to_recover.items():
            try:
                await self._recover_guild_player(gid, recovery)
            except Exception:
                session = self._sessions.get(gid)
                if session is not None:
                    session.node_disconnected = False
                log.exception("Failed recovering player for guild %s after node ready", gid)

    @commands.Cog.listener()
    async def on_wavelink_node_disconnected(self, payload: wavelink.NodeDisconnectedEventPayload) -> None:
        try:
            if getattr(self, "_unloading", False):
                return
            node = getattr(payload, "node", None)
            log.warning("Wavelink node disconnected: %r", node)
            self._handle_node_lost(node)
        except Exception:
            log.exception("Error in on_wavelink_node_disconnected")

    @commands.Cog.listener()
    async def on_wavelink_node_closed(
        self,
        node: wavelink.Node,
        disconnected: list[wavelink.Player] | None = None,
    ) -> None:
        try:
            if getattr(self, "_unloading", False):
                return
            log.warning("Wavelink node closed: %r (%d players)", node, len(disconnected or ()))
            self._handle_node_lost(node, extra_players=disconnected or ())
        except Exception:
            log.exception("Error in on_wavelink_node_closed")

    @commands.Cog.listener()
    async def on_wavelink_node_ready(self, payload: wavelink.NodeReadyEventPayload) -> None:
        try:
            if getattr(self, "_unloading", False):
                return
            node = getattr(payload, "node", None)
            resumed = bool(getattr(payload, "resumed", False))
            log.info("Wavelink node ready: %r (resumed=%s)", node, resumed)
            if resumed:
                await self._resume_after_node_ready(node)
                return
            await self._recover_after_node_ready(node)
        except Exception:
            log.exception("Error in on_wavelink_node_ready")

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
            session.active_playback_token = 0
            session.active_lavalink_track = None
            session.suppressed_load_failed_track = None
            session.suppressed_load_failed_token = 0
            self._clear_carried_load_failed_locked(session)
            session.task = None
            cancelling = current is not None and current.cancelling()
            if cancelling or session.node_disconnected:
                session.clear_late_403_state()
            pending = (
                not session.music_queue.empty()
                or (session.repeat_enabled and session.repeated_entry is not None)
                or session.pending_late_403_retry is not None
            )
            if pending and not cancelling and not session.node_disconnected:
                self._ensure_player_task(session)
            elif not cancelling and not session.node_disconnected:
                log.info("Music queue empty in guild %s", session.guild_id)
            went_idle = not pending and not cancelling and not session.node_disconnected
        if went_idle:
            await self.refresh_music_presence()

    async def _notify_repeated_track_failure(self, entry: MusicEntry, *, mode: str) -> None:
        title = _plain(flow_display(entry.track)[0] or "Unknown track")
        if mode == "repeat":
            action = "Disabled Repeat so playback doesn't keep retrying it."
        else:
            action = "Removed it from the loop so playback doesn't keep retrying it."
        embed = discord.Embed(
            title="Stopped retrying track",
            description=(
                f"**{title}** failed {TRACK_CONSECUTIVE_FAILURE_CAP} times in a row. "
                f"{action}"
            ),
            colour=discord.Colour.red(),
        )
        try:
            await entry.ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)
        except discord.HTTPException:
            log.warning("Could not send repeated failure notice for %r", title)

    async def _run_guild_player(self, session: GuildSession) -> None:
        """Play this server's queue until it is idle or the cog is unloaded."""
        retry_entry: MusicEntry | None = None
        retry_count = 0
        retry_requeued = False
        current_task = asyncio.current_task()
        async with session.lock:
            if session.task is None and current_task is not None:
                session.task = current_task
            session.running = True
        try:
            while True:
                resumed_track = False
                play_started_at: float | None = None
                is_retry = False
                is_late_retry = False
                async with session.lock:
                    pending_resume = session.resume_entry
                    pending_resume_lavalink = session.resume_lavalink_track
                    session.resume_entry = None
                    session.resume_lavalink_track = None
                    if pending_resume is not None:
                        session.clear_late_403_state()
                if pending_resume is not None:
                    retry_entry = None
                    retry_count = 0
                    retry_requeued = False
                    entry = pending_resume
                    lavalink_track = pending_resume_lavalink
                    resumed_track = True
                    requeued = bool(session.loop_enabled and not session.repeat_enabled)
                    player = self._get_player(entry.ctx.guild)
                    if player is None or self._voice_is_dead(entry.ctx.guild, player):
                        async with session.lock:
                            self._clear_carried_load_failed_locked(session)
                            if session.node_disconnected:
                                return
                        continue
                    async with session.lock:
                        self._clear_carried_load_failed_locked(session)
                        if session.node_disconnected:
                            return
                        if session.halt:
                            session.halt = False
                            session.current_entry = None
                            stopped = True
                        else:
                            stopped = False
                            session.current_entry = entry
                            session.playback_token += 1
                            token = session.playback_token
                            session.active_playback_token = token
                            session.signaled_playback_token = 0
                            session.active_lavalink_track = (
                                lavalink_track or getattr(player, "current", None)
                            )
                            session.last_end_reason = None
                            session.had_track_exception = False
                            session.had_http_403_exception = False
                            session.user_skipped = False
                            session.last_play_elapsed = 0.0
                            session.resumed_from_pause = False
                            session.suppressed_load_failed_track = None
                            session.suppressed_load_failed_token = 0
                            session.suppressed_stopped_tracks = ()
                            session.suppressed_stopped_token = 0
                            session.http_403_wait_event.clear()
                            session.late_403_candidate = None
                            session.next_song.clear()
                    if stopped:
                        await self.invalidate_current_np(session.guild_id, entry)
                        continue
                    if not (getattr(player, "playing", False) or getattr(player, "paused", False)):
                        async with session.lock:
                            self._retire_active_track_locked(session, entry)
                            session.current_entry = None
                        if not self._playback_will_continue(session):
                            await self.invalidate_current_np(session.guild_id, entry)
                        continue
                else:
                    if retry_entry is not None:
                        entry = retry_entry
                        requeued = retry_requeued
                        retry_entry = None
                        retry_requeued = False
                        is_retry = True
                    else:
                        pending_late_retry: _PendingLate403Retry | None = None
                        async with session.lock:
                            pending_late_retry = session.pending_late_403_retry
                            if pending_late_retry is not None:
                                session.pending_late_403_retry = None
                                session.late_403_retry_event.clear()
                        if pending_late_retry is not None:
                            entry = pending_late_retry.entry
                            retry_count = pending_late_retry.retry_count
                            requeued = pending_late_retry.requeued
                            is_retry = True
                            is_late_retry = True
                        else:
                            retry_count = 0
                            requeued = False
                            async with session.lock:
                                self._clear_carried_load_failed_locked(session)
                                if session.node_disconnected:
                                    return
                                if session.pending_late_403_retry is not None:
                                    continue
                                repeating = session.repeat_enabled and session.repeated_entry is not None
                                if session.music_queue.empty() and not repeating:
                                    return
                                # Queue is legitimately advancing to a new track: drop any old late-403 candidate.
                                session.late_403_candidate = None

                            entry = await self._get_entry(session)

                    skipped_retry = False
                    radio_started = False
                    async with session.lock:
                        if session.node_disconnected:
                            if is_retry:
                                self._retire_active_track_locked(session, entry)
                            self._clear_carried_load_failed_locked(session)
                            return
                        if session.halt:
                            session.halt = False
                            if is_retry:
                                self._retire_active_track_locked(session, entry)
                            self._clear_carried_load_failed_locked(session)
                            session.current_entry = None
                            abandoned = True
                        elif is_retry and session.user_skipped:
                            session.user_skipped = False
                            self._retire_active_track_locked(session, entry)
                            self._clear_carried_load_failed_locked(session)
                            session.current_entry = None
                            abandoned = False
                            skipped_retry = True
                        elif is_retry and session.radio is not None and not session.radio.stopping:
                            self._retire_active_track_locked(session, entry)
                            self._clear_carried_load_failed_locked(session)
                            session.current_entry = None
                            abandoned = False
                            radio_started = True
                        else:
                            session.current_entry = entry
                            abandoned = False
                    if radio_started:
                        retry_count = 0
                        continue
                    if skipped_retry:
                        retry_count = 0
                        if not self._playback_will_continue(session):
                            await self.invalidate_current_np(session.guild_id, entry)
                        continue
                    if abandoned:
                        if is_retry and requeued:
                            async with session.lock:
                                _discard_queued(session, entry)
                        retry_count = 0
                        await self.invalidate_current_np(session.guild_id, entry)
                        continue

                    if not await self._ensure_connected_for_entry(session, entry):
                        async with session.lock:
                            if is_retry:
                                self._retire_active_track_locked(session, entry)
                            self._clear_carried_load_failed_locked(session)
                        if session.node_disconnected:
                            return
                        retry_count = 0
                        await self._give_up_session(session, entry, "I couldn't join a voice channel, so I cleared the queue.")
                        continue

                    if await self._alone_in_channel(session, entry):
                        async with session.lock:
                            if is_retry:
                                self._retire_active_track_locked(session, entry)
                            self._clear_carried_load_failed_locked(session)
                        retry_count = 0
                        await self.invalidate_current_np(session.guild_id, entry)
                        continue

                    player = self._get_player(entry.ctx.guild)
                    if not player:
                        async with session.lock:
                            if is_retry:
                                self._retire_active_track_locked(session, entry)
                            self._clear_carried_load_failed_locked(session)
                        if session.node_disconnected:
                            return
                        retry_count = 0
                        log.error("No Wavelink player for guild %s", session.guild_id)
                        await self._give_up_session(session, entry, "Playback stopped because the voice connection dropped.")
                        continue

                    skipped_retry = False
                    radio_started = False
                    async with session.lock:
                        if session.node_disconnected:
                            if is_retry:
                                self._retire_active_track_locked(session, entry)
                            self._clear_carried_load_failed_locked(session)
                            return
                        if session.halt:
                            session.halt = False
                            if is_retry:
                                self._retire_active_track_locked(session, entry)
                            self._clear_carried_load_failed_locked(session)
                            session.current_entry = None
                            stopped = True
                        elif is_retry and (
                            session.user_skipped or bool(getattr(player, "paused", False))
                        ):
                            session.user_skipped = False
                            self._retire_active_track_locked(session, entry)
                            self._clear_carried_load_failed_locked(session)
                            session.current_entry = None
                            stopped = False
                            skipped_retry = True
                        elif is_retry and session.radio is not None and not session.radio.stopping:
                            self._retire_active_track_locked(session, entry)
                            self._clear_carried_load_failed_locked(session)
                            session.current_entry = None
                            stopped = False
                            radio_started = True
                        else:
                            stopped = False
                    if radio_started:
                        retry_count = 0
                        continue
                    if skipped_retry:
                        retry_count = 0
                        if not self._playback_will_continue(session):
                            await self.invalidate_current_np(session.guild_id, entry)
                        continue
                    if stopped:
                        if is_retry and requeued:
                            async with session.lock:
                                _discard_queued(session, entry)
                        retry_count = 0
                        await self.invalidate_current_np(session.guild_id, entry)
                        continue

                    token = 0
                    try:
                        if not is_retry:
                            async with session.lock:
                                if session.node_disconnected:
                                    return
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
                        # Drop a stale end, then read halt / node_disconnected. Stop sets
                        # next_song and halt together, so a stop or node drop during the card
                        # edit is still visible on the lock below.
                        skipped_retry = False
                        radio_started = False
                        async with session.lock:
                            node_lost = session.node_disconnected
                            if session.halt or node_lost:
                                if session.halt:
                                    session.halt = False
                                if is_retry:
                                    self._retire_active_track_locked(session, entry)
                                self._clear_carried_load_failed_locked(session)
                                session.current_entry = None
                                stopped = True
                            elif is_retry and (
                                session.user_skipped or bool(getattr(player, "paused", False))
                            ):
                                session.user_skipped = False
                                self._retire_active_track_locked(session, entry)
                                self._clear_carried_load_failed_locked(session)
                                session.current_entry = None
                                stopped = False
                                skipped_retry = True
                            elif is_retry and session.radio is not None and not session.radio.stopping:
                                self._retire_active_track_locked(session, entry)
                                self._clear_carried_load_failed_locked(session)
                                session.current_entry = None
                                stopped = False
                                radio_started = True
                            else:
                                stopped = False
                                session.playback_token += 1
                                token = session.playback_token
                                session.active_playback_token = token
                                session.signaled_playback_token = 0
                                session.active_lavalink_track = None
                                session.last_end_reason = None
                                session.had_track_exception = False
                                session.had_http_403_exception = False
                                session.user_skipped = False
                                session.last_play_elapsed = 0.0
                                session.resumed_from_pause = False
                                session.suppressed_load_failed_track = None
                                session.suppressed_load_failed_token = 0
                                if not is_retry:
                                    self._clear_carried_load_failed_locked(session)
                                session.suppressed_stopped_tracks = ()
                                session.suppressed_stopped_token = 0
                                session.http_403_wait_event.clear()
                                session.late_403_candidate = None
                                session.next_song.clear()
                        if radio_started:
                            retry_count = 0
                            continue
                        if skipped_retry:
                            retry_count = 0
                            if not self._playback_will_continue(session):
                                await self.invalidate_current_np(session.guild_id, entry)
                            continue
                        if stopped:
                            if requeued and not node_lost:
                                async with session.lock:
                                    _discard_queued(session, entry)
                            retry_count = 0
                            if node_lost:
                                return
                            await self.invalidate_current_np(session.guild_id, entry)
                            continue
                        await self._apply_volume(player, session)
                        play_started_at = self._clock()
                        # Omit volume. Passing it resets a !volume the listener just set.
                        await player.play(entry.track)
                        async with session.lock:
                            # A late end from the track we just replaced can land
                            # during play(). Drop it when this track is actually up.
                            # Halt and user_skipped stay latched so stop/skip still wake the wait.
                            if (
                                not session.halt
                                and not session.user_skipped
                                and not session.had_track_exception
                                and session.last_end_reason != "loadFailed"
                                and stale_end_during_startup(
                                    event_is_set=session.next_song.is_set(),
                                    started_track_is_playing=started_track_is_playing(player, entry.track),
                                )
                            ):
                                session.next_song.clear()
                                if session.signaled_playback_token == token:
                                    session.signaled_playback_token = 0
                            if session.repeat_enabled:
                                session.repeated_entry = entry
                                if requeued:
                                    _discard_queued(session, entry)
                                    requeued = False
                        if is_late_retry:
                            await self._refresh_live_card(entry.ctx.guild)
                        if not is_retry or is_late_retry:
                            await self.refresh_music_presence()
                            async with session.lock:
                                # halt is set before the status is cleared. This read
                                # and the schedule below do not await, so stop cannot
                                # land between them.
                                publish_status = not session.halt and not session.node_disconnected
                            channel = getattr(player, "channel", None)
                            if publish_status and channel is not None:
                                self._schedule_voice_status(channel, entry.track)
                    except Exception as e:
                        retry_count = 0
                        async with session.lock:
                            stopped = session.halt
                            node_lost = session.node_disconnected
                            if stopped:
                                session.halt = False
                            if not node_lost:
                                session.repeated_entry = None
                            session.current_entry = None
                            self._clear_carried_load_failed_locked(session)
                            self._retire_active_track_locked(session, entry)
                            if requeued and not node_lost:
                                _discard_queued(session, entry)
                        if node_lost:
                            return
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

                await self._wait_for_track_end(
                    session,
                    entry,
                    player,
                    play_started_at=play_started_at,
                )
                async with session.lock:
                    should_wait_for_403 = (
                        not session.had_http_403_exception
                        and not session.had_track_exception
                        and not session.halt
                        and not session.node_disconnected
                        and not session.user_skipped
                        and not (session.radio is not None and not session.radio.stopping)
                        and not bool(getattr(player, "paused", False))
                        and retry_count < TRACK_HTTP_403_MAX_RETRIES
                        and looks_like_possible_early_failure(
                            end_reason=session.last_end_reason,
                            played_for=session.last_play_elapsed,
                            length_ms=getattr(entry.track, "length", None),
                            user_skipped=session.user_skipped,
                            resumed_track=resumed_track,
                            resumed_from_pause=session.resumed_from_pause,
                        )
                    )
                    if should_wait_for_403:
                        session.http_403_wait_event.clear()
                if should_wait_for_403:
                    await self._wait_event_or_watch(
                        session.http_403_wait_event,
                        TRACK_HTTP_403_EXCEPTION_WAIT_SECONDS,
                    )
                backoff_delay = 0.0
                failure_notice_reason: str | None = None
                should_retry_403 = False
                exhausted_403_retries = False
                async with session.lock:
                    stopped = session.halt
                    node_lost = session.node_disconnected
                    if stopped:
                        session.halt = False
                    end_reason = session.last_end_reason
                    had_exception = session.had_track_exception
                    had_http_403 = session.had_http_403_exception
                    user_skipped = session.user_skipped
                    played_for = session.last_play_elapsed
                    radio_active = session.radio is not None and not session.radio.stopping
                    paused = bool(getattr(player, "paused", False))
                    active_ll_before_retire = session.active_lavalink_track
                    token_before_retire = session.active_playback_token
                    pending_load_failed = (
                        session.suppressed_load_failed_track
                        if (
                            session.suppressed_load_failed_track is not None
                            and session.active_playback_token > 0
                            and session.suppressed_load_failed_token == session.active_playback_token
                        )
                        else None
                    )

                    if (
                        had_http_403
                        and not stopped
                        and not node_lost
                        and not user_skipped
                        and not radio_active
                        and not paused
                        and end_reason in (None, "loadFailed", "finished")
                    ):
                        if retry_count < TRACK_HTTP_403_MAX_RETRIES:
                            should_retry_403 = True
                        else:
                            exhausted_403_retries = True

                    if should_retry_403:
                        if pending_load_failed is not None:
                            session.carried_load_failed_tracks.append(pending_load_failed)
                        session.suppressed_load_failed_track = None
                        session.suppressed_load_failed_token = 0
                        session.active_playback_token = 0
                        session.active_lavalink_track = None
                        session.late_403_candidate = None
                    else:
                        self._clear_carried_load_failed_locked(session)
                        self._retire_active_track_locked(session, entry)
                        session.current_entry = None

                    failure_count_key = None
                    prev_failure_count: int | None = None
                    had_failure_count_incremented = False
                    if not should_retry_403 and not stopped and not node_lost:
                        length_ms = getattr(entry.track, "length", None)
                        rapid_end = (
                            not resumed_track
                            and not (end_reason == "finished" and session.resumed_from_pause)
                            and is_rapid_track_failure(
                                end_reason=end_reason,
                                played_for=played_for,
                                length_ms=length_ms,
                                user_skipped=user_skipped,
                            )
                        )
                        failed = not user_skipped and (
                            end_reason == "loadFailed" or had_exception or rapid_end
                        )
                        entry_key = track_identity(entry.track) or id(entry.track)
                        will_replay = session.repeat_enabled or requeued
                        if failed and will_replay:
                            prev_failure_count = session.track_failure_counts.get(entry_key, 0)
                            failures = prev_failure_count + 1
                            session.track_failure_counts[entry_key] = failures
                            failure_count_key = entry_key
                            had_failure_count_incremented = True
                            if failures >= TRACK_CONSECUTIVE_FAILURE_CAP:
                                disabled_repeat = False
                                dropped_loop = False
                                if session.repeat_enabled:
                                    session.repeat_enabled = False
                                    session.repeated_entry = None
                                    disabled_repeat = True
                                if requeued:
                                    _discard_queued(session, entry)
                                    dropped_loop = True
                                session.track_failure_counts.pop(entry_key, None)
                                had_failure_count_incremented = False
                                if dropped_loop and session.music_queue.empty():
                                    session.loop_enabled = False
                                if disabled_repeat:
                                    failure_notice_reason = "repeat"
                                elif dropped_loop:
                                    failure_notice_reason = "loop"
                            else:
                                backoff_delay = TRACK_FAILURE_BACKOFF_SECONDS * failures
                        else:
                            session.track_failure_counts.pop(entry_key, None)

                    if (
                        not should_retry_403
                        and not exhausted_403_retries
                        and not had_http_403
                        and not had_exception
                        and not stopped
                        and not node_lost
                        and not user_skipped
                        and not radio_active
                        and not paused
                        and retry_count < TRACK_HTTP_403_MAX_RETRIES
                        and failure_notice_reason is None
                        and looks_like_possible_early_failure(
                            end_reason=end_reason,
                            played_for=played_for,
                            length_ms=getattr(entry.track, "length", None),
                            user_skipped=user_skipped,
                            resumed_track=resumed_track,
                            resumed_from_pause=session.resumed_from_pause,
                        )
                    ):
                        session.late_403_candidate = _Late403RetryCandidate(
                            entry=entry,
                            lavalink_track=active_ll_before_retire,
                            token=token_before_retire,
                            retry_count=retry_count,
                            requeued=requeued,
                            mode_generation=session.mode_generation,
                            end_reason=end_reason,
                            created_at=self._clock(),
                            failure_count_key=failure_count_key,
                            prev_failure_count=prev_failure_count,
                            had_failure_count_incremented=had_failure_count_incremented,
                        )
                        session.late_403_retry_event.clear()
                    elif not should_retry_403:
                        session.late_403_candidate = None

                log.info(
                    "Track end decision for %r in guild %s: end_reason=%s, had_http_403=%s, retry=%s (retry_count=%d/%d)",
                    entry_display_title(entry),
                    session.guild_id,
                    end_reason,
                    had_http_403,
                    should_retry_403,
                    retry_count,
                    TRACK_HTTP_403_MAX_RETRIES,
                )

                if node_lost:
                    return
                if should_retry_403:
                    retry_count += 1
                    retry_entry = entry
                    retry_requeued = requeued
                    log.info(
                        "Retrying %r after HTTP 403 (retry %d/%d) in guild %s",
                        entry_display_title(entry),
                        retry_count,
                        TRACK_HTTP_403_MAX_RETRIES,
                        session.guild_id,
                    )
                    continue
                if exhausted_403_retries:
                    log.warning(
                        "HTTP 403 retries exhausted (%d/%d) for %r in guild %s; advancing queue",
                        retry_count,
                        TRACK_HTTP_403_MAX_RETRIES,
                        entry_display_title(entry),
                        session.guild_id,
                    )
                retry_count = 0
                if failure_notice_reason is not None:
                    await self._notify_repeated_track_failure(entry, mode=failure_notice_reason)
                if stopped or not self._playback_will_continue(session):
                    await self.invalidate_current_np(session.guild_id, entry)
                elif backoff_delay > 0:
                    await self._wait_event_or_watch(session.late_403_retry_event, backoff_delay)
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
            session.clear_late_403_state()
            session.alone_notice_sent = False
            session.queue_ready.set()
        session.next_song.set()
        session.http_403_wait_event.set()
        session.late_403_retry_event.set()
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
            session.clear_late_403_state()
            already_sent = session.alone_notice_sent
            session.alone_notice_sent = True
            session.queue_ready.set()
        session.http_403_wait_event.set()
        session.late_403_retry_event.set()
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
        async with session.mode_lock:
            session.mode_generation += 1
            session.pending_node_recovery = None
            session.resume_entry = None
            session.resume_lavalink_track = None
            session.node_disconnected = False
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
                session.clear_late_403_state()
                session.alone_notice_sent = False
                in_flight = session.current_entry is not None
                session.halt = in_flight
                session.queue_ready.set()
            session.next_song.set()
            session.http_403_wait_event.set()
            session.late_403_retry_event.set()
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
        if session is not None:
            async with session.mode_lock:
                session.mode_generation += 1
                session.pending_node_recovery = None
                session.resume_entry = None
                session.resume_lavalink_track = None
                session.node_disconnected = False
                if session.radio is not None:
                    await self._stop_radio(guild, disconnect=False)
                async with session.lock:
                    session.reset_modes()
                    session.drain()
                    session.clear_late_403_state()
                    session.alone_notice_sent = False
                    session.halt = session.current_entry is not None
                    session.queue_ready.set()
                session.next_song.set()
                session.http_403_wait_event.set()
                session.late_403_retry_event.set()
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
        session = self._sessions.get(guild.id)
        view = NowPlayingView(
            self,
            entry,
            message,
            is_paused=is_paused,
            session=session,
        )
        try:
            await self._edit_np_card(
                guild.id,
                message,
                entry,
                view,
                attachments=self.disc_files(is_playing=not is_paused),
                fallback_is_paused=is_paused,
                fallback_session=session,
            )
        except (discord.NotFound, discord.HTTPException):
            return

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
        flow_meta = flow_metadata_for(entry.track)
        desc = (flow_meta.get("page_url") if flow_meta else None) or entry.track.uri or str(entry.track)
        embed = discord.Embed(
            title='Error While Playing:',
            description=desc,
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
        session = self._sessions.get(guild.id)
        player = self._get_player(guild)
        token: int | None = None
        if session is not None:
            token = session.active_playback_token or None
            session.user_skipped = True
            session.clear_late_403_state()
            session.http_403_wait_event.set()
            session.late_403_retry_event.set()
            self._suppress_stopped_track(
                session,
                extra_track=getattr(player, "current", None),
                token=token,
            )
        try:
            if player and (player.playing or player.paused):
                await player.skip(force=True)
        finally:
            self._signal_guild(guild.id, token=token)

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
            session = self._sessions.get(interaction.guild.id)
            if session is not None:
                session.http_403_wait_event.set()
            await interaction.response.defer()
        else:
            await interaction.response.send_message("Nothing is playing.", ephemeral=True)

    async def _button_resume(self, interaction):
        player = self._get_player(interaction.guild)
        if player and player.paused:
            await player.pause(False)
            session = self._sessions.get(interaction.guild.id)
            if session is not None and session.radio is not None:
                session.radio.resume_event.set()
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
            await self._play(ctx, shown, entry_ctx=entry_ctx, picked=picked, interaction=interaction)
            return
        await self._play(ctx, query, entry_ctx=entry_ctx, interaction=interaction)

    @play_slash.autocomplete("query")
    async def play_slash_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return await self._play_query_autocomplete(interaction, current)

    @app_commands.guild_only()
    async def play_in_voice(
        self,
        interaction: discord.Interaction,
        message: discord.Message,
    ) -> None:
        """Message context menu: queue a supported link or audio attachment in voice."""
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)

        try:
            target = first_playable_from_message(message)
            if target is None:
                await interaction.followup.send(
                    "Nothing playable in that message. I can play YouTube, Spotify, SoundCloud, "
                    "and Flow Music links, or an uploaded audio file.",
                    ephemeral=True,
                    allowed_mentions=NO_MENTIONS,
                )
                return

            voice = getattr(interaction.user, "voice", None)
            if voice is None or getattr(voice, "channel", None) is None:
                await interaction.followup.send(
                    "Join a voice channel first, then try again.",
                    ephemeral=True,
                    allowed_mentions=NO_MENTIONS,
                )
                return

            card_channel = play_in_voice_card_channel(interaction.guild, interaction.channel)
            if card_channel is None:
                await interaction.followup.send(
                    "I could not find the bot-spam channel for the now playing card.",
                    ephemeral=True,
                    allowed_mentions=NO_MENTIONS,
                )
                return

            guild = getattr(interaction, "guild", None)
            me = getattr(guild, "me", None) if guild is not None else None
            perms_for = getattr(card_channel, "permissions_for", None)
            if me is not None and callable(perms_for):
                try:
                    perms = perms_for(me)
                    if getattr(perms, "send_messages", True) is False:
                        await interaction.followup.send(
                            f"I cannot post the now playing card in {getattr(card_channel, 'mention', 'that channel')}.",
                            ephemeral=True,
                            allowed_mentions=NO_MENTIONS,
                        )
                        return
                except Exception:
                    pass

            base_ctx = await commands.Context.from_interaction(interaction)
            ctx = EphemeralContext(base_ctx)
            try:
                await self._join_author_voice(ctx)
            except commands.CommandError:
                return

            entry_ctx = ChannelContext(base_ctx, channel=card_channel)

            async def reply(tracks, queued, skipped):
                first_title = flow_display(tracks[0])[0] if tracks else None
                title = _plain(first_title or target.label or "that track")
                if queued == 1:
                    text = f"Queued: {title}"
                else:
                    text = f"Queued: {queued} songs, starting with {title}"
                if skipped:
                    text += f" ({skipped} skipped because the queue is capped at {MAX_QUEUE}.)"
                await ctx.send(text, allowed_mentions=NO_MENTIONS)

            await self._play(
                ctx,
                target.url,
                entry_ctx=entry_ctx,
                interaction=interaction,
                queued_reply=reply,
            )
        except Exception:
            log.exception("Failed to handle Play in voice context menu")
            try:
                await interaction.followup.send(
                    "Something went wrong trying to play that message.",
                    ephemeral=True,
                    allowed_mentions=NO_MENTIONS,
                )
            except Exception:
                pass

    @app_commands.command(
        name="radio",
        description="Start a nonstop radio station in your voice channel.",
    )
    @app_commands.describe(
        category="Optional genre to filter stations or start its first station.",
        station="Optional radio station to play.",
    )
    @app_commands.choices(
        category=[app_commands.Choice(name=c, value=c) for c in RADIO_CATEGORIES],
    )
    @app_commands.guild_only()
    async def radio(
        self,
        interaction: discord.Interaction,
        category: str | None = None,
        station: str | None = None,
    ) -> None:
        """Start a configured radio station as a nonstop live stream with no queue."""
        station_name = " ".join(str(station or "").split())
        category_name = " ".join(str(category or "").split())
        if not station_name and not category_name:
            msg = "Pick a category or a station to start radio."
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
            return

        ctx = await commands.Context.from_interaction(interaction)
        if not interaction.response.is_done():
            await interaction.response.defer(thinking=True)

        stations = radio_stations_for(_guild_config(ctx.guild.id))
        if station_name:
            chosen = find_radio_station(stations, station_name)
            if chosen is None:
                await ctx.send(
                    embed=discord.Embed(
                        title="Unknown radio station",
                        description="Pick a station from the /radio list.",
                        colour=discord.Colour.red(),
                    ),
                    allowed_mentions=NO_MENTIONS,
                )
                return
        else:
            chosen = (
                next((s for s in stations if s.category == category_name), None)
                if category_name in RADIO_CATEGORIES
                else None
            )
            if chosen is None:
                await ctx.send(
                    embed=discord.Embed(
                        title="No stations in category",
                        description=f"No configured radio stations found for **{_plain(category_name)}**.",
                        colour=discord.Colour.red(),
                    ),
                    allowed_mentions=NO_MENTIONS,
                )
                return

        session = self._session(ctx.guild.id)
        conflict_prompted = False
        if self._queue_active(ctx.guild):
            if not self._lavalink_ready():
                await ctx.send("Lavalink is not connected. Bot owner: `!lavalink start`")
                return
            if hasattr(ctx.author, "voice") and (not ctx.author.voice or not ctx.author.voice.channel):
                await ctx.send("You are not connected to a voice channel.")
                return
            conflict_prompted = True
            confirmed = await self._confirm_mode_switch(
                ctx,
                "A queue is playing. Clear it and start radio?",
            )
            if not confirmed:
                return
            async with session.mode_lock:
                if self._queue_active(ctx.guild):
                    await self._stop_queue_for_radio(ctx.guild)
                elif self._radio_active(ctx.guild.id):
                    await self._stop_radio(ctx.guild, disconnect=False)
                gen = session.mode_generation
        elif self._radio_active(ctx.guild.id):
            if not self._lavalink_ready():
                await ctx.send("Lavalink is not connected. Bot owner: `!lavalink start`")
                return
            if hasattr(ctx.author, "voice") and (not ctx.author.voice or not ctx.author.voice.channel):
                await ctx.send("You are not connected to a voice channel.")
                return
            async with session.mode_lock:
                if self._radio_active(ctx.guild.id):
                    await self._stop_radio(ctx.guild, disconnect=False)
                elif self._queue_active(ctx.guild):
                    await self._stop_queue_for_radio(ctx.guild)
                gen = session.mode_generation
        else:
            gen = session.mode_generation

        try:
            await self._join_author_voice(ctx)
        except commands.CommandError:
            return

        if (
            session.mode_generation != gen
            or self._queue_active(ctx.guild)
            or self._radio_active(ctx.guild.id)
        ):
            await self._finish_aborted_interaction(ctx, interaction=interaction)
            return

        entry_ctx = ChannelContext(ctx)
        started = await self._start_radio(
            ctx,
            chosen,
            entry_ctx=entry_ctx,
            expected_generation=gen,
            interaction=interaction,
        )
        if not started:
            return

        card_shown = bool(session.radio and session.radio.card_shown)
        if not card_shown:
            embed = discord.Embed(
                title="Radio started",
                description=f"Now streaming **{_plain(chosen.name)}**.",
                colour=PLAYING_ACCENT,
            )
            await ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)
        elif not conflict_prompted and hasattr(interaction, "delete_original_response"):
            try:
                await interaction.delete_original_response()
            except discord.HTTPException:
                pass

    @radio.autocomplete("station")
    async def radio_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        guild_id = getattr(interaction, "guild_id", None)
        config = _guild_config(guild_id) if guild_id is not None else None
        stations = radio_stations_for(config)
        namespace = getattr(interaction, "namespace", None)
        category = getattr(namespace, "category", None) if namespace is not None else None
        return radio_station_choices(stations, current, category=category)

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
        query = strip_play_command_prefix((current or "").strip())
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
                    name=autocomplete_label(getattr(track, "author", None), track.title, track.length),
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
        query = rewrite_somafm_stream_url(query)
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

    async def _load_flow_playlist_tracks(
        self,
        flow_result: FlowResolveResult,
    ) -> TrackResolve:
        semaphore = asyncio.Semaphore(FLOW_PLAYLIST_LOAD_CONCURRENCY)

        async def load_one(song: FlowSongMetadata):
            async with semaphore:
                try:
                    result = await self._search(song.audio_url)
                except Exception as exc:
                    log.warning(
                        "Failed to load Flow Music track %s (%s): %s",
                        song.clip_id or song.title,
                        song.audio_url,
                        exc,
                    )
                    return None
            track = first_loaded_track(result)
            if track is None:
                return None
            apply_flow_metadata(track, song)
            return track

        loaded = await asyncio.gather(*(load_one(song) for song in flow_result.songs))
        tracks = []
        unplayable = 0
        for track in loaded:
            if track is None:
                unplayable += 1
            else:
                tracks.append(track)

        return TrackResolve(
            tracks,
            unplayable=unplayable,
            playlist_name=flow_result.playlist_name or "Flow Music playlist",
            unavailable_skipped=flow_result.skipped,
        )

    async def _resolve_tracks(
        self,
        query: str,
        *,
        expand_collection: bool = False,
        flow_song: FlowSongMetadata | None = None,
        flow_result: FlowResolveResult | None = None,
    ) -> TrackResolve:
        query = canonical_youtube_url(strip_play_command_prefix(query))
        if flow_song is None and flow_result is None:
            flow_result = await resolve_flow_url(query)
            if flow_result is not None and flow_result.status != "success":
                return TrackResolve([])

        if flow_song is None and flow_result is not None and flow_result.kind == "song":
            flow_song = flow_result.song
            if flow_song is None:
                return TrackResolve([])

        if flow_song is not None:
            result = await self._search(flow_song.audio_url)
            outcome = self._tracks_from_result(flow_song.audio_url, result, single_track=False)
            for track in outcome.tracks:
                apply_flow_metadata(track, flow_song)
            return outcome

        if flow_result is not None and flow_result.kind == "playlist":
            return await self._load_flow_playlist_tracks(flow_result)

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
        interaction: discord.Interaction | None = None,
        queued_reply=None,
    ):
        if not self._lavalink_ready():
            embed = discord.Embed(
                title='Music unavailable',
                description='Lavalink is not connected. Bot owner: `!lavalink start`',
                colour=discord.Colour.red(),
            )
            await ctx.send(embed=embed)
            return

        flow_result: FlowResolveResult | None = None
        if picked is None:
            try:
                flow_result = await resolve_flow_url(url)
            except Exception as e:
                log.warning("Failed to resolve Flow Music URL %s: %s", url, e)
                flow_result = FlowResolveResult(status="error", kind="song")
            if flow_result is not None:
                if flow_result.status == "unsupported_collection":
                    embed = discord.Embed(
                        title="Single song link needed",
                        description=(
                            "Flow session and project links can't be played directly. "
                            "Please share a single song link (`flowmusic.app/song/...`) "
                            "or playlist link (`flowmusic.app/playlist/...`) instead."
                        ),
                        colour=discord.Colour.red(),
                    )
                    await ctx.send(embed=embed)
                    return
                if (
                    flow_result.status != "success"
                    or (flow_result.kind == "song" and flow_result.song is None)
                    or (flow_result.kind == "playlist" and not flow_result.songs)
                ):
                    default_err = (
                        "Could not resolve that Flow Music playlist link."
                        if flow_result.kind == "playlist"
                        else "Could not resolve that Flow Music song link."
                    )
                    embed = discord.Embed(
                        title="Error",
                        description=flow_result.error or default_err,
                        colour=discord.Colour.red(),
                    )
                    await ctx.send(embed=embed)
                    return

        session = self._session(ctx.guild.id)
        gen = session.mode_generation
        if self._radio_active(ctx.guild.id):
            confirmed = await self._confirm_mode_switch(
                ctx,
                "Radio is on, stop it and play this?",
            )
            if not confirmed:
                return
            async with session.mode_lock:
                if self._radio_active(ctx.guild.id):
                    await self._stop_radio(ctx.guild, disconnect=False)
                gen = session.mode_generation
            if not await self._ensure_voice_after_mode_switch(ctx):
                return
            if session.mode_generation != gen or self._radio_active(ctx.guild.id):
                await self._finish_aborted_interaction(ctx, interaction=interaction)
                return

        had_player = self._get_player(ctx.guild) is not None

        async with ctx.typing():
            if picked is not None:
                # /play autocomplete choice: queue that exact track, no fresh search.
                outcome = TrackResolve([picked])
            else:
                try:
                    outcome = await self._resolve_tracks(
                        url,
                        expand_collection=expand_collection,
                        flow_result=flow_result,
                    )
                except Exception as e:
                    log.warning("Failed to resolve tracks for %s: %s", url, e)
                    outcome = TrackResolve([])

            queued = 0
            skipped = 0
            aborted = False
            async with session.mode_lock:
                if session.mode_generation != gen or self._radio_active(ctx.guild.id):
                    log.info(
                        "Aborting play enqueue in guild %s; mode changed or stopped during resolve",
                        ctx.guild.id,
                    )
                    aborted = True
                elif had_player:
                    current_player = self._get_player(ctx.guild)
                    if current_player is None or self._voice_is_dead(ctx.guild, current_player):
                        log.info(
                            "Aborting play enqueue in guild %s; voice connection lost during resolve",
                            ctx.guild.id,
                        )
                        aborted = True
                if not aborted and outcome.tracks:
                    if shuffle:
                        random.shuffle(outcome.tracks)
                    if entry_ctx is None:
                        queued, skipped = await self._enqueue(ctx, outcome.tracks)
                    else:
                        queued, skipped = await self._enqueue(ctx, outcome.tracks, entry_ctx=entry_ctx)
            if aborted:
                await self._finish_aborted_interaction(ctx, interaction=interaction)
                return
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

        if queued_reply is not None and queued > 0:
            await queued_reply(outcome.tracks, queued, skipped)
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
            session = self._sessions.get(ctx.guild.id)
            if session is not None:
                session.http_403_wait_event.set()
            await self._refresh_live_card(ctx.guild)

    @commands.command()
    async def resume(self, ctx):
        """Resumes the current song."""
        player = self._get_player(ctx.guild)
        if player and player.paused:
            await player.pause(False)
            session = self._sessions.get(ctx.guild.id)
            if session is not None and session.radio is not None:
                session.radio.resume_event.set()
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
        if callable(getattr(server, "is_running", None)):
            try:
                await server.is_running()
            except Exception:
                log.exception("Failed to refresh Lavalink running state after bootstrap")
        if connected:
            log.info("Lavalink bootstrap finished; music is available.")
        else:
            log.warning("Lavalink bootstrap finished without a Wavelink connection; music is unavailable.")

    async def _close_wavelink_pool(self) -> None:
        from cogs.utils.lavalink_client import _eject_pool_nodes

        try:
            await _eject_pool_nodes()
        except Exception:
            log.exception("Failed to close/eject Wavelink pool nodes during unload")

    async def cog_unload(self):
        self._unloading = True
        menu = getattr(self, "play_in_voice_menu", None)
        bot = getattr(self, "bot", None)
        tree = getattr(bot, "tree", None) if bot is not None else None
        if menu is not None and tree is not None:
            tree.remove_command(menu.name, type=menu.type)
        idle_loop = getattr(self, "idle_timeout", None)
        if idle_loop is not None:
            idle_loop.cancel()
        cleanup = getattr(self, "_voice_status_cleanup_task", None)
        if cleanup is not None and not cleanup.done():
            cleanup.cancel()
            try:
                await cleanup
            except asyncio.CancelledError:
                pass
        pending = []
        for session in list(self._sessions.values()):
            session.pending_node_recovery = None
            session.resume_entry = None
            session.resume_lavalink_track = None
            session.node_disconnected = False
            session.clear_late_403_state()
            session.http_403_wait_event.set()
            session.late_403_retry_event.set()
            if session.task is not None and not session.task.done():
                session.task.cancel()
                pending.append(session.task)
            radio = session.radio
            pending.extend(self._cancel_radio_title_task_nowait(session, radio))
            if radio is not None:
                radio.disconnect_on_exit = False
                radio.stopping = True
                radio.stop_event.set()
                radio.stream_ended.set()
                radio.resume_event.set()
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

        # 1. Invalidate and stop all NowPlayingView instances so dead cog refs are released.
        self._ensure_np_state()
        np_guilds = (
            set(self.current_np_view)
            | set(self.current_np_message)
            | set(self.current_np_entry)
        )
        for gid in list(np_guilds):
            try:
                await self.invalidate_current_np(gid)
            except Exception:
                log.exception("Failed to invalidate now playing card in guild %s during unload", gid)
            self._forget_np(gid)

        pending_status = [
            task for task in list(getattr(self, "_voice_status_tasks", ()) or ()) if not task.done()
        ]
        if pending_status:
            await asyncio.gather(*pending_status, return_exceptions=True)

        # 2. Clear voice statuses and disconnect voice clients while Lavalink is still up.
        for voice_client in list(getattr(self.bot, "voice_clients", ()) or ()):
            channel = getattr(voice_client, "channel", None)
            if channel is not None:
                await self._clear_voice_status(channel)
            try:
                await voice_client.disconnect()
            except Exception:
                pass
        voice_status = getattr(self, "voice_status", None)
        if voice_status is not None:
            voice_status.uninstall()

        # 3. Close and eject Wavelink Pool nodes so reconnect loops don't outlive the cog.
        await self._close_wavelink_pool()

        # 4. Shut down Lavalink last.
        await self.shutdown_lavalink()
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
            command_name = getattr(getattr(ctx, "command", None), "name", None)
            guild = getattr(ctx, "guild", None)
            if command_name == "stop" and guild is not None and self._radio_active(guild.id):
                return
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