"""/radio mode, conflict prompts, radio idle timeout, reconnect/backoff, and station loading.

Completely offline: no live Discord, no live Lavalink, no network calls.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import discord
import pytest
import wavelink
from discord import app_commands
from discord.ext import commands

import cogs.music as music_module
from cogs.music import (
    CONFIRM_TIMEOUT_SECONDS,
    DEFAULT_RADIO_STATIONS,
    RADIO_CATEGORIES,
    RADIO_HEALTHY_SECONDS,
    RADIO_IDLE_MINUTES_DEFAULT,
    RADIO_MAX_RETRIES,
    RADIO_TITLE_POLL_SECONDS,
    RADIO_TUNING_TIMEOUT_SECONDS,
    GuildSession,
    ModeConflictView,
    Music,
    MusicEntry,
    NowPlayingView,
    RadioState,
    RadioStation,
    _radio_tuning_sound_path,
    find_radio_station,
    radio_backoff,
    radio_idle_seconds_for,
    radio_station_choices,
    radio_stations_for,
)
from cogs.utils.server_config import ServerConfig

_REAL_PLAYABLE_SEARCH = wavelink.Playable.search.__func__


def playable(identifier: str, title: str | None = None, uri: str | None = None, *, stream: bool = True):
    return wavelink.Playable(
        data={
            "encoded": f"enc-{identifier}",
            "info": {
                "identifier": identifier,
                "isSeekable": not stream,
                "author": "RadioHost",
                "length": 0 if stream else 180000,
                "isStream": stream,
                "position": 0,
                "title": title or identifier,
                "uri": uri or f"https://ice5.somafm.com/{identifier}",
                "sourceName": "http",
            },
            "pluginInfo": {},
        }
    )


@pytest.fixture(autouse=True)
def no_live_calls(monkeypatch):
    def boom(*_args, **_kwargs):
        raise AssertionError("live Lavalink call")

    async def no_title(*_args, **_kwargs):
        return None

    monkeypatch.setattr(wavelink.Playable, "search", boom)
    monkeypatch.setattr(wavelink.Pool, "fetch_tracks", boom)
    monkeypatch.setattr(music_module, "fetch_radio_song_title", no_title)


class _Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class _Typing:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class _FakeMessage:
    def __init__(self, message_id: int, channel, guild, content=None, view=None, embed=None) -> None:
        self.id = message_id
        self.channel = channel
        self.guild = guild
        self.content = content
        self.view = view
        self.embed = embed
        self.edits = []

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        if "view" in kwargs:
            self.view = kwargs["view"]
        return self


class _FakeChannel:
    def __init__(self, channel_id: int = 500, guild=None) -> None:
        self.id = channel_id
        self.guild = guild
        self.sent = []
        self._next_id = 1

    async def send(self, *args, **kwargs):
        msg_id = self._next_id
        self._next_id += 1
        content = args[0] if args else kwargs.get("content")
        msg = _FakeMessage(
            msg_id,
            self,
            self.guild,
            content=content,
            view=kwargs.get("view"),
            embed=kwargs.get("embed"),
        )
        self.sent.append(msg)
        return msg

    async def history(self, limit: int = 1):
        if self.sent:
            yield self.sent[-1]


class _FakeVoiceChannel:
    def __init__(self, channel_id: int = 900, name: str = "Lounge", members: int = 2) -> None:
        self.id = channel_id
        self.name = name
        self.voice_states = {i: SimpleNamespace() for i in range(members)}


class _FakePlayer(wavelink.Player):
    """Lightweight wavelink.Player stand-in for offline tests (no websocket/node)."""

    def __init__(self, guild, channel: _FakeVoiceChannel) -> None:
        self._guild = guild
        self._channel = channel
        self._connected = True
        self._playing = False
        self._paused = False
        self._current = None
        self.played = []
        self.stopped = 0
        self.disconnected = 0
        self.moved_to = []
        self.volumes = []
        self.queue = SimpleNamespace(clear=lambda: None)

    @property
    def guild(self):
        return self._guild

    @property
    def channel(self):
        return self._channel

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def playing(self) -> bool:
        return self._playing

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def current(self):
        return self._current

    async def play(self, track, **_kwargs):
        self.played.append(track)
        self._current = track
        self._playing = True
        self._paused = False
        return track

    async def stop(self, **_kwargs):
        self.stopped += 1
        self._playing = False
        self._paused = False
        self._current = None

    async def pause(self, value: bool):
        self._paused = value
        self._playing = not value

    async def disconnect(self, **_kwargs):
        self.disconnected += 1
        self._connected = False
        self._playing = False
        self._paused = False
        self._current = None
        self._guild.voice_client = None
        if self._guild.me is not None:
            self._guild.me.voice = None

    async def move_to(self, channel, **_kwargs):
        self.moved_to.append(channel)
        self._channel = channel
        if self._guild.me is not None:
            self._guild.me.voice = SimpleNamespace(channel=channel)

    async def set_volume(self, value: int):
        self.volumes.append(value)

    def cleanup(self):
        self._guild.voice_client = None


class _FakeGuild:
    def __init__(self, guild_id: int = 42, voice_channel: _FakeVoiceChannel | None = None) -> None:
        self.id = guild_id
        self.name = f"Guild-{guild_id}"
        self.voice_client = None
        self.me = SimpleNamespace(
            id=999,
            voice=SimpleNamespace(channel=voice_channel) if voice_channel is not None else None,
        )


class _FakeCtx:
    def __init__(
        self,
        guild: _FakeGuild,
        *,
        user_id: int = 7,
        voice_channel: _FakeVoiceChannel | None = None,
        channel: _FakeChannel | None = None,
    ) -> None:
        self.guild = guild
        self.channel = channel or _FakeChannel(guild=guild)
        self.author = SimpleNamespace(
            id=user_id,
            display_name="Nick",
            name="Nick",
            voice=SimpleNamespace(channel=voice_channel) if voice_channel is not None else None,
            roles=[],
        )
        self.message = SimpleNamespace(author=self.author)
        self.sent: list[_FakeMessage] = []
        self._on_send = None

    @property
    def voice_client(self):
        return self.guild.voice_client

    def typing(self):
        return _Typing()

    async def send(self, *args, **kwargs):
        msg = await self.channel.send(*args, **kwargs)
        self.sent.append(msg)
        if self._on_send is not None:
            self._on_send(msg)
        return msg


class _FakeResponse:
    def __init__(self) -> None:
        self.deferred = False
        self.messages = []
        self.edits = []

    def is_done(self) -> bool:
        return self.deferred or bool(self.messages) or bool(self.edits)

    async def defer(self, **_kwargs):
        self.deferred = True

    async def send_message(self, content=None, **kwargs):
        self.messages.append((content, kwargs))

    async def edit_message(self, **kwargs):
        self.edits.append(kwargs)


class _FakeFollowup:
    def __init__(self) -> None:
        self.messages = []

    async def send(self, content=None, **kwargs):
        self.messages.append((content, kwargs))


def _fake_interaction(
    *,
    guild: _FakeGuild | None = None,
    guild_id: int = 42,
    user_id: int = 7,
    voice_channel: _FakeVoiceChannel | None = None,
    namespace: SimpleNamespace | None = None,
):
    return SimpleNamespace(
        guild=guild,
        guild_id=guild.id if guild is not None else guild_id,
        user=SimpleNamespace(
            id=user_id,
            display_name="Nick",
            name="Nick",
            voice=SimpleNamespace(channel=voice_channel) if voice_channel is not None else None,
            roles=[],
        ),
        namespace=namespace,
        response=_FakeResponse(),
        followup=_FakeFollowup(),
    )


def _music(clock: _Clock | None = None) -> Music:
    music = Music.__new__(Music)
    music._sessions = {}
    music.current_np_message = {}
    music.current_np_entry = {}
    music.current_np_view = {}
    music._lavalink_ready = lambda: True
    music._ensure_player_task = lambda _session: None
    music.bot = SimpleNamespace(voice_clients=[], change_presence=_noop_async)
    clock = clock or _Clock()
    music._clock = clock
    music._slept = []

    async def instant_sleep(seconds):
        music._slept.append(seconds)
        clock.now += seconds
        await asyncio.sleep(0)

    music._sleep = instant_sleep
    return music


async def _noop_async(*_args, **_kwargs):
    return None


def _texts(view: NowPlayingView) -> str:
    chunks = []
    for item in view.walk_children():
        content = getattr(item, "content", None)
        if isinstance(content, str):
            chunks.append(content)
    return "\n".join(chunks)


def _buttons(view) -> list[discord.ui.Button]:
    if hasattr(view, "walk_children"):
        return [item for item in view.walk_children() if isinstance(item, discord.ui.Button)]
    return [item for item in view.children if isinstance(item, discord.ui.Button)]


def _selects(view) -> list[discord.ui.Select]:
    if hasattr(view, "walk_children"):
        return [item for item in view.walk_children() if isinstance(item, discord.ui.Select)]
    return [item for item in view.children if isinstance(item, discord.ui.Select)]


def _setup_voice(guild_id: int = 42, members: int = 2):
    vc_chan = _FakeVoiceChannel(channel_id=900, members=members)
    guild = _FakeGuild(guild_id=guild_id, voice_channel=vc_chan)
    player = _FakePlayer(guild, vc_chan)
    guild.voice_client = player
    return guild, vc_chan, player


# --- top-level slash command shape, start, stop, & now-playing --------------


def test_radio_top_level_command_shape_and_no_subcommand_group():
    cmd = Music.radio
    assert isinstance(cmd, app_commands.Command)
    assert not isinstance(cmd, app_commands.Group)
    assert cmd.name == "radio"
    assert cmd.description == "Start a nonstop radio station in your voice channel."
    assert cmd.guild_only is True
    assert [p.name for p in cmd.parameters] == ["category", "station"]
    category_param, station_param = cmd.parameters
    assert category_param.required is False
    assert station_param.required is False
    assert station_param.autocomplete is True
    assert [(c.name, c.value) for c in category_param.choices] == [
        (label, label) for label in RADIO_CATEGORIES
    ]

    payload = cmd.to_dict(discord.app_commands.CommandTree(discord.Client(intents=discord.Intents.none())))
    assert [opt["name"] for opt in payload["options"]] == ["category", "station"]
    assert all(not opt.get("required", False) for opt in payload["options"])

    assert not hasattr(Music, "radio_group")
    assert not hasattr(Music, "radio_start")
    assert not hasattr(Music, "radio_stop")

    music = _music()
    app_cmds = music.get_app_commands()
    radio_cmds = [c for c in app_cmds if c.name == "radio"]
    assert len(radio_cmds) == 1
    assert isinstance(radio_cmds[0], app_commands.Command)
    assert not any(isinstance(c, app_commands.Group) and c.name == "radio" for c in app_cmds)


def test_radio_starts_nonstop_posts_now_playing_card_with_stop_button(monkeypatch):
    async def scenario():
        music = _music()
        guild, vc_chan, player = _setup_voice()
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        interaction = _fake_interaction(guild=guild, voice_channel=vc_chan)
        deleted_original = []

        async def delete_original():
            deleted_original.append(True)

        interaction.delete_original_response = delete_original

        search_calls = []
        tuning_track = playable("radio_tuning", "radio_tuning", uri="file:///assets/sounds/radio_tuning.mp3", stream=False)
        stream_track = playable("xmas-lounge", "Christmas Lounge Stream")

        async def fake_search(query, **kwargs):
            search_calls.append((query, kwargs))
            if "radio_tuning.mp3" in query:
                return [tuning_track]
            return [stream_track]

        joined = []

        async def fake_join(c):
            joined.append(c)

        async def from_interaction(_inter):
            return ctx

        monkeypatch.setattr(wavelink.Playable, "search", fake_search)
        monkeypatch.setattr(commands.Context, "from_interaction", from_interaction)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: None)
        music._join_author_voice = fake_join

        await Music.radio.callback(music, interaction, station="SomaFM Christmas Lounge")

        assert interaction.response.deferred is True
        assert deleted_original == [True]
        assert joined == [ctx]
        assert len(search_calls) == 2
        assert ("http://127.0.0.1:2335/ice5/christmas-128-mp3", {}) in search_calls
        assert any("radio_tuning.mp3" in q and kw == {"source": None} for q, kw in search_calls)
        assert player.played == [tuning_track]

        # When the tuning clip ends, the station stream starts automatically.
        await music.on_wavelink_track_end(
            SimpleNamespace(player=player, track=tuning_track, reason="finished", original=tuning_track)
        )
        for _ in range(10):
            if len(player.played) >= 2:
                break
            await asyncio.sleep(0)
        assert player.played == [tuning_track, stream_track]

        session = music._session(guild.id)
        assert session.radio is not None
        assert session.radio.station == DEFAULT_RADIO_STATIONS[0]
        assert session.music_queue.empty()
        assert session.current_entry is None

        # Only one message is posted in the channel: the NowPlayingView card (no duplicate embed).
        assert len(ctx.channel.sent) == 1
        card_msg = ctx.channel.sent[0]
        assert card_msg is music.current_np_message[guild.id]
        assert isinstance(card_msg.view, NowPlayingView)
        assert card_msg.embed is None

        # Now-playing card shows the station name, includes Stop, and omits queue buttons.
        np_view = music.current_np_view[guild.id]
        card_text = _texts(np_view)
        assert "LIVE RADIO" in card_text
        assert "SomaFM Christmas Lounge" in card_text
        assert "radio_tuning" not in card_text
        buttons = _buttons(np_view)
        button_ids = [b.custom_id for b in buttons]
        assert "np_stop" in button_ids
        assert any(b.custom_id == "np_stop" and b.label == "Stop" for b in buttons)
        assert "np_skip" not in button_ids
        assert "np_repeat" not in button_ids
        assert "np_loop" not in button_ids
        assert "np_shuffle" not in button_ids

        # Unknown station reports the /radio list error without touching playback.
        bad_ctx = _FakeCtx(guild, voice_channel=vc_chan)

        async def from_bad_interaction(_inter):
            return bad_ctx

        monkeypatch.setattr(commands.Context, "from_interaction", from_bad_interaction)
        bad_inter = _fake_interaction(guild=guild, voice_channel=vc_chan)
        await Music.radio.callback(music, bad_inter, station="Not A Real Station")
        assert bad_ctx.sent
        assert bad_ctx.sent[-1].embed.title == "Unknown radio station"
        assert "Pick a station from the /radio list." in bad_ctx.sent[-1].embed.description

        await music._stop_radio(guild, disconnect=False)

    asyncio.run(scenario())


def test_prefix_stop_stops_radio_and_leaves_voice(monkeypatch):
    async def scenario():
        music = _music()
        guild, vc_chan, player = _setup_voice()
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        interaction = _fake_interaction(guild=guild, voice_channel=vc_chan)
        stream_track = playable("xmas-lounge", "Christmas Lounge Stream")

        async def fake_search(query, **kwargs):
            return [stream_track]

        async def from_interaction(_inter):
            return ctx

        monkeypatch.setattr(wavelink.Playable, "search", fake_search)
        monkeypatch.setattr(commands.Context, "from_interaction", from_interaction)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: None)

        await Music.radio.callback(music, interaction, station="SomaFM Christmas Lounge")

        session = music._session(guild.id)
        assert session.radio is not None
        radio_task = session.radio.task
        assert radio_task is not None and not radio_task.done()
        np_msg = music.current_np_message[guild.id]

        # !stop runs ensure_voice_connected + stop callback, fully stopping radio and leaving voice.
        stop_ctx = _FakeCtx(guild, voice_channel=vc_chan, channel=ctx.channel)
        stop_ctx.command = Music.stop
        await music.ensure_voice_connected(stop_ctx)
        await Music.stop.callback(music, stop_ctx)

        assert radio_task.done()
        assert session.radio is None
        assert player.stopped == 1
        assert player.disconnected == 1
        assert np_msg.edits
        ended_text = _texts(np_msg.view)
        assert "RADIO ENDED" in ended_text
        assert "Use `/radio` to tune back in" in ended_text
        assert _buttons(np_msg.view) == []

    asyncio.run(scenario())


def test_radio_now_playing_stop_button_stops_radio_and_marks_card_ended(monkeypatch):
    async def scenario():
        music = _music()
        guild, vc_chan, player = _setup_voice()
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        interaction = _fake_interaction(guild=guild, voice_channel=vc_chan)
        stream_track = playable("groove-salad", "Groove Salad Stream")

        async def fake_search(query, **kwargs):
            return [stream_track]

        async def from_interaction(_inter):
            return ctx

        monkeypatch.setattr(wavelink.Playable, "search", fake_search)
        monkeypatch.setattr(commands.Context, "from_interaction", from_interaction)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: None)
        monkeypatch.setattr("cogs.utils.server_config.get_guild_config", lambda _gid: None)

        await Music.radio.callback(music, interaction, station="SomaFM Groove Salad")

        session = music._session(guild.id)
        assert session.radio is not None
        radio_task = session.radio.task
        assert radio_task is not None and not radio_task.done()
        np_msg = music.current_np_message[guild.id]
        np_view = music.current_np_view[guild.id]

        stop_btn = next(b for b in _buttons(np_view) if b.custom_id == "np_stop")
        stop_inter = _fake_interaction(guild=guild, voice_channel=vc_chan)
        await stop_btn.callback(stop_inter)

        assert stop_inter.response.deferred is True
        assert radio_task.done()
        assert session.radio is None
        assert player.stopped == 1
        assert player.disconnected == 1
        assert np_msg.edits
        ended_text = _texts(np_msg.view)
        assert "RADIO ENDED" in ended_text
        assert "Use `/radio` to tune back in" in ended_text
        assert _buttons(np_msg.view) == []

    asyncio.run(scenario())


def test_radio_queue_buttons_are_noops_and_stop_button_stops_radio():
    async def scenario():
        music = _music()
        guild, vc_chan, player = _setup_voice()
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        session = music._session(guild.id)
        radio = RadioState(DEFAULT_RADIO_STATIONS[0], ctx, idle_seconds=120.0)
        radio.started = True
        session.radio = radio
        player._playing = True

        for handler in (
            music._button_skip,
            music._button_repeat,
            music._button_loop,
            music._button_shuffle,
        ):
            inter = _fake_interaction(guild=guild, voice_channel=vc_chan)
            await handler(inter)
            assert inter.response.messages
            assert inter.response.messages[0][1].get("ephemeral") is True

        assert not session.repeat_enabled
        assert not session.loop_enabled
        assert not session.shuffle_mode
        assert player.stopped == 0
        assert session.radio is radio

        # Stop button stops radio and leaves voice.
        stop_inter = _fake_interaction(guild=guild, voice_channel=vc_chan)
        await music._button_stop(stop_inter)
        assert session.radio is None
        assert player.stopped == 1
        assert player.disconnected == 1

    asyncio.run(scenario())


# --- station list loading & autocomplete ------------------------------------


def test_station_list_loading_defaults_guild_config_and_autocomplete(monkeypatch):
    # Missing or empty config -> default five in order.
    assert radio_stations_for(None) == list(DEFAULT_RADIO_STATIONS)
    empty_cfg = ServerConfig(1, {"music": {"radio_stations": []}})
    assert radio_stations_for(empty_cfg) == list(DEFAULT_RADIO_STATIONS)
    assert radio_idle_seconds_for(None) == RADIO_IDLE_MINUTES_DEFAULT * 60.0

    # Guild config list present -> uses those names & URLs, skipping bad rows.
    custom_cfg = ServerConfig(
        99,
        {
            "music": {
                "radio_idle_minutes": 5,
                "radio_stations": [
                    {"name": "Synthwave FM", "url": "https://stream.example.com/synth"},
                    {"name": "Bad URL", "url": "ftp://nope"},
                    {"name": "", "url": "https://stream.example.com/empty"},
                    {"name": "Jazz  Club", "url": "https://stream.example.com/jazz"},
                ],
            }
        },
    )
    stations = radio_stations_for(custom_cfg)
    assert stations == [
        RadioStation("Synthwave FM", "https://stream.example.com/synth"),
        RadioStation("Jazz Club", "https://stream.example.com/jazz"),
    ]
    assert radio_idle_seconds_for(custom_cfg) == 300.0
    assert find_radio_station(stations, "jazz club") == stations[1]
    assert [c.name for c in radio_station_choices(stations, "")] == ["Synthwave FM", "Jazz Club"]
    assert [c.name for c in radio_station_choices(stations, "synth")] == ["Synthwave FM"]

    # Autocomplete callback uses guild config when present, default five otherwise.
    music = _music()
    monkeypatch.setattr(
        music_module,
        "_guild_config",
        lambda gid: custom_cfg if gid == 99 else None,
    )

    custom_choices = asyncio.run(
        Music.radio_autocomplete(music, _fake_interaction(guild_id=99), "")
    )
    assert [c.name for c in custom_choices] == ["Synthwave FM", "Jazz Club"]

    default_choices = asyncio.run(
        Music.radio_autocomplete(music, _fake_interaction(guild_id=880094916418625638), "")
    )
    assert [c.name for c in default_choices] == [s.name for s in DEFAULT_RADIO_STATIONS]

    filtered = asyncio.run(
        Music.radio_autocomplete(music, _fake_interaction(guild_id=880094916418625638), "christmas")
    )
    assert [c.name for c in filtered] == [
        "SomaFM Christmas Lounge",
        "SomaFM Christmas Rocks!",
        "Lofi Girl Christmas",
    ]


def test_real_server_config_files_match_radio_expectations():
    configs_dir = Path(__file__).resolve().parents[1] / "server_configs"

    example_data = json.loads((configs_dir / "example.json").read_text(encoding="utf-8"))
    example_cfg = ServerConfig(1, example_data)
    assert example_cfg.music_radio_idle_minutes == 2.0
    assert example_cfg.music_radio_stations == [(s.name, s.url, None) for s in DEFAULT_RADIO_STATIONS]

    assert len(RADIO_CATEGORIES) == 17
    expected_counts = {
        "Hip Hop & R&B": 7,
        "Pop & Top 40": 8,
        "Rock & Metal": 4,
        "Indie/Alternative": 7,
        "Electronic & Dance": 3,
        "Progressive House": 3,
        "Progressive Rock & Metal": 1,
        "Chill & Lo-fi": 8,
        "Lounge": 3,
        "Relaxation": 4,
        "Country": 4,
        "Classical": 4,
        "Anime": 3,
        "K-pop": 3,
        "Latino": 4,
        "Phonk": 2,
        "Eclectic": 3,
    }
    assert set(expected_counts) == set(RADIO_CATEGORIES)
    for filename in ("932057681307512922.json", "1045144253627637830.json"):
        data = json.loads((configs_dir / filename).read_text(encoding="utf-8"))
        cfg = ServerConfig(1, data)
        assert cfg.music_radio_idle_minutes == 2.0
        raw_stations = data["music"]["radio_stations"]
        expected = [(row["name"], row["url"], row["category"]) for row in raw_stations]
        assert len(expected) == 71
        assert cfg.music_radio_stations == expected
        counts = {cat: sum(1 for _, _, c in cfg.music_radio_stations if c == cat) for cat in RADIO_CATEGORIES}
        assert counts == expected_counts

    # Shepherd's Farm has no explicit station list -> falls back to DEFAULT_RADIO_STATIONS.
    farm_data = json.loads((configs_dir / "880094916418625638.json").read_text(encoding="utf-8"))
    farm_cfg = ServerConfig(880094916418625638, farm_data)
    assert farm_cfg.music_radio_stations == []
    assert radio_stations_for(farm_cfg) == list(DEFAULT_RADIO_STATIONS)


def test_radio_category_autocomplete_filtering_and_normalized_matching(monkeypatch):
    configs_dir = Path(__file__).resolve().parents[1] / "server_configs"
    mts_data = json.loads((configs_dir / "932057681307512922.json").read_text(encoding="utf-8"))
    mts_cfg = ServerConfig(932057681307512922, mts_data)

    music = _music()
    monkeypatch.setattr(music_module, "_guild_config", lambda gid: mts_cfg if gid == 932057681307512922 else None)

    # Omitting category searches the full 71-station list and caps at 25.
    unfiltered = asyncio.run(
        Music.radio_autocomplete(music, _fake_interaction(guild_id=932057681307512922), "")
    )
    assert len(unfiltered) == 25

    # Typing "lofi" matches "1.FM lo-fi" (normalized hyphens/punctuation/spaces).
    lofi_choices = asyncio.run(
        Music.radio_autocomplete(music, _fake_interaction(guild_id=932057681307512922), "lofi")
    )
    assert "1.FM lo-fi" in [c.name for c in lofi_choices]
    assert "Lofi Girl Christmas" in [c.name for c in lofi_choices]
    assert "Lofi Girl Synthwave" in [c.name for c in lofi_choices]

    # Normalized matching in find_radio_station as well as exact matches.
    mts_stations = radio_stations_for(mts_cfg)
    assert find_radio_station(mts_stations, "1.FM lo-fi").name == "1.FM lo-fi"
    assert find_radio_station(mts_stations, "1fm lofi").name == "1.FM lo-fi"

    # Each of the 17 categories filters autocomplete strictly to that category.
    for category in RADIO_CATEGORIES:
        expected_names = [s.name for s in mts_stations if s.category == category]
        choices = asyncio.run(
            Music.radio_autocomplete(
                music,
                _fake_interaction(
                    guild_id=932057681307512922,
                    namespace=SimpleNamespace(category=category),
                ),
                "",
            )
        )
        assert [c.name for c in choices] == expected_names

    # Stations without a category (or invalid/missing) appear in unfiltered search, not named categories.
    mixed_cfg = ServerConfig(
        123,
        {
            "music": {
                "radio_stations": [
                    {"name": "Uncat Station", "url": "https://stream.example.com/uncat"},
                    {"name": "Bad Cat", "url": "https://stream.example.com/badcat", "category": 999},
                    {"name": "Blank Cat", "url": "https://stream.example.com/blank", "category": "   "},
                    {"name": "Chill Station", "url": "https://stream.example.com/chill", "category": "Chill & Lo-fi"},
                ]
            }
        },
    )
    mixed_stations = radio_stations_for(mixed_cfg)
    assert [s.category for s in mixed_stations] == [None, None, None, "Chill & Lo-fi"]
    assert [c.name for c in radio_station_choices(mixed_stations, "")] == [
        "Uncat Station",
        "Bad Cat",
        "Blank Cat",
        "Chill Station",
    ]
    assert [c.name for c in radio_station_choices(mixed_stations, "", category="Chill & Lo-fi")] == [
        "Chill Station",
    ]


# --- conflict prompts (play while radio, radio while queue) -----------------


def test_conflict_view_invoker_only_and_timeout_disables_buttons():
    async def scenario():
        view = ModeConflictView(invoker_id=7, timeout=0.05)
        msg = _FakeMessage(1, _FakeChannel(), _FakeGuild())
        view.message = msg

        # Another user cannot press Yes or Cancel.
        stranger = _fake_interaction(user_id=999)
        assert await view.interaction_check(stranger) is False
        assert stranger.response.messages
        assert stranger.response.messages[0][1].get("ephemeral") is True

        stranger2 = _fake_interaction(user_id=888)
        yes_btn = next(b for b in _buttons(view) if b.label == "Yes")
        await yes_btn.callback(stranger2)
        assert view.confirmed is None
        assert not any(b.disabled for b in _buttons(view))

        # Timeout disables buttons, edits the message, and changes nothing.
        result = await view.wait_for_choice()
        assert result is False
        assert view.confirmed is None
        assert all(b.disabled for b in _buttons(view))
        assert msg.edits

    asyncio.run(scenario())


def test_play_while_radio_on_prompts_cancel_timeout_and_yes(monkeypatch):
    async def run_case(choice: str, *, via_slash: bool):
        music = _music()
        guild, vc_chan, player = _setup_voice()
        other_chan = _FakeVoiceChannel(channel_id=901, name="Other", members=1)
        ctx = _FakeCtx(guild, user_id=7, voice_channel=other_chan)

        session = music._session(guild.id)
        radio = RadioState(DEFAULT_RADIO_STATIONS[0], _FakeCtx(guild, voice_channel=vc_chan), idle_seconds=120.0)
        radio.started = True
        session.radio = radio
        player._playing = True

        song = playable("song1234567", "Wonderwall", stream=False)

        async def fake_search(_query, **_kwargs):
            return [song]

        monkeypatch.setattr(wavelink.Playable, "search", fake_search)
        monkeypatch.setattr(music_module, "CONFIRM_TIMEOUT_SECONDS", 0.05)

        seen_prompts = []

        def on_send(msg: _FakeMessage):
            if isinstance(msg.view, ModeConflictView):
                seen_prompts.append(msg)
                if choice in ("yes", "cancel"):
                    target_label = "Yes" if choice == "yes" else "Cancel"
                    btn = next(b for b in _buttons(msg.view) if b.label == target_label)

                    async def press():
                        await asyncio.sleep(0)
                        # Stranger tries first -> rejected.
                        await btn.callback(_fake_interaction(guild=guild, user_id=999))
                        assert msg.view.confirmed is None
                        # Invoker presses -> accepted.
                        await btn.callback(_fake_interaction(guild=guild, user_id=7))

                    asyncio.create_task(press())

        ctx._on_send = on_send

        if via_slash:
            async def from_interaction(_inter):
                return ctx

            monkeypatch.setattr(commands.Context, "from_interaction", from_interaction)
            inter = _fake_interaction(guild=guild, user_id=7, voice_channel=other_chan)
            await Music.play_slash.callback(music, inter, "wonderwall")
        else:
            await music.ensure_voice(ctx)
            await music._play(ctx, "wonderwall")

        assert len(seen_prompts) == 1
        assert seen_prompts[0].content == "Radio is on, stop it and play this?"
        assert all(b.disabled for b in _buttons(seen_prompts[0].view))

        if choice == "yes":
            assert session.radio is None
            assert session.music_queue.qsize() == 1
            assert session.music_queue.get_nowait().track is song
            # Bot moved to the invoker's channel only AFTER Yes.
            assert player.moved_to == [other_chan]
        else:
            assert session.radio is radio
            assert session.music_queue.empty()
            assert player.moved_to == []
            assert player.stopped == 0

    for via_slash in (False, True):
        for choice in ("cancel", "timeout", "yes"):
            asyncio.run(run_case(choice, via_slash=via_slash))


def test_radio_while_queue_active_prompts_cancel_timeout_and_yes(monkeypatch):
    async def run_case(choice: str):
        music = _music()
        guild, vc_chan, player = _setup_voice()
        ctx = _FakeCtx(guild, user_id=7, voice_channel=vc_chan)

        session = music._session(guild.id)
        existing_entry = MusicEntry(playable("queued12345", "Old Song", stream=False), ctx)
        session.current_entry = existing_entry
        session.put(MusicEntry(playable("queued67890", "Next Song", stream=False), ctx))
        session.repeat_enabled = True
        player._playing = True

        radio_track = playable("groove-salad", "Groove Salad")

        async def fake_search(query, **kwargs):
            return [radio_track]

        async def from_interaction(_inter):
            return ctx

        monkeypatch.setattr(wavelink.Playable, "search", fake_search)
        monkeypatch.setattr(commands.Context, "from_interaction", from_interaction)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: None)
        monkeypatch.setattr(music_module, "CONFIRM_TIMEOUT_SECONDS", 0.05)

        seen_prompts = []

        def on_send(msg: _FakeMessage):
            if isinstance(msg.view, ModeConflictView):
                seen_prompts.append(msg)
                if choice in ("yes", "cancel"):
                    target_label = "Yes" if choice == "yes" else "Cancel"
                    btn = next(b for b in _buttons(msg.view) if b.label == target_label)

                    async def press():
                        await asyncio.sleep(0)
                        await btn.callback(_fake_interaction(guild=guild, user_id=999))
                        assert msg.view.confirmed is None
                        await btn.callback(_fake_interaction(guild=guild, user_id=7))

                    asyncio.create_task(press())

        ctx._on_send = on_send

        inter = _fake_interaction(guild=guild, user_id=7, voice_channel=vc_chan)
        await Music.radio.callback(music, inter, station="SomaFM Groove Salad")

        assert len(seen_prompts) == 1
        assert seen_prompts[0].content == "A queue is playing. Clear it and start radio?"
        assert all(b.disabled for b in _buttons(seen_prompts[0].view))

        if choice == "yes":
            assert session.music_queue.empty()
            assert session.current_entry is None
            assert session.repeat_enabled is False
            assert session.radio is not None
            assert session.radio.station.name == "SomaFM Groove Salad"
            assert player.played == [radio_track]
            # Clean up background radio task.
            await music._stop_radio(guild, disconnect=False)
        else:
            assert session.radio is None
            assert session.current_entry is existing_entry
            assert session.music_queue.qsize() == 1
            assert session.repeat_enabled is True
            assert player.played == []

    for choice in ("cancel", "timeout", "yes"):
        asyncio.run(run_case(choice))


# --- radio idle vs queue immediate-alone ------------------------------------


def test_radio_idle_disconnects_after_two_minutes_and_not_early():
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        guild, vc_chan, player = _setup_voice(members=1)  # Bot is alone in VC.
        music.bot.voice_clients = [player]

        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        session = music._session(guild.id)
        radio = RadioState(DEFAULT_RADIO_STATIONS[0], ctx, idle_seconds=120.0)
        radio.started = True
        session.radio = radio
        player._playing = True

        # _alone_in_channel must NOT kill radio.
        assert await music._alone_in_channel(session, MusicEntry(playable("x"), ctx)) is False
        assert player.disconnected == 0

        # First idle_timeout tick stamps alone_since = 1000.0; does NOT disconnect.
        await music.idle_timeout.coro(music)
        assert radio.alone_since == 1000.0
        assert session.radio is radio
        assert player.disconnected == 0

        # 90 seconds later (< 120s): still connected!
        clock.now = 1090.0
        await music.idle_timeout.coro(music)
        assert session.radio is radio
        assert player.disconnected == 0

        # Someone rejoins at t=1095 -> resets alone_since!
        vc_chan.voice_states = {0: SimpleNamespace(), 1: SimpleNamespace()}
        clock.now = 1095.0
        await music.idle_timeout.coro(music)
        assert radio.alone_since is None
        assert player.disconnected == 0

        # Alone again at t=1100 -> fresh 120s timer.
        vc_chan.voice_states = {0: SimpleNamespace()}
        clock.now = 1100.0
        await music.idle_timeout.coro(music)
        assert radio.alone_since == 1100.0
        assert player.disconnected == 0

        # At t=1219 (119s alone): still connected!
        clock.now = 1219.0
        await music.idle_timeout.coro(music)
        assert session.radio is radio
        assert player.disconnected == 0

        # At t=1220 (120s alone): disconnects radio and posts notice!
        clock.now = 1220.0
        await music.idle_timeout.coro(music)
        assert session.radio is None
        assert player.disconnected == 1
        assert any(m.embed and m.embed.title == "Radio stopped" for m in ctx.sent)

    asyncio.run(scenario())


def test_queue_mode_immediate_alone_disconnect_unchanged():
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        guild, vc_chan, player = _setup_voice(members=1)  # Bot is alone in VC.
        music.bot.voice_clients = [player]

        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        session = music._session(guild.id)
        entry = MusicEntry(playable("song1", stream=False), ctx)
        session.put(entry)
        player._playing = True

        # idle_timeout disconnects immediately in queue mode.
        await music.idle_timeout.coro(music)
        assert player.disconnected == 1
        assert session.music_queue.empty()

        # _alone_in_channel also disconnects immediately in queue mode.
        guild2, vc_chan2, player2 = _setup_voice(guild_id=43, members=1)
        ctx2 = _FakeCtx(guild2, voice_channel=vc_chan2)
        session2 = music._session(guild2.id)
        entry2 = MusicEntry(playable("song2", stream=False), ctx2)
        session2.put(entry2)
        assert await music._alone_in_channel(session2, entry2) is True
        assert player2.disconnected == 1
        assert session2.music_queue.empty()
        assert any(
            m.embed and "Disconnecting to save my owner some bandwidth" in m.embed.title
            for m in ctx2.sent
        )

    asyncio.run(scenario())


# --- auto-reconnect, backoff, healthy reset, and retry cap ------------------


def test_radio_reconnects_on_end_and_error_with_backoff_and_healthy_reset(monkeypatch):
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        guild, vc_chan, player = _setup_voice(members=2)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        station = DEFAULT_RADIO_STATIONS[0]

        session = music._session(guild.id)
        radio = RadioState(station, ctx, idle_seconds=120.0)
        session.radio = radio

        search_calls = []
        tracks = [
            playable("stream-1", "Stream 1", station.url),
            playable("stream-2", "Stream 2", station.url),
            playable("stream-3", "Stream 3", station.url),
            playable("stream-4", "Stream 4", station.url),
        ]
        play_index = 0

        async def fake_search(query, **kwargs):
            nonlocal play_index
            search_calls.append((query, kwargs))
            track = tracks[play_index]
            play_index += 1
            return [track]

        monkeypatch.setattr(wavelink.Playable, "search", fake_search)

        backoff_sleeps = []
        orig_play = player.play

        async def hooked_play(track, **kwargs):
            await orig_play(track, **kwargs)
            n = len(player.played)
            if n == 1:
                async def drop_first():
                    await asyncio.sleep(0)
                    # Replaced event must be ignored; real finished event triggers reconnect #1.
                    await music.on_wavelink_track_end(
                        SimpleNamespace(player=player, track=track, reason="replaced")
                    )
                    assert not radio.stream_ended.is_set()
                    clock.now += 5.0  # < RADIO_HEALTHY_SECONDS
                    await music.on_wavelink_track_end(
                        SimpleNamespace(player=player, track=track, reason="finished")
                    )

                asyncio.create_task(drop_first())
            elif n == 2:
                async def drop_second():
                    await asyncio.sleep(0)
                    # Exception after 5s -> triggers reconnect #2 (retries = 2, backoff = 3.0s).
                    clock.now += 5.0
                    await music.on_wavelink_track_exception(
                        SimpleNamespace(player=player, track=track, exception="boom")
                    )

                asyncio.create_task(drop_second())
            elif n == 3:
                async def drop_third():
                    await asyncio.sleep(0)
                    # Healthy for >= RADIO_HEALTHY_SECONDS -> resets retries to 0!
                    clock.now += RADIO_HEALTHY_SECONDS + 1.0
                    await music.on_wavelink_track_end(
                        SimpleNamespace(player=player, track=track, reason="finished")
                    )

                asyncio.create_task(drop_third())
            elif n == 4:
                # Stop cleanly after verifying the reset backoff.
                radio.stopping = True
                radio.stop_event.set()
                radio.stream_ended.set()

        player.play = hooked_play

        async def tracking_sleep(seconds):
            if seconds != music_module.RADIO_WATCH_SECONDS:
                backoff_sleeps.append(seconds)
            clock.now += seconds
            await asyncio.sleep(0)

        music._sleep = tracking_sleep

        await music._run_radio(session, radio)

        # Every resolve used Playable.search(rewritten station.url) with NO source prefix.
        assert search_calls == [("http://127.0.0.1:2335/ice5/christmas-128-mp3", {})] * 4
        assert [t.identifier for t in player.played] == [
            "stream-1",
            "stream-2",
            "stream-3",
            "stream-4",
        ]
        # Backoffs: attempt 1 (1.5s), attempt 2 (3.0s), then healthy reset -> attempt 1 (1.5s)!
        assert backoff_sleeps == [radio_backoff(1), radio_backoff(2), radio_backoff(1)]

    asyncio.run(scenario())


def test_radio_retry_cap_posts_notice_and_stops(monkeypatch):
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        guild, vc_chan, player = _setup_voice(members=2)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        station = DEFAULT_RADIO_STATIONS[1]

        session = music._session(guild.id)
        radio = RadioState(station, ctx, idle_seconds=120.0)
        session.radio = radio

        initial = playable("initial-1", "Initial", station.url)
        calls = 0

        async def failing_search(query, **kwargs):
            nonlocal calls
            assert kwargs == {}
            assert query == "http://127.0.0.1:2335/ice5/xmasrocks-128-mp3"
            calls += 1
            if calls == 1:
                return [initial]
            return None  # Every reconnect attempt fails to resolve.

        monkeypatch.setattr(wavelink.Playable, "search", failing_search)

        orig_play = player.play

        async def drop_immediately(track, **kwargs):
            await orig_play(track, **kwargs)
            await music.on_wavelink_track_end(
                SimpleNamespace(player=player, track=track, reason="loadFailed")
            )

        player.play = drop_immediately

        backoff_sleeps = []

        async def tracking_sleep(seconds):
            if seconds != music_module.RADIO_WATCH_SECONDS:
                backoff_sleeps.append(seconds)
            clock.now += seconds
            await asyncio.sleep(0)

        music._sleep = tracking_sleep

        await music._run_radio(session, radio)

        # 1 initial search + RADIO_MAX_RETRIES (5) failed reconnect attempts.
        assert calls == 1 + RADIO_MAX_RETRIES
        assert backoff_sleeps == [radio_backoff(i) for i in range(1, RADIO_MAX_RETRIES + 1)]
        assert session.radio is None
        assert player.disconnected == 1

        # Failure notice posted to channel.
        notices = [m.embed for m in ctx.sent if m.embed is not None]
        assert any(
            e.title == "Radio stopped"
            and station.name in e.description
            and str(RADIO_MAX_RETRIES) in e.description
            for e in notices
        )

    asyncio.run(scenario())


def _load_support_config() -> ServerConfig:
    raw = json.loads(Path("server_configs/1045144253627637830.json").read_text(encoding="utf-8"))
    return ServerConfig(1045144253627637830, raw)


def test_radio_card_category_select_rerenders_without_changing_playback(monkeypatch):
    async def scenario():
        cfg = _load_support_config()
        stations = radio_stations_for(cfg)
        assert len(stations) == 71
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: cfg)

        music = _music()
        guild, vc_chan, player = _setup_voice(guild_id=cfg.guild_id, members=2)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        initial_station = next(s for s in stations if s.category == "Hip Hop & R&B")
        track = playable("initial-hh", initial_station.name, initial_station.url)
        monkeypatch.setattr(wavelink.Playable, "search", lambda *_a, **_kw: _async_val([track]))

        assert await music._start_radio(ctx, initial_station)
        session = music._session(guild.id)
        try:
            card_msg = ctx.channel.sent[0]
            view = card_msg.view
            assert "LIVE RADIO" in _texts(view)
            assert "Started by **Nick**" in _texts(view)
            btn_ids = {b.custom_id for b in _buttons(view)}
            assert btn_ids == {"np_stop", "np_pause", "np_resume"}

            selects = _selects(view)
            assert [s.custom_id for s in selects] == ["np_radio_category", "np_radio_station"]
            cat_select, st_select = selects
            assert len(cat_select.options) == 17
            assert [o.label for o in cat_select.options] == list(RADIO_CATEGORIES)
            assert [o.value for o in cat_select.options] == list(RADIO_CATEGORIES)
            assert [o.value for o in cat_select.options if o.default] == ["Hip Hop & R&B"]
            hh_keys = {s.key for s in stations if s.category == "Hip Hop & R&B"}
            assert initial_station.key not in {o.value for o in st_select.options}
            assert set(o.value for o in st_select.options) == hh_keys - {initial_station.key}
            assert len(st_select.options) <= 25

            # Pick "Rock & Metal" in category select — playback must not change.
            play_count_before = len(player.played)
            inter = _fake_interaction(guild=guild, voice_channel=vc_chan)
            inter.data = {"values": ["Rock & Metal"]}
            await cat_select.callback(inter)

            assert inter.response.deferred is True
            assert len(player.played) == play_count_before
            assert session.radio.station == initial_station
            updated_view = card_msg.view
            assert "Started by **Nick**" in _texts(updated_view)
            new_cat, new_st = _selects(updated_view)
            assert [o.value for o in new_cat.options if o.default] == ["Rock & Metal"]
            rock_keys = {s.key for s in stations if s.category == "Rock & Metal"}
            assert {o.value for o in new_st.options} == rock_keys

            # Pause and Resume preserve browse_category ("Rock & Metal").
            pause_btn = next(b for b in _buttons(updated_view) if b.custom_id == "np_pause")
            await pause_btn.callback(_fake_interaction(guild=guild, voice_channel=vc_chan))
            paused_cat, _ = _selects(card_msg.view)
            assert [o.value for o in paused_cat.options if o.default] == ["Rock & Metal"]

            resume_btn = next(b for b in _buttons(card_msg.view) if b.custom_id == "np_resume")
            await resume_btn.callback(_fake_interaction(guild=guild, voice_channel=vc_chan))
            resumed_cat, _ = _selects(card_msg.view)
            assert [o.value for o in resumed_cat.options if o.default] == ["Rock & Metal"]
        finally:
            await music._stop_radio(guild, disconnect=False)

    asyncio.run(scenario())


async def _async_val(val):
    return val


def test_radio_card_station_select_retunes_in_place_and_keeps_controls(monkeypatch):
    async def scenario():
        cfg = _load_support_config()
        stations = radio_stations_for(cfg)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: cfg)

        music = _music()
        guild, vc_chan, player = _setup_voice(guild_id=cfg.guild_id, members=2)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        station_a = next(s for s in stations if s.category == "Pop & Top 40")
        station_b = next(s for s in stations if s.category == "Pop & Top 40" and s.key != station_a.key)
        tuning_track = playable("radio_tuning", "radio_tuning", uri="file:///assets/sounds/radio_tuning.mp3", stream=False)
        track_a = playable("pop-a", station_a.name, station_a.url)
        track_b = playable("pop-b", station_b.name, station_b.url)

        async def search_fn(query, **_kwargs):
            if "radio_tuning.mp3" in query:
                return [tuning_track]
            if "xmasrocks" in query or station_b.url.split("//", 1)[-1].split("/", 1)[-1] in query:
                return [track_b]
            return [track_a]

        monkeypatch.setattr(wavelink.Playable, "search", search_fn)

        assert await music._start_radio(ctx, station_a)
        await music.on_wavelink_track_end(
            SimpleNamespace(player=player, track=tuning_track, reason="finished", original=tuning_track)
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert player.played == [tuning_track, track_a]

        session = music._session(guild.id)
        try:
            gen_before = session.mode_generation
            card_msg = ctx.channel.sent[0]
            _, st_select = _selects(card_msg.view)

            tuner = _fake_interaction(guild=guild, user_id=99, voice_channel=vc_chan)
            tuner.user.display_name = "Alex"
            tuner.user.name = "Alex"
            tuner.data = {"values": [station_b.key]}
            await st_select.callback(tuner)

            assert tuner.response.deferred is True
            assert player.disconnected == 0
            assert player.played[-1] is tuning_track
            assert "radio_tuning" not in _texts(card_msg.view)

            await music.on_wavelink_track_end(
                SimpleNamespace(player=player, track=tuning_track, reason="finished", original=tuning_track)
            )
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert player.played == [tuning_track, track_a, tuning_track, track_b]
            assert session.radio.station == station_b
            assert session.mode_generation == gen_before + 1
            # Reuses the existing card rather than posting a second message.
            assert len(ctx.channel.sent) == 1

            card_text = _texts(card_msg.view)
            assert station_b.name in card_text
            assert "Tuned by **Alex**" in card_text
            assert {b.custom_id for b in _buttons(card_msg.view)} == {"np_stop", "np_pause", "np_resume"}

            # Pause, Resume, and Stop still work after a tune.
            pause_btn = next(b for b in _buttons(card_msg.view) if b.custom_id == "np_pause")
            await pause_btn.callback(_fake_interaction(guild=guild, voice_channel=vc_chan))
            assert player.paused is True
            assert "Tuned by **Alex**" in _texts(card_msg.view)

            resume_btn = next(b for b in _buttons(card_msg.view) if b.custom_id == "np_resume")
            await resume_btn.callback(_fake_interaction(guild=guild, voice_channel=vc_chan))
            assert player.paused is False

            stop_btn = next(b for b in _buttons(card_msg.view) if b.custom_id == "np_stop")
            await stop_btn.callback(_fake_interaction(guild=guild, voice_channel=vc_chan))
            assert session.radio is None
            assert player.disconnected == 1
        finally:
            await music._stop_radio(guild, disconnect=False)

    asyncio.run(scenario())


def test_radio_card_selects_reject_outsider_and_stale_card(monkeypatch):
    async def scenario():
        cfg = _load_support_config()
        stations = radio_stations_for(cfg)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: cfg)

        music = _music()
        guild, vc_chan, player = _setup_voice(guild_id=cfg.guild_id, members=2)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        station_a = stations[0]
        track_a = playable("st-a", station_a.name, station_a.url)
        monkeypatch.setattr(wavelink.Playable, "search", lambda *_a, **_kw: _async_val([track_a]))

        assert await music._start_radio(ctx, station_a)
        session = music._session(guild.id)
        try:
            card_msg = ctx.channel.sent[0]
            cat_select, st_select = _selects(card_msg.view)

            # User not in voice channel (no DJ role) is rejected on both selects.
            outsider_cat = _fake_interaction(guild=guild, user_id=55, voice_channel=None)
            outsider_cat.data = {"values": ["Rock & Metal"]}
            await cat_select.callback(outsider_cat)
            assert outsider_cat.response.messages[-1][1]["ephemeral"] is True
            assert "same voice channel" in outsider_cat.response.messages[-1][0]

            outsider_st = _fake_interaction(guild=guild, user_id=55, voice_channel=None)
            outsider_st.data = {"values": [stations[1].key]}
            await st_select.callback(outsider_st)
            assert outsider_st.response.messages[-1][1]["ephemeral"] is True
            assert "same voice channel" in outsider_st.response.messages[-1][0]
            assert session.radio.station == station_a
            assert len(player.played) == 1

            # Stale card is rejected with "This player is no longer active."
            music.current_np_message[guild.id] = _FakeMessage(9999, ctx.channel, guild)
            stale_inter = _fake_interaction(guild=guild, voice_channel=vc_chan)
            stale_inter.data = {"values": [stations[1].key]}
            await st_select.callback(stale_inter)
            assert stale_inter.response.messages[-1][0] == "This player is no longer active."
            assert stale_inter.response.messages[-1][1]["ephemeral"] is True
            assert session.radio.station == station_a
        finally:
            await music._stop_radio(guild, disconnect=False)

    asyncio.run(scenario())


def test_radio_retune_aborts_when_mode_generation_changes_and_on_load_failure(monkeypatch):
    async def scenario():
        cfg = _load_support_config()
        stations = radio_stations_for(cfg)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: cfg)

        music = _music()
        guild, vc_chan, player = _setup_voice(guild_id=cfg.guild_id, members=2)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        station_a = stations[0]
        station_b = stations[1]
        track_a = playable("st-a", station_a.name, station_a.url)
        track_b = playable("st-b", station_b.name, station_b.url)

        monkeypatch.setattr(wavelink.Playable, "search", lambda *_a, **_kw: _async_val([track_a]))
        assert await music._start_radio(ctx, station_a)
        session = music._session(guild.id)
        try:
            # 1) mode_generation changes mid-resolve -> retune aborts, station A stays active.
            async def bump_gen_search(*_args, **_kwargs):
                session.mode_generation += 1
                return [track_b]

            monkeypatch.setattr(wavelink.Playable, "search", bump_gen_search)
            inter_race = _fake_interaction(guild=guild, voice_channel=vc_chan)
            ok = await music._retune_radio(inter_race, station_b)
            assert ok is False
            assert session.radio.station == station_a
            assert player.played == [track_a]
            assert inter_race.followup.messages[-1][1]["ephemeral"] is True

            # 2) Track load failure -> ephemeral error, station A stays active.
            monkeypatch.setattr(wavelink.Playable, "search", lambda *_a, **_kw: _async_val(None))
            inter_fail = _fake_interaction(guild=guild, voice_channel=vc_chan)
            ok_fail = await music._retune_radio(inter_fail, station_b)
            assert ok_fail is False
            assert session.radio.station == station_a
            assert player.played == [track_a]
            assert inter_fail.followup.messages[-1][1]["ephemeral"] is True
        finally:
            await music._stop_radio(guild, disconnect=False)

    asyncio.run(scenario())


def test_radio_card_uncategorized_stations_and_frozen_or_queue_cards(monkeypatch):
    async def scenario():
        uncat_a = RadioStation("Uncat A", "https://example.com/a", None)
        uncat_b = RadioStation("Uncat B", "https://example.com/b", None)
        rock_c = RadioStation("Rock C", "https://example.com/c", "Rock & Metal")
        mixed_cfg = SimpleNamespace(
            music_radio_stations=[
                (uncat_a.name, uncat_a.url, None),
                (uncat_b.name, uncat_b.url, None),
                (rock_c.name, rock_c.url, "Rock & Metal"),
            ],
            music_radio_idle_minutes=5,
        )
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: mixed_cfg)

        music = _music()
        guild, vc_chan, _player = _setup_voice(guild_id=777, members=2)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        track_a = playable("ua", uncat_a.name, uncat_a.url)
        monkeypatch.setattr(wavelink.Playable, "search", lambda *_a, **_kw: _async_val([track_a]))

        assert await music._start_radio(ctx, uncat_a)
        try:
            card_msg = ctx.channel.sent[0]
            view = card_msg.view
            cat_select, st_select = _selects(view)
            # No false category pre-selected.
            assert not any(o.default for o in cat_select.options)
            # Station select lists only other uncategorized stations.
            assert [o.value for o in st_select.options] == [uncat_b.key]

            # Choosing a named category lists only that category's stations (no uncategorized).
            inter = _fake_interaction(guild=guild, voice_channel=vc_chan)
            inter.data = {"values": ["Rock & Metal"]}
            await cat_select.callback(inter)
            _, new_st = _selects(card_msg.view)
            assert [o.value for o in new_st.options] == [rock_c.key]

            # Timeout freezes card and removes selects & buttons.
            await card_msg.view.on_timeout()
            assert _selects(card_msg.view) == []
            assert _buttons(card_msg.view) == []

            # Ended radio card has no selects.
            ended = NowPlayingView(
                music,
                MusicEntry(track_a, ctx, radio_station=uncat_a),
                card_msg,
                ended=True,
                session=music._session(guild.id),
            )
            assert _selects(ended) == []

            # Queue / track card (no radio_station) has no selects.
            queue_card = NowPlayingView(
                music,
                MusicEntry(playable("q1", "Normal Song", "https://example.com/q", stream=False), ctx),
                session=music._session(guild.id),
            )
            assert _selects(queue_card) == []
        finally:
            await music._stop_radio(guild, disconnect=False)

    asyncio.run(scenario())



def test_radio_category_only_starts_first_station_and_posts_card(monkeypatch):
    async def scenario():
        cfg = _load_support_config()
        stations = radio_stations_for(cfg)
        first_rock = next(s for s in stations if s.category == "Rock & Metal")

        music = _music()
        guild, vc_chan, player = _setup_voice(guild_id=cfg.guild_id)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        interaction = _fake_interaction(guild=guild, voice_channel=vc_chan)
        stream_track = playable("rock-1", first_rock.name, first_rock.url)

        async def fake_search(_query, **_kwargs):
            return [stream_track]

        joined = []

        async def fake_join(c):
            joined.append(c)

        async def from_interaction(_inter):
            return ctx

        monkeypatch.setattr(wavelink.Playable, "search", fake_search)
        monkeypatch.setattr(commands.Context, "from_interaction", from_interaction)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: cfg)
        music._join_author_voice = fake_join

        await Music.radio.callback(music, interaction, category="Rock & Metal")

        assert interaction.response.deferred is True
        assert joined == [ctx]
        assert player.played == [stream_track]

        session = music._session(guild.id)
        assert session.radio is not None
        assert session.radio.station == first_rock

        np_view = music.current_np_view[guild.id]
        card_text = _texts(np_view)
        assert "LIVE RADIO" in card_text
        assert first_rock.name in card_text

        button_ids = {b.custom_id for b in _buttons(np_view)}
        assert {"np_stop", "np_pause", "np_resume"} <= button_ids
        assert not ({"np_skip", "np_repeat", "np_loop", "np_shuffle"} & button_ids)

        selects = _selects(np_view)
        assert [s.custom_id for s in selects] == ["np_radio_category", "np_radio_station"]
        cat_select, _ = selects
        assert [o.value for o in cat_select.options if o.default] == ["Rock & Metal"]

        await music._stop_radio(guild, disconnect=False)

    asyncio.run(scenario())


def test_radio_neither_category_nor_station_replies_ephemeral_without_joining_voice(monkeypatch):
    async def scenario():
        music = _music()
        guild, vc_chan, player = _setup_voice()
        interaction = _fake_interaction(guild=guild, voice_channel=vc_chan)

        joined = []

        async def fake_join(c):
            joined.append(c)

        connect_calls = []

        async def fake_connect(*_a, **_kw):
            connect_calls.append(True)
            return player

        vc_chan.connect = fake_connect
        music._join_author_voice = fake_join

        await Music.radio.callback(music, interaction)

        assert interaction.response.deferred is False
        assert len(interaction.response.messages) == 1
        content, kwargs = interaction.response.messages[0]
        assert kwargs.get("ephemeral") is True
        assert "category" in content.lower() and "station" in content.lower()
        assert joined == []
        assert connect_calls == []
        assert player.played == []
        assert music._session(guild.id).radio is None

    asyncio.run(scenario())


def test_radio_empty_or_invalid_category_errors_without_joining_voice(monkeypatch):
    async def scenario():
        music = _music()
        guild, vc_chan, player = _setup_voice()

        joined = []

        async def fake_join(c):
            joined.append(c)

        music._join_author_voice = fake_join
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: None)

        for bad_category in ("Hip Hop & R&B", "Not A Category"):
            ctx = _FakeCtx(guild, voice_channel=vc_chan)
            inter = _fake_interaction(guild=guild, voice_channel=vc_chan)

            async def from_interaction(_inter, c=ctx):
                return c

            monkeypatch.setattr(commands.Context, "from_interaction", from_interaction)

            await Music.radio.callback(music, inter, category=bad_category)

            assert inter.response.deferred is True
            assert ctx.sent
            assert ctx.sent[-1].embed is not None
            assert ctx.sent[-1].embed.title == "No stations in category"
            assert joined == []
            assert player.played == []
            assert music._session(guild.id).radio is None

    asyncio.run(scenario())


def test_radio_station_overrides_category_for_playback(monkeypatch):
    async def scenario():
        music = _music()
        guild, vc_chan, player = _setup_voice()
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        interaction = _fake_interaction(guild=guild, voice_channel=vc_chan)
        stream_track = playable("groove-salad", "Groove Salad Stream")

        async def fake_search(_query, **_kwargs):
            return [stream_track]

        async def from_interaction(_inter):
            return ctx

        monkeypatch.setattr(wavelink.Playable, "search", fake_search)
        monkeypatch.setattr(commands.Context, "from_interaction", from_interaction)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: None)

        await Music.radio.callback(
            music,
            interaction,
            category="Rock & Metal",
            station="SomaFM Groove Salad",
        )

        session = music._session(guild.id)
        assert session.radio is not None
        assert session.radio.station.name == "SomaFM Groove Salad"
        assert player.played == [stream_track]

        await music._stop_radio(guild, disconnect=False)

    asyncio.run(scenario())


def test_radio_tuning_fallback_when_clip_fails_to_load_or_play(monkeypatch):
    async def scenario():
        music = _music()
        guild, vc_chan, player = _setup_voice()
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        station = DEFAULT_RADIO_STATIONS[0]
        stream_track = playable("xmas-lounge", "Christmas Lounge Stream")

        async def search_missing_tuning(query, **_kwargs):
            if "radio_tuning.mp3" in query:
                return None
            return [stream_track]

        monkeypatch.setattr(wavelink.Playable, "search", search_missing_tuning)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: None)

        assert await music._start_radio(ctx, station)
        assert player.played == [stream_track]
        assert music._session(guild.id).radio.in_tuning is False
        assert station.name in _texts(music.current_np_view[guild.id])
        await music._stop_radio(guild, disconnect=False)

        # Also test fallback when player.play(tuning_track) raises.
        guild2, vc_chan2, player2 = _setup_voice(guild_id=43)
        ctx2 = _FakeCtx(guild2, voice_channel=vc_chan2)
        tuning_track = playable("radio_tuning", "radio_tuning", uri="file:///assets/sounds/radio_tuning.mp3", stream=False)

        async def search_with_tuning(query, **_kwargs):
            if "radio_tuning.mp3" in query:
                return [tuning_track]
            return [stream_track]

        monkeypatch.setattr(wavelink.Playable, "search", search_with_tuning)

        orig_play = player2.play

        async def fail_tuning_play(track, **kwargs):
            if track is tuning_track:
                raise RuntimeError("local source disabled")
            return await orig_play(track, **kwargs)

        player2.play = fail_tuning_play

        assert await music._start_radio(ctx2, station)
        assert player2.played == [stream_track]
        assert music._session(guild2.id).radio.in_tuning is False
        await music._stop_radio(guild2, disconnect=False)

    asyncio.run(scenario())


def test_radio_stop_during_tuning_cancels_and_does_not_start_station(monkeypatch):
    async def scenario():
        music = _music()
        guild, vc_chan, player = _setup_voice()
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        station = DEFAULT_RADIO_STATIONS[0]
        tuning_track = playable("radio_tuning", "radio_tuning", uri="file:///assets/sounds/radio_tuning.mp3", stream=False)
        stream_track = playable("xmas-lounge", "Christmas Lounge Stream")

        async def fake_search(query, **_kwargs):
            if "radio_tuning.mp3" in query:
                return [tuning_track]
            return [stream_track]

        monkeypatch.setattr(wavelink.Playable, "search", fake_search)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: None)

        assert await music._start_radio(ctx, station)
        assert player.played == [tuning_track]

        # Stop while static is still playing.
        await music._stop_session(guild)
        session = music._session(guild.id)
        assert session.radio is None
        assert player.disconnected == 1

        # Even if a late track-end arrives for the tuning clip, station must not start.
        await music.on_wavelink_track_end(
            SimpleNamespace(player=player, track=tuning_track, reason="finished", original=tuning_track)
        )
        await asyncio.sleep(0)
        assert player.played == [tuning_track]

    asyncio.run(scenario())


def test_radio_newer_tune_during_tuning_cancels_previous_sequence(monkeypatch):
    async def scenario():
        music = _music()
        guild, vc_chan, player = _setup_voice()
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        station_a = DEFAULT_RADIO_STATIONS[0]
        station_b = DEFAULT_RADIO_STATIONS[1]
        tuning_track = playable("radio_tuning", "radio_tuning", uri="file:///assets/sounds/radio_tuning.mp3", stream=False)
        track_a = playable("station-a", station_a.name, station_a.url)
        track_b = playable("station-b", station_b.name, station_b.url)

        async def fake_search(query, **_kwargs):
            if "radio_tuning.mp3" in query:
                return [tuning_track]
            if "xmasrocks" in query:
                return [track_b]
            return [track_a]

        monkeypatch.setattr(wavelink.Playable, "search", fake_search)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: None)

        assert await music._start_radio(ctx, station_a)
        session = music._session(guild.id)
        gen_after_a = session.mode_generation
        assert player.played == [tuning_track]

        # Retune to station B while station A's static clip is still playing.
        tuner = _fake_interaction(guild=guild, user_id=99, voice_channel=vc_chan)
        tuner.user.display_name = "Alex"
        tuner.user.name = "Alex"
        assert await music._retune_radio(tuner, station_b)
        assert session.mode_generation == gen_after_a + 1
        assert session.radio.station == station_b
        assert player.played == [tuning_track, tuning_track]

        card_text = _texts(music.current_np_view[guild.id])
        assert station_b.name in card_text
        assert "LIVE RADIO" in card_text
        assert "radio_tuning" not in card_text

        # When the tuning clip ends, only station B starts (never station A).
        await music.on_wavelink_track_end(
            SimpleNamespace(player=player, track=tuning_track, reason="finished", original=tuning_track)
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert player.played == [tuning_track, tuning_track, track_b]

        await music._stop_radio(guild, disconnect=False)

    asyncio.run(scenario())


def test_radio_pause_and_resume_during_tuning_clip(monkeypatch):
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock=clock)
        guild, vc_chan, player = _setup_voice()
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        station = DEFAULT_RADIO_STATIONS[0]
        tuning_track = playable("radio_tuning", "radio_tuning", uri="file:///assets/sounds/radio_tuning.mp3", stream=False)
        stream_track = playable("xmas-lounge", "Christmas Lounge Stream")

        async def fake_search(query, **_kwargs):
            if "radio_tuning.mp3" in query:
                return [tuning_track]
            return [stream_track]

        monkeypatch.setattr(wavelink.Playable, "search", fake_search)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: None)

        assert await music._start_radio(ctx, station)
        assert player.played == [tuning_track]

        # Pause during the tuning clip.
        await music._button_pause(_fake_interaction(guild=guild, voice_channel=vc_chan))
        assert player.paused is True
        await asyncio.sleep(0)
        assert player.played == [tuning_track]
        assert music._session(guild.id).radio is not None

        # Resume and let the tuning clip finish -> station starts.
        await music._button_resume(_fake_interaction(guild=guild, voice_channel=vc_chan))
        assert player.paused is False
        await music.on_wavelink_track_end(
            SimpleNamespace(player=player, track=tuning_track, reason="finished", original=tuning_track)
        )
        for _ in range(10):
            if len(player.played) >= 2:
                break
            await asyncio.sleep(0)
        assert player.played == [tuning_track, stream_track]

        await music._stop_radio(guild, disconnect=False)

    asyncio.run(scenario())


def test_radio_tuning_resolve_uses_source_none_and_no_search_prefix(monkeypatch):
    """Regression for 2.9.7: real wavelink Playable.search must NOT add ytmsearch: to local path."""
    async def scenario():
        music = _music()
        tuning_track = playable(
            "radio_tuning",
            "radio_tuning",
            uri="file:///assets/sounds/radio_tuning.mp3",
            stream=False,
        )
        fetched_identifiers: list[str] = []

        async def fake_fetch_tracks(_cls, identifier, **_kwargs):
            fetched_identifiers.append(identifier)
            return [tuning_track]

        # Restore real Playable.search so wavelink's actual prefix logic runs!
        monkeypatch.setattr(wavelink.Playable, "search", classmethod(_REAL_PLAYABLE_SEARCH))
        monkeypatch.setattr(wavelink.Pool, "fetch_tracks", classmethod(fake_fetch_tracks))

        track = await music._resolve_tuning_track()
        assert track is tuning_track
        assert len(fetched_identifiers) == 1
        sent_id = fetched_identifiers[0]
        assert sent_id == str(_radio_tuning_sound_path())
        assert not sent_id.lower().startswith(("ytmsearch:", "ytsearch:", "spsearch:", "scsearch:"))

        # Default _search() for non-URL /play queries still keeps YouTube Music prefix.
        fetched_identifiers.clear()
        await music._search("never gonna give you up")
        assert len(fetched_identifiers) == 1
        assert fetched_identifiers[0].startswith("ytmsearch:")

    asyncio.run(scenario())


def test_radio_tuning_sound_asset_exists_and_duration_is_about_two_seconds():
    from mutagen.mp3 import MP3

    path = _radio_tuning_sound_path()
    assert path.is_file(), f"Missing tuning sound asset at {path}"
    audio = MP3(str(path))
    duration = float(audio.info.length)
    assert 1.85 <= duration <= 2.2, f"Expected ~2s tuning clip, got {duration:.3f}s"


def test_radio_tuning_safety_timeout_starts_station_when_end_event_never_arrives(monkeypatch):
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock=clock)
        guild, vc_chan, player = _setup_voice()
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        station = DEFAULT_RADIO_STATIONS[0]
        tuning_track = playable(
            "radio_tuning",
            "radio_tuning",
            uri="file:///assets/sounds/radio_tuning.mp3",
            stream=False,
        )
        stream_track = playable("xmas-lounge", "Christmas Lounge Stream")

        async def fake_search(query, **kwargs):
            if "radio_tuning.mp3" in query:
                assert kwargs == {"source": None}
                return [tuning_track]
            return [stream_track]

        monkeypatch.setattr(wavelink.Playable, "search", fake_search)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: None)

        timeout_gate = asyncio.Event()
        tuning_sleeps: list[float] = []

        async def controlled_sleep(seconds: float):
            if seconds == RADIO_TUNING_TIMEOUT_SECONDS:
                tuning_sleeps.append(seconds)
                await timeout_gate.wait()
                clock.now += seconds
                return
            await asyncio.sleep(60)

        music._sleep = controlled_sleep

        assert await music._start_radio(ctx, station)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert player.played == [tuning_track]
        assert tuning_sleeps == [RADIO_TUNING_TIMEOUT_SECONDS]

        # Track-end never arrives; release the fake 4s safety timeout.
        timeout_gate.set()
        for _ in range(15):
            if len(player.played) >= 2:
                break
            await asyncio.sleep(0)

        assert player.played == [tuning_track, stream_track]
        session = music._session(guild.id)
        assert session.radio is not None
        assert session.radio.in_tuning is False
        assert session.radio.retries == 0
        card_text = _texts(music.current_np_view[guild.id])
        assert station.name in card_text
        assert "LIVE RADIO" in card_text
        assert "radio_tuning" not in card_text

        await music._stop_radio(guild, disconnect=False)

    asyncio.run(scenario())


def test_radio_card_renders_with_and_without_song_title(monkeypatch):
    monkeypatch.setattr(music_module, "_guild_config", lambda _gid: None)
    music = _music()
    guild, vc_chan, _player = _setup_voice()
    ctx = _FakeCtx(guild, voice_channel=vc_chan)
    station = DEFAULT_RADIO_STATIONS[0]
    track = playable("xmas-lounge", station.name, station.url)
    session = music._session(guild.id)

    # Without a song title: line omitted.
    entry_no_title = MusicEntry(track, ctx, radio_station=station)
    view_no_title = NowPlayingView(music, entry_no_title, session=session)
    text_no_title = _texts(view_no_title)
    assert "LIVE RADIO" in text_no_title
    assert "Started by **Nick**" in text_no_title
    assert "🎵" not in text_no_title

    # With a song title: shown under LIVE RADIO / Started by details.
    entry_with_title = MusicEntry(
        track,
        ctx,
        radio_station=station,
        radio_now_playing="Massive Attack – Teardrop",
    )
    view_with_title = NowPlayingView(music, entry_with_title, session=session)
    text_with_title = _texts(view_with_title)
    assert "LIVE RADIO" in text_with_title
    assert "Started by **Nick**" in text_with_title
    assert "🎵 Massive Attack – Teardrop" in text_with_title
    assert text_with_title.index("Started by **Nick**") < text_with_title.index(
        "🎵 Massive Attack – Teardrop"
    )

    # Ended card omits live song line.
    view_ended = NowPlayingView(music, entry_with_title, ended=True, session=session)
    assert "🎵" not in _texts(view_ended)


def test_radio_title_updater_updates_card_skips_unchanged_and_cancels_on_stop_and_retune(monkeypatch):
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock=clock)
        guild, vc_chan, _player = _setup_voice()
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        station_a = DEFAULT_RADIO_STATIONS[0]  # SomaFM Christmas Lounge
        station_b = DEFAULT_RADIO_STATIONS[1]  # SomaFM Christmas Rocks!
        yt_station = DEFAULT_RADIO_STATIONS[2]  # Lofi Girl Christmas (YouTube)
        track_a = playable("st-a", station_a.name, station_a.url)
        track_b = playable("st-b", station_b.name, station_b.url)
        track_yt = playable("st-yt", yt_station.name, yt_station.url)

        async def fake_search(query, **_kwargs):
            if "radio_tuning.mp3" in query:
                return None
            if "xmasrocks" in query:
                return [track_b]
            if "youtube.com" in query:
                return [track_yt]
            return [track_a]

        monkeypatch.setattr(wavelink.Playable, "search", fake_search)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: None)

        titles = iter(
            [
                "Bing Crosby – White Christmas",
                "Bing Crosby – White Christmas",  # unchanged -> no edit!
                "Nat King Cole – The Christmas Song",
                RuntimeError("transient HTTP error"),  # silent failure -> omit line!
                "Trans-Siberian Orchestra – Carol of the Bells",  # after retune
            ]
        )
        fetch_calls: list[str] = []

        async def fake_fetch(url: str):
            fetch_calls.append(url)
            val = next(titles, None)
            if isinstance(val, Exception):
                raise val
            return val

        monkeypatch.setattr(music_module, "fetch_radio_song_title", fake_fetch)

        poll_gate = asyncio.Event()
        poll_waiting = asyncio.Event()
        poll_sleeps: list[float] = []

        async def fake_title_sleep(seconds: float):
            poll_sleeps.append(seconds)
            poll_waiting.set()
            await poll_gate.wait()
            poll_gate.clear()
            poll_waiting.clear()
            clock.now += seconds

        music._title_sleep = fake_title_sleep

        assert await music._start_radio(ctx, station_a)
        session = music._session(guild.id)
        card_msg = ctx.channel.sent[0]
        first_title_task = session.radio_title_task
        assert first_title_task is not None

        # 1) Initial fetch populates the song title on the card.
        await asyncio.wait_for(poll_waiting.wait(), timeout=1.0)
        assert poll_sleeps == [RADIO_TITLE_POLL_SECONDS]
        assert len(card_msg.edits) == 1
        assert "🎵 Bing Crosby – White Christmas" in _texts(card_msg.view)

        # 2) Second poll returns the SAME title -> must NOT trigger an edit.
        poll_gate.set()
        await asyncio.wait_for(poll_waiting.wait(), timeout=1.0)
        assert len(card_msg.edits) == 1

        # 3) Third poll returns a NEW title -> edits card with new song.
        poll_gate.set()
        await asyncio.wait_for(poll_waiting.wait(), timeout=1.0)
        assert len(card_msg.edits) == 2
        assert "🎵 Nat King Cole – The Christmas Song" in _texts(card_msg.view)

        # 4) Fourth poll raises -> fails silently, omits song line, posts no error embed.
        poll_gate.set()
        await asyncio.wait_for(poll_waiting.wait(), timeout=1.0)
        assert len(card_msg.edits) == 3
        assert "🎵" not in _texts(card_msg.view)
        assert len(ctx.channel.sent) == 1  # no error embed sent

        # 5) Retune cancels the first updater task and starts one for station B.
        tuner = _fake_interaction(guild=guild, user_id=99, voice_channel=vc_chan)
        tuner.user.display_name = "Alex"
        tuner.user.name = "Alex"
        assert await music._retune_radio(tuner, station_b)
        assert first_title_task.done()
        second_title_task = session.radio_title_task
        assert second_title_task is not None and second_title_task is not first_title_task

        await asyncio.wait_for(poll_waiting.wait(), timeout=1.0)
        assert "🎵 Trans-Siberian Orchestra – Carol of the Bells" in _texts(card_msg.view)

        # 6) Stop cancels the active updater task cleanly.
        await music._stop_radio(guild, disconnect=False)
        assert second_title_task.done()
        assert session.radio_title_task is None

        # 7) YouTube station never starts a title updater and never fetches metadata.
        fetch_count_before_yt = len(fetch_calls)
        assert await music._start_radio(ctx, yt_station)
        assert session.radio_title_task is None
        assert session.radio.title_task is None
        assert len(fetch_calls) == fetch_count_before_yt
        assert "🎵" not in _texts(music.current_np_view[guild.id])
        await music._stop_radio(guild, disconnect=False)

    asyncio.run(scenario())


def test_radio_title_updater_handles_no_title_station_without_wiping_card(monkeypatch):
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock=clock)
        guild, vc_chan, _player = _setup_voice()
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        station = RadioStation(
            "IMER Tropicalisima",
            "https://s2.mexside.net/8022/stream",
            "Latino",
        )
        stream_track = playable("imer-trop", station.name, station.url)

        async def fake_search(query, **_kwargs):
            if "radio_tuning.mp3" in query:
                return None
            return [stream_track]

        monkeypatch.setattr(wavelink.Playable, "search", fake_search)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: None)

        fetch_calls: list[str] = []

        async def fake_fetch(url: str):
            fetch_calls.append(url)
            return None

        monkeypatch.setattr(music_module, "fetch_radio_song_title", fake_fetch)

        poll_gate = asyncio.Event()
        poll_waiting = asyncio.Event()

        async def fake_title_sleep(seconds: float):
            poll_waiting.set()
            await poll_gate.wait()
            poll_gate.clear()
            poll_waiting.clear()
            clock.now += seconds

        music._title_sleep = fake_title_sleep

        assert await music._start_radio(ctx, station)
        card_msg = ctx.channel.sent[0]
        try:
            # First two polls return None -> no crash, no card edit, card stays intact.
            await asyncio.wait_for(poll_waiting.wait(), timeout=1.0)
            poll_gate.set()
            await asyncio.wait_for(poll_waiting.wait(), timeout=1.0)

            assert len(fetch_calls) == 2
            assert card_msg.edits == []
            assert "LIVE RADIO" in _texts(card_msg.view)
            assert "IMER Tropicalisima" in _texts(card_msg.view)
            assert "🎵" not in _texts(card_msg.view)
            assert [s.custom_id for s in _selects(card_msg.view)] == ["np_radio_category", "np_radio_station"]
            assert {b.custom_id for b in _buttons(card_msg.view)} == {"np_stop", "np_pause", "np_resume"}
        finally:
            await music._stop_radio(guild, disconnect=False)

    asyncio.run(scenario())


def test_radio_title_updater_aborts_on_generation_change_and_cancels_on_unload(monkeypatch):
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock=clock)
        music._unloading = False
        music._voice_status_cleanup_task = None
        music._voice_status_tasks = set()
        guild, vc_chan, _player = _setup_voice()
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        station = DEFAULT_RADIO_STATIONS[0]
        stream_track = playable("xmas-lounge", station.name, station.url)

        async def fake_search(query, **_kwargs):
            if "radio_tuning.mp3" in query:
                return None
            return [stream_track]

        monkeypatch.setattr(wavelink.Playable, "search", fake_search)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: None)

        fetch_started = asyncio.Event()
        fetch_release = asyncio.Event()

        async def slow_fetch(_url: str):
            fetch_started.set()
            await fetch_release.wait()
            return "Late Artist – Late Song"

        monkeypatch.setattr(music_module, "fetch_radio_song_title", slow_fetch)

        assert await music._start_radio(ctx, station)
        session = music._session(guild.id)
        card_msg = ctx.channel.sent[0]
        title_task = session.radio_title_task
        assert title_task is not None

        # Bump mode_generation while fetch is in flight -> updater aborts without editing card!
        await asyncio.wait_for(fetch_started.wait(), timeout=1.0)
        session.mode_generation += 1
        fetch_release.set()
        await asyncio.wait_for(title_task, timeout=1.0)
        assert card_msg.edits == []
        assert "🎵" not in _texts(card_msg.view)
        await music._stop_radio(guild, disconnect=False)

        # Also verify cog_unload cancels an active title updater task.
        fetch_started.clear()
        fetch_release.clear()
        assert await music._start_radio(ctx, station)
        unload_title_task = session.radio_title_task
        assert unload_title_task is not None and not unload_title_task.done()
        await asyncio.wait_for(fetch_started.wait(), timeout=1.0)

        monkeypatch.setattr(music, "_close_wavelink_pool", _noop_async)
        monkeypatch.setattr(music, "shutdown_lavalink", _noop_async)
        await music.cog_unload()
        assert unload_title_task.done()
        assert session.radio_title_task is None

    asyncio.run(scenario())


def test_radio_station_select_acks_immediately_while_mode_lock_is_held(monkeypatch):
    """A) station_select and _retune_radio must ack BEFORE waiting on mode_lock or I/O."""
    async def scenario():
        cfg = _load_support_config()
        stations = radio_stations_for(cfg)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: cfg)

        music = _music()
        guild, vc_chan, player = _setup_voice(guild_id=cfg.guild_id, members=2)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        station_a = next(s for s in stations if s.category == "Pop & Top 40")
        station_b = next(s for s in stations if s.category == "Pop & Top 40" and s.key != station_a.key)
        track_a = playable("pop-a", station_a.name, station_a.url)
        track_b = playable("pop-b", station_b.name, station_b.url)

        search_started = False
        tuning_waited = False
        orig_wait_tuning = music._wait_radio_tuning

        async def spy_wait_tuning(session, radio):
            nonlocal tuning_waited
            tuning_waited = True
            return await orig_wait_tuning(session, radio)

        music._wait_radio_tuning = spy_wait_tuning

        async def search_fn(query, **_kwargs):
            nonlocal search_started
            if "radio_tuning.mp3" in query:
                return None
            if station_b.url.split("//", 1)[-1].split("/", 1)[-1] in query:
                search_started = True
                return [track_b]
            return [track_a]

        monkeypatch.setattr(wavelink.Playable, "search", search_fn)

        assert await music._start_radio(ctx, station_a)
        session = music._session(guild.id)
        try:
            card_msg = ctx.channel.sent[0]
            _, st_select = _selects(card_msg.view)
            tuner = _fake_interaction(guild=guild, user_id=99, voice_channel=vc_chan)
            tuner.user.display_name = "Alex"
            tuner.user.name = "Alex"
            tuner.data = {"values": [station_b.key]}

            played_before = len(player.played)
            # Hold session.mode_lock and fire station_select concurrently.
            await session.mode_lock.acquire()
            try:
                select_task = asyncio.create_task(st_select.callback(tuner))
                await asyncio.sleep(0)
                await asyncio.sleep(0)

                # Interaction MUST already be acked even while mode_lock is still held,
                # and BEFORE any Playable.search, player.play, or _wait_radio_tuning.
                assert tuner.response.is_done() is True
                assert tuner.response.deferred is True
                assert search_started is False
                assert len(player.played) == played_before
                assert tuning_waited is False
                assert not select_task.done()
            finally:
                session.mode_lock.release()

            # Once mode_lock is released, the retune completes cleanly.
            await asyncio.wait_for(select_task, timeout=2.0)
            assert session.radio is not None
            assert session.radio.station == station_b
            assert player.played[-1] is track_b

            # Calling _retune_radio directly after radio stops uses followup (already deferred),
            # never response.send_message.
            await music._stop_radio(guild, disconnect=False)
            inactive_inter = _fake_interaction(guild=guild, user_id=99, voice_channel=vc_chan)
            ok = await music._retune_radio(inactive_inter, station_a)
            assert ok is False
            assert inactive_inter.response.deferred is True
            assert inactive_inter.response.messages == []
            assert inactive_inter.followup.messages[-1][1]["ephemeral"] is True
            assert "no longer active" in inactive_inter.followup.messages[-1][0]
        finally:
            await music._stop_radio(guild, disconnect=False)

    asyncio.run(scenario())


def test_radio_title_edit_releases_mode_lock_no_attachments_and_retune_wins_race(monkeypatch):
    """B & D) Title edit does not hold mode_lock, does not re-upload attachments, and never clobbers a retune."""
    async def scenario():
        cfg = _load_support_config()
        stations = radio_stations_for(cfg)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: cfg)

        music = _music()
        guild, vc_chan, player = _setup_voice(guild_id=cfg.guild_id, members=2)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        station_a = next(s for s in stations if s.category == "Pop & Top 40")
        station_b = next(s for s in stations if s.category == "Pop & Top 40" and s.key != station_a.key)
        track_a = playable("pop-a", station_a.name, station_a.url)
        track_b = playable("pop-b", station_b.name, station_b.url)

        async def search_fn(query, **_kwargs):
            if "radio_tuning.mp3" in query:
                return None
            if station_b.url.split("//", 1)[-1].split("/", 1)[-1] in query:
                return [track_b]
            return [track_a]

        monkeypatch.setattr(wavelink.Playable, "search", search_fn)

        assert await music._start_radio(ctx, station_a)
        session = music._session(guild.id)
        try:
            # Cancel background updater so we can drive _apply_radio_title_update deterministically.
            await music._cancel_radio_title_task(session, session.radio)
            card_msg = ctx.channel.sent[0]
            radio_a = session.radio
            gen_a = session.mode_generation

            disc_files_calls = 0
            orig_disc_files = music.disc_files

            def spy_disc_files(*args, **kwargs):
                nonlocal disc_files_calls
                disc_files_calls += 1
                return orig_disc_files(*args, **kwargs)

            music.disc_files = spy_disc_files

            # 1) Normal title edit: verify NO attachments / NO disc_files re-upload.
            ok_title = await music._apply_radio_title_update(
                session,
                radio_a,
                gen_a,
                "Daft Punk – Around the World",
            )
            assert ok_title is True
            assert disc_files_calls == 0
            assert len(card_msg.edits) == 1
            assert "attachments" not in card_msg.edits[0]
            assert "🎵 Daft Punk – Around the World" in _texts(card_msg.view)

            # 2) Slow/hanging title edit: mode_lock MUST be free during await message.edit,
            #    and a concurrent station_select retune must win without being clobbered.
            edit_entered = asyncio.Event()
            edit_release = asyncio.Event()
            lock_held_during_edit: list[bool] = []
            title_edit_kwargs: list[dict] = []
            orig_edit = card_msg.edit

            async def hanging_once_edit(**kwargs):
                if not edit_entered.is_set() and "attachments" not in kwargs:
                    lock_held_during_edit.append(session.mode_lock.locked())
                    title_edit_kwargs.append(dict(kwargs))
                    edit_entered.set()
                    await edit_release.wait()
                    # Do NOT overwrite card_msg.view if a retune already replaced it; simulate Discord returning msg.
                    return card_msg
                return await orig_edit(**kwargs)

            card_msg.edit = hanging_once_edit

            title_update_task = asyncio.create_task(
                music._apply_radio_title_update(
                    session,
                    radio_a,
                    gen_a,
                    "Stale Artist – Stale Song",
                )
            )
            await asyncio.wait_for(edit_entered.wait(), timeout=1.0)
            assert lock_held_during_edit == [False]
            assert "attachments" not in title_edit_kwargs[0]
            assert disc_files_calls == 0
            assert not session.mode_lock.locked()

            # Retune via station_select while the title edit is still hanging!
            _, st_select = _selects(card_msg.view)
            tuner = _fake_interaction(guild=guild, user_id=99, voice_channel=vc_chan)
            tuner.user.display_name = "Alex"
            tuner.user.name = "Alex"
            tuner.data = {"values": [station_b.key]}

            await asyncio.wait_for(st_select.callback(tuner), timeout=2.0)
            assert tuner.response.deferred is True
            assert session.radio.station == station_b
            view_after_retune = music.current_np_view[guild.id]
            entry_after_retune = music.current_np_entry[guild.id]
            assert station_b.name in _texts(view_after_retune)

            # Release the hanging title edit: it must return False, stop its stale view,
            # and NOT overwrite station B's card/view/entry/now_playing.
            stale_view = title_edit_kwargs[0]["view"]
            edit_release.set()
            applied = await asyncio.wait_for(title_update_task, timeout=1.0)
            assert applied is False
            assert stale_view.is_finished() is True
            assert music.current_np_view[guild.id] is view_after_retune
            assert music.current_np_entry[guild.id] is entry_after_retune
            assert session.radio.station == station_b
            assert session.radio.now_playing is None
            assert "Stale Artist" not in _texts(music.current_np_view[guild.id])
        finally:
            await music._stop_radio(guild, disconnect=False)

    asyncio.run(scenario())


def test_radio_title_updater_allows_only_one_in_flight_fetch_per_guild(monkeypatch):
    """Ensure per-guild title fetches never overlap or pile up."""
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock=clock)
        guild, vc_chan, _player = _setup_voice()
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        station = DEFAULT_RADIO_STATIONS[0]
        stream_track = playable("xmas-lounge", station.name, station.url)

        async def fake_search(query, **_kwargs):
            if "radio_tuning.mp3" in query:
                return None
            return [stream_track]

        monkeypatch.setattr(wavelink.Playable, "search", fake_search)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: None)

        active = 0
        max_active = 0
        first_entered = asyncio.Event()
        release_first = asyncio.Event()

        async def slow_fetch(_url: str):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            first_entered.set()
            try:
                await release_first.wait()
                return "Artist – Song"
            finally:
                active -= 1

        monkeypatch.setattr(music_module, "fetch_radio_song_title", slow_fetch)

        assert await music._start_radio(ctx, station)
        session = music._session(guild.id)
        try:
            await asyncio.wait_for(first_entered.wait(), timeout=1.0)
            # Even if a second updater coroutine runs concurrently for the same guild,
            # the per-guild fetch lock ensures at most 1 in-flight fetch.
            extra_task = asyncio.create_task(
                music._run_radio_title_updater(session, session.radio, session.mode_generation)
            )
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert active == 1
            assert max_active == 1

            release_first.set()
            extra_task.cancel()
            try:
                await extra_task
            except asyncio.CancelledError:
                pass
            assert max_active == 1
        finally:
            release_first.set()
            await music._stop_radio(guild, disconnect=False)

    asyncio.run(scenario())


def _make_view_store():
    from discord.ui.view import ViewStore

    state = SimpleNamespace()
    return ViewStore(state)


class _ViewStoreMessage(_FakeMessage):
    def __init__(self, message_id: int, channel, guild, view_store, content=None, view=None, embed=None):
        super().__init__(message_id, channel, guild, content=content, view=view, embed=embed)
        self._view_store = view_store

    async def edit(self, **kwargs):
        res = await super().edit(**kwargs)
        if "view" in kwargs and kwargs["view"] is not None:
            self._view_store.add_view(kwargs["view"], self.id)
        return res


class _ViewStoreChannel(_FakeChannel):
    def __init__(self, channel_id: int, guild, view_store):
        super().__init__(channel_id=channel_id, guild=guild)
        self._view_store = view_store

    async def send(self, *args, **kwargs):
        msg_id = self._next_id
        self._next_id += 1
        content = args[0] if args else kwargs.get("content")
        view = kwargs.get("view")
        msg = _ViewStoreMessage(
            msg_id,
            self,
            self.guild,
            self._view_store,
            content=content,
            view=view,
            embed=kwargs.get("embed"),
        )
        self.sent.append(msg)
        if view is not None:
            self._view_store.add_view(view, msg.id)
        return msg


async def _yield_loop(turns: int = 5) -> None:
    for _ in range(turns):
        await asyncio.sleep(0)


def _component_interaction(guild, user, message, *, values: list[str] | None = None):
    data = {"values": list(values)} if values is not None else {}
    return SimpleNamespace(
        guild=guild,
        user=user,
        channel=message.channel,
        message=message,
        data=data,
        response=_FakeResponse(),
        followup=_FakeFollowup(),
    )


def test_viewstore_dispatch_survives_title_refresh_retune_pause_resume_and_category(monkeypatch):
    async def scenario():
        store = _make_view_store()
        guild, voice_channel, player = _setup_voice(guild_id=42, members=2)
        channel = _ViewStoreChannel(500, guild, store)
        user = SimpleNamespace(
            id=77,
            name="Tester",
            display_name="Tester",
            voice=SimpleNamespace(channel=voice_channel),
            roles=[],
        )

        music = _music()
        music.bot = SimpleNamespace(
            user=SimpleNamespace(id=999),
            voice_clients=[],
            change_presence=_noop_async,
            get_channel=lambda cid: channel if cid == channel.id else None,
            _connection=SimpleNamespace(_views=store, store_view=store.add_view),
        )

        stations = [
            RadioStation(
                name="SomaFM Christmas Rocks!",
                url="https://somafm.com/christmasrocks130.pls",
                category="Eclectic",
            ),
            RadioStation(
                name="SomaFM Groove Salad",
                url="https://somafm.com/groovesalad130.pls",
                category="Chill & Lo-fi",
            ),
        ]
        monkeypatch.setattr(music_module, "radio_stations_for", lambda _cfg: stations)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: SimpleNamespace(music_radio_stations=stations))

        async def _no_tuning(*_a, **_kw):
            return None

        async def _fake_search(query, **_kw):
            return [playable(query, title="http://somafm.com", uri=query)]

        async def _fake_title(_url):
            return "Initial Artist - Track"

        monkeypatch.setattr(music, "_resolve_tuning_track", _no_tuning)
        monkeypatch.setattr(wavelink.Playable, "search", _fake_search)
        monkeypatch.setattr(music_module, "fetch_radio_song_title", _fake_title)
        # Prevent background title updater from racing; we drive _apply_radio_title_update explicitly.
        monkeypatch.setattr(music, "_start_radio_title_updater", lambda *_a, **_kw: None)

        # Spy on callbacks BEFORE creating any NowPlayingView so bound callbacks route through the spy.
        called: list[tuple[str, int]] = []
        errors: list[BaseException] = []
        done_event = asyncio.Event()

        orig_cat = NowPlayingView.category_select
        orig_sta = NowPlayingView.station_select
        orig_stop = NowPlayingView.stop_button
        orig_pause = NowPlayingView.pause_button
        orig_resume = NowPlayingView.resume_button

        async def _run_spy(name: str, orig, self, interaction):
            called.append((name, id(self)))
            try:
                return await orig(self, interaction)
            except BaseException as exc:
                errors.append(exc)
                raise
            finally:
                done_event.set()

        async def spy_cat(self, interaction):
            return await _run_spy("np_radio_category", orig_cat, self, interaction)

        async def spy_sta(self, interaction):
            return await _run_spy("np_radio_station", orig_sta, self, interaction)

        async def spy_stop(self, interaction):
            return await _run_spy("np_stop", orig_stop, self, interaction)

        async def spy_pause(self, interaction):
            return await _run_spy("np_pause", orig_pause, self, interaction)

        async def spy_resume(self, interaction):
            return await _run_spy("np_resume", orig_resume, self, interaction)

        monkeypatch.setattr(NowPlayingView, "category_select", spy_cat)
        monkeypatch.setattr(NowPlayingView, "station_select", spy_sta)
        monkeypatch.setattr(NowPlayingView, "stop_button", spy_stop)
        monkeypatch.setattr(NowPlayingView, "pause_button", spy_pause)
        monkeypatch.setattr(NowPlayingView, "resume_button", spy_resume)

        async def dispatch_and_wait(component_type: int, custom_id: str, interaction) -> None:
            done_event.clear()
            store.dispatch_view(component_type, custom_id, interaction)
            await asyncio.wait_for(done_event.wait(), timeout=2.0)
            await asyncio.sleep(0)
            assert not errors, f"View callback raised unexpected error: {errors!r}"

        def assert_store_bound_to(message_id: int, expected_view: NowPlayingView) -> None:
            assert message_id in store._views
            dispatch_map = store._views[message_id]
            for key in (
                (3, "np_radio_category"),
                (3, "np_radio_station"),
                (2, "np_stop"),
                (2, "np_pause"),
                (2, "np_resume"),
            ):
                assert key in dispatch_map, f"Missing {key!r} in ViewStore for message {message_id}"
                assert dispatch_map[key].view is expected_view

        ctx = _FakeCtx(guild, user_id=77, voice_channel=voice_channel, channel=channel)
        try:
            assert await music._start_radio(ctx, stations[0])
            msg = music.current_np_message[guild.id]
            initial_view = music.current_np_view[guild.id]
            assert_store_bound_to(msg.id, initial_view)

            # (A) Initial card dispatches category and station through real ViewStore.
            await dispatch_and_wait(3, "np_radio_category", _component_interaction(guild, user, msg, values=["Chill & Lo-fi"]))
            assert called[-1] == ("np_radio_category", id(initial_view))
            view_after_cat = music.current_np_view[guild.id]
            assert view_after_cat is not initial_view
            assert initial_view.is_finished()
            assert_store_bound_to(msg.id, view_after_cat)

            await dispatch_and_wait(3, "np_radio_station", _component_interaction(guild, user, msg, values=[stations[1].key]))
            assert called[-1] == ("np_radio_station", id(view_after_cat))
            view_after_initial_retune = music.current_np_view[guild.id]
            assert view_after_initial_retune is not view_after_cat
            assert view_after_cat.is_finished()
            assert music._session(guild.id).radio.station == stations[1]
            assert_store_bound_to(msg.id, view_after_initial_retune)

            # (B) Title refresh via _apply_radio_title_update keeps dispatch alive on the NEW view.
            session = music._session(guild.id)
            updated = await music._apply_radio_title_update(session, session.radio, session.mode_generation, "New Artist - New Song")
            assert updated is True
            view_after_title = music.current_np_view[guild.id]
            assert view_after_title is not view_after_initial_retune
            assert view_after_initial_retune.is_finished()
            assert_store_bound_to(msg.id, view_after_title)

            # Dispatch category, pause, resume, station on the post-title-refresh chain!
            await dispatch_and_wait(3, "np_radio_category", _component_interaction(guild, user, msg, values=["Eclectic"]))
            assert called[-1] == ("np_radio_category", id(view_after_title))
            view_after_cat2 = music.current_np_view[guild.id]
            assert view_after_cat2 is not view_after_title
            assert view_after_title.is_finished()
            assert_store_bound_to(msg.id, view_after_cat2)

            # (C) Pause and Resume refreshes keep dispatch working.
            await dispatch_and_wait(2, "np_pause", _component_interaction(guild, user, msg))
            assert called[-1] == ("np_pause", id(view_after_cat2))
            assert player.paused is True
            view_after_pause = music.current_np_view[guild.id]
            assert view_after_pause is not view_after_cat2
            assert view_after_cat2.is_finished()
            assert_store_bound_to(msg.id, view_after_pause)

            await dispatch_and_wait(2, "np_resume", _component_interaction(guild, user, msg))
            assert called[-1] == ("np_resume", id(view_after_pause))
            assert player.paused is False
            view_after_resume = music.current_np_view[guild.id]
            assert view_after_resume is not view_after_pause
            assert view_after_pause.is_finished()
            assert_store_bound_to(msg.id, view_after_resume)

            # (C) Station select retune keeps dispatch working on the retuned view.
            await dispatch_and_wait(3, "np_radio_station", _component_interaction(guild, user, msg, values=[stations[0].key]))
            assert called[-1] == ("np_radio_station", id(view_after_resume))
            assert session.radio.station == stations[0]
            view_after_retune = music.current_np_view[guild.id]
            assert view_after_retune is not view_after_resume
            assert view_after_resume.is_finished()
            assert_store_bound_to(msg.id, view_after_retune)

            # (B/C) Title refresh after retune still dispatches np_stop on the NEW view.
            updated2 = await music._apply_radio_title_update(session, session.radio, session.mode_generation, "Second Artist - Second Song")
            assert updated2 is True
            view_after_title2 = music.current_np_view[guild.id]
            assert view_after_title2 is not view_after_retune
            assert view_after_retune.is_finished()
            assert_store_bound_to(msg.id, view_after_title2)

            await dispatch_and_wait(2, "np_stop", _component_interaction(guild, user, msg))
            assert called[-1] == ("np_stop", id(view_after_title2))
            assert view_after_title2.is_finished()
            assert session.radio is None

            # (D) Superseded / stopped view does not fire.
            before_count = len(called)
            assert view_after_title.is_finished()
            item = next(c for c in view_after_title.walk_children() if getattr(c, "custom_id", None) == "np_stop")
            task = view_after_title._dispatch_item(item, _component_interaction(guild, user, msg))
            assert task is None
            done_event.clear()
            store.dispatch_view(2, "np_stop", _component_interaction(guild, user, msg))
            await _yield_loop()
            assert not done_event.is_set()
            assert len(called) == before_count

            # (A) Also prove np_stop fires directly on a freshly posted initial card.
            player2 = _FakePlayer(guild, voice_channel)
            guild.voice_client = player2
            guild.me.voice = SimpleNamespace(channel=voice_channel)
            assert await music._start_radio(ctx, stations[0])
            fresh_msg = music.current_np_message[guild.id]
            fresh_view = music.current_np_view[guild.id]
            assert_store_bound_to(fresh_msg.id, fresh_view)
            await dispatch_and_wait(2, "np_stop", _component_interaction(guild, user, fresh_msg))
            assert called[-1] == ("np_stop", id(fresh_view))
            assert fresh_view.is_finished()
            assert session.radio is None
        finally:
            await music._stop_radio(guild, disconnect=False)
            music._release_np_view(guild.id)

    asyncio.run(scenario())


def test_radio_card_and_logs_use_station_name_never_stream_title_or_url(caplog):
    async def scenario():
        guild = _FakeGuild()
        channel = _FakeChannel(500, guild=guild)
        ctx = _FakeCtx(guild, user_id=77, channel=channel)
        music = _music()

        station = RadioStation(
            name="SomaFM Christmas Rocks!",
            url="https://somafm.com/christmasrocks130.pls",
            category="Eclectic",
        )
        track = SimpleNamespace(title="http://somafm.com", uri="http://ice1.somafm.com/christmasrocks-128-mp3", author="", length=0)
        entry = MusicEntry(track, ctx, radio_station=station)

        try:
            with caplog.at_level("INFO", logger="cogs.music"):
                msg = await music.present_now_playing(entry)
                assert msg is not None
                # Reuse/edit path too:
                entry2 = MusicEntry(track, ctx, radio_station=station, radio_tuned=True)
                await music.present_now_playing(entry2)

            rendered = _texts(msg.view)
            assert "SomaFM Christmas Rocks!" in rendered
            assert "http://somafm.com" not in rendered

            info_messages = [r.getMessage() for r in caplog.records]
            assert any("Posted a new now playing card for 'SomaFM Christmas Rocks!'" in m for m in info_messages)
            assert any("Edited now playing card for 'SomaFM Christmas Rocks!'" in m for m in info_messages)
            assert not any("http://somafm.com" in m for m in info_messages)
        finally:
            music._release_np_view(guild.id)

    asyncio.run(scenario())

