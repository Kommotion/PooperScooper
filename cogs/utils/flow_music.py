"""Helpers for resolving Google Flow Music song and playlist links to playable audio URLs."""

from __future__ import annotations

import logging
import math
import re
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, Literal
from urllib.parse import urlparse

import aiohttp
import wavelink

log = logging.getLogger(__name__)

FLOW_HOSTS = frozenset({"flowmusic.app", "www.flowmusic.app"})
FLOW_API_BASE = "https://www.flowmusic.app/__api"
FLOW_SONG_PAGE_URL = "https://www.flowmusic.app/song/{uuid}"
FLOW_CLIP_FALLBACK_URL = "https://storage.googleapis.com/producer-app-public/clips/{uuid}.m4a"
FLOW_FETCH_TIMEOUT_SECONDS = 8.0
FLOW_PLAYLIST_PAGE_LIMIT = 100
FLOW_PLAYLIST_MAX_CLIPS = 200
FLOW_CLIPS_BATCH_SIZE = 50
FLOW_METADATA_CACHE_MAX = 500
DEFAULT_FLOW_TITLE = "Flow Music Song"
DEFAULT_FLOW_AUTHOR = "Kommotion"
DEFAULT_FLOW_API_AUTHOR = "Flow Music"
DEFAULT_FLOW_PLAYLIST_NAME = "Flow Music playlist"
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
_IMAGE_META_KEYS = frozenset({"og:image", "og:image:secure_url", "og:image:url"})
_ARTIST_META_KEYS = frozenset({"music:musician", "author", "article:author"})
_SKIPPED_PRIVACIES = frozenset({"private", "forced_private"})

_FLOW_METADATA_CACHE: OrderedDict[str, dict[str, str | None]] = OrderedDict()


@dataclass(frozen=True)
class FlowUrlMatch:
    kind: Literal["song", "playlist", "session", "project"]
    url: str
    song_id: str | None = None
    playlist_id: str | None = None


@dataclass(frozen=True)
class FlowSongMetadata:
    audio_url: str
    title: str
    author: str
    used_fallback: bool = False
    artwork_url: str | None = None
    page_url: str | None = None
    duration_ms: int | None = None
    clip_id: str | None = None


@dataclass(frozen=True)
class FlowResolveResult:
    status: Literal["success", "unsupported_collection", "error"]
    kind: Literal["song", "playlist", "session", "project"]
    song: FlowSongMetadata | None = None
    error: str | None = None
    playlist_name: str | None = None
    songs: tuple[FlowSongMetadata, ...] = ()
    skipped: int = 0


def _is_http_url(value: str | None) -> bool:
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if not stripped:
        return False
    try:
        parsed = urlparse(stripped)
    except ValueError:
        return False
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc)


def _flow_song_page_url(song_id: str) -> str:
    return FLOW_SONG_PAGE_URL.format(uuid=song_id.lower())


def classify_flow_url(query: str) -> FlowUrlMatch | None:
    """Classify a Flow Music URL as song, playlist, session, or project, or return None."""
    stripped = (query or "").strip()
    if not stripped:
        return None
    try:
        parsed = urlparse(stripped)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    host = (parsed.hostname or "").lower()
    if host not in FLOW_HOSTS:
        return None

    path = parsed.path.rstrip("/")
    lower_path = path.lower()
    for prefix in ("/song/", "/embed/"):
        if lower_path.startswith(prefix):
            song_id = path[len(prefix) :]
            if _UUID_RE.fullmatch(song_id):
                return FlowUrlMatch(kind="song", url=stripped, song_id=song_id.lower())
            return None

    if lower_path.startswith("/playlist/"):
        playlist_id = path[len("/playlist/") :]
        if _UUID_RE.fullmatch(playlist_id):
            return FlowUrlMatch(kind="playlist", url=stripped, playlist_id=playlist_id.lower())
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
        self.og_images: list[str] = []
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
        elif key in _IMAGE_META_KEYS:
            self.og_images.append(content)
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
    """Extract playable audio URL, title, author, and artwork from a Flow song HTML page."""
    parser = _FlowMetaParser()
    parser.feed(html)
    parser.close()

    normalized_id = song_id.lower()
    audio_url, used_fallback = _select_audio_url(parser.og_audios, normalized_id)
    fallback_artist = next((a for a in parser.artist_candidates if a.strip()), None)
    title, author = _split_title_and_author(parser.og_title, fallback_artist=fallback_artist)
    artwork_url = next((url.strip() for url in parser.og_images if _is_http_url(url)), None)
    return FlowSongMetadata(
        audio_url=audio_url,
        title=title,
        author=author,
        used_fallback=used_fallback,
        artwork_url=artwork_url,
        page_url=_flow_song_page_url(normalized_id),
        clip_id=normalized_id,
    )


def _parse_duration_ms(raw: Any) -> int | None:
    if isinstance(raw, Mapping):
        if "value" in raw:
            raw = raw["value"]
        elif "seconds" in raw:
            raw = raw["seconds"]
        else:
            return None
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        seconds = float(raw)
    elif isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        try:
            seconds = float(stripped)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return int(round(seconds * 1000))


def _is_clip_playable(clip: Any) -> bool:
    if not isinstance(clip, Mapping):
        return False
    if clip.get("deleted_at"):
        return False
    privacy = clip.get("privacy")
    if isinstance(privacy, str) and privacy.strip().lower() in _SKIPPED_PRIVACIES:
        return False
    return True


def _clip_to_song_metadata(
    clip_id: str,
    clip: Mapping[str, Any],
    *,
    usernames: Mapping[str, str],
) -> FlowSongMetadata:
    normalized_id = clip_id.lower()
    raw_audio = clip.get("audio_url")
    if isinstance(raw_audio, str) and _is_http_url(raw_audio):
        audio_url = raw_audio.strip()
        used_fallback = False
    else:
        audio_url = fallback_clip_url(normalized_id)
        used_fallback = True

    raw_title = clip.get("title")
    title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else DEFAULT_FLOW_TITLE

    raw_author_id = clip.get("author_id")
    author_key = str(raw_author_id).strip() if raw_author_id is not None else ""
    author = (usernames.get(author_key) or "").strip() or DEFAULT_FLOW_API_AUTHOR

    raw_image = clip.get("image_url")
    artwork_url = raw_image.strip() if isinstance(raw_image, str) and _is_http_url(raw_image) else None

    duration_ms = _parse_duration_ms(clip.get("duration"))
    return FlowSongMetadata(
        audio_url=audio_url,
        title=title,
        author=author,
        used_fallback=used_fallback,
        artwork_url=artwork_url,
        page_url=_flow_song_page_url(normalized_id),
        duration_ms=duration_ms,
        clip_id=normalized_id,
    )


async def _read_json(resp: Any) -> Any:
    try:
        return await resp.json(content_type=None)
    except TypeError:
        return await resp.json()


async def _api_get_json(
    session: Any,
    url: str,
    *,
    timeout: aiohttp.ClientTimeout,
) -> Any | None:
    headers = {"User-Agent": FLOW_USER_AGENT}
    try:
        async with session.get(url, headers=headers, timeout=timeout) as resp:
            if resp.status >= 400:
                log.warning("Flow API GET %s returned HTTP %s", url, resp.status)
                return None
            return await _read_json(resp)
    except (aiohttp.ClientError, TimeoutError, ValueError, OSError) as exc:
        log.warning("Flow API GET %s failed: %s", url, exc)
        return None


async def _api_post_json(
    session: Any,
    url: str,
    payload: dict[str, Any],
    *,
    timeout: aiohttp.ClientTimeout,
) -> Any | None:
    headers = {"User-Agent": FLOW_USER_AGENT}
    try:
        async with session.post(url, json=payload, headers=headers, timeout=timeout) as resp:
            if resp.status >= 400:
                log.warning("Flow API POST %s returned HTTP %s", url, resp.status)
                return None
            return await _read_json(resp)
    except (aiohttp.ClientError, TimeoutError, ValueError, OSError) as exc:
        log.warning("Flow API POST %s failed: %s", url, exc)
        return None


async def _fetch_clips_map(
    session: Any,
    clip_ids: list[str],
    *,
    timeout: aiohttp.ClientTimeout,
) -> dict[str, Any] | None:
    unique_ids = list(dict.fromkeys(clip_ids))
    clips_by_id: dict[str, Any] = {}
    url = f"{FLOW_API_BASE}/clips"
    for start in range(0, len(unique_ids), FLOW_CLIPS_BATCH_SIZE):
        batch = unique_ids[start : start + FLOW_CLIPS_BATCH_SIZE]
        data = await _api_post_json(session, url, {"clip_ids": batch}, timeout=timeout)
        if not isinstance(data, Mapping):
            return None
        raw_clips = data.get("clips")
        if not isinstance(raw_clips, Mapping):
            return None
        for key, value in raw_clips.items():
            key_str = str(key)
            clips_by_id[key_str] = value
            lowered = key_str.lower()
            if lowered not in clips_by_id:
                clips_by_id[lowered] = value
    return clips_by_id


async def _fetch_usernames_map(
    session: Any,
    user_ids: list[str],
    *,
    timeout: aiohttp.ClientTimeout,
) -> dict[str, str]:
    unique_ids = list(dict.fromkeys(uid for uid in user_ids if uid))
    if not unique_ids:
        return {}
    usernames: dict[str, str] = {}
    url = f"{FLOW_API_BASE}/usernames/get"
    for start in range(0, len(unique_ids), FLOW_CLIPS_BATCH_SIZE):
        batch = unique_ids[start : start + FLOW_CLIPS_BATCH_SIZE]
        data = await _api_post_json(session, url, {"user_ids": batch}, timeout=timeout)
        if not isinstance(data, Mapping):
            continue
        rows = data.get("data")
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            uid = row.get("user_id")
            username = row.get("username")
            if uid is not None and isinstance(username, str) and username.strip():
                usernames[str(uid).strip()] = username.strip()
    return usernames


async def _fetch_playlist_name(
    session: Any,
    playlist_id: str,
    *,
    timeout: aiohttp.ClientTimeout,
) -> str:
    url = f"{FLOW_API_BASE}/playlists?playlist_ids={playlist_id}"
    data = await _api_get_json(session, url, timeout=timeout)
    if not isinstance(data, Mapping):
        return DEFAULT_FLOW_PLAYLIST_NAME
    playlists = data.get("playlists")
    if not isinstance(playlists, list) or not playlists:
        return DEFAULT_FLOW_PLAYLIST_NAME
    chosen = None
    for item in playlists:
        if isinstance(item, Mapping) and str(item.get("id") or "").lower() == playlist_id.lower():
            chosen = item
            break
    if chosen is None and isinstance(playlists[0], Mapping):
        chosen = playlists[0]
    if chosen is not None:
        name = chosen.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return DEFAULT_FLOW_PLAYLIST_NAME


async def _resolve_flow_song_via_api(
    song_id: str,
    *,
    timeout: float = FLOW_FETCH_TIMEOUT_SECONDS,
    session: aiohttp.ClientSession | None = None,
) -> FlowResolveResult | None:
    """Resolve a single Flow song via the JSON API, or return None to fall back to HTML."""
    client_timeout = aiohttp.ClientTimeout(total=timeout)
    owns_session = session is None
    active_session = session or aiohttp.ClientSession(timeout=client_timeout)
    try:
        clips_by_id = await _fetch_clips_map(active_session, [song_id], timeout=client_timeout)
        if clips_by_id is None:
            return None
        clip = clips_by_id.get(song_id)
        if clip is None:
            clip = clips_by_id.get(song_id.lower())
        if clip is None:
            return None
        if not _is_clip_playable(clip):
            return FlowResolveResult(
                status="error",
                kind="song",
                error="That Flow Music song is private or has been deleted.",
            )
        author_id = clip.get("author_id")
        user_ids = [str(author_id).strip()] if author_id is not None and str(author_id).strip() else []
        usernames = await _fetch_usernames_map(active_session, user_ids, timeout=client_timeout)
        song = _clip_to_song_metadata(song_id, clip, usernames=usernames)
        return FlowResolveResult(status="success", kind="song", song=song)
    except Exception as exc:
        log.warning("Failed to resolve Flow song %s via API: %s", song_id, exc)
        return None
    finally:
        if owns_session:
            await active_session.close()


async def _resolve_flow_playlist(
    playlist_id: str,
    *,
    timeout: float = FLOW_FETCH_TIMEOUT_SECONDS,
    session: aiohttp.ClientSession | None = None,
) -> FlowResolveResult:
    """Resolve a public Flow Music playlist via the JSON API."""
    client_timeout = aiohttp.ClientTimeout(total=timeout)
    owns_session = session is None
    active_session = session or aiohttp.ClientSession(timeout=client_timeout)
    try:
        ordered_clip_ids: list[str] = []
        offset = 0
        while len(ordered_clip_ids) < FLOW_PLAYLIST_MAX_CLIPS:
            page_url = (
                f"{FLOW_API_BASE}/playlists/{playlist_id}"
                f"?limit={FLOW_PLAYLIST_PAGE_LIMIT}&offset={offset}"
            )
            page_data = await _api_get_json(active_session, page_url, timeout=client_timeout)
            if page_data is None:
                if offset == 0:
                    return FlowResolveResult(
                        status="error",
                        kind="playlist",
                        error="Could not load that Flow Music playlist right now. Please try again.",
                    )
                break
            if not isinstance(page_data, Mapping) or not isinstance(page_data.get("clips"), list):
                if offset == 0:
                    return FlowResolveResult(
                        status="error",
                        kind="playlist",
                        error="Could not read that Flow Music playlist.",
                    )
                break
            page_clips = page_data["clips"]
            if not page_clips:
                break
            for item in page_clips:
                if len(ordered_clip_ids) >= FLOW_PLAYLIST_MAX_CLIPS:
                    break
                if not isinstance(item, Mapping):
                    continue
                raw_cid = item.get("clip_id")
                if isinstance(raw_cid, str) and raw_cid.strip():
                    ordered_clip_ids.append(raw_cid.strip())
            if len(page_clips) < FLOW_PLAYLIST_PAGE_LIMIT:
                break
            offset += len(page_clips)

        if not ordered_clip_ids:
            return FlowResolveResult(
                status="error",
                kind="playlist",
                error="That Flow Music playlist is empty or could not be found.",
            )

        clips_by_id = await _fetch_clips_map(active_session, ordered_clip_ids, timeout=client_timeout)
        if clips_by_id is None:
            return FlowResolveResult(
                status="error",
                kind="playlist",
                error="Could not load songs from that Flow Music playlist right now.",
            )

        playable_entries: list[tuple[str, Mapping[str, Any]]] = []
        skipped = 0
        for cid in ordered_clip_ids:
            clip = clips_by_id.get(cid)
            if clip is None:
                clip = clips_by_id.get(cid.lower())
            if not _is_clip_playable(clip):
                skipped += 1
                continue
            playable_entries.append((cid, clip))

        if not playable_entries:
            return FlowResolveResult(
                status="error",
                kind="playlist",
                error="No playable songs were found in that Flow Music playlist.",
                skipped=skipped,
            )

        author_ids = [
            str(clip.get("author_id")).strip()
            for _, clip in playable_entries
            if clip.get("author_id") is not None and str(clip.get("author_id")).strip()
        ]
        usernames = await _fetch_usernames_map(active_session, author_ids, timeout=client_timeout)
        playlist_name = await _fetch_playlist_name(active_session, playlist_id, timeout=client_timeout)

        songs = tuple(
            _clip_to_song_metadata(cid, clip, usernames=usernames)
            for cid, clip in playable_entries
        )
        return FlowResolveResult(
            status="success",
            kind="playlist",
            playlist_name=playlist_name,
            songs=songs,
            skipped=skipped,
        )
    except Exception as exc:
        log.warning("Failed to resolve Flow playlist %s: %s", playlist_id, exc)
        return FlowResolveResult(
            status="error",
            kind="playlist",
            error="Could not load that Flow Music playlist right now. Please try again.",
        )
    finally:
        if owns_session:
            await active_session.close()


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
    except (aiohttp.ClientError, TimeoutError, UnicodeDecodeError, OSError) as exc:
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

    try:
        if match.kind == "playlist":
            assert match.playlist_id is not None
            return await _resolve_flow_playlist(
                match.playlist_id,
                timeout=timeout,
                session=session,
            )

        assert match.song_id is not None
        api_result = await _resolve_flow_song_via_api(
            match.song_id,
            timeout=timeout,
            session=session,
        )
        if api_result is not None:
            return api_result

        html = await fetch_flow_song_html(match.url, timeout=timeout, session=session)
        if html:
            song = parse_flow_song_html(html, match.song_id)
        else:
            song = FlowSongMetadata(
                audio_url=fallback_clip_url(match.song_id),
                title=DEFAULT_FLOW_TITLE,
                author=DEFAULT_FLOW_AUTHOR,
                used_fallback=True,
                page_url=_flow_song_page_url(match.song_id),
                clip_id=match.song_id,
            )
        return FlowResolveResult(status="success", kind="song", song=song)
    except Exception as exc:
        log.warning("Unexpected error resolving Flow Music URL %s: %s", query, exc)
        return FlowResolveResult(
            status="error",
            kind=match.kind,
            error="Could not resolve that Flow Music link right now.",
        )


def _remember_flow_metadata(key: str | None, payload: dict[str, str | None]) -> None:
    if not key:
        return
    _FLOW_METADATA_CACHE[key] = payload
    _FLOW_METADATA_CACHE.move_to_end(key)
    while len(_FLOW_METADATA_CACHE) > FLOW_METADATA_CACHE_MAX:
        _FLOW_METADATA_CACHE.popitem(last=False)


def apply_flow_metadata(track: wavelink.Playable, song: FlowSongMetadata) -> None:
    """Override Lavalink's filename-derived metadata with Flow song metadata and cache it."""
    track._title = song.title
    track._author = song.author
    if song.artwork_url:
        track._artwork = song.artwork_url
    extras_dict: dict[str, str | None] = {
        "source": "flowmusic",
        "title": song.title,
        "author": song.author,
        "artwork": song.artwork_url,
        "page_url": song.page_url,
    }
    track.extras = extras_dict
    for key in (getattr(track, "identifier", None), getattr(track, "uri", None)):
        if isinstance(key, str) and key:
            _remember_flow_metadata(key, dict(extras_dict))


def _extras_to_dict(extras: Any) -> dict[str, Any] | None:
    if extras is None:
        return None
    if isinstance(extras, Mapping):
        return dict(extras)
    try:
        return dict(extras)
    except (TypeError, ValueError):
        pass
    raw = getattr(extras, "__dict__", None)
    if isinstance(raw, dict):
        return dict(raw)
    return None


def flow_metadata_for(track: Any) -> dict[str, str | None] | None:
    """Return Flow Music metadata for a track from extras or the fallback cache, else None."""
    if track is None:
        return None
    extras_map = _extras_to_dict(getattr(track, "extras", None))
    if extras_map and extras_map.get("source") == "flowmusic":
        return {
            "source": "flowmusic",
            "title": extras_map.get("title"),
            "author": extras_map.get("author"),
            "artwork": extras_map.get("artwork"),
            "page_url": extras_map.get("page_url"),
        }
    for attr in ("identifier", "uri"):
        key = getattr(track, attr, None)
        if isinstance(key, str) and key in _FLOW_METADATA_CACHE:
            _FLOW_METADATA_CACHE.move_to_end(key)
            return dict(_FLOW_METADATA_CACHE[key])
    return None


def flow_display(track: Any) -> tuple[str | None, str | None, str | None]:
    """Return (title, author, artwork) preferring Flow metadata when available."""
    if track is None:
        return (None, None, None)
    plain_title = getattr(track, "title", None)
    plain_author = getattr(track, "author", None)
    plain_artwork = getattr(track, "artwork", None)
    meta = flow_metadata_for(track)
    if meta is None:
        return (plain_title, plain_author, plain_artwork)
    return (
        meta.get("title") or plain_title,
        meta.get("author") or plain_author,
        meta.get("artwork") or plain_artwork,
    )
