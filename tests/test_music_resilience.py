"""Unit tests for music resilience fixes F1, F2, F3, F4, F5, and F7.

Completely offline: pure asyncio + mocks, no live Discord, no Lavalink, no network.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import discord
import pytest
import wavelink
from discord.ext import commands

import cogs.music as music_module
from cogs.music import (
    DEFAULT_RADIO_STATIONS,
    TRACK_CONSECUTIVE_FAILURE_CAP,
    TRACK_END_GRACE_SECONDS,
    TRACK_FAILURE_BACKOFF_SECONDS,
    GuildSession,
    Music,
    MusicEntry,
    NowPlayingView,
    RadioState,
    ScooperPlayer,
    track_should_give_up,
)


def playable(
    identifier: str,
    title: str | None = None,
    *,
    length: int = 180_000,
    stream: bool = False,
    uri: str | None = None,
) -> wavelink.Playable:
    return wavelink.Playable(
        data={
            "encoded": f"enc-{identifier}",
            "info": {
                "identifier": identifier,
                "isSeekable": not stream,
                "author": "Artist",
                "length": 0 if stream else length,
                "isStream": stream,
                "position": 0,
                "title": title or identifier,
                "uri": uri or f"https://www.youtube.com/watch?v={identifier}",
                "sourceName": "youtube",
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
        self.sent: list[_FakeMessage] = []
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


class _FakeNode:
    def __init__(self, identifier: str = "main", status: wavelink.NodeStatus = wavelink.NodeStatus.CONNECTED) -> None:
        self.identifier = identifier
        self.status = status
        self.players: dict[int, object] = {}
        self.closed_calls: list[bool] = []

    async def close(self, eject: bool = False) -> None:
        self.closed_calls.append(eject)
        self.status = wavelink.NodeStatus.DISCONNECTED


class _FakeVoiceChannel:
    def __init__(self, channel_id: int = 900, name: str = "Lounge", members: int = 2, guild=None) -> None:
        self.id = channel_id
        self.name = name
        self.guild = guild
        self.voice_states = {i: SimpleNamespace() for i in range(members)}
        self.connect_calls: list[dict] = []
        self._connect_factory = None

    async def connect(self, **kwargs):
        self.connect_calls.append(kwargs)
        if self._connect_factory is not None:
            return await self._connect_factory(self, **kwargs)
        new_player = _FakePlayer(self.guild, self, node=getattr(self, "_node", None))
        if self.guild is not None:
            self.guild.voice_client = new_player
            if self.guild.me is not None:
                self.guild.me.voice = SimpleNamespace(channel=self)
        return new_player


class _FakePlayer(wavelink.Player):
    """Lightweight wavelink.Player stand-in with controllable node status."""

    def __init__(self, guild, channel: _FakeVoiceChannel, *, node: _FakeNode | None = None) -> None:
        self._guild = guild
        self._channel = channel
        self._node = node
        self._connected = True
        self._playing = False
        self._paused = False
        self._current = None
        self._original = None
        self._previous = None
        self.played: list[wavelink.Playable] = []
        self.stopped = 0
        self.skipped = 0
        self.disconnected = 0
        self.cleaned_up = 0
        self.volumes: list[int] = []
        self.queue = SimpleNamespace(clear=lambda: None)

    @property
    def node(self):
        return self._node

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
        self._original = track
        self._previous = track
        self._playing = True
        self._paused = False
        return track

    async def stop(self, **_kwargs):
        self.stopped += 1
        self._playing = False
        self._paused = False
        self._current = None

    async def skip(self, **_kwargs):
        self.skipped += 1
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
        if self._guild is not None and self._guild.voice_client is self:
            self._guild.voice_client = None
        if self._guild is not None and self._guild.me is not None:
            self._guild.me.voice = None

    async def set_volume(self, value: int):
        self.volumes.append(value)

    def cleanup(self):
        self.cleaned_up += 1
        if self._guild is not None and self._guild.voice_client is self:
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

    @property
    def voice_client(self):
        return self.guild.voice_client

    def typing(self):
        return _Typing()

    async def send(self, *args, **kwargs):
        msg = await self.channel.send(*args, **kwargs)
        self.sent.append(msg)
        return msg


async def _noop_async(*_args, **_kwargs):
    return None


def _music(clock: _Clock | None = None) -> Music:
    music = Music.__new__(Music)
    music._sessions = {}
    music.current_np_message = {}
    music.current_np_entry = {}
    music.current_np_view = {}
    music._voice_status_tasks = set()
    music._voice_status_cleanup_task = None
    music._lavalink_bootstrap_task = None
    music._lavalink_shutdown_done = False
    music._unloading = False
    music._lavalink_ready = lambda: True
    music._schedule_voice_status = lambda *_args, **_kwargs: None
    music.bot = SimpleNamespace(
        voice_clients=[],
        guilds=[],
        get_guild=lambda _gid: None,
        change_presence=_noop_async,
    )
    clock = clock or _Clock()
    music._clock = clock
    music._slept: list[float] = []

    async def instant_sleep(seconds: float):
        music._slept.append(seconds)
        clock.now += seconds
        await asyncio.sleep(0)

    music._sleep = instant_sleep
    return music


def _setup_voice(
    guild_id: int = 42,
    *,
    members: int = 2,
    node: _FakeNode | None = None,
):
    vc_chan = _FakeVoiceChannel(channel_id=900, members=members)
    guild = _FakeGuild(guild_id=guild_id, voice_channel=vc_chan)
    vc_chan.guild = guild
    vc_chan._node = node
    player = _FakePlayer(guild, vc_chan, node=node)
    guild.voice_client = player
    if node is not None:
        node.players[guild_id] = player
    return guild, vc_chan, player


# ---------------------------------------------------------------------------
# F1: Node disconnect / close / ready recovery & _voice_is_dead
# ---------------------------------------------------------------------------


def test_f1_voice_is_dead_treats_non_connected_node_as_dead():
    music = _music()
    node = _FakeNode(status=wavelink.NodeStatus.CONNECTED)
    guild, _chan, player = _setup_voice(node=node)

    assert music._voice_is_dead(guild, player) is False
    assert music._needs_reconnect(guild, player) is False

    node.status = wavelink.NodeStatus.CONNECTING
    assert music._voice_is_dead(guild, player) is True
    assert music._needs_reconnect(guild, player) is True

    node.status = wavelink.NodeStatus.DISCONNECTED
    assert music._voice_is_dead(guild, player) is True
    assert music._needs_reconnect(guild, player) is True


def test_f1_node_disconnect_wakes_radio_and_node_ready_recovers_player(monkeypatch):
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        node = _FakeNode(status=wavelink.NodeStatus.CONNECTED)
        guild, vc_chan, old_player = _setup_voice(guild_id=42, node=node)
        music.bot.voice_clients = [old_player]
        music.bot.get_guild = lambda gid: guild if gid == 42 else None

        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        station = DEFAULT_RADIO_STATIONS[0]
        session = music._session(guild.id)
        radio = RadioState(station, ctx, idle_seconds=120.0)
        radio.started = True
        radio.card_shown = True
        radio.track = playable("initial-radio", "Initial Radio", stream=True)
        old_player._playing = True
        old_player._current = radio.track
        session.radio = radio

        recovered_track = playable("resumed-radio", "Resumed Radio", stream=True)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: None)

        async def fake_search(_query, **_kwargs):
            return [recovered_track]

        monkeypatch.setattr(wavelink.Playable, "search", fake_search)

        # Start the real radio waiter task so we verify it wakes on disconnect.
        radio_task = asyncio.create_task(
            music._run_radio(session, radio, already_playing=True, started_at=clock.now)
        )
        radio.task = radio_task
        await asyncio.sleep(0)
        assert not radio_task.done()

        # Simulate Lavalink node dropping its websocket.
        node.status = wavelink.NodeStatus.CONNECTING
        await music.on_wavelink_node_disconnected(wavelink.NodeDisconnectedEventPayload(node=node))

        assert radio.stream_ended.is_set()
        assert session.node_disconnected is True
        assert session.pending_node_recovery is not None
        assert session.pending_node_recovery.mode == "radio"
        await asyncio.wait_for(radio_task, timeout=1.0)
        assert radio_task.done()

        # Simulate Lavalink coming back with a fresh session (resumed=False).
        node.status = wavelink.NodeStatus.CONNECTED
        await music.on_wavelink_node_ready(
            wavelink.NodeReadyEventPayload(node=node, resumed=False, session_id="new-session")
        )

        # Old player was dropped, channel was reconnected with ScooperPlayer, and radio resumed.
        assert old_player.disconnected == 1
        assert len(vc_chan.connect_calls) == 1
        assert vc_chan.connect_calls[0]["cls"] is ScooperPlayer
        new_player = guild.voice_client
        assert new_player is not None and new_player is not old_player
        assert new_player.played == [recovered_track]
        assert session.radio is not None
        assert session.radio.station == station

        # Clean up background radio task.
        await music._stop_radio(guild, disconnect=False)

    asyncio.run(scenario())


def test_f1_node_closed_wakes_queue_waiter_and_node_ready_continues_queue():
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        node = _FakeNode(status=wavelink.NodeStatus.CONNECTED)
        guild, vc_chan, old_player = _setup_voice(guild_id=42, node=node)
        music.bot.voice_clients = [old_player]
        music.bot.get_guild = lambda gid: guild if gid == 42 else None

        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        t1 = playable("track-1", "Track One")
        t2 = playable("track-2", "Track Two")
        e1 = MusicEntry(t1, ctx)
        e2 = MusicEntry(t2, ctx)

        session = music._session(guild.id)
        session.current_entry = e1
        session.put(e2)
        old_player._playing = True
        old_player._current = t1

        ensured: list[int] = []

        def record_ensure(sess):
            ensured.append(sess.guild_id)

        music._ensure_player_task = record_ensure

        wait_task = asyncio.create_task(music._wait_for_track_end(session, e1, old_player))
        await asyncio.sleep(0)
        assert not wait_task.done()

        # Simulate Wavelink Node.close() dispatching on_wavelink_node_closed(node, disconnected).
        node.status = wavelink.NodeStatus.DISCONNECTED
        await music.on_wavelink_node_closed(node, [old_player])

        assert session.next_song.is_set()
        await asyncio.wait_for(wait_task, timeout=1.0)
        assert session.pending_node_recovery is not None
        assert session.pending_node_recovery.mode == "queue"

        # Simulate node ready (resumed=False) -> drops stale player, reconnects, continues queue.
        node.status = wavelink.NodeStatus.CONNECTED
        await music.on_wavelink_node_ready(
            wavelink.NodeReadyEventPayload(node=node, resumed=False, session_id="fresh")
        )

        assert old_player.disconnected == 1
        assert len(vc_chan.connect_calls) == 1
        assert guild.voice_client is not None and guild.voice_client is not old_player
        assert ensured == [guild.id]
        # Remaining track stays in queue ready to play.
        assert session.music_queue.qsize() == 1
        assert session.music_queue.get_nowait() is e2

    asyncio.run(scenario())


def test_f1_node_ready_resumed_true_does_not_drop_voice_and_exceptions_are_caught():
    async def scenario():
        music = _music()
        node = _FakeNode(status=wavelink.NodeStatus.CONNECTED)
        guild, vc_chan, player = _setup_voice(guild_id=42, node=node)
        music.bot.voice_clients = [player]

        # resumed=True must NOT drop or reconnect the voice client.
        await music.on_wavelink_node_ready(
            wavelink.NodeReadyEventPayload(node=node, resumed=True, session_id="same")
        )
        assert player.disconnected == 0
        assert vc_chan.connect_calls == []

        # Exceptions during channel.connect in recovery must be caught and logged, never raised.
        async def boom(_chan, **_kwargs):
            raise RuntimeError("discord voice down")

        vc_chan._connect_factory = boom
        await music.on_wavelink_node_ready(
            wavelink.NodeReadyEventPayload(node=node, resumed=False, session_id="new")
        )
        assert player.disconnected == 1

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# F2: Consecutive rapid failure tracking & cap for Repeat / Loop
# ---------------------------------------------------------------------------


def test_f2_repeat_stops_replaying_after_failure_cap_with_backoff_and_one_notice():
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        bad_track = playable("bad-repeat-1", "Broken Song", length=180_000)
        entry = MusicEntry(bad_track, ctx)
        session = music._session(guild.id)
        session.repeat_enabled = True
        session.put(entry)

        orig_play = player.play

        async def fail_on_play(track, **kwargs):
            await orig_play(track, **kwargs)

            async def emit_failure():
                await asyncio.sleep(0)
                player._current = None
                player._playing = False
                await music.on_wavelink_track_exception(
                    SimpleNamespace(player=player, track=track, exception={"message": "403"})
                )
                await music.on_wavelink_track_end(
                    SimpleNamespace(player=player, track=track, reason="loadFailed")
                )

            asyncio.create_task(emit_failure())

        player.play = fail_on_play

        await music._run_guild_player(session)

        assert len(player.played) == TRACK_CONSECUTIVE_FAILURE_CAP
        assert session.repeat_enabled is False
        assert session.repeated_entry is None
        # Backoff applied between attempt 1->2 and attempt 2->3.
        backoff_sleeps = [s for s in music._slept if s != TRACK_END_GRACE_SECONDS]
        assert backoff_sleeps == [
            TRACK_FAILURE_BACKOFF_SECONDS * 1,
            TRACK_FAILURE_BACKOFF_SECONDS * 2,
        ]
        notices = [
            m.embed
            for m in ctx.channel.sent
            if m.embed is not None and m.embed.title == "Stopped retrying track"
        ]
        assert len(notices) == 1
        assert "Broken Song" in notices[0].description

    asyncio.run(scenario())


def test_f2_loop_drops_failing_entry_after_cap_and_resets_counter_on_normal_play():
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        bad_track = playable("bad-loop-1", "Bad Loop Track", length=180_000)
        good_track = playable("good-loop-1", "Good Track", length=180_000)
        bad_entry = MusicEntry(bad_track, ctx)
        good_entry = MusicEntry(good_track, ctx)

        session = music._session(guild.id)
        session.loop_enabled = True
        session.put(bad_entry)
        session.put(good_entry)

        orig_play = player.play
        play_count = 0

        async def scripted_play(track, **kwargs):
            nonlocal play_count
            play_count += 1
            await orig_play(track, **kwargs)

            async def emit():
                await asyncio.sleep(0)
                player._current = None
                player._playing = False
                if track is bad_track:
                    # Rapid failure (< 5s).
                    clock.now += 0.5
                    await music.on_wavelink_track_end(
                        SimpleNamespace(player=player, track=track, reason="finished")
                    )
                else:
                    # Healthy normal play (> 5s) -> resets consecutive_failures to 0.
                    clock.now += 60.0
                    # After verifying counter reset on the first healthy play, disable loop
                    # on the second healthy play so the test terminates cleanly.
                    if play_count >= 2:
                        session.loop_enabled = False
                    await music.on_wavelink_track_end(
                        SimpleNamespace(player=player, track=track, reason="finished")
                    )

            asyncio.create_task(emit())

        player.play = scripted_play

        await music._run_guild_player(session)
        assert session.consecutive_failures == 0

        # Now test a solo broken entry with Loop on: dropped after cap with 1 notice.
        session2 = music._session(43)
        guild2, vc_chan2, player2 = _setup_voice(guild_id=43)
        ctx2 = _FakeCtx(guild2, voice_channel=vc_chan2)
        solo_bad = playable("solo-bad", "Solo Broken", length=180_000)
        session2.loop_enabled = True
        session2.put(MusicEntry(solo_bad, ctx2))

        orig_play2 = player2.play

        async def fail_solo(track, **kwargs):
            await orig_play2(track, **kwargs)

            async def emit():
                await asyncio.sleep(0)
                player2._current = None
                player2._playing = False
                await music.on_wavelink_track_end(
                    SimpleNamespace(player=player2, track=track, reason="loadFailed")
                )

            asyncio.create_task(emit())

        player2.play = fail_solo

        await music._run_guild_player(session2)

        assert len(player2.played) == TRACK_CONSECUTIVE_FAILURE_CAP
        assert session2.music_queue.empty()
        notices = [
            m.embed
            for m in ctx2.channel.sent
            if m.embed is not None and m.embed.title == "Stopped retrying track"
        ]
        assert len(notices) == 1
        assert "Solo Broken" in notices[0].description

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# F3: Mode transition lock, generation counter, and specific RadioState stop
# ---------------------------------------------------------------------------


def test_f3_concurrent_radio_and_play_cannot_both_run(monkeypatch):
    async def scenario():
        music = _music()
        guild, vc_chan, player = _setup_voice(guild_id=42)
        radio_ctx = _FakeCtx(guild, voice_channel=vc_chan)
        play_ctx = _FakeCtx(guild, voice_channel=vc_chan)

        radio_track = playable("radio-stream", "Radio Stream", stream=True)
        song_track = playable("queue-song", "Queue Song", stream=False)

        radio_resolve_gate = asyncio.Event()
        radio_resolving = asyncio.Event()

        async def slow_radio_resolve(_url: str):
            radio_resolving.set()
            await radio_resolve_gate.wait()
            return radio_track

        async def fast_track_resolve(_query: str, **_kwargs):
            return music_module.TrackResolve([song_track])

        started_queue_tasks: list[int] = []

        def fake_ensure(sess):
            started_queue_tasks.append(sess.guild_id)
            sess.running = True

        music._resolve_radio_track = slow_radio_resolve
        music._resolve_tracks = fast_track_resolve
        music._ensure_player_task = fake_ensure
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: None)

        # 1. /radio starts resolving; while it awaits, /play resolves and enqueues.
        radio_task = asyncio.create_task(
            music._start_radio(radio_ctx, DEFAULT_RADIO_STATIONS[0], entry_ctx=radio_ctx)
        )
        await radio_resolving.wait()

        await music._play(play_ctx, "queue song")
        radio_resolve_gate.set()
        radio_started = await radio_task

        session = music._session(guild.id)
        # Queue won the race; radio must NOT start or call player.play().
        assert radio_started is False
        assert session.radio is None
        assert player.played == []
        assert session.music_queue.qsize() == 1
        assert started_queue_tasks == [guild.id]

        # 2. Reverse race: /play is resolving while /radio starts first.
        guild2, vc_chan2, player2 = _setup_voice(guild_id=43)
        radio_ctx2 = _FakeCtx(guild2, voice_channel=vc_chan2)
        play_ctx2 = _FakeCtx(guild2, voice_channel=vc_chan2)

        play_resolve_gate = asyncio.Event()
        play_resolving = asyncio.Event()

        async def slow_play_resolve(_query: str, **_kwargs):
            play_resolving.set()
            await play_resolve_gate.wait()
            return music_module.TrackResolve([song_track])

        async def fast_radio_resolve(_url: str):
            return radio_track

        music._resolve_tracks = slow_play_resolve
        music._resolve_radio_track = fast_radio_resolve

        play_task = asyncio.create_task(music._play(play_ctx2, "slow song"))
        await play_resolving.wait()

        radio_started2 = await music._start_radio(
            radio_ctx2, DEFAULT_RADIO_STATIONS[0], entry_ctx=radio_ctx2
        )
        play_resolve_gate.set()
        await play_task

        session2 = music._session(guild2.id)
        assert radio_started2 is True
        assert session2.radio is not None
        assert player2.played == [radio_track]
        # /play saw radio became active and aborted without enqueuing!
        assert session2.music_queue.empty()
        assert started_queue_tasks == [guild.id]

        await music._stop_radio(guild2, disconnect=False)

    asyncio.run(scenario())


def test_f3_stop_during_radio_start_prevents_playback(monkeypatch):
    async def scenario():
        music = _music()
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        radio_track = playable("radio-abort", "Radio Abort", stream=True)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: None)

        # Case A: !stop happens during _resolve_radio_track.
        resolve_started = asyncio.Event()
        resolve_release = asyncio.Event()

        async def gated_resolve(_url: str):
            resolve_started.set()
            await resolve_release.wait()
            return radio_track

        music._resolve_radio_track = gated_resolve

        start_task = asyncio.create_task(
            music._start_radio(ctx, DEFAULT_RADIO_STATIONS[0], entry_ctx=ctx)
        )
        await resolve_started.wait()
        await music._stop_session(guild)
        resolve_release.set()

        started = await start_task
        session = music._session(guild.id)
        assert started is False
        assert player.played == []
        assert session.radio is None

        # Case B: !stop happens during present_now_playing (after play(), before radio.task).
        guild2, vc_chan2, player2 = _setup_voice(guild_id=43)
        ctx2 = _FakeCtx(guild2, voice_channel=vc_chan2)
        card_started = asyncio.Event()
        card_release = asyncio.Event()

        async def instant_resolve(_url: str):
            return radio_track

        orig_present = music.present_now_playing

        async def gated_present(entry, **kwargs):
            card_started.set()
            await card_release.wait()
            return await orig_present(entry, **kwargs)

        music._resolve_radio_track = instant_resolve
        music.present_now_playing = gated_present

        start_task2 = asyncio.create_task(
            music._start_radio(ctx2, DEFAULT_RADIO_STATIONS[0], entry_ctx=ctx2)
        )
        await card_started.wait()
        await music._stop_session(guild2)
        card_release.set()

        started2 = await start_task2
        session2 = music._session(guild2.id)
        assert started2 is False
        assert session2.radio is None
        assert player2.disconnected == 1

    asyncio.run(scenario())


def test_f3_idle_stop_does_not_kill_newer_station():
    async def scenario():
        music = _music()
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        session = music._session(guild.id)
        old_radio = RadioState(DEFAULT_RADIO_STATIONS[0], ctx, idle_seconds=120.0)
        old_radio.started = True
        session.radio = old_radio

        new_radio = RadioState(DEFAULT_RADIO_STATIONS[1], ctx, idle_seconds=120.0)
        new_radio.started = True

        notify_started = asyncio.Event()
        notify_release = asyncio.Event()
        orig_notify = music._notify_radio_idle

        async def slow_notify(radio):
            notify_started.set()
            await notify_release.wait()
            await orig_notify(radio)

        music._notify_radio_idle = slow_notify

        idle_task = asyncio.create_task(music._stop_radio_idle(guild, old_radio))
        await notify_started.wait()

        # A newer station starts while the old idle notice is in flight.
        session.radio = new_radio
        notify_release.set()
        await idle_task

        # The newer station must stay active and connected!
        assert session.radio is new_radio
        assert new_radio.stopping is False
        assert player.disconnected == 0
        assert player.stopped == 0

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# F4: cog_unload order
# ---------------------------------------------------------------------------


def test_f4_cog_unload_order_invalidates_views_disconnects_voice_closes_pool_then_lavalink(monkeypatch):
    async def scenario():
        order: list[str] = []
        music = _music()

        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        entry = MusicEntry(playable("unload-track", "Unload Song"), ctx)

        # Register an active NowPlayingView & message.
        msg = await ctx.channel.send(content="card")
        view = NowPlayingView(music, entry, msg, session=music._session(guild.id))
        orig_view_stop = view.stop

        def tracked_view_stop():
            order.append("view_stop")
            orig_view_stop()

        view.stop = tracked_view_stop

        orig_msg_edit = msg.edit

        async def tracked_msg_edit(**kwargs):
            order.append("np_invalidate_edit")
            return await orig_msg_edit(**kwargs)

        msg.edit = tracked_msg_edit
        music._remember_np(guild.id, msg, entry, view)

        # Track voice status clear & uninstall.
        class _FakeVoiceStatus:
            async def clear(self, channel):
                order.append("clear_voice_status")

            def uninstall(self):
                order.append("voice_status_uninstall")

        music.voice_status = _FakeVoiceStatus()

        # Track voice client disconnect.
        orig_disconnect = player.disconnect

        async def tracked_disconnect(**kwargs):
            order.append("voice_disconnect")
            await orig_disconnect(**kwargs)

        player.disconnect = tracked_disconnect
        music.bot.voice_clients = [player]

        # Track Wavelink Pool node close/eject.
        fake_node = _FakeNode()

        async def tracked_node_close(eject: bool = False):
            order.append(f"node_close(eject={eject})")

        fake_node.close = tracked_node_close

        async def tracked_pool_close():
            order.append("pool_close")

        monkeypatch.setattr(wavelink.Pool, "_Pool__nodes", {"main": fake_node}, raising=False)
        monkeypatch.setattr(wavelink.Pool, "close", tracked_pool_close)

        # Track Lavalink server shutdown.
        class _FakeServer:
            async def stop(self):
                order.append("lavalink_stop")

        music.bot.lavalink_server = _FakeServer()

        await music.cog_unload()

        # All NowPlayingViews stopped & forgotten.
        assert music.current_np_view == {}
        assert music.current_np_message == {}
        assert music.current_np_entry == {}

        # Verify strict ordering:
        # 1. NP view stop/invalidation BEFORE voice disconnect
        # 2. Voice status clear & voice disconnect BEFORE pool close/eject
        # 3. Pool close/eject BEFORE Lavalink server stop
        assert "view_stop" in order
        assert "clear_voice_status" in order
        assert "voice_disconnect" in order
        assert "node_close(eject=True)" in order
        assert "pool_close" in order
        assert "lavalink_stop" in order

        assert order.index("view_stop") < order.index("voice_disconnect")
        assert order.index("clear_voice_status") < order.index("voice_disconnect")
        assert order.index("voice_disconnect") < order.index("node_close(eject=True)")
        assert order.index("node_close(eject=True)") < order.index("lavalink_stop")
        assert order.index("pool_close") < order.index("lavalink_stop")

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# F5: Paused time must not count toward track timeout
# ---------------------------------------------------------------------------


def test_f5_paused_time_does_not_count_toward_track_timeout():
    # Direct unit test of track_should_give_up.
    assert (
        track_should_give_up(
            length_ms=180_000,
            elapsed_seconds=500.0,
            playing=False,
            paused=True,
            voice_dead=False,
        )
        is False
    )
    # Dead voice link must still give up even while paused.
    assert (
        track_should_give_up(
            length_ms=180_000,
            elapsed_seconds=1.0,
            playing=False,
            paused=True,
            voice_dead=True,
        )
        is True
    )

    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        # 30-second track -> timeout = 30 + 20 = 50s of ACTIVE playback.
        track = playable("pause-test", "Pause Test", length=30_000)
        entry = MusicEntry(track, ctx)
        session = music._session(guild.id)

        player._playing = False
        player._paused = True

        # Stay paused for 200 seconds (10 ticks of 20s) — far past the 50s timeout —
        # then resume and check that it does NOT time out immediately on resume!
        ticks = 0

        async def scripted_sleep(seconds: float):
            nonlocal ticks
            ticks += 1
            clock.now += seconds
            if ticks == 10:
                # 200s paused elapsed -> resume playback!
                player._paused = False
                player._playing = True
            elif ticks == 12:
                # After 40s of active play (< 50s timeout), song finishes normally!
                session.next_song.set()
            await asyncio.sleep(0)

        music._sleep = scripted_sleep

        await music._wait_for_track_end(session, entry, player)

        # Player was NOT force-stopped during pause or on resume.
        assert player.stopped == 0
        # Total wall-clock elapsed was 240s, but active play elapsed was only ~40s (< 50s timeout).
        assert clock.now - 1000.0 == 240.0
        assert session.last_play_elapsed < 50.0

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# F7: Single advance per started track & explicit stop on TrackStuck
# ---------------------------------------------------------------------------


def test_f7_track_exception_plus_load_failed_does_not_skip_next_track():
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        t1 = playable("track-err-1", "Track 1 (Broken)", length=180_000)
        t2 = playable("track-ok-2", "Track 2 (Healthy)", length=180_000)
        session = music._session(guild.id)
        session.put(MusicEntry(t1, ctx))
        session.put(MusicEntry(t2, ctx))

        t2_started = asyncio.Event()
        t2_allow_finish = asyncio.Event()
        orig_play = player.play

        async def hooked_play(track, **kwargs):
            await orig_play(track, **kwargs)
            if track is t1:
                async def fail_t1():
                    await asyncio.sleep(0)
                    player._current = None
                    player._playing = False
                    # Emit TrackException first -> advances to Track 2.
                    await music.on_wavelink_track_exception(
                        SimpleNamespace(player=player, track=t1, exception={"message": "boom"})
                    )
                    # Wait until Track 2 has ACTUALLY started, then deliver Track 1's
                    # delayed TrackEnd(loadFailed)!
                    await t2_started.wait()
                    await music.on_wavelink_track_end(
                        SimpleNamespace(player=player, track=t1, reason="loadFailed")
                    )
                    # Give event loop a turn to verify Track 2 was NOT skipped.
                    await asyncio.sleep(0)
                    assert session.current_entry is not None
                    assert session.current_entry.track is t2
                    assert not session.next_song.is_set()
                    t2_allow_finish.set()

                asyncio.create_task(fail_t1())
            elif track is t2:
                t2_started.set()

                async def finish_t2():
                    await t2_allow_finish.wait()
                    clock.now += 60.0
                    player._current = None
                    player._playing = False
                    await music.on_wavelink_track_end(
                        SimpleNamespace(player=player, track=t2, reason="finished")
                    )

                asyncio.create_task(finish_t2())

        player.play = hooked_play

        await asyncio.wait_for(music._run_guild_player(session), timeout=2.0)

        assert player.played == [t1, t2]

    asyncio.run(scenario())


def test_f7_late_end_event_for_old_track_is_ignored():
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        t1 = playable("old-track-1", "Old Track")
        t2 = playable("new-track-2", "New Track")
        session = music._session(guild.id)

        # Simulate t1 having been retired and t2 currently active with token 2.
        session.retired_tracks.append(t1)
        session.current_entry = MusicEntry(t2, ctx)
        session.playback_token = 2
        session.active_playback_token = 2
        session.signaled_playback_token = 0
        session.next_song.clear()

        # Late TrackEnd for t1 must be ignored.
        await music.on_wavelink_track_end(
            SimpleNamespace(player=player, track=t1, reason="finished")
        )
        assert not session.next_song.is_set()
        assert session.signaled_playback_token == 0

        # Real TrackEnd for t2 advances ONCE; duplicate TrackEnd for t2 does not signal twice.
        await music.on_wavelink_track_end(
            SimpleNamespace(player=player, track=t2, reason="finished")
        )
        assert session.next_song.is_set()
        assert session.signaled_playback_token == 2

        session.next_song.clear()
        await music.on_wavelink_track_end(
            SimpleNamespace(player=player, track=t2, reason="finished")
        )
        assert not session.next_song.is_set()

    asyncio.run(scenario())


def test_f7_track_stuck_explicitly_stops_player_before_advancing():
    async def scenario():
        music = _music()
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        t1 = playable("stuck-track-1", "Stuck Song")
        session = music._session(guild.id)
        session.current_entry = MusicEntry(t1, ctx)
        session.playback_token = 1
        session.active_playback_token = 1
        session.signaled_playback_token = 0
        player._playing = True
        player._current = t1

        events_order: list[str] = []
        orig_stop = player.stop
        orig_signal = music._signal_guild

        async def tracked_stop(**kwargs):
            events_order.append("player_stop")
            await orig_stop(**kwargs)

        def tracked_signal(gid, **kwargs):
            events_order.append("signal_guild")
            return orig_signal(gid, **kwargs)

        player.stop = tracked_stop
        music._signal_guild = tracked_signal

        await music.on_wavelink_track_stuck(
            SimpleNamespace(player=player, track=t1, threshold=10_000)
        )

        assert player.stopped == 1
        assert player.playing is False
        assert session.next_song.is_set()
        assert events_order == ["player_stop", "signal_guild"]

        # Subsequent TrackEnd(reason="stopped") caused by player.stop() is suppressed
        # even after Track 2 starts.
        t2 = playable("after-stuck-2", "Next Song")
        session.retired_tracks.append(t1)
        session.current_entry = MusicEntry(t2, ctx)
        session.playback_token = 2
        session.active_playback_token = 2
        session.signaled_playback_token = 0
        session.next_song.clear()

        await music.on_wavelink_track_end(
            SimpleNamespace(player=player, track=t1, reason="stopped")
        )
        assert not session.next_song.is_set()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Regression fixes: B1, B2, S1-S7, Minor 1, Minor 5
# ---------------------------------------------------------------------------


def _spotify_playable(identifier: str, title: str, *, length: int = 180_000) -> wavelink.Playable:
    return wavelink.Playable(
        data={
            "encoded": f"sp-enc-{identifier}",
            "info": {
                "identifier": identifier,
                "isSeekable": True,
                "author": "Spotify Artist",
                "length": length,
                "isStream": False,
                "position": 0,
                "title": title,
                "uri": f"https://open.spotify.com/track/{identifier}",
                "sourceName": "spotify",
            },
            "pluginInfo": {},
        }
    )


def _fake_deferred_interaction(guild: _FakeGuild, voice_channel: _FakeVoiceChannel | None = None):
    state = {"deferred": False, "deleted": 0, "delete_error": False}

    class _Resp:
        def is_done(self) -> bool:
            return state["deferred"]

        async def defer(self, **_kwargs):
            state["deferred"] = True

    async def delete_original_response():
        state["deleted"] += 1
        if state["delete_error"]:
            raise discord.HTTPException(SimpleNamespace(status=404, reason="Not Found"), "gone")

    return (
        SimpleNamespace(
            guild=guild,
            guild_id=guild.id,
            user=SimpleNamespace(
                id=7,
                display_name="Nick",
                name="Nick",
                voice=SimpleNamespace(channel=voice_channel) if voice_channel is not None else None,
                roles=[],
            ),
            response=_Resp(),
            delete_original_response=delete_original_response,
        ),
        state,
    )


def test_b1_node_ready_resumed_true_restarts_queue_and_does_not_strand_tracks():
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        node = _FakeNode(status=wavelink.NodeStatus.CONNECTED)
        guild, vc_chan, player = _setup_voice(guild_id=42, node=node)
        music.bot.voice_clients = [player]
        music.bot.get_guild = lambda gid: guild if gid == 42 else None

        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        t1 = playable("b1-q-1", "Track One")
        t2 = playable("b1-q-2", "Track Two")
        e1 = MusicEntry(t1, ctx)
        e2 = MusicEntry(t2, ctx)

        session = music._session(guild.id)
        session.put(e1)
        session.put(e2)

        t1_playing = asyncio.Event()
        t2_playing = asyncio.Event()
        orig_play = player.play

        async def hooked_play(track, **kwargs):
            await orig_play(track, **kwargs)
            await music.on_wavelink_track_start(wavelink.TrackStartEventPayload(player=player, track=track))
            if track is t1:
                t1_playing.set()
            elif track is t2:
                t2_playing.set()

        player.play = hooked_play

        async with session.lock:
            music._ensure_player_task(session)
        await asyncio.wait_for(t1_playing.wait(), timeout=1.0)
        first_task = session.task
        assert first_task is not None

        # Transient WS drop while Track 1 is still playing on Lavalink.
        node.status = wavelink.NodeStatus.CONNECTING
        await music.on_wavelink_node_disconnected(wavelink.NodeDisconnectedEventPayload(node=node))
        await asyncio.wait_for(first_task, timeout=1.0)
        assert session.pending_node_recovery is not None
        assert session.pending_node_recovery.mode == "queue"

        # Node resumes the existing session (resumed=True): voice is NOT dropped,
        # queue task re-attaches to Track 1 and later advances to Track 2.
        node.status = wavelink.NodeStatus.CONNECTED
        await music.on_wavelink_node_ready(
            wavelink.NodeReadyEventPayload(node=node, resumed=True, session_id="same")
        )
        assert player.disconnected == 0
        assert vc_chan.connect_calls == []
        assert session.node_disconnected is False
        assert session.task is not None and not session.task.done()

        # Let re-attached task enter _wait_for_track_end, then finish Track 1.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        player._playing = False
        player._current = None
        await music.on_wavelink_track_end(
            wavelink.TrackEndEventPayload(player=player, track=t1, reason="finished")
        )
        await asyncio.wait_for(t2_playing.wait(), timeout=1.0)
        assert player.played == [t1, t2]

        # Finish Track 2 cleanly.
        await asyncio.sleep(0)
        player._playing = False
        player._current = None
        await music.on_wavelink_track_end(
            wavelink.TrackEndEventPayload(player=player, track=t2, reason="finished")
        )
        await asyncio.wait_for(session.task, timeout=1.0)

        # Case B: Track finished while WS was down (player not playing on resume),
        # queued Track 3 must still start instead of stranding!
        t3 = playable("b1-q-3", "Track Three")
        e3 = MusicEntry(t3, ctx)
        t3_playing = asyncio.Event()

        async def play_t3(track, **kwargs):
            await orig_play(track, **kwargs)
            if track is t3:
                t3_playing.set()

        player.play = play_t3
        session.put(e3)
        session.current_entry = e1
        node.status = wavelink.NodeStatus.CONNECTING
        await music.on_wavelink_node_disconnected(wavelink.NodeDisconnectedEventPayload(node=node))
        player._playing = False
        player._current = None

        node.status = wavelink.NodeStatus.CONNECTED
        await music.on_wavelink_node_ready(
            wavelink.NodeReadyEventPayload(node=node, resumed=True, session_id="same")
        )
        await asyncio.wait_for(t3_playing.wait(), timeout=1.0)
        assert player.disconnected == 0
        player._playing = False
        player._current = None
        await music.on_wavelink_track_end(
            wavelink.TrackEndEventPayload(player=player, track=t3, reason="finished")
        )
        await asyncio.wait_for(session.task, timeout=1.0)

    asyncio.run(scenario())


def test_b1_node_ready_resumed_true_reattaches_radio_or_falls_through(monkeypatch):
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        node = _FakeNode(status=wavelink.NodeStatus.CONNECTED)
        guild, vc_chan, player = _setup_voice(guild_id=42, node=node)
        music.bot.voice_clients = [player]
        music.bot.get_guild = lambda gid: guild if gid == 42 else None
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: None)

        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        station = DEFAULT_RADIO_STATIONS[0]
        radio_track = playable("b1-radio-1", "Radio Stream", stream=True)
        recovered_track = playable("b1-radio-2", "Recovered Stream", stream=True)

        async def fake_search(_query, **_kwargs):
            return [recovered_track]

        monkeypatch.setattr(wavelink.Playable, "search", fake_search)

        session = music._session(guild.id)
        radio = RadioState(station, ctx, idle_seconds=120.0)
        radio.started = True
        radio.card_shown = True
        radio.track = radio_track
        player._playing = True
        player._current = radio_track
        session.radio = radio
        radio.task = asyncio.create_task(
            music._run_radio(session, radio, already_playing=True, started_at=clock.now)
        )
        await asyncio.sleep(0)

        # Case A: Transient WS drop while radio keeps playing on Lavalink.
        node.status = wavelink.NodeStatus.CONNECTING
        await music.on_wavelink_node_disconnected(wavelink.NodeDisconnectedEventPayload(node=node))
        await asyncio.wait_for(radio.task, timeout=1.0)
        assert session.radio is None

        sent_before = len(ctx.channel.sent)
        node.status = wavelink.NodeStatus.CONNECTED
        await music.on_wavelink_node_ready(
            wavelink.NodeReadyEventPayload(node=node, resumed=True, session_id="same")
        )

        # Re-attached without dropping voice and without posting a duplicate NP card.
        assert player.disconnected == 0
        assert vc_chan.connect_calls == []
        assert music._radio_active(guild.id) is True
        assert session.radio is not None
        assert session.radio.station == station
        assert session.radio.task is not None and not session.radio.task.done()
        assert len(ctx.channel.sent) == sent_before

        # Case B: Transient WS drop where radio stopped on Lavalink during the drop ->
        # resumed=True falls through to _recover_guild_player and restarts radio.
        node.status = wavelink.NodeStatus.CONNECTING
        await music.on_wavelink_node_disconnected(wavelink.NodeDisconnectedEventPayload(node=node))
        await asyncio.wait_for(session.radio.task, timeout=1.0) if session.radio and session.radio.task else None
        player._playing = False
        player._current = None

        node.status = wavelink.NodeStatus.CONNECTED
        await music.on_wavelink_node_ready(
            wavelink.NodeReadyEventPayload(node=node, resumed=True, session_id="same")
        )
        assert player.disconnected == 1
        assert len(vc_chan.connect_calls) == 1
        new_player = guild.voice_client
        assert new_player is not None and new_player is not player
        assert new_player.played == [recovered_track]
        assert music._radio_active(guild.id) is True

        await music._stop_radio(guild, disconnect=False)

    asyncio.run(scenario())


def test_b2_track_stuck_end_during_stop_does_not_double_advance():
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        t1 = playable("b2-stuck-1", "Stuck Track")
        t2 = playable("b2-stuck-2", "Next Track")
        session = music._session(guild.id)
        session.put(MusicEntry(t1, ctx))
        session.put(MusicEntry(t2, ctx))

        t1_started = asyncio.Event()
        t2_started = asyncio.Event()
        orig_play = player.play
        orig_stop = player.stop

        async def hooked_play(track, **kwargs):
            await orig_play(track, **kwargs)
            await music.on_wavelink_track_start(wavelink.TrackStartEventPayload(player=player, track=track))
            if track is t1:
                t1_started.set()
            elif track is t2:
                t2_started.set()

        async def stop_that_delivers_end_before_returning(**kwargs):
            # Lavalink delivers TrackEnd(stopped) over WS BEFORE await player.stop() returns.
            await orig_stop(**kwargs)
            await music.on_wavelink_track_end(
                wavelink.TrackEndEventPayload(player=player, track=t1, reason="stopped")
            )
            await asyncio.sleep(0)

        player.play = hooked_play
        player.stop = stop_that_delivers_end_before_returning

        runner = asyncio.create_task(music._run_guild_player(session))
        await asyncio.wait_for(t1_started.wait(), timeout=1.0)
        await asyncio.sleep(0)

        await music.on_wavelink_track_stuck(
            wavelink.TrackStuckEventPayload(player=player, track=t1, threshold=10_000)
        )
        await asyncio.wait_for(t2_started.wait(), timeout=1.0)
        await asyncio.sleep(0)

        # Track 2 must STILL be active (not double-advanced!).
        assert session.current_entry is not None
        assert session.current_entry.track is t2
        assert not session.next_song.is_set()

        # Finish Track 2 cleanly.
        clock.now += 60.0
        player._playing = False
        player._current = None
        await music.on_wavelink_track_end(
            wavelink.TrackEndEventPayload(player=player, track=t2, reason="finished")
        )
        await asyncio.wait_for(runner, timeout=1.0)
        assert player.played == [t1, t2]

    asyncio.run(scenario())


def test_b2_spotify_skip_mirrored_youtube_and_overwritten_original_no_double_advance():
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        t1_sp = _spotify_playable("sp-1", "Spotify Track 1")
        t1_yt = playable("yt-mirror-1", "Spotify Track 1 (YT mirror)")
        t2_sp = _spotify_playable("sp-2", "Spotify Track 2")
        t2_yt = playable("yt-mirror-2", "Spotify Track 2 (YT mirror)")
        t3_sp = _spotify_playable("sp-3", "Spotify Track 3")

        session = music._session(guild.id)
        session.put(MusicEntry(t1_sp, ctx))
        session.put(MusicEntry(t2_sp, ctx))
        session.put(MusicEntry(t3_sp, ctx))

        t1_started = asyncio.Event()
        t2_started = asyncio.Event()
        t3_started = asyncio.Event()
        orig_play = player.play
        orig_skip = player.skip

        async def hooked_play(track, **kwargs):
            await orig_play(track, **kwargs)
            if track is t1_sp:
                await music.on_wavelink_track_start(
                    wavelink.TrackStartEventPayload(player=player, track=t1_yt)
                )
                t1_started.set()
            elif track is t2_sp:
                # NOTE: player.play(t2_sp) already overwrote player._previous = t2_sp
                # (exact Wavelink 3.5.2 behavior).
                t2_started.set()
            elif track is t3_sp:
                t3_started.set()

        # Case A: TrackEnd(stopped, track=t1_yt) arrives DURING await player.skip()
        async def skip_delivering_mirrored_end(**kwargs):
            await orig_skip(**kwargs)
            await music.on_wavelink_track_end(
                wavelink.TrackEndEventPayload(player=player, track=t1_yt, reason="stopped")
            )
            await asyncio.sleep(0)

        player.play = hooked_play
        player.skip = skip_delivering_mirrored_end

        runner = asyncio.create_task(music._run_guild_player(session))
        await asyncio.wait_for(t1_started.wait(), timeout=1.0)
        await asyncio.sleep(0)

        await music._skip_playing(guild)
        await asyncio.wait_for(t2_started.wait(), timeout=1.0)
        await asyncio.sleep(0)

        # Track 2 is now playing and player._previous is t2_sp!
        assert session.current_entry is not None
        assert session.current_entry.track is t2_sp
        assert player._previous is t2_sp
        assert not session.next_song.is_set()

        # Case B: Late TrackEnd(stopped) for t1_yt arrives AFTER player.play(t2_sp)
        # overwrote player._previous -> payload.original IS t2_sp!
        # Even before TrackStart for t2_yt has fired, retired_tracks catches t1_yt.
        late_payload = wavelink.TrackEndEventPayload(player=player, track=t1_yt, reason="stopped")
        assert late_payload.original is t2_sp
        await music.on_wavelink_track_end(late_payload)
        await asyncio.sleep(0)
        assert session.current_entry.track is t2_sp
        assert not session.next_song.is_set()

        # Also verify after TrackStart for t2_yt sets active_lavalink_track = t2_yt,
        # an unknown old mirrored track with payload.original == t2_sp is still rejected.
        await music.on_wavelink_track_start(
            wavelink.TrackStartEventPayload(player=player, track=t2_yt)
        )
        other_old_yt = playable("yt-unknown-old", "Other Old Mirror")
        late_payload_2 = wavelink.TrackEndEventPayload(
            player=player, track=other_old_yt, reason="stopped"
        )
        assert late_payload_2.original is t2_sp
        await music.on_wavelink_track_end(late_payload_2)
        await asyncio.sleep(0)
        assert session.current_entry.track is t2_sp
        assert not session.next_song.is_set()

        # Real TrackEnd for t2_yt advances to Track 3 cleanly.
        clock.now += 60.0
        player._playing = False
        player._current = None
        await music.on_wavelink_track_end(
            wavelink.TrackEndEventPayload(player=player, track=t2_yt, reason="finished")
        )
        await asyncio.wait_for(t3_started.wait(), timeout=1.0)
        await asyncio.sleep(0)
        clock.now += 60.0
        player._playing = False
        player._current = None
        await music.on_wavelink_track_end(
            wavelink.TrackEndEventPayload(player=player, track=t3_sp, reason="finished")
        )
        await asyncio.wait_for(runner, timeout=1.0)
        assert player.played == [t1_sp, t2_sp, t3_sp]

    asyncio.run(scenario())


def test_s1_fast_disconnect_to_ready_keeps_node_disconnected_until_recovered():
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        node = _FakeNode(status=wavelink.NodeStatus.CONNECTED)
        guild, vc_chan, old_player = _setup_voice(guild_id=42, node=node)
        music.bot.voice_clients = [old_player]
        music.bot.get_guild = lambda gid: guild if gid == 42 else None

        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        t1 = playable("s1-1", "Track 1")
        t2 = playable("s1-2", "Track 2")
        session = music._session(guild.id)
        session.put(MusicEntry(t1, ctx))
        session.put(MusicEntry(t2, ctx))

        t1_playing = asyncio.Event()
        orig_play = old_player.play

        async def hooked_play(track, **kwargs):
            await orig_play(track, **kwargs)
            if track is t1:
                t1_playing.set()

        old_player.play = hooked_play

        async with session.lock:
            music._ensure_player_task(session)
        await asyncio.wait_for(t1_playing.wait(), timeout=1.0)
        old_task = session.task
        assert old_task is not None

        observed_disconnected: list[tuple[str, bool]] = []
        orig_drop = music._drop_voice_client

        async def spy_drop(g):
            observed_disconnected.append(("drop_voice", session.node_disconnected))
            await asyncio.sleep(0)
            await orig_drop(g)

        async def spy_connect(chan, **kwargs):
            observed_disconnected.append(("connect", session.node_disconnected))
            assert old_task.done()
            await asyncio.sleep(0)
            new_player = _FakePlayer(chan.guild, chan, node=node)
            chan.guild.voice_client = new_player
            chan.guild.me.voice = SimpleNamespace(channel=chan)
            return new_player

        ensured_state: list[bool] = []
        orig_ensure = music._ensure_player_task

        def spy_ensure(sess):
            ensured_state.append(sess.node_disconnected)
            return orig_ensure(sess)

        music._drop_voice_client = spy_drop
        vc_chan._connect_factory = spy_connect
        music._ensure_player_task = spy_ensure

        # Fast disconnect -> ready WITHOUT yielding so old_task hasn't exited yet!
        node.status = wavelink.NodeStatus.CONNECTING
        await music.on_wavelink_node_disconnected(wavelink.NodeDisconnectedEventPayload(node=node))
        assert not old_task.done()

        node.status = wavelink.NodeStatus.CONNECTED
        await music.on_wavelink_node_ready(
            wavelink.NodeReadyEventPayload(node=node, resumed=False, session_id="fresh")
        )

        # node_disconnected remained True through drop_voice and connect,
        # and was cleared right before starting the new player task.
        assert observed_disconnected == [("drop_voice", True), ("connect", True)]
        assert ensured_state == [False]
        assert session.node_disconnected is False
        assert old_task.done()
        # Old task did NOT advance to Track 2 on the dying player!
        assert old_player.played == [t1]

        # Stop the newly started player cleanly.
        await music._stop_session(guild)
        if session.task is not None:
            await asyncio.wait_for(session.task, timeout=1.0)

    asyncio.run(scenario())


def test_s2_node_drop_during_present_now_playing_no_error_and_keeps_repeat():
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        node = _FakeNode(status=wavelink.NodeStatus.CONNECTED)
        guild, vc_chan, player = _setup_voice(guild_id=42, node=node)
        music.bot.voice_clients = [player]
        music.bot.get_guild = lambda gid: guild if gid == 42 else None

        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        t1 = playable("s2-1", "Repeat Song")
        entry = MusicEntry(t1, ctx)
        session = music._session(guild.id)
        session.repeat_enabled = True
        session.repeated_entry = entry
        session.put(entry)

        orig_present = music.present_now_playing

        async def present_with_node_drop(ent, **kwargs):
            msg = await orig_present(ent, **kwargs)
            node.status = wavelink.NodeStatus.CONNECTING
            await music.on_wavelink_node_disconnected(wavelink.NodeDisconnectedEventPayload(node=node))
            return msg

        music.present_now_playing = present_with_node_drop

        await asyncio.wait_for(music._run_guild_player(session), timeout=1.0)

        assert player.played == []
        assert session.repeated_entry is entry
        errors = [
            m.embed
            for m in ctx.channel.sent
            if m.embed is not None and m.embed.title == "Error While Playing:"
        ]
        assert errors == []

        # Also verify if player.play raises after a node drop during play():
        guild2, vc_chan2, player2 = _setup_voice(guild_id=43, node=node)
        node.status = wavelink.NodeStatus.CONNECTED
        ctx2 = _FakeCtx(guild2, voice_channel=vc_chan2)
        entry2 = MusicEntry(playable("s2-2", "Repeat Song 2"), ctx2)
        session2 = music._session(guild2.id)
        session2.repeat_enabled = True
        session2.repeated_entry = entry2
        session2.put(entry2)
        music.present_now_playing = orig_present

        async def play_drop_and_raise(track, **_kwargs):
            session2.node_disconnected = True
            raise RuntimeError("ws closed mid-play")

        player2.play = play_drop_and_raise
        await asyncio.wait_for(music._run_guild_player(session2), timeout=1.0)

        assert session2.repeated_entry is entry2
        errors2 = [
            m.embed
            for m in ctx2.channel.sent
            if m.embed is not None and m.embed.title == "Error While Playing:"
        ]
        assert errors2 == []

    asyncio.run(scenario())


def test_s3_normal_finished_after_pause_resume_and_short_tracks_not_failures():
    # Direct checks on is_rapid_track_failure:
    # 6s-7.5s tracks within TRACK_RAPID_FAILURE_SECONDS + 3s buffer are never rapid failures.
    assert (
        music_module.is_rapid_track_failure(
            end_reason="finished", played_for=4.2, length_ms=6_000, user_skipped=False
        )
        is False
    )
    assert (
        music_module.is_rapid_track_failure(
            end_reason="finished", played_for=4.9, length_ms=8_000, user_skipped=False
        )
        is False
    )
    # Normal finished on a 12s track is not treated as rapid failure.
    assert (
        music_module.is_rapid_track_failure(
            end_reason="finished", played_for=4.5, length_ms=12_000, user_skipped=False
        )
        is False
    )
    # Normal finished on a 180s track after 0.5s IS still caught as a rapid failure.
    assert (
        music_module.is_rapid_track_failure(
            end_reason="finished", played_for=0.5, length_ms=180_000, user_skipped=False
        )
        is True
    )

    async def scenario():
        # Case A: Paused at t=0 for >=20s, resumed, and finishes normally within that tick.
        clock = _Clock(1000.0)
        music = _music(clock)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        track = playable("s3-pause", "Paused Track", length=20_000)
        entry = MusicEntry(track, ctx)
        session = music._session(guild.id)
        session.repeat_enabled = True
        session.put(entry)

        orig_play = player.play
        plays = 0

        async def play_then_pause_and_resume(t, **kwargs):
            nonlocal plays
            plays += 1
            await orig_play(t, **kwargs)
            player._paused = True
            player._playing = False

        player.play = play_then_pause_and_resume

        tick = 0

        async def scripted_sleep(seconds: float):
            nonlocal tick
            tick += 1
            if tick == 1:
                # 20s paused tick
                clock.now += seconds
            elif tick == 2:
                # Resumed mid-tick and finishes 12s later -> woke=True while not paused.
                player._paused = False
                player._playing = True
                clock.now += 12.0
                player._playing = False
                player._current = None
                session.repeat_enabled = False
                await music.on_wavelink_track_end(
                    wavelink.TrackEndEventPayload(player=player, track=track, reason="finished")
                )
            await asyncio.sleep(0)

        music._sleep = scripted_sleep

        await asyncio.wait_for(music._run_guild_player(session), timeout=1.0)
        assert session.consecutive_failures == 0
        assert session.last_play_elapsed >= 12.0

        # Case B: 6-second short track with 1.5s startup await overhead (played_for=4.5s)
        # played 4 times on Repeat must NOT disable Repeat.
        clock2 = _Clock(2000.0)
        music2 = _music(clock2)
        guild2, vc_chan2, player2 = _setup_voice(guild_id=43)
        ctx2 = _FakeCtx(guild2, voice_channel=vc_chan2)

        short_track = playable("s3-short", "Short Jingle", length=6_000)
        session2 = music2._session(guild2.id)
        session2.repeat_enabled = True
        session2.put(MusicEntry(short_track, ctx2))

        orig_play2 = player2.play
        orig_presence2 = music2.refresh_music_presence
        short_plays = 0

        async def slow_presence(**kwargs):
            clock2.now += 1.5
            return await orig_presence2(**kwargs)

        async def play_short(t, **kwargs):
            nonlocal short_plays
            short_plays += 1
            await orig_play2(t, **kwargs)

            async def emit_finish():
                await asyncio.sleep(0)
                clock2.now += 4.5
                player2._playing = False
                player2._current = None
                if short_plays >= 4:
                    session2.repeat_enabled = False
                await music2.on_wavelink_track_end(
                    wavelink.TrackEndEventPayload(player=player2, track=t, reason="finished")
                )

            asyncio.create_task(emit_finish())

        music2.refresh_music_presence = slow_presence
        player2.play = play_short

        await asyncio.wait_for(music2._run_guild_player(session2), timeout=1.0)
        assert short_plays == 4
        assert session2.consecutive_failures == 0
        notices = [
            m.embed
            for m in ctx2.channel.sent
            if m.embed is not None and m.embed.title == "Stopped retrying track"
        ]
        assert notices == []

    asyncio.run(scenario())


def test_s4_consecutive_failures_resets_on_track_change_and_non_repeating():
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        b1 = playable("s4-b1", "Bad 1", length=180_000)
        b2 = playable("s4-b2", "Bad 2", length=180_000)
        b3 = playable("s4-b3", "Bad 3", length=180_000)

        # Case A: Repeat off for b1 & b2 (both fail), then Repeat enabled for b3 (fails once).
        # b3 must NOT hit the 3-failure cap on its first failure!
        session = music._session(guild.id)
        session.put(MusicEntry(b1, ctx))
        session.put(MusicEntry(b2, ctx))
        e3 = MusicEntry(b3, ctx)
        session.put(e3)

        orig_play = player.play
        b3_attempts = 0

        async def scripted_play(track, **kwargs):
            nonlocal b3_attempts
            if track is b3:
                b3_attempts += 1
                if b3_attempts == 1:
                    session.repeat_enabled = True
                    session.repeated_entry = e3
            await orig_play(track, **kwargs)

            async def emit():
                await asyncio.sleep(0)
                player._playing = False
                player._current = None
                if track is b3 and b3_attempts == 2:
                    # Succeed on 2nd attempt and stop repeating so the test ends cleanly.
                    clock.now += 60.0
                    session.repeat_enabled = False
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(player=player, track=track, reason="finished")
                    )
                else:
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(player=player, track=track, reason="loadFailed")
                    )

            asyncio.create_task(emit())

        player.play = scripted_play
        await asyncio.wait_for(music._run_guild_player(session), timeout=1.0)
        assert b3_attempts == 2
        notices = [
            m.embed
            for m in ctx.channel.sent
            if m.embed is not None and m.embed.title == "Stopped retrying track"
        ]
        assert notices == []

        # Case B: Loop on with 3 distinct failing tracks [b1, b2, b3].
        # Each failing once in turn resets the per-track streak to 1, so b3 is NOT dropped on failure 1.
        guild2, vc_chan2, player2 = _setup_voice(guild_id=43)
        ctx2 = _FakeCtx(guild2, voice_channel=vc_chan2)
        session2 = music._session(guild2.id)
        session2.loop_enabled = True
        session2.put(MusicEntry(b1, ctx2))
        session2.put(MusicEntry(b2, ctx2))
        session2.put(MusicEntry(b3, ctx2))

        orig_play2 = player2.play
        seen_order: list[wavelink.Playable] = []

        async def loop_play(track, **kwargs):
            seen_order.append(track)
            await orig_play2(track, **kwargs)

            async def emit():
                await asyncio.sleep(0)
                player2._playing = False
                player2._current = None
                if len(seen_order) >= 3:
                    # Stop looping after verifying b3 got its chance without being dropped.
                    session2.loop_enabled = False
                    session2.drain()
                await music.on_wavelink_track_end(
                    wavelink.TrackEndEventPayload(player=player2, track=track, reason="loadFailed")
                )

            asyncio.create_task(emit())

        player2.play = loop_play
        await asyncio.wait_for(music._run_guild_player(session2), timeout=1.0)
        assert seen_order == [b1, b2, b3]
        notices2 = [
            m.embed
            for m in ctx2.channel.sent
            if m.embed is not None and m.embed.title == "Stopped retrying track"
        ]
        assert notices2 == []

    asyncio.run(scenario())


def test_s5_skip_during_play_startup_and_token_scoped_load_failed_suppression():
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        t1 = playable("s5-1", "Track 1")
        t2 = playable("s5-2", "Track 2")
        session = music._session(guild.id)
        session.put(MusicEntry(t1, ctx))
        session.put(MusicEntry(t2, ctx))

        in_play = asyncio.Event()
        resume_play = asyncio.Event()
        t2_started = asyncio.Event()
        orig_play = player.play

        # Mimic real Wavelink 3.5.2 Player.skip(): does NOT clear player._current!
        async def wavelink_like_skip(**_kwargs):
            player.skipped += 1
            return player._current

        async def hooked_play(track, **kwargs):
            await orig_play(track, **kwargs)
            if track is t1:
                in_play.set()
                await resume_play.wait()
            elif track is t2:
                t2_started.set()

        player.play = hooked_play
        player.skip = wavelink_like_skip

        runner = asyncio.create_task(music._run_guild_player(session))
        await asyncio.wait_for(in_play.wait(), timeout=1.0)

        # User runs !skip while await player.play(t1) is still in flight.
        await music._skip_playing(guild)
        # Real TrackEnd(stopped) arrives and is suppressed by suppressed_stopped_tracks.
        await music.on_wavelink_track_end(
            wavelink.TrackEndEventPayload(player=player, track=t1, reason="stopped")
        )
        # Now player.play(t1) returns with player._current still == t1:
        # stale_end_during_startup must NOT clear next_song because user_skipped is True!
        resume_play.set()

        await asyncio.wait_for(t2_started.wait(), timeout=1.0)
        assert session.current_entry is not None
        assert session.current_entry.track is t2

        # Cleanly finish Track 2.
        await asyncio.sleep(0)
        clock.now += 60.0
        player._playing = False
        player._current = None
        await music.on_wavelink_track_end(
            wavelink.TrackEndEventPayload(player=player, track=t2, reason="finished")
        )
        await asyncio.wait_for(runner, timeout=1.0)

        # Case B: Stale suppressed_load_failed_track from token 1 (when no loadFailed
        # arrived for token 1) must NOT suppress TrackEnd(loadFailed) on token 2!
        guild2, vc_chan2, player2 = _setup_voice(guild_id=43)
        ctx2 = _FakeCtx(guild2, voice_channel=vc_chan2)
        tx = playable("s5-x", "Repeating Track X")
        session2 = music._session(guild2.id)
        session2.repeat_enabled = True
        session2.put(MusicEntry(tx, ctx2))

        orig_play2 = player2.play
        attempt = 0

        async def play_x(track, **kwargs):
            nonlocal attempt
            attempt += 1
            await orig_play2(track, **kwargs)

            async def emit():
                await asyncio.sleep(0)
                player2._playing = False
                player2._current = None
                if attempt == 1:
                    # Token 1 gets TrackException ONLY (no TrackEnd(loadFailed)).
                    await music.on_wavelink_track_exception(
                        wavelink.TrackExceptionEventPayload(
                            player=player2, track=track, exception={"message": "transient"}
                        )
                    )
                elif attempt == 2:
                    # Token 2 gets TrackEnd(loadFailed) ONLY -> must NOT be suppressed!
                    session2.repeat_enabled = False
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(player=player2, track=track, reason="loadFailed")
                    )

            asyncio.create_task(emit())

        player2.play = play_x
        await asyncio.wait_for(music._run_guild_player(session2), timeout=1.0)
        assert attempt == 2
        assert player2.stopped == 0

    asyncio.run(scenario())


def test_s6_bootstrap_with_auto_start_false_refreshes_cached_running_state(monkeypatch, tmp_path):
    import cogs.utils.lavalink_client as lavalink_client
    import cogs.utils.lavalink_server as lavalink_server
    from cogs.utils.lavalink_server import LavalinkServerManager, LavalinkSettings

    settings = LavalinkSettings(
        enabled=True,
        managed=True,
        auto_start=False,
        kill_existing=False,
        host="127.0.0.1",
        port=19999,
        password="pw",
        java_executable="java",
        directory=tmp_path,
        ytdlp_executable=None,
        spotify_country_code="US",
        deezer_arl="",
        startup_timeout_seconds=2,
    )
    manager = LavalinkServerManager(settings, {})

    monkeypatch.setattr(lavalink_server, "_lavalink_http_ready", lambda host, port, password=None: True)
    monkeypatch.setattr(lavalink_server, "_port_listening", lambda host, port: False)
    monkeypatch.setattr(music_module, "load_credentials", lambda: {})

    async def fake_connect(_bot, _creds):
        return True

    monkeypatch.setattr(lavalink_client, "connect_lavalink_with_retry", fake_connect)

    music = _music()
    music.bot.wait_until_ready = _noop_async
    music.bot.lavalink_settings = settings
    music.bot.lavalink_server = manager

    assert manager.running is False
    asyncio.run(music._bootstrap_lavalink())
    assert manager.running is True


def test_s7_aborted_slash_play_and_radio_resolve_deferred_thinking(monkeypatch):
    async def scenario():
        music = _music()
        guild, vc_chan, player = _setup_voice(guild_id=42)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: None)

        # 1. Aborted /play (mode changed during _resolve_tracks) sends notice.
        play_ctx = _FakeCtx(guild, voice_channel=vc_chan)
        play_inter, play_state = _fake_deferred_interaction(guild, vc_chan)

        async def from_play(_inter):
            return play_ctx

        async def slow_resolve(_q, **_kw):
            music._session(guild.id).mode_generation += 1
            return music_module.TrackResolve([playable("s7-1", "Track 1")])

        monkeypatch.setattr(commands.Context, "from_interaction", from_play)
        music._resolve_tracks = slow_resolve

        await Music.play_slash.callback(music, play_inter, "some song")
        assert play_state["deferred"] is True
        assert any("Playback changed" in (m.content or "") for m in play_ctx.sent)
        assert music._session(guild.id).music_queue.empty()

        # 2. Aborted /play (voice lost during _resolve_tracks) sends notice.
        play_ctx2 = _FakeCtx(guild, voice_channel=vc_chan)
        play_inter2, play_state2 = _fake_deferred_interaction(guild, vc_chan)

        async def from_play2(_inter):
            return play_ctx2

        async def voice_drop_resolve(_q, **_kw):
            guild.voice_client = None
            return music_module.TrackResolve([playable("s7-2", "Track 2")])

        monkeypatch.setattr(commands.Context, "from_interaction", from_play2)
        music._resolve_tracks = voice_drop_resolve

        await Music.play_slash.callback(music, play_inter2, "another song")
        assert play_state2["deferred"] is True
        assert any("Playback changed" in (m.content or "") for m in play_ctx2.sent)

        # 3. Aborted /radio (mode changed during _resolve_radio_track) sends notice.
        guild.voice_client = player
        radio_ctx = _FakeCtx(guild, voice_channel=vc_chan)
        radio_inter, radio_state = _fake_deferred_interaction(guild, vc_chan)

        async def from_radio(_inter):
            return radio_ctx

        async def aborting_radio_resolve(_url):
            music._session(guild.id).mode_generation += 1
            return playable("s7-r", "Radio", stream=True)

        monkeypatch.setattr(commands.Context, "from_interaction", from_radio)
        music._resolve_radio_track = aborting_radio_resolve

        await Music.radio.callback(music, radio_inter, station=DEFAULT_RADIO_STATIONS[0].name)
        assert radio_state["deferred"] is True
        assert any("Playback changed" in (m.content or "") for m in radio_ctx.sent)
        assert music._session(guild.id).radio is None

        # 4. Aborted /radio where ctx.send raises HTTPException falls back to
        # delete_original_response (and catches HTTPException from that too).
        radio_ctx2 = _FakeCtx(guild, voice_channel=vc_chan)
        radio_inter2, radio_state2 = _fake_deferred_interaction(guild, vc_chan)
        radio_state2["delete_error"] = True

        async def failing_send(*_args, **_kwargs):
            raise discord.HTTPException(SimpleNamespace(status=400, reason="Bad"), "fail")

        radio_ctx2.send = failing_send

        async def from_radio2(_inter):
            return radio_ctx2

        monkeypatch.setattr(commands.Context, "from_interaction", from_radio2)
        await Music.radio.callback(music, radio_inter2, station=DEFAULT_RADIO_STATIONS[0].name)
        assert radio_state2["deferred"] is True
        assert radio_state2["deleted"] == 1

    asyncio.run(scenario())


def test_minor1_start_radio_abort_during_card_does_not_clobber_newer_card(monkeypatch):
    async def scenario():
        music = _music()
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        monkeypatch.setattr(music_module, "_guild_config", lambda _gid: None)

        radio_track = playable("m1-radio", "Old Radio", stream=True)
        newer_track = playable("m1-newer", "Newer Track")

        async def fast_resolve(_url):
            return radio_track

        orig_present = music.present_now_playing
        newer_card = None

        async def supersede_during_card(entry, **kwargs):
            nonlocal newer_card
            old_card = await orig_present(entry, **kwargs)
            # Another command supersedes this radio and installs a newer NP card.
            music._session(guild.id).mode_generation += 1
            newer_entry = MusicEntry(newer_track, ctx)
            newer_card = await ctx.channel.send(content="newer-card")
            music.current_np_message[guild.id] = newer_card
            music.current_np_entry[guild.id] = newer_entry
            return old_card

        music._resolve_radio_track = fast_resolve
        music.present_now_playing = supersede_during_card

        started = await music._start_radio(ctx, DEFAULT_RADIO_STATIONS[0], entry_ctx=ctx)
        assert started is False
        assert newer_card is not None
        assert music.current_np_message[guild.id] is newer_card
        # The newer card was NOT clobbered/edited by the aborted radio start!
        assert newer_card.edits == []

    asyncio.run(scenario())


def test_minor5_run_radio_waits_until_unpaused_before_reconnecting():
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        station = DEFAULT_RADIO_STATIONS[0]
        initial_track = playable("m5-init", "Initial Stream", stream=True)
        reconnected_track = playable("m5-reconn", "Reconnected Stream", stream=True)

        session = music._session(guild.id)
        radio = RadioState(station, ctx, idle_seconds=300.0)
        radio.started = True
        radio.card_shown = True
        radio.track = initial_track
        session.radio = radio

        player._current = initial_track
        player._playing = False
        player._paused = True

        resolve_calls = 0

        async def fake_resolve(_url):
            nonlocal resolve_calls
            resolve_calls += 1
            return reconnected_track

        music._resolve_radio_track = fake_resolve

        # Pause-wait ticks: keep radio paused for a watch tick, verify no reconnect occurs.
        pause_ticks = 0
        unpause_gate = asyncio.Event()

        async def gated_sleep(seconds: float):
            nonlocal pause_ticks
            clock.now += seconds
            pause_ticks += 1
            await asyncio.sleep(0)
            if pause_ticks >= 2 and not unpause_gate.is_set():
                await unpause_gate.wait()

        music._sleep = gated_sleep

        task = asyncio.create_task(
            music._run_radio(session, radio, already_playing=True, started_at=clock.now)
        )
        radio.task = task

        # Trigger EOF while paused.
        radio.stream_ended.set()
        for _ in range(5):
            await asyncio.sleep(0)

        # Must NOT have resolved or replayed while player.paused is True!
        assert resolve_calls == 0
        assert player.played == []

        # Resume via _button_resume -> unpauses player and wakes radio.resume_event.
        inter, _state = _fake_deferred_interaction(guild, vc_chan)
        await music._button_resume(inter)
        unpause_gate.set()

        for _ in range(10):
            await asyncio.sleep(0)
            if player.played:
                break

        assert resolve_calls == 1
        assert player.played == [reconnected_track]

        await music._stop_radio(guild, disconnect=False)

    asyncio.run(scenario())


def test_f2_multi_track_failing_loop_reaches_cap_and_stops():
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        track_a = playable("loop-fail-a", "Broken Track A", length=180_000)
        track_b = playable("loop-fail-b", "Broken Track B", length=180_000)
        session = music._session(guild.id)
        session.loop_enabled = True
        session.put(MusicEntry(track_a, ctx))
        session.put(MusicEntry(track_b, ctx))

        orig_play = player.play
        max_attempts = 2 * TRACK_CONSECUTIVE_FAILURE_CAP + 4

        async def always_fail(track, **kwargs):
            assert len(player.played) < max_attempts, "loop spun past failure cap"
            await orig_play(track, **kwargs)

            async def emit():
                await asyncio.sleep(0)
                player._current = None
                player._playing = False
                await music.on_wavelink_track_end(
                    wavelink.TrackEndEventPayload(player=player, track=track, reason="loadFailed")
                )

            asyncio.create_task(emit())

        player.play = always_fail

        await asyncio.wait_for(music._run_guild_player(session), timeout=1.0)

        assert len(player.played) == 2 * TRACK_CONSECUTIVE_FAILURE_CAP
        assert player.played == [track_a, track_b] * TRACK_CONSECUTIVE_FAILURE_CAP
        assert session.music_queue.empty()
        assert session.loop_enabled is False
        assert session.track_failure_counts == {}
        assert session.consecutive_failures == 0
        notices = [
            m.embed
            for m in ctx.channel.sent
            if m.embed is not None and m.embed.title == "Stopped retrying track"
        ]
        assert len(notices) == 2
        assert any("Broken Track A" in n.description for n in notices)
        assert any("Broken Track B" in n.description for n in notices)

        # Verify !stop clears accumulated per-track failure counts.
        guild2, vc_chan2, _player2 = _setup_voice(guild_id=43)
        session2 = music._session(guild2.id)
        session2.track_failure_counts[("encoded", "enc-x")] = 2
        await music._stop_session(guild2)
        assert session2.track_failure_counts == {}

    asyncio.run(scenario())


def test_f1_back_to_back_disconnect_after_resumed_true_preserves_resume_entry():
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        node = _FakeNode(status=wavelink.NodeStatus.CONNECTED)
        guild, vc_chan, player = _setup_voice(guild_id=42, node=node)
        music.bot.voice_clients = [player]
        music.bot.get_guild = lambda gid: guild if gid == 42 else None

        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        t_sp = playable("res-sp-1", "Resumed Spotify Track")
        t_yt = playable("res-yt-1", "Mirrored YouTube Track")
        entry = MusicEntry(t_sp, ctx)

        session = music._session(guild.id)
        session.current_entry = entry
        session.active_lavalink_track = t_yt
        player._playing = True
        player._current = t_yt

        # Disconnect 1: snapshot captures current_entry and active_lavalink_track.
        node.status = wavelink.NodeStatus.CONNECTING
        await music.on_wavelink_node_disconnected(wavelink.NodeDisconnectedEventPayload(node=node))
        assert session.pending_node_recovery is not None
        assert session.pending_node_recovery.current_entry is entry
        assert session.pending_node_recovery.active_lavalink_track is t_yt

        # Simulate old player task having exited and cleared current_entry/active_lavalink_track.
        session.current_entry = None
        session.active_lavalink_track = None

        # Ready 1 (resumed=True): sets resume_entry/resume_lavalink_track and creates task
        # without yielding so the new task has not yet moved resume_entry -> current_entry.
        node.status = wavelink.NodeStatus.CONNECTED
        await music.on_wavelink_node_ready(
            wavelink.NodeReadyEventPayload(node=node, resumed=True, session_id="same-1")
        )
        assert session.current_entry is None
        assert session.resume_entry is entry
        assert session.resume_lavalink_track is t_yt

        # Disconnect 2 arrives BEFORE the newly created _run_guild_player task runs.
        node.status = wavelink.NodeStatus.CONNECTING
        await music.on_wavelink_node_disconnected(wavelink.NodeDisconnectedEventPayload(node=node))

        # Snapshot must preserve the resumed track via resume_entry / resume_lavalink_track!
        assert session.pending_node_recovery is not None
        assert session.pending_node_recovery.mode == "queue"
        assert session.pending_node_recovery.current_entry is entry
        assert session.pending_node_recovery.active_lavalink_track is t_yt

        # Ready 2 (resumed=True): re-attaches cleanly and waits for the resumed track to finish.
        node.status = wavelink.NodeStatus.CONNECTED
        await music.on_wavelink_node_ready(
            wavelink.NodeReadyEventPayload(node=node, resumed=True, session_id="same-2")
        )
        for _ in range(5):
            await asyncio.sleep(0)
            if session.current_entry is entry:
                break
        assert session.current_entry is entry
        assert session.active_lavalink_track is t_yt

        # Finish the resumed track cleanly.
        clock.now += 60.0
        player._playing = False
        player._current = None
        await music.on_wavelink_track_end(
            wavelink.TrackEndEventPayload(player=player, track=t_yt, reason="finished")
        )
        if session.task is not None:
            await asyncio.wait_for(session.task, timeout=1.0)

        # Also verify resumed=False after a back-to-back disconnect re-queues entry instead of dropping it.
        node2 = _FakeNode(status=wavelink.NodeStatus.CONNECTED)
        guild2, vc_chan2, player2 = _setup_voice(guild_id=43, node=node2)
        music.bot.voice_clients = [player2]
        music.bot.get_guild = lambda gid: guild2 if gid == 43 else None
        ctx2 = _FakeCtx(guild2, voice_channel=vc_chan2)
        t2 = playable("res-fresh-2", "Track Requeued On Fresh")
        entry2 = MusicEntry(t2, ctx2)
        session2 = music._session(guild2.id)
        session2.resume_entry = entry2
        session2.resume_lavalink_track = t2
        player2._playing = True
        player2._current = t2

        node2.status = wavelink.NodeStatus.CONNECTING
        await music.on_wavelink_node_disconnected(wavelink.NodeDisconnectedEventPayload(node=node2))
        assert session2.pending_node_recovery is not None
        assert session2.pending_node_recovery.current_entry is entry2
        assert session2.pending_node_recovery.active_lavalink_track is t2

        ensured: list[int] = []
        music._ensure_player_task = lambda sess: ensured.append(sess.guild_id)
        node2.status = wavelink.NodeStatus.CONNECTED
        await music.on_wavelink_node_ready(
            wavelink.NodeReadyEventPayload(node=node2, resumed=False, session_id="fresh-2")
        )
        assert ensured == [guild2.id]
        assert session2.music_queue.get_nowait() is entry2

    asyncio.run(scenario())
