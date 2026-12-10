"""Google Flow Music song resolution in /play and !play. Mocked only: no network, Discord, or Lavalink."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import aiohttp
import pytest
import wavelink

import cogs.music as music_module
import cogs.utils.flow_music as flow_music
from cogs.music import Music
from cogs.utils.flow_music import (
    DEFAULT_FLOW_AUTHOR,
    DEFAULT_FLOW_TITLE,
    FlowResolveResult,
    classify_flow_url,
    fallback_clip_url,
    parse_flow_song_html,
    resolve_flow_url,
)

SONG_UUID = "12345678-9abc-def0-1234-56789abcdef0"
FALLBACK_M4A = f"https://storage.googleapis.com/producer-app-public/clips/{SONG_UUID}.m4a"


def playable(identifier: str, title: str | None = None, author: str = "Unknown"):
    return wavelink.Playable(
        data={
            "encoded": identifier,
            "info": {
                "identifier": identifier,
                "isSeekable": True,
                "author": author,
                "length": 180000,
                "isStream": False,
                "position": 0,
                "title": title or identifier,
                "uri": identifier,
                "sourceName": "http",
            },
            "pluginInfo": {},
        }
    )


@pytest.fixture(autouse=True)
def no_live_calls(monkeypatch):
    def boom(*_args, **_kwargs):
        raise AssertionError("live Lavalink call")

    async def no_api(*_args, **_kwargs):
        return None

    monkeypatch.setattr(wavelink.Playable, "search", boom)
    monkeypatch.setattr(flow_music, "_resolve_flow_song_via_api", no_api)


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


# --- URL classification -----------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        f"https://www.flowmusic.app/song/{SONG_UUID}",
        f"https://flowmusic.app/song/{SONG_UUID}",
        f"http://flowmusic.app/song/{SONG_UUID}",
        f"https://www.flowmusic.app/song/{SONG_UUID}/",
        f"https://flowmusic.app/song/{SONG_UUID}?utm_source=share",
        f"https://www.flowmusic.app/song/{SONG_UUID}/?ref=discord",
    ],
)
def test_classify_flow_song_urls(url):
    match = classify_flow_url(url)
    assert match is not None
    assert match.kind == "song"
    assert match.song_id == SONG_UUID


@pytest.mark.parametrize(
    ("url", "expected_kind"),
    [
        ("https://flowmusic.app/session/abc-123", "session"),
        ("https://www.flowmusic.app/session/abc-123/", "session"),
        ("http://flowmusic.app/project/proj-456?view=1", "project"),
        ("https://www.flowmusic.app/project/proj-456", "project"),
    ],
)
def test_classify_flow_session_and_project_urls(url, expected_kind):
    match = classify_flow_url(url)
    assert match is not None
    assert match.kind == expected_kind
    assert match.song_id is None


@pytest.mark.parametrize(
    "query",
    [
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://soundcloud.com/artist/track",
        "https://flowmusic.app/song/not-a-uuid",
        "https://flowmusic.app/about",
        "flowmusic.app/song/" + SONG_UUID,
        "never gonna give you up",
    ],
)
def test_classify_non_flow_urls_returns_none(query):
    assert classify_flow_url(query) is None


# --- HTML parsing & fallback ------------------------------------------------


def test_parse_flow_html_og_audio_and_by_artist():
    html = """
    <html><head>
      <meta property="og:title" content="Neon Skyline by Starlight" />
      <meta property="og:audio" content="https://cdn.example.com/audio/neon.m4a" />
    </head></html>
    """
    song = parse_flow_song_html(html, SONG_UUID)
    assert song.audio_url == "https://cdn.example.com/audio/neon.m4a"
    assert song.title == "Neon Skyline"
    assert song.author == "Starlight"
    assert not song.used_fallback


def test_parse_flow_html_prefers_m4a_over_wav():
    html = """
    <html><head>
      <meta property="og:title" content="Crystal Rain" />
      <meta property="og:audio" content="https://cdn.example.com/audio/crystal.wav" />
      <meta property="og:audio:secure_url" content="https://cdn.example.com/audio/crystal.m4a" />
      <meta name="author" content="Echoes" />
    </head></html>
    """
    song = parse_flow_song_html(html, SONG_UUID)
    assert song.audio_url == "https://cdn.example.com/audio/crystal.m4a"
    assert song.title == "Crystal Rain"
    assert song.author == "Echoes"
    assert not song.used_fallback


def test_parse_flow_html_wav_only_falls_back_to_gcs_m4a():
    html = """
    <html><head>
      <meta property="og:title" content="Wave Only" />
      <meta property="og:audio" content="https://cdn.example.com/audio/wave.wav?token=1" />
    </head></html>
    """
    song = parse_flow_song_html(html, SONG_UUID)
    assert song.audio_url == fallback_clip_url(SONG_UUID) == FALLBACK_M4A
    assert song.title == "Wave Only"
    assert song.author == DEFAULT_FLOW_AUTHOR
    assert song.used_fallback


def test_parse_flow_html_missing_og_audio_falls_back_to_gcs_m4a():
    html = "<html><head><meta property='og:title' content='No Audio Tag' /></head></html>"
    song = parse_flow_song_html(html, SONG_UUID)
    assert song.audio_url == FALLBACK_M4A
    assert song.title == "No Audio Tag"
    assert song.author == DEFAULT_FLOW_AUTHOR
    assert song.used_fallback


def test_resolve_flow_url_fetch_failure_uses_m4a_fallback_and_simple_title(monkeypatch):
    async def fail_fetch(*_args, **_kwargs):
        return None

    monkeypatch.setattr(flow_music, "fetch_flow_song_html", fail_fetch)
    result = asyncio.run(resolve_flow_url(f"https://flowmusic.app/song/{SONG_UUID}"))
    assert result is not None
    assert result.status == "success"
    assert result.song is not None
    assert result.song.audio_url == FALLBACK_M4A
    assert result.song.title == DEFAULT_FLOW_TITLE
    assert SONG_UUID not in result.song.title
    assert ".m4a" not in result.song.title
    assert result.song.author == DEFAULT_FLOW_AUTHOR
    assert result.song.used_fallback


def test_fetch_flow_song_html_handles_client_error_gracefully():
    class _FailingSession:
        def get(self, *_args, **_kwargs):
            raise aiohttp.ClientError("network down")

    html = asyncio.run(
        flow_music.fetch_flow_song_html(
            f"https://flowmusic.app/song/{SONG_UUID}",
            session=_FailingSession(),
        )
    )
    assert html is None


# --- _resolve_tracks & _play integration ------------------------------------


def test_resolve_tracks_searches_resolved_audio_url_and_overrides_track_metadata(monkeypatch):
    music = _music()
    page_url = f"https://www.flowmusic.app/song/{SONG_UUID}?ref=test"
    resolved_audio = "https://cdn.example.com/clips/song.m4a"
    searched = []

    async def fake_fetch(url, **_kwargs):
        assert url == page_url
        return (
            f'<meta property="og:title" content="Midnight Drive by Kommotion">'
            f'<meta property="og:audio" content="{resolved_audio}">'
        )

    async def fake_search(query, source=None):
        searched.append((query, source))
        return [playable(f"{SONG_UUID}.m4a", title=f"{SONG_UUID}.m4a", author="Unknown")]

    monkeypatch.setattr(flow_music, "fetch_flow_song_html", fake_fetch)
    music._search = fake_search

    outcome = asyncio.run(music._resolve_tracks(page_url))
    assert searched == [(resolved_audio, None)]
    assert len(outcome.tracks) == 1
    track = outcome.tracks[0]
    assert track.title == "Midnight Drive"
    assert track.author == "Kommotion"


def test_play_searches_resolved_audio_url_not_html_page(monkeypatch):
    music = _music()
    page_url = f"https://flowmusic.app/song/{SONG_UUID}"
    searched = []

    async def fake_fetch(_url, **_kwargs):
        return '<meta property="og:title" content="Solar Flare by Nova">'

    async def fake_search(query, source=None):
        searched.append((query, source))
        return [playable(f"{SONG_UUID}.m4a", title=f"{SONG_UUID}.m4a", author="Unknown")]

    monkeypatch.setattr(flow_music, "fetch_flow_song_html", fake_fetch)
    music._search = fake_search

    ctx = _Ctx()
    asyncio.run(music._play(ctx, page_url))

    assert searched == [(FALLBACK_M4A, None)]
    queued = _queued(music)
    assert len(queued) == 1
    assert queued[0].track.title == "Solar Flare"
    assert queued[0].track.author == "Nova"
    assert ctx.sent[-1].title == "Queued up"
    assert ctx.sent[-1].description == page_url


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://flowmusic.app/session/abc123",
        "https://www.flowmusic.app/project/xyz789",
    ],
)
def test_session_and_project_links_rejected_without_search_or_stopping_radio(bad_url):
    music = _music()
    radio_stopped = []
    confirm_called = []

    music._radio_active = lambda _guild_id: True

    async def fake_confirm(*_args, **_kwargs):
        confirm_called.append(True)
        return True

    async def fake_stop_radio(*_args, **_kwargs):
        radio_stopped.append(True)

    async def no_search(*_args, **_kwargs):
        raise AssertionError("session/project link must not be searched")

    music._confirm_mode_switch = fake_confirm
    music._stop_radio = fake_stop_radio
    music._search = no_search

    ctx = _Ctx()
    asyncio.run(music._play(ctx, bad_url))

    assert confirm_called == []
    assert radio_stopped == []
    assert _queued(music) == []
    assert len(ctx.sent) == 1
    msg = ctx.sent[0]
    text = msg.description if hasattr(msg, "description") else str(msg)
    assert "single song link" in text.lower()


def test_flow_resolve_failure_before_radio_confirm_does_not_stop_radio(monkeypatch):
    music = _music()
    radio_stopped = []
    confirm_called = []

    music._radio_active = lambda _guild_id: True

    async def fake_confirm(*_args, **_kwargs):
        confirm_called.append(True)
        return True

    async def fake_stop_radio(*_args, **_kwargs):
        radio_stopped.append(True)

    async def boom_resolve(*_args, **_kwargs):
        raise RuntimeError("unexpected resolve failure")

    monkeypatch.setattr(music_module, "resolve_flow_url", boom_resolve)
    music._confirm_mode_switch = fake_confirm
    music._stop_radio = fake_stop_radio

    ctx = _Ctx()
    asyncio.run(music._play(ctx, f"https://flowmusic.app/song/{SONG_UUID}"))

    assert confirm_called == []
    assert radio_stopped == []
    assert _queued(music) == []
    assert ctx.sent[-1].title == "Error"


def test_flow_lavalink_load_failure_replies_with_friendly_error_embed(monkeypatch):
    music = _music()

    async def fake_fetch(*_args, **_kwargs):
        return None

    async def empty_search(*_args, **_kwargs):
        return None

    monkeypatch.setattr(flow_music, "fetch_flow_song_html", fake_fetch)
    music._search = empty_search

    ctx = _Ctx()
    asyncio.run(music._play(ctx, f"https://flowmusic.app/song/{SONG_UUID}"))

    assert _queued(music) == []
    assert ctx.sent[-1].title == "Error"
    assert "playable tracks" in ctx.sent[-1].description.lower()


def test_flow_song_with_radio_active_confirms_then_plays(monkeypatch):
    music = _music()
    radio_stopped = []
    confirm_called = []

    music._radio_active = lambda _guild_id: True

    async def fake_confirm(*_args, **_kwargs):
        confirm_called.append(True)
        return True

    async def fake_stop_radio(*_args, **_kwargs):
        radio_stopped.append(True)
        music._radio_active = lambda _guild_id: False

    async def fake_ensure_voice(*_args, **_kwargs):
        return True

    async def fake_fetch(*_args, **_kwargs):
        return '<meta property="og:title" content="After Radio by Kommotion">'

    async def fake_search(query, source=None):
        assert query == FALLBACK_M4A
        return [playable(f"{SONG_UUID}.m4a")]

    monkeypatch.setattr(flow_music, "fetch_flow_song_html", fake_fetch)
    music._confirm_mode_switch = fake_confirm
    music._stop_radio = fake_stop_radio
    music._ensure_voice_after_mode_switch = fake_ensure_voice
    music._search = fake_search

    ctx = _Ctx()
    asyncio.run(music._play(ctx, f"https://flowmusic.app/song/{SONG_UUID}"))

    assert confirm_called == [True]
    assert radio_stopped == [True]
    queued = _queued(music)
    assert len(queued) == 1
    assert queued[0].track.title == "After Radio"
    assert queued[0].track.author == "Kommotion"
