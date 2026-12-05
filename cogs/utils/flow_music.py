"""Helpers for resolving Google Flow Music song links to playable audio URLs."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Literal
from urllib.parse import urlparse

import aiohttp
import wavelink

log = logging.getLogger(__name__)

FLOW_HOSTS = frozenset({"flowmusic.app", "www.flowmusic.app"})
FLOW_CLIP_FALLBACK_URL = "https://storage.googleapis.com/producer-app-public/clips/{uuid}.m4a"
FLOW_FETCH_TIMEOUT_SECONDS = 8.0
DEFAULT_FLOW_TITLE = "Flow Music Song"
DEFAULT_FLOW_AUTHOR = "Kommotion"
FLOW_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_BY_SUFFIX_RE = re.compile(r"^(.*?)\s+by\s+(.+?)$", re.IGNORECASE)

_AUDIO_META_KEYS = frozenset({"og:audio", "og:audio:secure_url", "og:audio:url"})
_ARTIST_META_KEYS = frozenset({"music:musician", "author", "article:author"})


@dataclass(frozen=True)
class FlowUrlMatch:
    kind: Literal["song", "session", "project"]
    url: str
    song_id: str | None = None


@dataclass(frozen=True)
class FlowSongMetadata:
    audio_url: str
    title: str
    author: str
    used_fallback: bool = False


@dataclass(frozen=True)
class FlowResolveResult:
    status: Literal["success", "unsupported_collection", "error"]
    kind: Literal["song", "session", "project"]
    song: FlowSongMetadata | None = None
    error: str | None = None


def classify_flow_url(query: str) -> FlowUrlMatch | None:
    """Classify a Flow Music URL as song, session, or project, or return None."""
    stripped = (query or "").strip()
    if not stripped:
        return None
    parsed = urlparse(stripped)
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    host = (parsed.hostname or "").lower()
    if host not in FLOW_HOSTS:
        return None

    path = parsed.path.rstrip("/")
    lower_path = path.lower()
    if lower_path.startswith("/song/"):
        song_id = path[len("/song/") :]
        if _UUID_RE.fullmatch(song_id):
            return FlowUrlMatch(kind="song", url=stripped, song_id=song_id.lower())
        return None

    if lower_path == "/session" or lower_path.startswith("/session/"):
        return FlowUrlMatch(kind="session", url=stripped)

    if lower_path == "/project" or lower_path.startswith("/project/"):
        return FlowUrlMatch(kind="project", url=stripped)

    return None


def fallback_clip_url(song_id: str) -> str:
    """Return the public GCS fallback m4a URL for a Flow song UUID."""
    return FLOW_CLIP_FALLBACK_URL.format(uuid=song_id.lower())


class _FlowMetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.og_audios: list[str] = []
        self.og_title: str | None = None
        self.artist_candidates: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "meta":
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs if k}
        content = attr_map.get("content", "").strip()
        if not content:
            return
        key = (attr_map.get("property") or attr_map.get("name") or "").strip().lower()
        if key in _AUDIO_META_KEYS:
            self.og_audios.append(content)
        elif key == "og:title" and self.og_title is None:
            self.og_title = content
        elif key in _ARTIST_META_KEYS:
            self.artist_candidates.append(content)


def _select_audio_url(candidates: list[str], song_id: str) -> tuple[str, bool]:
    valid = [
        url.strip()
        for url in candidates
        if urlparse(url.strip()).scheme.lower() in ("http", "https")
    ]
    for url in valid:
        if urlparse(url).path.lower().endswith(".m4a"):
            return url, False
    for url in valid:
        if not urlparse(url).path.lower().endswith(".wav"):
            return url, False
    return fallback_clip_url(song_id), True


def _split_title_and_author(
    raw_title: str | None,
    *,
    fallback_artist: str | None = None,
) -> tuple[str, str]:
    title = (raw_title or "").strip()
    default_author = (fallback_artist or "").strip() or DEFAULT_FLOW_AUTHOR
    if not title:
        return DEFAULT_FLOW_TITLE, default_author

    match = _BY_SUFFIX_RE.match(title)
    if match:
        clean_title = match.group(1).strip()
        artist = match.group(2).strip()
        if clean_title and artist:
            return clean_title, artist
    return title, default_author


def parse_flow_song_html(html: str, song_id: str) -> FlowSongMetadata:
    """Extract playable audio URL, title, and author from a Flow song HTML page."""
    parser = _FlowMetaParser()
    parser.feed(html)
    parser.close()

    audio_url, used_fallback = _select_audio_url(parser.og_audios, song_id)
    fallback_artist = next((a for a in parser.artist_candidates if a.strip()), None)
    title, author = _split_title_and_author(parser.og_title, fallback_artist=fallback_artist)
    return FlowSongMetadata(
        audio_url=audio_url,
        title=title,
        author=author,
        used_fallback=used_fallback,
    )


async def fetch_flow_song_html(
    url: str,
    *,
    timeout: float = FLOW_FETCH_TIMEOUT_SECONDS,
    session: aiohttp.ClientSession | None = None,
) -> str | None:
    """Fetch a public Flow song page, returning HTML or None on failure."""
    client_timeout = aiohttp.ClientTimeout(total=timeout)
    headers = {"User-Agent": FLOW_USER_AGENT}
    owns_session = session is None
    active_session = session or aiohttp.ClientSession(timeout=client_timeout)
    try:
        async with active_session.get(url, headers=headers, timeout=client_timeout) as resp:
            if resp.status >= 400:
                log.warning("Flow song page %s returned HTTP %s", url, resp.status)
                return None
            return await resp.text()
    except (aiohttp.ClientError, TimeoutError, UnicodeDecodeError) as exc:
        log.warning("Failed to fetch Flow song page %s: %s", url, exc)
        return None
    finally:
        if owns_session:
            await active_session.close()


async def resolve_flow_url(
    query: str,
    *,
    session: aiohttp.ClientSession | None = None,
    timeout: float = FLOW_FETCH_TIMEOUT_SECONDS,
) -> FlowResolveResult | None:
    """Resolve a Flow Music URL, or return None if query is not a Flow URL."""
    match = classify_flow_url(query)
    if match is None:
        return None
    if match.kind in ("session", "project"):
        return FlowResolveResult(status="unsupported_collection", kind=match.kind)

    assert match.song_id is not None
    html = await fetch_flow_song_html(match.url, timeout=timeout, session=session)
    if html:
        song = parse_flow_song_html(html, match.song_id)
    else:
        song = FlowSongMetadata(
            audio_url=fallback_clip_url(match.song_id),
            title=DEFAULT_FLOW_TITLE,
            author=DEFAULT_FLOW_AUTHOR,
            used_fallback=True,
        )
    return FlowResolveResult(status="success", kind="song", song=song)


def apply_flow_metadata(track: wavelink.Playable, song: FlowSongMetadata) -> None:
    """Override Lavalink's filename-derived title and author with Flow song metadata."""
    track._title = song.title
    track._author = song.author
