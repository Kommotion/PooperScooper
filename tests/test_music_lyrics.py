"""/lyrics slash command, LavaLyrics REST parsing, pagination, and Lavalink template checks.

Completely offline: no live Discord, no live Lavalink, no network calls.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace

import discord
import pytest
import wavelink
import yaml
from discord import app_commands

from cogs.music import (
    DEFAULT_RADIO_STATIONS,
    EMBED_TITLE_LIMIT,
    LYRICS_NOT_FOUND_MESSAGE,
    LYRICS_PAGE_CHAR_LIMIT,
    LyricsPaginationView,
    Music,
    RadioState,
    lyrics_embed_title,
    lyrics_rest_path,
    paginate_lyrics,
    parse_lyrics_payload,
)
from cogs.utils.lavalink_server import LavalinkSettings, write_lavalink_config

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_PATH = REPO_ROOT / "lavalink" / "application.yml.template"


def playable(
    identifier: str = "track123456",
    title: str | None = "Bohemian Rhapsody",
    author: str | None = "Queen",
    *,
    stream: bool = False,
):
    return wavelink.Playable(
        data={
            "encoded": f"enc-{identifier}",
            "info": {
                "identifier": identifier,
                "isSeekable": not stream,
                "author": author if author is not None else "",
                "length": 0 if stream else 354000,
                "isStream": stream,
                "position": 0,
                "title": title if title is not None else "",
                "uri": f"https://open.spotify.com/track/{identifier}",
                "sourceName": "spotify",
            },
            "pluginInfo": {},
        }
    )


class _FakeNode:
    def __init__(self, session_id: str | None = "sess-abc123", handler=None) -> None:
        self.session_id = session_id
        self.uri = "http://localhost:2333"
        self.calls: list[dict] = []
        self._handler = handler

    async def send(self, method: str = "GET", *, path: str, data=None, params=None):
        self.calls.append({"method": method, "path": path, "data": data, "params": params})
        if self._handler is None:
            return None
        result = self._handler(method=method, path=path, data=data, params=params)
        if asyncio.iscoroutine(result):
            return await result
        return result


class _FakePlayer(wavelink.Player):
    def __init__(self, guild, *, current=None, node=None) -> None:
        self._guild = guild
        self._current = current
        self._connected = True
        self._node = node

    @property
    def guild(self):
        return self._guild

    @property
    def current(self):
        return self._current

    @property
    def node(self):
        return self._node


class _FakeMessage:
    def __init__(self, embed=None, view=None) -> None:
        self.embed = embed
        self.view = view
        self.edits: list[dict] = []

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        if "embed" in kwargs:
            self.embed = kwargs["embed"]
        if "view" in kwargs:
            self.view = kwargs["view"]
        return self


class _FakeResponse:
    def __init__(self) -> None:
        self.deferred = False
        self.defer_kwargs: list[dict] = []
        self.messages: list[tuple[object, dict]] = []
        self.edits: list[dict] = []

    def is_done(self) -> bool:
        return self.deferred or bool(self.messages) or bool(self.edits)

    async def defer(self, **kwargs):
        self.deferred = True
        self.defer_kwargs.append(kwargs)

    async def send_message(self, content=None, **kwargs):
        self.messages.append((content, kwargs))

    async def edit_message(self, **kwargs):
        self.edits.append(kwargs)


class _FakeFollowup:
    def __init__(self) -> None:
        self.messages: list[tuple[object, dict]] = []

    async def send(self, content=None, **kwargs):
        self.messages.append((content, kwargs))
        if kwargs.get("wait"):
            return _FakeMessage(embed=kwargs.get("embed"), view=kwargs.get("view"))
        return None


def _fake_guild(guild_id: int = 932057681307512922, player=None):
    return SimpleNamespace(id=guild_id, name="MTS", voice_client=player)


def _fake_interaction(*, guild=None, guild_id: int = 932057681307512922, user_id: int = 77):
    return SimpleNamespace(
        guild=guild,
        guild_id=guild.id if guild is not None else guild_id,
        user=SimpleNamespace(id=user_id, display_name="Listener", name="listener"),
        response=_FakeResponse(),
        followup=_FakeFollowup(),
    )


def _music() -> Music:
    music = Music.__new__(Music)
    music._sessions = {}
    music.bot = SimpleNamespace(get_guild=lambda _gid: None)
    return music


def _buttons(view: discord.ui.View) -> list[discord.ui.Button]:
    return [item for item in view.children if isinstance(item, discord.ui.Button)]


# --- command shape ----------------------------------------------------------


def test_lyrics_command_shape_and_guild_only():
    cmd = Music.lyrics
    assert isinstance(cmd, app_commands.Command)
    assert cmd.name == "lyrics"
    assert cmd.guild_only is True
    assert cmd.parameters == []


# --- nothing playing & radio mode -------------------------------------------


def test_lyrics_when_nothing_playing_no_player_and_no_current_track():
    async def scenario():
        music = _music()

        # Case 1: no voice player at all.
        guild_no_player = _fake_guild(player=None)
        inter1 = _fake_interaction(guild=guild_no_player)
        await Music.lyrics.callback(music, inter1)
        assert inter1.response.deferred is False
        assert len(inter1.response.messages) == 1
        msg1, kwargs1 = inter1.response.messages[0]
        assert "nothing is playing" in msg1.lower()
        assert kwargs1.get("ephemeral") is True

        # Case 2: connected player with no current track.
        node = _FakeNode(handler=lambda **_kw: pytest.fail("Node.send must not be called"))
        guild_idle = _fake_guild()
        guild_idle.voice_client = _FakePlayer(guild_idle, current=None, node=node)
        inter2 = _fake_interaction(guild=guild_idle)
        await Music.lyrics.callback(music, inter2)
        assert inter2.response.deferred is False
        assert len(inter2.response.messages) == 1
        msg2, kwargs2 = inter2.response.messages[0]
        assert "nothing is playing" in msg2.lower()
        assert kwargs2.get("ephemeral") is True
        assert node.calls == []

    asyncio.run(scenario())


def test_lyrics_when_radio_mode_is_on_replies_exact_not_found():
    async def scenario():
        music = _music()
        node = _FakeNode(handler=lambda **_kw: pytest.fail("Node.send must not be called in radio mode"))
        guild = _fake_guild(guild_id=42)
        guild.voice_client = _FakePlayer(
            guild,
            current=playable("radio-stream", "SomaFM Christmas Lounge", "SomaFM", stream=True),
            node=node,
        )
        session = music._session(guild.id)
        session.radio = RadioState(
            DEFAULT_RADIO_STATIONS[0],
            SimpleNamespace(guild=guild),
            idle_seconds=120.0,
        )

        inter = _fake_interaction(guild=guild)
        await Music.lyrics.callback(music, inter)

        assert inter.response.deferred is False
        assert len(inter.response.messages) == 1
        msg, _kwargs = inter.response.messages[0]
        assert msg == "No lyrics found for this one"
        assert msg == LYRICS_NOT_FOUND_MESSAGE
        assert node.calls == []

    asyncio.run(scenario())


# --- REST path, params, deferral, and error handling ------------------------


def test_lyrics_node_send_path_params_and_defer():
    async def scenario():
        music = _music()
        seen_deferred_before_send: list[bool] = []
        guild_id = 932057681307512922
        session_id = "lavalink-session-xyz"

        def handler(**_kwargs):
            seen_deferred_before_send.append(inter.response.deferred)
            return {
                "sourceName": "spotify",
                "provider": "Musixmatch",
                "text": "Is this the real life?\nIs this just fantasy?\n\n   \n",
                "lines": [],
            }

        node = _FakeNode(session_id=session_id, handler=handler)
        guild = _fake_guild(guild_id=guild_id)
        guild.voice_client = _FakePlayer(
            guild,
            current=playable("bohemian", "Bohemian Rhapsody", "Queen"),
            node=node,
        )
        inter = _fake_interaction(guild=guild)

        await Music.lyrics.callback(music, inter)

        # Deferred BEFORE the REST call ran.
        assert seen_deferred_before_send == [True]
        assert inter.response.deferred is True

        # Exact Node.send arguments.
        assert len(node.calls) == 1
        call = node.calls[0]
        assert call["method"] == "GET"
        assert call["path"] == f"v4/sessions/{session_id}/players/{guild_id}/track/lyrics"
        assert call["path"] == lyrics_rest_path(session_id, guild_id)
        assert call["params"] == {"skipTrackSource": "true"}

        # Verify Wavelink's URI join (f"{node.uri}/{path.removesuffix('/')}") has no double slash.
        joined_uri = f"{node.uri}/{call['path'].removesuffix('/')}"
        assert joined_uri == f"http://localhost:2333/v4/sessions/{session_id}/players/{guild_id}/track/lyrics"
        assert "//v4" not in joined_uri

        # Single-page lyrics embed with title, author, stripped trailing empty lines, and source footer.
        assert len(inter.followup.messages) == 1
        content, kwargs = inter.followup.messages[0]
        assert content is None
        assert "view" not in kwargs
        embed = kwargs["embed"]
        assert isinstance(embed, discord.Embed)
        assert "Bohemian Rhapsody" in embed.title
        assert "Queen" in embed.title
        assert embed.description == "Is this the real life?\nIs this just fantasy?"
        assert "Musixmatch" in embed.footer.text
        assert "spotify" in embed.footer.text

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "case_name,handler",
    [
        ("204_none", lambda **_kw: None),
        ("empty_dict", lambda **_kw: {}),
        ("empty_text_and_lines", lambda **_kw: {"text": "  \n\n  ", "lines": []}),
        ("blank_lines_only", lambda **_kw: {"text": None, "lines": [{"line": "  "}, {"line": ""}]}),
        (
            "404_lavalink_exception",
            lambda **_kw: (_ for _ in ()).throw(
                wavelink.LavalinkException(
                    data={"status": 404, "error": "Not Found", "path": "/v4/sessions/x/players/1/track/lyrics", "timestamp": 0}
                )
            ),
        ),
        (
            "node_exception",
            lambda **_kw: (_ for _ in ()).throw(wavelink.NodeException(status=500)),
        ),
        (
            "unexpected_runtime_error",
            lambda **_kw: (_ for _ in ()).throw(RuntimeError("boom")),
        ),
    ],
)
def test_lyrics_204_empty_and_errors_reply_exact_not_found(case_name, handler):
    async def scenario():
        music = _music()
        node = _FakeNode(session_id="sess-1", handler=handler)
        guild = _fake_guild(guild_id=101)
        guild.voice_client = _FakePlayer(guild, current=playable(), node=node)
        inter = _fake_interaction(guild=guild)

        await Music.lyrics.callback(music, inter)

        assert inter.response.deferred is True
        assert len(inter.followup.messages) == 1
        content, kwargs = inter.followup.messages[0]
        assert content == "No lyrics found for this one", f"failed case {case_name}"
        assert "embed" not in kwargs

    asyncio.run(scenario())


def test_lyrics_missing_node_session_replies_exact_not_found():
    async def scenario():
        music = _music()
        node = _FakeNode(session_id=None)
        guild = _fake_guild(guild_id=101)
        guild.voice_client = _FakePlayer(guild, current=playable(), node=node)
        inter = _fake_interaction(guild=guild)

        await Music.lyrics.callback(music, inter)

        assert inter.response.deferred is True
        assert len(inter.followup.messages) == 1
        assert inter.followup.messages[0][0] == "No lyrics found for this one"
        assert node.calls == []

    asyncio.run(scenario())


# --- text vs lines[] parsing ------------------------------------------------


def test_lyrics_from_lines_array_when_text_missing_or_empty():
    async def scenario():
        music = _music()
        payload = {
            "sourceName": "lrclib",
            "provider": None,
            "text": None,
            "lines": [
                {"timestamp": 0, "duration": 2000, "line": "We're no strangers to love"},
                {"timestamp": 2000, "duration": 2000, "line": "You know the rules and so do I"},
                {"timestamp": 4000, "duration": 1000, "line": ""},
                {"timestamp": 5000, "duration": 1000, "line": "   "},
            ],
        }
        node = _FakeNode(session_id="sess-2", handler=lambda **_kw: payload)
        guild = _fake_guild(guild_id=202)
        guild.voice_client = _FakePlayer(
            guild,
            current=playable("rick", "Never Gonna Give You Up", "Rick Astley"),
            node=node,
        )
        inter = _fake_interaction(guild=guild)

        await Music.lyrics.callback(music, inter)

        assert len(inter.followup.messages) == 1
        embed = inter.followup.messages[0][1]["embed"]
        assert embed.description == "We're no strangers to love\nYou know the rules and so do I"
        assert "Never Gonna Give You Up" in embed.title
        assert "Rick Astley" in embed.title
        assert "lrclib" in embed.footer.text

    asyncio.run(scenario())


def test_parse_lyrics_payload_prefers_text_and_strips_trailing_empty_lines():
    parsed = parse_lyrics_payload(
        {
            "text": "Line A\r\n\r\nLine B\r\n\r\n   \r\n",
            "lines": [{"line": "Fallback ignored"}],
            "provider": "LRCLIB",
            "sourceName": "lrclib",
        }
    )
    assert parsed is not None
    assert parsed.text == "Line A\n\nLine B"
    # Identical provider/sourceName (case-insensitive) is not duplicated.
    assert parsed.source == "LRCLIB"

    # Empty string "text" falls back to lines[].
    fallback = parse_lyrics_payload(
        {
            "text": "   ",
            "lines": [{"line": "First"}, {"line": "Second"}, {"line": ""}],
        }
    )
    assert fallback is not None
    assert fallback.text == "First\nSecond"
    assert fallback.source is None


def test_lyrics_embed_title_handles_missing_author_and_long_titles():
    assert lyrics_embed_title("Song", "Artist") == "Song — Artist"
    assert lyrics_embed_title("Instrumental Only", "") == "Instrumental Only"
    assert lyrics_embed_title(None, None) == "Lyrics"
    long_title = lyrics_embed_title("A" * 300, "B" * 50)
    assert len(long_title) <= EMBED_TITLE_LIMIT
    assert long_title.endswith("…")


# --- pagination & invoker-only buttons + timeout ----------------------------


def test_paginate_lyrics_splits_on_line_boundaries_under_limit():
    lines = [f"Line {i:03d}: " + ("word " * 12).strip() for i in range(90)]
    full_text = "\n".join(lines)
    assert len(full_text) > 4096

    pages = paginate_lyrics(full_text)
    assert len(pages) >= 2
    assert all(0 < len(page) <= LYRICS_PAGE_CHAR_LIMIT < 4096 for page in pages)

    # Every original line appears intact (no mid-line splits when lines fit).
    reconstructed = "\n".join(pages).splitlines()
    assert reconstructed == lines


def test_paginate_lyrics_handles_oversized_single_line():
    wall = " ".join(["la"] * 2000)
    pages = paginate_lyrics(wall, max_chars=500)
    assert len(pages) > 1
    assert all(0 < len(page) <= 500 for page in pages)


def test_lyrics_long_song_paginates_with_invoker_only_buttons_and_clean_timeout():
    async def scenario():
        music = _music()
        lines = [f"Verse line {i:03d} — singing along to the chorus right now" for i in range(110)]
        long_text = "\n".join(lines)
        assert len(long_text) > 4096

        node = _FakeNode(
            session_id="sess-long",
            handler=lambda **_kw: {"text": long_text, "provider": "Musixmatch", "sourceName": "spotify"},
        )
        guild = _fake_guild(guild_id=303)
        guild.voice_client = _FakePlayer(
            guild,
            current=playable("epic", "American Pie", "Don McLean"),
            node=node,
        )
        invoker_inter = _fake_interaction(guild=guild, user_id=77)

        await Music.lyrics.callback(music, invoker_inter)

        assert len(invoker_inter.followup.messages) == 1
        _content, kwargs = invoker_inter.followup.messages[0]
        embed = kwargs["embed"]
        view = kwargs["view"]
        assert isinstance(view, LyricsPaginationView)
        assert view.message is not None
        assert len(view.pages) >= 2
        assert all(len(p) <= LYRICS_PAGE_CHAR_LIMIT < 4096 for p in view.pages)
        assert embed.description == view.pages[0]
        assert f"Page 1/{len(view.pages)}" in embed.footer.text

        # Initial button states: Previous disabled, Page indicator disabled, Next enabled.
        assert view.previous_button.disabled is True
        assert view.page_indicator.disabled is True
        assert view.page_indicator.label == f"Page 1/{len(view.pages)}"
        assert view.next_button.disabled is False

        # Non-invoker cannot press Next.
        stranger = _fake_interaction(guild=guild, user_id=999)
        assert await view.interaction_check(stranger) is False
        assert stranger.response.messages
        assert stranger.response.messages[0][1].get("ephemeral") is True

        stranger2 = _fake_interaction(guild=guild, user_id=888)
        await view.next_button.callback(stranger2)
        assert view.page_index == 0
        assert stranger2.response.messages
        assert stranger2.response.messages[0][1].get("ephemeral") is True

        # Invoker presses Next -> page 2.
        next_click = _fake_interaction(guild=guild, user_id=77)
        await view.next_button.callback(next_click)
        assert view.page_index == 1
        assert view.previous_button.disabled is False
        assert view.page_indicator.label == f"Page 2/{len(view.pages)}"
        assert len(next_click.response.edits) == 1
        assert next_click.response.edits[0]["embed"].description == view.pages[1]

        # Invoker presses Previous -> back to page 1.
        prev_click = _fake_interaction(guild=guild, user_id=77)
        await view.previous_button.callback(prev_click)
        assert view.page_index == 0
        assert view.previous_button.disabled is True
        assert len(prev_click.response.edits) == 1
        assert prev_click.response.edits[0]["embed"].description == view.pages[0]

        # Timeout disables every button and edits the message cleanly.
        await view.on_timeout()
        assert all(btn.disabled for btn in _buttons(view))
        assert len(view.message.edits) == 1
        assert view.message.edits[0]["view"] is view

    asyncio.run(scenario())


# --- Lavalink template & write_lavalink_config checks -----------------------


def test_lavalink_template_has_lavalyrics_and_preserves_all_placeholders():
    text = TEMPLATE_PATH.read_text(encoding="utf-8")

    # Original placeholders are all present and no new placeholders were introduced.
    expected_placeholders = {
        "{{SPOTIFY_CLIENT_ID}}",
        "{{SPOTIFY_SECRET}}",
        "{{SPOTIFY_COUNTRY_CODE}}",
        "{{DEEZER_ARL}}",
        "{{YTDLP_PATH}}",
        "{{LAVALINK_PORT}}",
        "{{LAVALINK_PASSWORD}}",
    }
    found_placeholders = set(re.findall(r"\{\{[A-Z0-9_]+\}\}", text))
    assert found_placeholders == expected_placeholders

    # Render via dummy substitutions and parse YAML structurally.
    rendered = text
    for placeholder, value in (
        ("{{SPOTIFY_CLIENT_ID}}", "id"),
        ("{{SPOTIFY_SECRET}}", "secret"),
        ("{{SPOTIFY_COUNTRY_CODE}}", "US"),
        ("{{DEEZER_ARL}}", ""),
        ("{{YTDLP_PATH}}", "C:/yt-dlp.exe"),
        ("{{LAVALINK_PORT}}", "2333"),
        ("{{LAVALINK_PASSWORD}}", "pass"),
    ):
        rendered = rendered.replace(placeholder, value)

    parsed = yaml.safe_load(rendered)

    # lavalink.plugins has both lavasrc and lavalyrics with maven.lavalink.dev releases repo.
    plugins_list = parsed["lavalink"]["plugins"]
    assert {"dependency": "com.github.topi314.lavasrc:lavasrc-plugin:4.8.3"} in plugins_list
    assert {
        "dependency": "com.github.topi314.lavalyrics:lavalyrics-plugin:1.1.0",
        "repository": "https://maven.lavalink.dev/releases",
    } in plugins_list

    # Root plugins.lavalyrics.sources has spotify and lrcLib.
    assert parsed["plugins"]["lavalyrics"]["sources"] == ["spotify", "lrcLib"]

    # plugins.lavasrc.lyrics-sources has exact flags (deezer/youtube false).
    lyrics_sources = parsed["plugins"]["lavasrc"]["lyrics-sources"]
    assert lyrics_sources == {
        "spotify": True,
        "deezer": False,
        "youtube": False,
        "yandexmusic": False,
        "vkmusic": False,
        "lrcLib": True,
    }


def test_write_lavalink_config_keeps_deezer_lyrics_disabled_even_with_arl(tmp_path):
    (tmp_path / "application.yml.template").write_text(
        TEMPLATE_PATH.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    fake_ytdlp = tmp_path / "yt-dlp.exe"
    fake_ytdlp.write_text("", encoding="utf-8")

    settings = LavalinkSettings(
        enabled=True,
        managed=True,
        auto_start=False,
        kill_existing=False,
        host="localhost",
        port=2333,
        password="test-password",
        java_executable="java",
        directory=tmp_path,
        ytdlp_executable=str(fake_ytdlp),
        spotify_country_code="US",
        deezer_arl="fake-arl-token",
        startup_timeout_seconds=30,
    )
    output_path = write_lavalink_config(
        settings,
        {"spotify_client_id": "cid", "spotify_secret": "csec"},
    )
    parsed = yaml.safe_load(output_path.read_text(encoding="utf-8"))

    # Audio source deezer flips to True when ARL is set, while lyrics-sources.deezer stays False.
    assert parsed["plugins"]["lavasrc"]["sources"]["deezer"] is True
    assert parsed["plugins"]["lavasrc"]["lyrics-sources"]["deezer"] is False
    assert parsed["plugins"]["lavasrc"]["lyrics-sources"]["youtube"] is False
    assert parsed["plugins"]["lavasrc"]["lyrics-sources"]["spotify"] is True
    assert parsed["plugins"]["lavasrc"]["lyrics-sources"]["lrcLib"] is True
