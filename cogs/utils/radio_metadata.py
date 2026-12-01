"""Live song-title metadata fetchers for /radio stations.

Supports:
1. SomaFM public songs JSON API (https://somafm.com/songs/<channel>.json)
2. Radio Paradise now-playing API (https://api.radioparadise.com/api/now_playing?chan=0)
   with ICY metadata fallback
3. Icecast / Shoutcast ICY metadata (Icy-MetaData: 1) for HTTP/HTTPS streams
4. YouTube stations: explicitly omitted (returns None without network I/O)

All network calls use short timeouts, run asynchronously (or off-thread for raw
Shoutcast v1 fallback), and fail silently to None.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import socket
import ssl
import threading
import time
from urllib.parse import urljoin, urlsplit

import aiohttp

log = logging.getLogger(__name__)

RADIO_METADATA_TIMEOUT_SECONDS = 5.0
RADIO_ICY_TIMEOUT_SECONDS = 6.0
RADIO_ICY_MAX_BLOCKS = 4
RADIO_ICY_MAX_METAINT = 256 * 1024
RADIO_TITLE_MAX_LENGTH = 140
RADIO_METADATA_USER_AGENT = "PooperScooper/1.0"

_YOUTUBE_HOSTS = frozenset({"youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"})
_SOMAFM_HOST_RE = re.compile(r"^(?:ice(?:[1-6])?\.)?somafm\.com$", re.IGNORECASE)
_SOMAFM_RELAY_PATH_RE = re.compile(r"^/ice(?:[1-6])?/([a-z0-9-]+)$", re.IGNORECASE)
_SOMAFM_STREAM_SUFFIX_RE = re.compile(r"-\d+-(?:mp3|aac|aacp|ogg)$", re.IGNORECASE)
_SOMAFM_SLUG_RE = re.compile(r"^[a-z0-9-]+$")
_ICY_STREAM_TITLE_RE = re.compile(r"StreamTitle='(.*?)'(?:;|$)", re.IGNORECASE | re.DOTALL)
_SEPARATOR_RE = re.compile(r"\s+(?:-|–|—)\s+")
_AUDIO_EXT_RE = re.compile(r"\.(?:mp3|aac|aacp|ogg|wav|flac|m4a|m3u|pls|wma)$", re.IGNORECASE)
_URL_FRAGMENT_RE = re.compile(r"(?:https?://|www\.)", re.IGNORECASE)
_ASSET_PREFIX_RE = re.compile(
    r"^(?:ad|ads|spot|jingle|sweeper|liner|promo|id|trk|track|file|asset|clip|bump|bumper)[_-]?\d*$",
    re.IGNORECASE,
)
_JUNK_PLACEHOLDERS = frozenset(
    {
        "unknown",
        "unknown artist",
        "unknown title",
        "unknown track",
        "n/a",
        "none",
        "null",
        "untitled",
        "default",
        "stream",
        "live",
        "live stream",
        "commercial",
        "commercial break",
        "commercial free",
        "advertisement",
        "ad",
        "ad break",
        "promo",
        "station id",
        "jingle",
        "sweeper",
        "break",
        "181.fm",
        "1.fm",
        "somafm",
    }
)


def is_youtube_station_url(url: str | None) -> bool:
    """Return True when `url` points at a YouTube host."""
    if not isinstance(url, str) or not url.strip():
        return False
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower().removeprefix("www.")
    return host in _YOUTUBE_HOSTS


def station_supports_live_titles(url: str | None) -> bool:
    """Return True when a station URL is eligible for live song-title polling."""
    if not isinstance(url, str) or not url.strip():
        return False
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return False
    if is_youtube_station_url(url):
        return False
    return True


def somafm_channel_slug(url: str | None) -> str | None:
    """Extract the SomaFM channel slug from an official ice* or localhost relay URL."""
    if not isinstance(url, str) or not url.strip():
        return None
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in ("http", "https"):
        return None
    host = (parts.hostname or "").lower()
    raw_segment: str | None = None
    if _SOMAFM_HOST_RE.fullmatch(host):
        segments = [seg for seg in parts.path.split("/") if seg]
        if segments:
            raw_segment = segments[0]
    elif host in ("127.0.0.1", "localhost"):
        match = _SOMAFM_RELAY_PATH_RE.fullmatch(parts.path)
        if match:
            raw_segment = match.group(1)
    if not raw_segment:
        return None
    slug = _SOMAFM_STREAM_SUFFIX_RE.sub("", raw_segment).lower()
    if not slug or not _SOMAFM_SLUG_RE.fullmatch(slug):
        return None
    return slug


def radioparadise_channel(url: str | None) -> int | None:
    """Return the Radio Paradise numeric channel id for a Radio Paradise stream URL."""
    if not isinstance(url, str) or not url.strip():
        return None
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in ("http", "https"):
        return None
    host = (parts.hostname or "").lower()
    if host != "radioparadise.com" and not host.endswith(".radioparadise.com"):
        return None
    path = parts.path.lower()
    if "mellow" in path:
        return 1
    if "rock" in path:
        return 2
    if "eclectic" in path or "global" in path:
        return 3
    if "serenity" in path:
        return 4
    return 0


def _clean_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(html.unescape(value).split())


def _is_junk_segment(text: str, *, is_artist: bool = False) -> bool:
    if not text:
        return True
    lowered = text.casefold()
    if lowered in _JUNK_PLACEHOLDERS:
        return True
    if _URL_FRAGMENT_RE.search(text):
        return True
    if _AUDIO_EXT_RE.search(text):
        return True
    if _ASSET_PREFIX_RE.fullmatch(text):
        return True
    # Single-token underscore IDs like "STAR90S_0042" or "asset_98765".
    if " " not in text and "_" in text:
        return True
    # Must contain at least one letter or digit.
    if not any(ch.isalnum() for ch in text):
        return True
    # Bare long digit strings (e.g. "12345678") are asset IDs, not artists.
    if is_artist and text.isdigit() and len(text) >= 5:
        return True
    return False


def format_radio_song_title(artist: object, title: object) -> str | None:
    """Format a clean 'Artist – Title' string, or return None if invalid/junk."""
    clean_artist = _clean_text(artist)
    clean_title = _clean_text(title)
    if _is_junk_segment(clean_artist, is_artist=True) or _is_junk_segment(clean_title):
        return None
    if not any(ch.isalpha() for ch in clean_artist) and not any(ch.isalpha() for ch in clean_title):
        return None
    combined = f"{clean_artist} – {clean_title}"
    if len(combined) > RADIO_TITLE_MAX_LENGTH:
        combined = combined[: RADIO_TITLE_MAX_LENGTH - 1].rstrip() + "…"
    return combined


def parse_icy_stream_title(raw_title: object) -> str | None:
    """Parse and validate an ICY StreamTitle value into 'Artist – Title'."""
    cleaned = _clean_text(raw_title)
    if not cleaned:
        return None
    if _URL_FRAGMENT_RE.search(cleaned) or _AUDIO_EXT_RE.search(cleaned):
        return None
    parts = _SEPARATOR_RE.split(cleaned, maxsplit=1)
    if len(parts) != 2:
        # No artist/title separator (e.g. bare asset ID, station bumper, or ad tag).
        return None
    artist, title = parts
    return format_radio_song_title(artist, title)


def parse_icy_metadata_block(meta_bytes: bytes) -> str | None:
    """Extract and format StreamTitle from a raw ICY metadata block."""
    if not meta_bytes:
        return None
    stripped = meta_bytes.rstrip(b"\x00")
    if not stripped:
        return None
    try:
        text = stripped.decode("utf-8")
    except UnicodeDecodeError:
        text = stripped.decode("latin-1", errors="replace")
    match = _ICY_STREAM_TITLE_RE.search(text)
    if not match:
        return None
    return parse_icy_stream_title(match.group(1))


def parse_somafm_songs_payload(payload: object) -> str | None:
    """Parse https://somafm.com/songs/<channel>.json into 'Artist – Title'."""
    if not isinstance(payload, dict):
        return None
    songs = payload.get("songs")
    if not isinstance(songs, list) or not songs:
        return None
    first = songs[0]
    if not isinstance(first, dict):
        return None
    return format_radio_song_title(first.get("artist"), first.get("title"))


def parse_radioparadise_payload(payload: object) -> str | None:
    """Parse https://api.radioparadise.com/api/now_playing?chan=0 into 'Artist – Title'."""
    if not isinstance(payload, dict):
        return None
    return format_radio_song_title(payload.get("artist"), payload.get("title"))


def _parse_metaint(raw: object) -> int | None:
    if raw is None:
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if value <= 0 or value > RADIO_ICY_MAX_METAINT:
        return None
    return value


async def fetch_somafm_title(
    slug: str,
    *,
    session: aiohttp.ClientSession | None = None,
    timeout: float = RADIO_METADATA_TIMEOUT_SECONDS,
) -> str | None:
    """Fetch the current song title for a SomaFM channel slug."""
    if not slug or not _SOMAFM_SLUG_RE.fullmatch(slug):
        return None
    api_url = f"https://somafm.com/songs/{slug}.json"
    client_timeout = aiohttp.ClientTimeout(total=timeout)
    owns_session = session is None
    active_session = session or aiohttp.ClientSession(
        timeout=client_timeout,
        headers={"User-Agent": RADIO_METADATA_USER_AGENT},
    )
    try:
        async with asyncio.timeout(timeout):
            async with active_session.get(api_url, timeout=client_timeout) as resp:
                if resp.status != 200:
                    return None
                payload = await resp.json(content_type=None)
        return parse_somafm_songs_payload(payload)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug("SomaFM metadata fetch failed for %s: %s", slug, exc)
        return None
    finally:
        if owns_session:
            await active_session.close()


async def fetch_radioparadise_title(
    chan: int = 0,
    *,
    session: aiohttp.ClientSession | None = None,
    timeout: float = RADIO_METADATA_TIMEOUT_SECONDS,
) -> str | None:
    """Fetch the current song title from Radio Paradise's now-playing API."""
    api_url = f"https://api.radioparadise.com/api/now_playing?chan={int(chan)}"
    client_timeout = aiohttp.ClientTimeout(total=timeout)
    owns_session = session is None
    active_session = session or aiohttp.ClientSession(
        timeout=client_timeout,
        headers={"User-Agent": RADIO_METADATA_USER_AGENT},
    )
    try:
        async with asyncio.timeout(timeout):
            async with active_session.get(api_url, timeout=client_timeout) as resp:
                if resp.status != 200:
                    return None
                payload = await resp.json(content_type=None)
        return parse_radioparadise_payload(payload)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug("Radio Paradise metadata fetch failed for chan=%s: %s", chan, exc)
        return None
    finally:
        if owns_session:
            await active_session.close()


def _read_exact_socket(sock: socket.socket, count: int) -> bytes | None:
    chunks = bytearray()
    while len(chunks) < count:
        chunk = sock.recv(count - len(chunks))
        if not chunk:
            return None
        chunks.extend(chunk)
    return bytes(chunks)


def _recv_with_deadline(
    sock: socket.socket,
    size: int,
    deadline: float,
    cancel_event: threading.Event | None = None,
) -> bytes | None:
    """Receive up to `size` bytes while honoring an absolute wall-clock `deadline`."""
    while True:
        if cancel_event is not None and cancel_event.is_set():
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("ICY raw socket read timed out")
        sock.settimeout(min(remaining, 0.25))
        try:
            chunk = sock.recv(size)
        except TimeoutError:
            if time.monotonic() >= deadline:
                raise TimeoutError("ICY raw socket read timed out")
            continue
        if not chunk:
            return None
        return chunk


def _fetch_icy_title_raw_socket(
    url: str,
    timeout: float = RADIO_ICY_TIMEOUT_SECONDS,
    max_blocks: int = RADIO_ICY_MAX_BLOCKS,
    *,
    max_redirects: int = 3,
    cancel_event: threading.Event | None = None,
) -> str | None:
    """Blocking raw-socket ICY reader for legacy Shoutcast v1 ('ICY 200 OK') servers."""
    deadline = time.monotonic() + max(0.01, float(timeout))
    current_url = url
    for _ in range(max_redirects + 1):
        if cancel_event is not None and cancel_event.is_set():
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        parts = urlsplit(current_url)
        scheme = parts.scheme.lower()
        if scheme not in ("http", "https") or not parts.hostname:
            return None
        host = parts.hostname
        port = parts.port or (443 if scheme == "https" else 80)
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"

        try:
            raw_sock = socket.create_connection((host, port), timeout=remaining)
        except Exception as exc:
            log.debug("Raw ICY metadata connect failed for %s: %s", current_url, exc)
            return None
        sock: socket.socket = raw_sock
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            sock.settimeout(remaining)
            if scheme == "https":
                ctx = ssl.create_default_context()
                sock = ctx.wrap_socket(raw_sock, server_hostname=host)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                sock.settimeout(remaining)
            host_header = host if (port in (80, 443)) else f"{host}:{port}"
            req = (
                f"GET {path} HTTP/1.0\r\n"
                f"Host: {host_header}\r\n"
                f"User-Agent: {RADIO_METADATA_USER_AGENT}\r\n"
                f"Icy-MetaData: 1\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii", errors="ignore")
            sock.sendall(req)

            header_buf = bytearray()
            while b"\r\n\r\n" not in header_buf and len(header_buf) < 16384:
                chunk = _recv_with_deadline(sock, 1024, deadline, cancel_event)
                if not chunk:
                    return None
                header_buf.extend(chunk)
            sep_idx = header_buf.find(b"\r\n\r\n")
            if sep_idx == -1:
                return None

            raw_headers = header_buf[:sep_idx].decode("latin-1", errors="replace")
            remainder = bytearray(header_buf[sep_idx + 4 :])
            lines = raw_headers.split("\r\n")
            if not lines:
                return None
            status_parts = lines[0].split()
            status_code = int(status_parts[1]) if len(status_parts) >= 2 and status_parts[1].isdigit() else 0
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if status_code in (301, 302, 303, 307, 308) and "location" in headers:
                current_url = urljoin(current_url, headers["location"])
                continue
            if status_code != 200:
                return None

            metaint = _parse_metaint(headers.get("icy-metaint"))
            if metaint is None:
                return None

            def take(n: int) -> bytes | None:
                while len(remainder) < n:
                    chunk = _recv_with_deadline(
                        sock,
                        min(16384, n - len(remainder)),
                        deadline,
                        cancel_event,
                    )
                    if not chunk:
                        return None
                    remainder.extend(chunk)
                out = bytes(remainder[:n])
                del remainder[:n]
                return out

            for _block in range(max_blocks):
                if take(metaint) is None:
                    return None
                len_byte = take(1)
                if len_byte is None:
                    return None
                meta_len = len_byte[0] * 16
                if meta_len == 0:
                    continue
                meta_bytes = take(meta_len)
                if meta_bytes is None:
                    return None
                parsed = parse_icy_metadata_block(meta_bytes)
                if parsed:
                    return parsed
            return None
        except Exception as exc:
            log.debug("Raw ICY metadata read failed for %s: %s", current_url, exc)
            return None
        finally:
            try:
                sock.close()
            except OSError:
                pass
    return None


async def fetch_icy_title(
    url: str,
    *,
    session: aiohttp.ClientSession | None = None,
    timeout: float = RADIO_ICY_TIMEOUT_SECONDS,
    max_blocks: int = RADIO_ICY_MAX_BLOCKS,
) -> str | None:
    """Fetch the current song title from an HTTP/HTTPS stream's ICY metadata."""
    deadline = time.monotonic() + max(0.01, float(timeout))
    client_timeout = aiohttp.ClientTimeout(total=timeout)
    owns_session = session is None
    active_session = session or aiohttp.ClientSession(
        timeout=client_timeout,
        headers={"User-Agent": RADIO_METADATA_USER_AGENT},
    )
    try:
        async with asyncio.timeout(timeout):
            async with active_session.get(
                url,
                headers={"Icy-MetaData": "1", "User-Agent": RADIO_METADATA_USER_AGENT},
                timeout=client_timeout,
            ) as resp:
                if resp.status != 200:
                    return None
                metaint = _parse_metaint(resp.headers.get("icy-metaint"))
                if metaint is None:
                    return None
                for _ in range(max_blocks):
                    await resp.content.readexactly(metaint)
                    len_byte = await resp.content.readexactly(1)
                    meta_len = len_byte[0] * 16
                    if meta_len == 0:
                        continue
                    meta_bytes = await resp.content.readexactly(meta_len)
                    parsed = parse_icy_metadata_block(meta_bytes)
                    if parsed:
                        return parsed
                return None
    except asyncio.CancelledError:
        raise
    except aiohttp.http_exceptions.BadStatusLine:
        # Legacy Shoutcast v1 returns "ICY 200 OK"; handle off-thread with remaining budget.
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        cancel_event = threading.Event()
        try:
            async with asyncio.timeout(remaining):
                return await asyncio.to_thread(
                    _fetch_icy_title_raw_socket,
                    url,
                    remaining,
                    max_blocks,
                    cancel_event=cancel_event,
                )
        except asyncio.CancelledError:
            cancel_event.set()
            raise
        except Exception as exc:
            cancel_event.set()
            log.debug("Raw ICY fallback failed for %s: %s", url, exc)
            return None
    except Exception as exc:
        log.debug("ICY metadata fetch failed for %s: %s", url, exc)
        return None
    finally:
        if owns_session:
            await active_session.close()


async def fetch_radio_song_title(
    url: str | None,
    *,
    session: aiohttp.ClientSession | None = None,
    timeout: float | None = None,
) -> str | None:
    """Fetch the current 'Artist – Title' for a configured radio station URL."""
    if not station_supports_live_titles(url):
        return None
    assert isinstance(url, str)

    meta_timeout = RADIO_METADATA_TIMEOUT_SECONDS if timeout is None else timeout
    icy_timeout = RADIO_ICY_TIMEOUT_SECONDS if timeout is None else timeout

    slug = somafm_channel_slug(url)
    if slug is not None:
        return await fetch_somafm_title(slug, session=session, timeout=meta_timeout)

    rp_chan = radioparadise_channel(url)
    if rp_chan is not None:
        title = await fetch_radioparadise_title(rp_chan, session=session, timeout=meta_timeout)
        if title:
            return title
        return await fetch_icy_title(url, session=session, timeout=icy_timeout)

    return await fetch_icy_title(url, session=session, timeout=icy_timeout)
