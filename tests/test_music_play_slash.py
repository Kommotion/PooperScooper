"""/play slash command and its autocomplete. Mocked only: no Discord, no Lavalink."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
import wavelink
from discord import app_commands
from discord.ext import commands

import cogs.music as music_module
from cogs.music import (
    AUTOCOMPLETE_CACHE_MAX,
    AUTOCOMPLETE_CACHE_TTL_SECONDS,
    AUTOCOMPLETE_DEBOUNCE_SECONDS,
    AUTOCOMPLETE_MAX_CHOICES,
    ChannelContext,
    Music,
    autocomplete_label,
    format_track_length,
    strip_play_command_prefix,
)


def playable(identifier: str, title: str | None = None, length: int = 225000, author: str = "Artist"):
    return wavelink.Playable(
        data={
            "encoded": identifier,
            "info": {
                "identifier": identifier,
                "isSeekable": True,
                "author": author,
                "length": length,
                "isStream": False,
                "position": 0,
                "title": title or identifier,
                "uri": f"https://www.youtube.com/watch?v={identifier}",
                "sourceName": "youtube",
            },
            "pluginInfo": {},
        }
    )


@pytest.fixture(autouse=True)
def no_live_calls(monkeypatch):
    def boom(*_args, **_kwargs):
        raise AssertionError("live Lavalink call")

    monkeypatch.setattr(wavelink.Playable, "search", boom)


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


class _Response:
    def __init__(self) -> None:
        self.deferred = False

    def is_done(self) -> bool:
        return self.deferred

    async def defer(self, **_kwargs):
        self.deferred = True


def _interaction(user_id: int = 7):
    return SimpleNamespace(
        guild_id=42,
        user=SimpleNamespace(id=user_id),
        response=_Response(),
    )


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _music(clock: _Clock | None = None) -> Music:
    music = Music.__new__(Music)
    music._sessions = {}
    music._lavalink_ready = lambda: True
    music._ensure_player_task = lambda _session: None
    clock = clock or _Clock()
    music._clock = clock

    async def instant_sleep(seconds):
        clock.now += seconds

    music._sleep = instant_sleep
    return music


def _queued(music: Music) -> list:
    session = music._session(42)
    found = []
    while not session.music_queue.empty():
        found.append(session.music_queue.get_nowait())
    return found


def _complete(music: Music, current: str, interaction=None):
    return asyncio.run(music._play_query_autocomplete(interaction or _interaction(), current))


# --- autocomplete -----------------------------------------------------------


def test_autocomplete_caps_at_five_and_labels_artist_title_length():
    music = _music()
    tracks = [playable(f"vid{i:08d}", f"Song {i}", length=225000 + i * 1000) for i in range(8)]
    calls = []

    async def fake_search(query, source=None):
        calls.append((query, source))
        return tracks

    music._search = fake_search
    choices = _complete(music, "song")

    assert calls == [("song", "spsearch")]
    assert len(choices) == AUTOCOMPLETE_MAX_CHOICES == 5
    for choice, track in zip(choices, tracks):
        assert isinstance(choice, app_commands.Choice)
        assert choice.name == f"{track.author} \u2013 {track.title}, {format_track_length(track.length)}"
        assert len(choice.value) <= 100
        assert "http" not in choice.value
    assert choices[0].name == "Artist \u2013 Song 0, 3:45"


def test_autocomplete_falls_back_to_ytsearch_like_play():
    music = _music()
    calls = []

    async def fake_search(query, source=None):
        calls.append(source)
        return None if source == "spsearch" else [playable("abcdefghijk", "Only One")]

    music._search = fake_search
    choices = _complete(music, "only one")
    assert calls == ["spsearch", "ytsearch"]
    assert [c.name for c in choices] == ["Artist \u2013 Only One, 3:45"]


def test_autocomplete_label_formatting_and_edge_cases():
    # Author + title with en dash (U+2013) and optional length suffix.
    assert autocomplete_label("Rick Astley", "Never Gonna Give You Up", 213000) == (
        "Rick Astley \u2013 Never Gonna Give You Up, 3:33"
    )
    assert autocomplete_label("Rick Astley", "Never Gonna Give You Up") == (
        "Rick Astley \u2013 Never Gonna Give You Up"
    )

    # Whitespace collapse.
    assert autocomplete_label("  Daft   Punk ", " Around\tthe\nWorld  ", 429000) == (
        "Daft Punk \u2013 Around the World, 7:09"
    )

    # Missing/blank author uses title only; missing/blank title falls back to "Unknown track".
    assert autocomplete_label(None, "Live Stream", None) == "Live Stream"
    assert autocomplete_label("   ", "Live Stream", 0) == "Live Stream"
    assert autocomplete_label("", "Live Stream", 225000) == "Live Stream, 3:45"
    assert autocomplete_label(None, None) == "Unknown track"
    assert autocomplete_label("Artist", "  ") == "Artist \u2013 Unknown track"

    # Trailing " - Topic" stripped from YouTube channel author names.
    assert autocomplete_label("Daft Punk - Topic", "Get Lucky", 248000) == (
        "Daft Punk \u2013 Get Lucky, 4:08"
    )
    assert autocomplete_label("Daft Punk  -  topic ", "Get Lucky") == (
        "Daft Punk \u2013 Get Lucky"
    )
    assert autocomplete_label(" - Topic", "Get Lucky") == "Get Lucky"

    # Avoid duplicating artist when title already starts with the author name.
    assert autocomplete_label("Queen", "Queen - Bohemian Rhapsody", 355000) == (
        "Queen - Bohemian Rhapsody, 5:55"
    )
    assert autocomplete_label("Queen - Topic", "queen \u2013 Bohemian Rhapsody", 355000) == (
        "queen \u2013 Bohemian Rhapsody, 5:55"
    )
    assert autocomplete_label("Artist", "Artistic Song", 180000) == (
        "Artist \u2013 Artistic Song, 3:00"
    )

    # Length suffix kept only when it still fits alongside artist + title.
    exact_fit = autocomplete_label("Artist", "a" * 85, 225000)  # "Artist – " (9) + 85 + ", 3:45" (6) = 100
    assert len(exact_fit) == 100
    assert exact_fit.endswith(", 3:45")

    drops_suffix = autocomplete_label("Artist", "a" * 87, 225000)  # 9 + 87 = 96 <= 100, +6 > 100
    assert drops_suffix == f"Artist \u2013 {'a' * 87}"
    assert len(drops_suffix) == 96

    # Long strings truncated with ellipsis to <= 100 chars, artist + title first.
    long = autocomplete_label("Long Artist", "x" * 300, 225000)
    assert len(long) <= 100
    assert long.startswith("Long Artist \u2013 ")
    assert long.endswith("…")
    assert not long.endswith(", 3:45")


def test_autocomplete_superseded_during_debounce_returns_empty():
    music = _music()
    searched = []

    async def fake_search(query, source=None):
        searched.append(query)
        return [playable("abcdefghijk", query)]

    music._search = fake_search
    interaction = _interaction()

    async def scenario():
        gate = asyncio.Event()
        real_sleep = music._sleep

        async def held_sleep(seconds):
            await gate.wait()
            await real_sleep(seconds)

        music._sleep = held_sleep
        first = asyncio.create_task(music._play_query_autocomplete(interaction, "never gon"))
        await asyncio.sleep(0)
        second = asyncio.create_task(music._play_query_autocomplete(interaction, "never gonna"))
        await asyncio.sleep(0)
        gate.set()
        return await first, await second

    old, new = asyncio.run(scenario())
    assert old == []
    assert [c.name for c in new] == ["Artist \u2013 never gonna, 3:45"]
    assert searched == ["never gonna"]


def test_autocomplete_debounce_uses_configured_pause():
    music = _music()
    slept = []

    async def record_sleep(seconds):
        slept.append(seconds)

    music._sleep = record_sleep

    async def fake_search(query, source=None):
        return [playable("abcdefghijk")]

    music._search = fake_search
    _complete(music, "abc")
    assert slept == [AUTOCOMPLETE_DEBOUNCE_SECONDS]
    assert 0.3 <= AUTOCOMPLETE_DEBOUNCE_SECONDS <= 0.5


def test_autocomplete_budget_spent_returns_empty_without_search():
    clock = _Clock()
    music = _music(clock)

    async def slow_debounce(seconds):
        clock.now += 3.0

    music._sleep = slow_debounce

    async def fake_search(query, source=None):
        raise AssertionError("should not search after the 3 second window")

    music._search = fake_search
    assert _complete(music, "abc") == []


def test_autocomplete_search_timeout_returns_empty(monkeypatch):
    music = _music()

    async def hang(query, source=None):
        await asyncio.sleep(10)

    music._search = hang
    monkeypatch.setattr(music_module, "AUTOCOMPLETE_BUDGET_SECONDS", 0.45)
    assert _complete(music, "abc") == []


def test_autocomplete_search_error_returns_empty():
    music = _music()

    async def broken(query, source=None):
        raise wavelink.LavalinkException(data={"status": 500, "error": "x", "path": "/v4/loadtracks", "timestamp": 0})

    music._search = broken
    assert _complete(music, "abc") == []


def test_autocomplete_skips_urls_short_text_and_offline_lavalink():
    music = _music()

    async def fake_search(query, source=None):
        raise AssertionError("no search expected")

    music._search = fake_search
    assert _complete(music, "https://youtu.be/abcdefghijk") == []
    assert _complete(music, "a") == []
    music._lavalink_ready = lambda: False
    assert _complete(music, "abc") == []


def test_autocomplete_cache_is_bounded_and_expires():
    clock = _Clock()
    music = _music(clock)
    keys = [music._cache_autocomplete_track(playable(f"v{i:010d}")) for i in range(AUTOCOMPLETE_CACHE_MAX + 20)]
    assert len(music._ac_cache) == AUTOCOMPLETE_CACHE_MAX
    assert music._autocomplete_pick(keys[0]) == (True, None)
    assert music._autocomplete_pick(keys[-1])[1].identifier == f"v{AUTOCOMPLETE_CACHE_MAX + 19:010d}"
    clock.now += AUTOCOMPLETE_CACHE_TTL_SECONDS + 1
    assert music._autocomplete_pick(keys[-1]) == (True, None)
    assert len(music._ac_cache) == 0
    assert music._autocomplete_pick("never gonna give you up") == (False, None)


# --- /play submit -----------------------------------------------------------


def _run_slash(music: Music, query: str, monkeypatch, *, ctx=None):
    ctx = ctx or _Ctx()
    joined = []

    async def from_interaction(interaction):
        return ctx

    async def join(c):
        joined.append(c)

    monkeypatch.setattr(commands.Context, "from_interaction", from_interaction)
    music._join_author_voice = join
    interaction = _interaction()
    asyncio.run(Music.play_slash.callback(music, interaction, query))
    return ctx, interaction, joined


def test_selecting_a_choice_queues_that_exact_cached_track(monkeypatch):
    music = _music()
    tracks = [playable("aaaaaaaaaaa", "Song A"), playable("bbbbbbbbbbb", "Song B")]

    async def fake_search(query, source=None):
        return tracks

    music._search = fake_search
    choices = _complete(music, "song")
    picked_key = choices[1].value

    async def no_resolve(*_args, **_kwargs):
        raise AssertionError("a picked suggestion must not run a fresh best-match search")

    music._resolve_tracks = no_resolve
    ctx, interaction, joined = _run_slash(music, picked_key, monkeypatch)

    assert interaction.response.deferred
    assert joined == [ctx]
    queued = _queued(music)
    assert [entry.track.identifier for entry in queued] == ["bbbbbbbbbbb"]
    assert queued[0].track is tracks[1]
    assert isinstance(queued[0].ctx, ChannelContext)
    assert ctx.sent[-1].title == "Queued up"
    assert "Song B" in ctx.sent[-1].description


def test_expired_choice_reports_error_and_queues_nothing(monkeypatch):
    music = _music()
    ctx, _interaction_, _joined = _run_slash(music, "pick:0123456789abcdef", monkeypatch)
    assert _queued(music) == []
    assert ctx.sent[-1].title == "Error"


def test_free_text_uses_best_single_match_like_play(monkeypatch):
    music = _music()
    calls = []

    async def fake_search(query, source=None):
        calls.append((query, source))
        return [playable("aaaaaaaaaaa", "Something Else"), playable("bbbbbbbbbbb", "Wonderwall")]

    music._search = fake_search
    ctx, _i, _j = _run_slash(music, "wonderwall", monkeypatch)
    assert calls == [("wonderwall", "spsearch")]
    queued = _queued(music)
    assert [entry.track.identifier for entry in queued] == ["bbbbbbbbbbb"]
    assert ctx.sent[-1].description == "wonderwall"

    # Same query through !play's path queues the same single track.
    prefix_ctx = _Ctx()
    asyncio.run(music._play(prefix_ctx, "wonderwall"))
    prefix_queued = _queued(music)
    assert [entry.track.identifier for entry in prefix_queued] == ["bbbbbbbbbbb"]
    assert prefix_queued[0].ctx is prefix_ctx
    assert prefix_ctx.sent[-1].description == ctx.sent[-1].description


def test_pasted_url_searches_without_source_prefix(monkeypatch):
    music = _music()
    calls = []
    url = "https://www.youtube.com/watch?v=abcdefghijk"

    async def fake_search(query, source=None):
        calls.append((query, source))
        return [playable("abcdefghijk", "Linked")]

    music._search = fake_search
    ctx, _i, _j = _run_slash(music, url, monkeypatch)
    assert calls == [(url, None)]
    assert [entry.track.identifier for entry in _queued(music)] == ["abcdefghijk"]
    assert ctx.sent[-1].description == url


def test_slash_stops_when_voice_join_fails(monkeypatch):
    music = _music()
    ctx = _Ctx()

    async def from_interaction(interaction):
        return ctx

    async def refuse(c):
        await c.send("You are not connected to a voice channel.")
        raise commands.CommandError("Author not connected to a voice channel.")

    async def no_resolve(*_args, **_kwargs):
        raise AssertionError("must not search when voice join failed")

    monkeypatch.setattr(commands.Context, "from_interaction", from_interaction)
    music._join_author_voice = refuse
    music._resolve_tracks = no_resolve
    asyncio.run(Music.play_slash.callback(music, _interaction(), "song"))
    assert ctx.sent == ["You are not connected to a voice channel."]
    assert _queued(music) == []


def test_channel_context_posts_later_cards_to_channel():
    ctx = _Ctx()
    wrapped = ChannelContext(ctx)
    asyncio.run(wrapped.send(content="hi"))
    assert ctx.channel.sent == [{"content": "hi"}]
    assert ctx.sent == []
    assert wrapped.guild is ctx.guild
    assert wrapped.message.author is ctx.author


# --- !play unchanged --------------------------------------------------------


def test_prefix_play_hooks_share_the_voice_join():
    music = _music()
    seen = []

    async def join(ctx):
        seen.append(ctx)

    music._join_author_voice = join
    ctx = _Ctx()
    asyncio.run(music.ensure_voice(ctx))
    assert seen == [ctx]
    for command in (Music.play, Music.play_shuffle, Music.play_playlist):
        assert command._before_invoke is Music.ensure_voice


def test_slash_command_shape():
    command = Music.play_slash
    assert isinstance(command, app_commands.Command)
    assert command.name == "play"
    assert "URL or search query" in command.description
    assert [p.name for p in command.parameters] == ["query"]
    assert command.parameters[0].autocomplete
    assert command.guild_only
    # The prefix group is still a prefix command.
    assert isinstance(Music.play, commands.Group)


# --- pasted !play / /play prefixes -----------------------------------------


def test_strip_play_command_prefix_cases():
    url = "https://www.youtube.com/watch?v=Yh3izPU8xZI"
    assert strip_play_command_prefix(None) == ""
    assert strip_play_command_prefix("") == ""
    assert strip_play_command_prefix("   ") == ""
    assert strip_play_command_prefix("!play") == ""
    assert strip_play_command_prefix("/play") == ""
    assert strip_play_command_prefix("  !PLAY  ") == ""
    assert strip_play_command_prefix(f"!play {url}") == url
    assert strip_play_command_prefix(f"/play {url}") == url
    assert strip_play_command_prefix(f"!PLAY {url}") == url
    assert strip_play_command_prefix(f"/Play {url}") == url
    assert strip_play_command_prefix(f"! {url}") == url
    assert strip_play_command_prefix(f"!{url}") == url
    assert strip_play_command_prefix(f"/ {url}") == url
    assert strip_play_command_prefix(f"/{url}") == url
    assert strip_play_command_prefix("!HTTP://example.com/a") == "HTTP://example.com/a"
    assert strip_play_command_prefix("!player one") == "!player one"
    assert strip_play_command_prefix("!playlist x") == "!playlist x"
    assert strip_play_command_prefix("!Hero") == "!Hero"
    assert strip_play_command_prefix("! player one") == "! player one"
    assert strip_play_command_prefix("wonderwall") == "wonderwall"


@pytest.mark.parametrize(
    "raw_query",
    [
        "!play https://www.youtube.com/watch?v=Yh3izPU8xZI",
        "/play https://www.youtube.com/watch?v=Yh3izPU8xZI",
        "! https://www.youtube.com/watch?v=Yh3izPU8xZI",
        "!https://www.youtube.com/watch?v=Yh3izPU8xZI",
        "!PLAY https://www.youtube.com/watch?v=Yh3izPU8xZI",
    ],
)
def test_play_slash_strips_command_prefix_before_url(raw_query, monkeypatch):
    url = "https://www.youtube.com/watch?v=Yh3izPU8xZI"
    music = _music()
    calls = []

    async def fake_search(query, source=None):
        calls.append((query, source))
        return [playable("Yh3izPU8xZI", "Linked")]

    music._search = fake_search
    _run_slash(music, raw_query, monkeypatch)

    assert calls == [(url, None)]
    assert all(source not in ("spsearch", "ytsearch") for _, source in calls)
    assert [entry.track.identifier for entry in _queued(music)] == ["Yh3izPU8xZI"]


@pytest.mark.parametrize("raw_query", ["!player one", "!Hero"])
def test_play_slash_keeps_non_command_bang_queries_as_search(raw_query, monkeypatch):
    music = _music()
    calls = []

    async def fake_search(query, source=None):
        calls.append((query, source))
        return [playable("aaaaaaaaaaa", raw_query)]

    music._search = fake_search
    _run_slash(music, raw_query, monkeypatch)

    assert calls[0] == (raw_query, "spsearch")


def test_play_slash_bare_play_prefix_does_not_raise(monkeypatch):
    music = _music()
    calls = []

    async def fake_search(query, source=None):
        calls.append((query, source))
        return None

    music._search = fake_search
    _run_slash(music, "!play", monkeypatch)


def test_autocomplete_skips_prefixed_url_without_searching():
    music = _music()
    calls = []

    async def fake_search(query, source=None):
        calls.append((query, source))
        raise AssertionError("no search expected for prefixed URL")

    music._search = fake_search
    assert _complete(music, "!play https://www.youtube.com/watch?v=Yh3izPU8xZI") == []
    assert calls == []


def test_autocomplete_keeps_player_one_as_search():
    music = _music()
    calls = []

    async def fake_search(query, source=None):
        calls.append((query, source))
        return [playable("aaaaaaaaaaa", "Player One")]

    music._search = fake_search
    choices = _complete(music, "!player one")
    assert calls == [("!player one", "spsearch")]
    assert [c.name for c in choices] == ["Artist \u2013 Player One, 3:45"]
