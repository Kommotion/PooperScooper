"""Flow Music playlist support, richer song metadata, and card display. Mocked only: no network."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import aiohttp
import discord
import pytest
import wavelink

import cogs.music as music_module
import cogs.utils.flow_music as flow_music
from cogs.music import (
    MAX_QUEUE,
    Music,
    NowPlayingView,
    PlayableTarget,
    TrackResolve,
    _is_supported_music_host,
    first_playable_from_message,
    queue_result_copy,
)
from cogs.utils.flow_music import (
    DEFAULT_FLOW_API_AUTHOR,
    DEFAULT_FLOW_PLAYLIST_NAME,
    FLOW_METADATA_CACHE_MAX,
    FlowResolveResult,
    FlowSongMetadata,
    apply_flow_metadata,
    classify_flow_url,
    fallback_clip_url,
    flow_display,
    flow_metadata_for,
    resolve_flow_url,
)

PLAYLIST_UUID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
CLIP_1 = "11111111-1111-1111-1111-111111111111"
CLIP_2 = "22222222-2222-2222-2222-222222222222"
CLIP_3 = "33333333-3333-3333-3333-333333333333"
CLIP_4 = "44444444-4444-4444-4444-444444444444"
CLIP_5 = "55555555-5555-5555-5555-555555555555"
CLIP_6 = "66666666-6666-6666-6666-666666666666"


@pytest.fixture(autouse=True)
def clean_flow_cache_and_block_live_search(monkeypatch):
    flow_music._FLOW_METADATA_CACHE.clear()

    def boom(*_args, **_kwargs):
        raise AssertionError("live Lavalink call")

    monkeypatch.setattr(wavelink.Playable, "search", boom)
    yield
    flow_music._FLOW_METADATA_CACHE.clear()


def _playable(
    identifier: str,
    *,
    title: str | None = None,
    author: str = "Unknown",
    uri: str | None = None,
    artwork: str | None = None,
    length: int = 181940,
) -> wavelink.Playable:
    return wavelink.Playable(
        data={
            "encoded": f"enc:{identifier}",
            "info": {
                "identifier": identifier,
                "isSeekable": True,
                "author": author,
                "length": length,
                "isStream": False,
                "position": 0,
                "title": title or identifier,
                "uri": uri if uri is not None else identifier,
                "artworkUrl": artwork,
                "sourceName": "http",
            },
            "pluginInfo": {},
        }
    )


class _FakeResponse:
    def __init__(self, status: int = 200, *, json_data=None, text_data: str = "") -> None:
        self.status = status
        self._json_data = json_data
        self._text_data = text_data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def json(self, **_kwargs):
        if isinstance(self._json_data, Exception):
            raise self._json_data
        return self._json_data

    async def text(self):
        return self._text_data


class _FakeSession:
    def __init__(self, *, get_handler=None, post_handler=None) -> None:
        self._get_handler = get_handler
        self._post_handler = post_handler
        self.get_calls: list[str] = []
        self.post_calls: list[tuple[str, dict]] = []

    def get(self, url: str, **kwargs):
        self.get_calls.append(url)
        if self._get_handler is None:
            raise AssertionError(f"Unexpected GET {url}")
        result = self._get_handler(url, kwargs)
        if isinstance(result, Exception):
            raise result
        return result

    def post(self, url: str, **kwargs):
        payload = kwargs.get("json")
        self.post_calls.append((url, payload))
        if self._post_handler is None:
            raise AssertionError(f"Unexpected POST {url}")
        result = self._post_handler(url, payload, kwargs)
        if isinstance(result, Exception):
            raise result
        return result


class _Typing:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class _Channel:
    def __init__(self) -> None:
        self.sent = []

    async def send(self, *_args, **kwargs):
        self.sent.append(kwargs)


class _Ctx:
    def __init__(self) -> None:
        self.sent = []
        self.guild = SimpleNamespace(id=42)
        self.channel = _Channel()
        self.author = SimpleNamespace(id=7)
        self.message = SimpleNamespace(author=self.author)

    def typing(self):
        return _Typing()

    async def send(self, *args, **kwargs):
        self.sent.append(kwargs.get("embed") if "embed" in kwargs else (args[0] if args else None))


def _music() -> Music:
    music = Music.__new__(Music)
    music._sessions = {}
    music._lavalink_ready = lambda: True
    music._ensure_player_task = lambda _session: None
    music._get_player = lambda _guild: None
    music._radio_active = lambda _guild_id: False
    return music


def _queued(music: Music) -> list:
    session = music._session(42)
    found = []
    while not session.music_queue.empty():
        found.append(session.music_queue.get_nowait())
    return found


def _walk_payload(components):
    for component in components:
        yield component
        nested = component.get("components")
        if isinstance(nested, list):
            yield from _walk_payload(nested)
        accessory = component.get("accessory")
        if isinstance(accessory, dict):
            yield accessory


def _card_texts(view: NowPlayingView) -> str:
    chunks = []
    for item in view.walk_children():
        content = getattr(item, "content", None)
        if isinstance(content, str):
            chunks.append(content)
    return "\n".join(chunks)


# --- URL classification -----------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected_kind", "expected_id"),
    [
        (f"https://flowmusic.app/playlist/{PLAYLIST_UUID}", "playlist", PLAYLIST_UUID),
        (f"https://www.flowmusic.app/playlist/{PLAYLIST_UUID}/", "playlist", PLAYLIST_UUID),
        (f"http://flowmusic.app/playlist/{PLAYLIST_UUID}?ref=discord", "playlist", PLAYLIST_UUID),
        (f"https://flowmusic.app/song/{CLIP_1}", "song", CLIP_1),
        (f"https://www.flowmusic.app/song/{CLIP_1}", "song", CLIP_1),
        (f"https://flowmusic.app/embed/{CLIP_2}", "song", CLIP_2),
        (f"https://www.flowmusic.app/embed/{CLIP_2}/?autoplay=1", "song", CLIP_2),
    ],
)
def test_classify_flow_playlist_song_and_embed_urls(url, expected_kind, expected_id):
    match = classify_flow_url(url)
    assert match is not None
    assert match.kind == expected_kind
    if expected_kind == "playlist":
        assert match.playlist_id == expected_id
        assert match.song_id is None
    else:
        assert match.song_id == expected_id
        assert match.playlist_id is None


@pytest.mark.parametrize(
    "bad_url",
    [
        f"https://evilflowmusic.app/playlist/{PLAYLIST_UUID}",
        f"https://flowmusic.app.evil.com/playlist/{PLAYLIST_UUID}",
        f"https://sub.flowmusic.app/song/{CLIP_1}",
        f"ftp://flowmusic.app/playlist/{PLAYLIST_UUID}",
        f"ftp://www.flowmusic.app/song/{CLIP_1}",
        f"https://flowmusic.app/playlists/{PLAYLIST_UUID}",
        f"https://flowmusic.app/playlist/{PLAYLIST_UUID}/extra",
        f"https://flowmusic.app/song/{CLIP_1}/extra",
        f"https://flowmusic.app/embed/{CLIP_1}/extra",
        "https://flowmusic.app/playlist/not-a-uuid",
        "https://flowmusic.app/embed/12345",
        "https://flowmusic.app/about",
        "https://www.flowmusic.app/",
        f"flowmusic.app/playlist/{PLAYLIST_UUID}",
    ],
)
def test_classify_flow_url_rejects_invalid_hosts_paths_uuids_and_schemes(bad_url):
    assert classify_flow_url(bad_url) is None


# --- Playlist resolver with mocked HTTP -------------------------------------


def test_resolve_flow_playlist_ordered_clips_usernames_and_name():
    def handle_get(url, _kwargs):
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        if parsed.path == f"/__api/playlists/{PLAYLIST_UUID}":
            assert qs["limit"] == ["100"]
            assert qs["offset"] == ["0"]
            return _FakeResponse(
                json_data={
                    "clips": [
                        {"id": "row-1", "clip_id": CLIP_3, "playlist_id": PLAYLIST_UUID, "sort_index": None},
                        {"id": "row-2", "clip_id": CLIP_1, "playlist_id": PLAYLIST_UUID, "sort_index": None},
                        {"id": "row-3", "clip_id": CLIP_2, "playlist_id": PLAYLIST_UUID, "sort_index": None},
                    ]
                }
            )
        if parsed.path == "/__api/playlists" and qs.get("playlist_ids") == [PLAYLIST_UUID]:
            return _FakeResponse(
                json_data={
                    "playlists": [
                        {"id": PLAYLIST_UUID, "name": "Late Night Synth", "num_songs": 3, "privacy": "public"}
                    ]
                }
            )
        raise AssertionError(f"Unexpected GET {url}")

    def handle_post(url, payload, _kwargs):
        parsed = urlparse(url)
        if parsed.path == "/__api/clips":
            assert payload == {"clip_ids": [CLIP_3, CLIP_1, CLIP_2]}
            # Intentionally return keys in a different order than requested.
            return _FakeResponse(
                json_data={
                    "clips": {
                        CLIP_1: {
                            "title": "Neon Drift",
                            "audio_url": f"https://media.flowmusic.app/clips/{CLIP_1}.m4a",
                            "image_url": "https://media.flowmusic.app/assets/art1.jpg",
                            "duration": {"value": "181.94"},
                            "author_id": "user-a",
                            "privacy": "public",
                            "deleted_at": None,
                        },
                        CLIP_2: {
                            "title": "Ghost Echo",
                            "audio_url": None,  # missing -> fallback_clip_url
                            "image_url": "https://media.flowmusic.app/assets/art2.jpg",
                            "duration": "95.5",
                            "author_id": "user-missing",
                            "privacy": "unlisted",
                            "deleted_at": None,
                        },
                        CLIP_3: {
                            "title": "Opening Pulse",
                            "audio_url": f"https://media.flowmusic.app/clips/{CLIP_3}.m4a",
                            "image_url": "https://media.flowmusic.app/assets/art3.jpg",
                            "duration": {"value": "210.0"},
                            "author_id": "user-b",
                            "privacy": "public",
                            "deleted_at": None,
                        },
                    }
                }
            )
        if parsed.path == "/__api/usernames/get":
            assert set(payload["user_ids"]) == {"user-a", "user-b", "user-missing"}
            return _FakeResponse(
                json_data={
                    "data": [
                        {"user_id": "user-a", "username": "SynthWizard", "fallback_name": "Anon"},
                        {"user_id": "user-b", "username": "NightRunner", "fallback_name": "Anon2"},
                        {"user_id": "user-missing", "username": "", "fallback_name": "Fallback"},
                    ]
                }
            )
        raise AssertionError(f"Unexpected POST {url}")

    session = _FakeSession(get_handler=handle_get, post_handler=handle_post)
    result = asyncio.run(
        resolve_flow_url(f"https://www.flowmusic.app/playlist/{PLAYLIST_UUID}", session=session)
    )

    assert result is not None
    assert result.status == "success"
    assert result.kind == "playlist"
    assert result.playlist_name == "Late Night Synth"
    assert result.skipped == 0
    assert [song.clip_id for song in result.songs] == [CLIP_3, CLIP_1, CLIP_2]

    first, second, third = result.songs
    assert first.title == "Opening Pulse"
    assert first.author == "NightRunner"
    assert first.audio_url == f"https://media.flowmusic.app/clips/{CLIP_3}.m4a"
    assert first.artwork_url == "https://media.flowmusic.app/assets/art3.jpg"
    assert first.duration_ms == 210000
    assert first.page_url == f"https://www.flowmusic.app/song/{CLIP_3}"
    assert not first.used_fallback

    assert second.title == "Neon Drift"
    assert second.author == "SynthWizard"
    assert second.duration_ms == 181940

    assert third.title == "Ghost Echo"
    assert third.author == DEFAULT_FLOW_API_AUTHOR
    assert third.audio_url == fallback_clip_url(CLIP_2)
    assert third.used_fallback
    assert third.duration_ms == 95500


def test_resolve_flow_playlist_paging_and_batching_chunks_of_50():
    all_ids = [f"00000000-0000-0000-0000-{i:012d}" for i in range(120)]
    clip_batches: list[int] = []
    offsets_seen: list[int] = []

    def handle_get(url, _kwargs):
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        if parsed.path == f"/__api/playlists/{PLAYLIST_UUID}":
            offset = int(qs["offset"][0])
            limit = int(qs["limit"][0])
            offsets_seen.append(offset)
            chunk = all_ids[offset : offset + limit]
            return _FakeResponse(
                json_data={
                    "clips": [
                        {"id": f"row-{cid}", "clip_id": cid, "playlist_id": PLAYLIST_UUID, "sort_index": None}
                        for cid in chunk
                    ]
                }
            )
        if parsed.path == "/__api/playlists":
            return _FakeResponse(json_data={"playlists": []})
        raise AssertionError(f"Unexpected GET {url}")

    def handle_post(url, payload, _kwargs):
        parsed = urlparse(url)
        if parsed.path == "/__api/clips":
            batch = payload["clip_ids"]
            clip_batches.append(len(batch))
            return _FakeResponse(
                json_data={
                    "clips": {
                        cid: {
                            "title": f"Track {cid[-3:]}",
                            "audio_url": f"https://media.flowmusic.app/clips/{cid}.m4a",
                            "image_url": f"https://media.flowmusic.app/assets/{cid[-3:]}.jpg",
                            "duration": {"value": "120"},
                            "author_id": "u1",
                            "privacy": "public",
                            "deleted_at": None,
                        }
                        for cid in batch
                    }
                }
            )
        if parsed.path == "/__api/usernames/get":
            return _FakeResponse(json_data={"data": [{"user_id": "u1", "username": "DJ"}]})
        raise AssertionError(f"Unexpected POST {url}")

    session = _FakeSession(get_handler=handle_get, post_handler=handle_post)
    result = asyncio.run(
        resolve_flow_url(f"https://flowmusic.app/playlist/{PLAYLIST_UUID}", session=session)
    )

    assert result is not None
    assert result.status == "success"
    assert offsets_seen == [0, 100]
    assert clip_batches == [50, 50, 20]
    assert len(result.songs) == 120
    assert [s.clip_id for s in result.songs] == all_ids
    assert result.playlist_name == DEFAULT_FLOW_PLAYLIST_NAME


def test_resolve_flow_playlist_filters_null_deleted_private_and_forced_private():
    ordered = [CLIP_1, CLIP_2, CLIP_3, CLIP_4, CLIP_5, CLIP_6]

    def handle_get(url, _kwargs):
        parsed = urlparse(url)
        if parsed.path == f"/__api/playlists/{PLAYLIST_UUID}":
            return _FakeResponse(
                json_data={"clips": [{"clip_id": cid} for cid in ordered]}
            )
        if parsed.path == "/__api/playlists":
            return _FakeResponse(json_data={"playlists": [{"id": PLAYLIST_UUID, "name": "Filtered Mix"}]})
        raise AssertionError(url)

    def handle_post(url, _payload, _kwargs):
        parsed = urlparse(url)
        if parsed.path == "/__api/clips":
            return _FakeResponse(
                json_data={
                    "clips": {
                        CLIP_1: {
                            "title": "Public Song",
                            "audio_url": f"https://media.flowmusic.app/clips/{CLIP_1}.m4a",
                            "privacy": "public",
                            "deleted_at": None,
                            "author_id": "u1",
                        },
                        CLIP_2: None,  # null clip -> skipped
                        CLIP_3: {
                            "title": "Deleted Song",
                            "audio_url": f"https://media.flowmusic.app/clips/{CLIP_3}.m4a",
                            "privacy": "public",
                            "deleted_at": "2026-01-01T00:00:00Z",
                            "author_id": "u1",
                        },
                        CLIP_4: {
                            "title": "Private Song",
                            "audio_url": f"https://media.flowmusic.app/clips/{CLIP_4}.m4a",
                            "privacy": "private",
                            "deleted_at": None,
                            "author_id": "u1",
                        },
                        CLIP_5: {
                            "title": "Forced Private Song",
                            "audio_url": f"https://media.flowmusic.app/clips/{CLIP_5}.m4a",
                            "privacy": "forced_private",
                            "deleted_at": None,
                            "author_id": "u1",
                        },
                        CLIP_6: {
                            "title": "Unlisted Gem",
                            "audio_url": f"https://media.flowmusic.app/clips/{CLIP_6}.m4a",
                            "privacy": "unlisted",
                            "deleted_at": None,
                            "author_id": "u1",
                        },
                    }
                }
            )
        if parsed.path == "/__api/usernames/get":
            return _FakeResponse(json_data={"data": [{"user_id": "u1", "username": "Creator"}]})
        raise AssertionError(url)

    session = _FakeSession(get_handler=handle_get, post_handler=handle_post)
    result = asyncio.run(
        resolve_flow_url(f"https://flowmusic.app/playlist/{PLAYLIST_UUID}", session=session)
    )

    assert result is not None
    assert result.status == "success"
    assert result.skipped == 4
    assert [song.title for song in result.songs] == ["Public Song", "Unlisted Gem"]
    assert [song.clip_id for song in result.songs] == [CLIP_1, CLIP_6]


def test_resolve_flow_playlist_empty_unknown_and_network_failure_return_friendly_error():
    empty_session = _FakeSession(get_handler=lambda _url, _kw: _FakeResponse(json_data={"clips": []}))
    empty_res = asyncio.run(
        resolve_flow_url(f"https://flowmusic.app/playlist/{PLAYLIST_UUID}", session=empty_session)
    )
    assert empty_res is not None
    assert empty_res.status == "error"
    assert empty_res.kind == "playlist"
    assert empty_res.error
    assert "empty" in empty_res.error.lower() or "found" in empty_res.error.lower()

    failing_session = _FakeSession(
        get_handler=lambda _url, _kw: aiohttp.ClientError("connection reset")
    )
    fail_res = asyncio.run(
        resolve_flow_url(f"https://flowmusic.app/playlist/{PLAYLIST_UUID}", session=failing_session)
    )
    assert fail_res is not None
    assert fail_res.status == "error"
    assert fail_res.kind == "playlist"
    assert fail_res.error


def test_resolve_flow_single_song_uses_api_first_and_falls_back_to_html():
    def api_post(url, payload, _kwargs):
        parsed = urlparse(url)
        if parsed.path == "/__api/clips":
            assert payload == {"clip_ids": [CLIP_1]}
            return _FakeResponse(
                json_data={
                    "clips": {
                        CLIP_1: {
                            "title": "API Track",
                            "audio_url": f"https://media.flowmusic.app/clips/{CLIP_1}.m4a",
                            "image_url": "https://media.flowmusic.app/assets/cover.jpg",
                            "duration": {"value": "142.5"},
                            "author_id": "u42",
                            "privacy": "public",
                            "deleted_at": None,
                        }
                    }
                }
            )
        if parsed.path == "/__api/usernames/get":
            return _FakeResponse(json_data={"data": [{"user_id": "u42", "username": "FlowArtist"}]})
        raise AssertionError(url)

    api_session = _FakeSession(post_handler=api_post)
    api_res = asyncio.run(
        resolve_flow_url(f"https://flowmusic.app/embed/{CLIP_1}", session=api_session)
    )
    assert api_res is not None
    assert api_res.status == "success"
    assert api_res.kind == "song"
    assert api_res.song is not None
    assert api_res.song.title == "API Track"
    assert api_res.song.author == "FlowArtist"
    assert api_res.song.artwork_url == "https://media.flowmusic.app/assets/cover.jpg"
    assert api_res.song.duration_ms == 142500
    assert api_res.song.page_url == f"https://www.flowmusic.app/song/{CLIP_1}"

    # When API returns null clip, falls back to HTML scrape.
    fallback_session = _FakeSession(
        post_handler=lambda _url, _p, _kw: _FakeResponse(json_data={"clips": {CLIP_2: None}}),
        get_handler=lambda _url, _kw: _FakeResponse(
            text_data=(
                '<meta property="og:title" content="Scraped Song by Scraped Artist" />'
                '<meta property="og:audio" content="https://cdn.example.com/scraped.m4a" />'
                '<meta property="og:image" content="https://cdn.example.com/scraped.jpg" />'
            )
        ),
    )
    html_res = asyncio.run(
        resolve_flow_url(f"https://flowmusic.app/song/{CLIP_2}", session=fallback_session)
    )
    assert html_res is not None
    assert html_res.status == "success"
    assert html_res.song is not None
    assert html_res.song.title == "Scraped Song"
    assert html_res.song.author == "Scraped Artist"
    assert html_res.song.audio_url == "https://cdn.example.com/scraped.m4a"
    assert html_res.song.artwork_url == "https://cdn.example.com/scraped.jpg"


# --- Metadata application, extras, and fallback cache -----------------------


def test_apply_flow_metadata_and_fallback_cache_recovery():
    audio_url = f"https://media.flowmusic.app/clips/{CLIP_1}.m4a"
    artwork_url = "https://media.flowmusic.app/assets/cover1.jpg"
    page_url = f"https://www.flowmusic.app/song/{CLIP_1}"
    song = FlowSongMetadata(
        audio_url=audio_url,
        title="Starlight Highway",
        author="Kommotion",
        artwork_url=artwork_url,
        page_url=page_url,
        duration_ms=181940,
        clip_id=CLIP_1,
    )

    track = _playable(audio_url, title=f"{CLIP_1}.m4a", author="Unknown", uri=audio_url)
    apply_flow_metadata(track, song)

    assert track.title == "Starlight Highway"
    assert track.author == "Kommotion"
    assert track.artwork == artwork_url
    extras = dict(track.extras)
    assert extras == {
        "source": "flowmusic",
        "title": "Starlight Highway",
        "author": "Kommotion",
        "artwork": artwork_url,
        "page_url": page_url,
    }
    assert flow_metadata_for(track) == extras
    assert flow_display(track) == ("Starlight Highway", "Kommotion", artwork_url)

    # Fresh Playable rebuilt from Lavalink event: no extras, raw filename title, no artwork.
    rebuilt = _playable(audio_url, title=f"{CLIP_1}.m4a", author="Unknown", uri=audio_url, artwork=None)
    assert dict(rebuilt.extras) == {}
    assert rebuilt.artwork is None
    assert flow_metadata_for(rebuilt) == extras
    assert flow_display(rebuilt) == ("Starlight Highway", "Kommotion", artwork_url)

    # Unrelated non-Flow track returns None and plain values.
    other = _playable("yt-123", title="Regular Song", author="Regular Artist", uri="https://youtu.be/abc", artwork="https://img/yt.jpg")
    assert flow_metadata_for(other) is None
    assert flow_display(other) == ("Regular Song", "Regular Artist", "https://img/yt.jpg")


def test_flow_metadata_cache_is_bounded():
    for i in range(FLOW_METADATA_CACHE_MAX + 50):
        key = f"https://media.flowmusic.app/clips/clip-{i}.m4a"
        track = _playable(key, uri=key)
        apply_flow_metadata(
            track,
            FlowSongMetadata(audio_url=key, title=f"Song {i}", author="Artist"),
        )
    assert len(flow_music._FLOW_METADATA_CACHE) <= FLOW_METADATA_CACHE_MAX


# --- Now playing card with Flow artwork & metadata --------------------------


def test_now_playing_card_shows_flow_title_author_page_url_and_cover_art_thumbnail():
    audio_url = f"https://media.flowmusic.app/clips/{CLIP_1}.m4a"
    artwork_url = "https://media.flowmusic.app/assets/neon_art.jpg"
    page_url = f"https://www.flowmusic.app/song/{CLIP_1}"
    song = FlowSongMetadata(
        audio_url=audio_url,
        title="Midnight Neon",
        author="FlowCreator",
        artwork_url=artwork_url,
        page_url=page_url,
        clip_id=CLIP_1,
    )

    loaded = _playable(audio_url, title=f"{CLIP_1}.m4a", author="Unknown", uri=audio_url)
    apply_flow_metadata(loaded, song)
    # Simulate a rebuilt Playable that lost extras and private overrides.
    rebuilt = _playable(audio_url, title=f"{CLIP_1}.m4a", author="Unknown", uri=audio_url, artwork=None)

    cog = SimpleNamespace(
        music_queue=SimpleNamespace(qsize=lambda: 1),
        repeat_enabled=False,
        loop_enabled=False,
        shuffle_mode=False,
    )
    author = SimpleNamespace(display_name="Jacqu", name="Jacqu")
    entry = SimpleNamespace(
        track=rebuilt,
        ctx=SimpleNamespace(message=SimpleNamespace(author=author)),
    )

    view = NowPlayingView(cog, entry)
    flat = list(_walk_payload(view.to_components()))
    thumb_urls = [
        item["media"]["url"]
        for item in flat
        if item.get("type") == discord.ComponentType.thumbnail.value
    ]
    assert artwork_url in thumb_urls

    text = _card_texts(view)
    assert "Midnight Neon" in text
    assert "FlowCreator" in text
    assert page_url in text


# --- first_playable_from_message & link detection ---------------------------


def test_first_playable_from_message_accepts_flow_playlist_and_ignores_lookalike():
    playlist_url = f"https://flowmusic.app/playlist/{PLAYLIST_UUID}"
    song_url = f"https://www.flowmusic.app/song/{CLIP_1}"
    embed_url = f"https://flowmusic.app/embed/{CLIP_2}"

    msg = SimpleNamespace(
        content=f"bad https://evilflowmusic.app/playlist/{PLAYLIST_UUID} good {playlist_url}",
        attachments=[],
    )
    assert first_playable_from_message(msg) == PlayableTarget(url=playlist_url, label=None)
    assert first_playable_from_message(SimpleNamespace(content=song_url, attachments=[])) == PlayableTarget(
        url=song_url, label=None
    )
    assert first_playable_from_message(SimpleNamespace(content=embed_url, attachments=[])) == PlayableTarget(
        url=embed_url, label=None
    )

    for rejected in (
        f"https://evilflowmusic.app/playlist/{PLAYLIST_UUID}",
        f"https://flowmusic.app.evil.com/song/{CLIP_1}",
        "https://flowmusic.app/about",
        "https://flowmusic.app/session/abc123",
        "https://flowmusic.app/project/proj123",
        "https://flowmusic.app/playlist/not-a-uuid",
    ):
        assert not _is_supported_music_host(rejected)
        assert first_playable_from_message(SimpleNamespace(content=rejected, attachments=[])) is None


# --- _resolve_tracks & _play integration for Flow playlists -----------------


def test_play_flow_playlist_preserves_order_limits_concurrency_and_reports_counts(monkeypatch):
    songs = tuple(
        FlowSongMetadata(
            audio_url=f"https://media.flowmusic.app/clips/clip-{i}.m4a",
            title=f"Song {i}",
            author=f"Artist {i}",
            artwork_url=f"https://media.flowmusic.app/assets/art-{i}.jpg",
            page_url=f"https://www.flowmusic.app/song/00000000-0000-0000-0000-{i:012d}",
            clip_id=f"00000000-0000-0000-0000-{i:012d}",
        )
        for i in range(6)
    )

    async def fake_resolve(url, **_kwargs):
        assert url == f"https://flowmusic.app/playlist/{PLAYLIST_UUID}"
        return FlowResolveResult(
            status="success",
            kind="playlist",
            playlist_name="Road Trip Mix",
            songs=songs,
            skipped=2,
        )

    in_flight = 0
    max_in_flight = 0

    async def fake_search(query, source=None):
        nonlocal in_flight, max_in_flight
        assert source is None
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            # Make earlier tracks finish slower to prove order is preserved.
            idx = int(query.rsplit("clip-", 1)[1].split(".", 1)[0])
            await asyncio.sleep(0.01 * (6 - idx))
            if idx == 3:
                return None  # simulate one unloadable track
            return [_playable(query, title=f"clip-{idx}.m4a", author="Unknown", uri=query)]
        finally:
            in_flight -= 1

    monkeypatch.setattr(music_module, "resolve_flow_url", fake_resolve)
    music = _music()
    music._search = fake_search

    ctx = _Ctx()
    asyncio.run(music._play(ctx, f"https://flowmusic.app/playlist/{PLAYLIST_UUID}"))

    assert max_in_flight <= 4
    queued = _queued(music)
    assert [e.track.title for e in queued] == ["Song 0", "Song 1", "Song 2", "Song 4", "Song 5"]
    assert queued[0].track.author == "Artist 0"
    assert queued[0].track.artwork == "https://media.flowmusic.app/assets/art-0.jpg"

    embed = ctx.sent[-1]
    assert embed.title == "Queued up"
    assert embed.colour == discord.Colour.blue()
    assert "5 songs" in embed.description
    assert "Road Trip Mix" in embed.description
    assert "2 private or deleted songs were skipped" in embed.description
    assert "1 track couldn't be loaded" in embed.description


def test_play_flow_playlist_error_sends_red_embed_without_stopping_radio(monkeypatch):
    async def fake_resolve(_url, **_kwargs):
        return FlowResolveResult(
            status="error",
            kind="playlist",
            error="That Flow Music playlist is empty or could not be found.",
        )

    monkeypatch.setattr(music_module, "resolve_flow_url", fake_resolve)
    music = _music()
    music._radio_active = lambda _gid: True
    confirm_called = []

    async def fake_confirm(*_args, **_kwargs):
        confirm_called.append(True)
        return True

    music._confirm_mode_switch = fake_confirm

    ctx = _Ctx()
    asyncio.run(music._play(ctx, f"https://flowmusic.app/playlist/{PLAYLIST_UUID}"))

    assert confirm_called == []
    assert _queued(music) == []
    embed = ctx.sent[-1]
    assert embed.title == "Error"
    assert embed.colour == discord.Colour.red()
    assert "empty" in embed.description.lower()


def test_queue_result_copy_for_named_flow_playlist():
    notice = queue_result_copy(
        f"https://flowmusic.app/playlist/{PLAYLIST_UUID}",
        3,
        1,
        TrackResolve(
            [],
            unplayable=1,
            playlist_name="Chill *Hits*",
            unavailable_skipped=2,
        ),
    )
    assert not notice.error
    assert notice.title == "Queued up"
    assert "3 songs" in notice.description
    assert r"Chill \*Hits\*" in notice.description
    assert "2 private or deleted songs" in notice.description
    assert "1 track couldn't be loaded" in notice.description
    assert f"capped at {MAX_QUEUE}" in notice.description
