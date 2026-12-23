"""Offline unit tests for bounded YouTube HTTP 403 playback retries in cogs/music.py."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest
import wavelink

import cogs.music as music_module
from cogs.music import (
    DEFAULT_RADIO_STATIONS,
    TRACK_CONSECUTIVE_FAILURE_CAP,
    TRACK_END_GRACE_SECONDS,
    TRACK_HTTP_403_EXCEPTION_WAIT_SECONDS,
    TRACK_HTTP_403_LATE_CANDIDATE_TTL_SECONDS,
    TRACK_HTTP_403_MAX_RETRIES,
    MusicEntry,
    RadioState,
    is_http_403_track_exception,
)
from tests.test_music_resilience import (
    _Clock,
    _FakeCtx,
    _music,
    _setup_voice,
    playable,
)


HTTP_403_EXCEPTION = {
    "message": "Something broke when playing the track.",
    "severity": "fault",
    "cause": "java.lang.RuntimeException: Not success status code: 403",
    "causeStackTrace": "java.lang.RuntimeException: Not success status code: 403\n\tat ...",
}

NON_403_EXCEPTION = {
    "message": "Something broke when playing the track.",
    "severity": "fault",
    "cause": "java.io.IOException: Connection reset",
    "causeStackTrace": "java.io.IOException: Connection reset\n\tat ...",
}


@pytest.fixture(autouse=True)
def no_live_calls(monkeypatch):
    def boom(*_args, **_kwargs):
        raise AssertionError("live Lavalink call")

    async def no_title(*_args, **_kwargs):
        return None

    monkeypatch.setattr(wavelink.Playable, "search", boom)
    monkeypatch.setattr(wavelink.Pool, "fetch_tracks", boom)
    monkeypatch.setattr(music_module, "fetch_radio_song_title", no_title)


def _use_real_sleep(music, *, instant_backoff: bool = False) -> None:
    """Use real asyncio.sleep without advancing the fake clock so timeouts cannot fire."""

    async def real_sleep(seconds: float):
        music._slept.append(seconds)
        if instant_backoff and seconds < TRACK_END_GRACE_SECONDS:
            await asyncio.sleep(0)
            return
        await asyncio.sleep(seconds)

    music._sleep = real_sleep


def _assert_no_track_end_timeout(caplog) -> None:
    assert not any(
        "No track-end event" in rec.message for rec in caplog.records
    ), "Test unexpectedly hit the missing track-end event timeout fallback"


def test_is_http_403_track_exception_matching_rules():
    assert is_http_403_track_exception(HTTP_403_EXCEPTION) is True
    assert is_http_403_track_exception(
        SimpleNamespace(
            message="broken",
            severity="fault",
            cause="java.lang.RuntimeException: Not success status code: 403",
        )
    ) is True
    # causeStackTrace is accepted when cause is missing or blank.
    assert is_http_403_track_exception(
        {"causeStackTrace": "java.lang.RuntimeException: Not success status code: 403\n..."}
    ) is True
    assert is_http_403_track_exception(
        {"cause": "", "causeStackTrace": "Not success status code: 403"}
    ) is True
    assert is_http_403_track_exception(
        SimpleNamespace(cause=None, causeStackTrace="Not success status code: 403")
    ) is True
    # causeStackTrace is ignored when cause is present and non-empty.
    assert is_http_403_track_exception(
        {
            "cause": "java.io.IOException: Connection reset",
            "causeStackTrace": "Not success status code: 403",
        }
    ) is False
    assert is_http_403_track_exception(
        SimpleNamespace(
            cause="java.io.IOException: Connection reset",
            causeStackTrace="Not success status code: 403",
        )
    ) is False
    # Non-matching cases.
    assert is_http_403_track_exception(NON_403_EXCEPTION) is False
    assert is_http_403_track_exception({"message": "403"}) is False
    assert is_http_403_track_exception(None) is False
    assert is_http_403_track_exception({}) is False


def test_403_then_success_replays_same_entry_and_preserves_order_without_card_spam(caplog):
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        _use_real_sleep(music)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        track_a = playable("yt-a", "Track A")
        track_b = playable("yt-b", "Track B")
        entry_a = MusicEntry(track_a, ctx)
        entry_b = MusicEntry(track_b, ctx)

        session = music._session(guild.id)
        session.put(entry_a)
        session.put(entry_b)

        orig_play = player.play
        a_plays = 0
        played_entries: list[MusicEntry | None] = []
        tokens_seen: list[int] = []

        async def scripted_play(track, **kwargs):
            nonlocal a_plays
            await orig_play(track, **kwargs)
            played_entries.append(session.current_entry)
            tokens_seen.append(session.active_playback_token)

            async def emit():
                nonlocal a_plays
                await asyncio.sleep(0)
                player._current = None
                player._playing = False
                if track is track_a:
                    a_plays += 1
                    if a_plays == 1:
                        clock.now += 2.0
                        await music.on_wavelink_track_exception(
                            wavelink.TrackExceptionEventPayload(
                                player=player, track=track, exception=HTTP_403_EXCEPTION
                            )
                        )
                        await music.on_wavelink_track_end(
                            wavelink.TrackEndEventPayload(
                                player=player, track=track, reason="loadFailed"
                            )
                        )
                        return
                clock.now += 60.0
                await music.on_wavelink_track_end(
                    wavelink.TrackEndEventPayload(
                        player=player, track=track, reason="finished"
                    )
                )

            asyncio.create_task(emit())

        player.play = scripted_play

        with caplog.at_level(logging.INFO, logger=music_module.__name__):
            await asyncio.wait_for(music._run_guild_player(session), timeout=1.0)

        assert player.played == [track_a, track_a, track_b]
        assert player.stopped == 0
        _assert_no_track_end_timeout(caplog)
        assert played_entries == [entry_a, entry_a, entry_b]
        # Each attempt (including the retry) got a fresh playback token.
        assert len(set(tokens_seen)) == 3
        # Only one channel message was ever posted (no extra card or spam on retry).
        assert len(ctx.channel.sent) == 1
        assert any(
            "Retrying 'Track A' after HTTP 403 (retry 1/2) in guild 42" in rec.message
            for rec in caplog.records
            if rec.levelno == logging.INFO
        )

    asyncio.run(scenario())


def test_403_three_times_in_a_row_stops_after_two_retries_and_advances(caplog):
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        _use_real_sleep(music)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        track_a = playable("yt-fail-a", "Failing A")
        track_b = playable("yt-ok-b", "Working B")
        session = music._session(guild.id)
        session.put(MusicEntry(track_a, ctx))
        session.put(MusicEntry(track_b, ctx))

        orig_play = player.play
        max_plays = TRACK_HTTP_403_MAX_RETRIES + 5

        async def scripted_play(track, **kwargs):
            assert len(player.played) < max_plays, "retry loop did not terminate"
            await orig_play(track, **kwargs)

            async def emit():
                await asyncio.sleep(0)
                player._current = None
                player._playing = False
                if track is track_a:
                    clock.now += 2.0
                    await music.on_wavelink_track_exception(
                        wavelink.TrackExceptionEventPayload(
                            player=player, track=track, exception=HTTP_403_EXCEPTION
                        )
                    )
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player, track=track, reason="loadFailed"
                        )
                    )
                else:
                    clock.now += 60.0
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player, track=track, reason="finished"
                        )
                    )

            asyncio.create_task(emit())

        player.play = scripted_play

        with caplog.at_level(logging.INFO, logger=music_module.__name__):
            await asyncio.wait_for(music._run_guild_player(session), timeout=1.0)

        assert player.played == [track_a, track_a, track_a, track_b]
        assert player.stopped == 0
        _assert_no_track_end_timeout(caplog)
        assert len(ctx.channel.sent) == 1
        assert any(
            "Retrying 'Failing A' after HTTP 403 (retry 1/2) in guild 42" in rec.message
            for rec in caplog.records
            if rec.levelno == logging.INFO
        )
        assert any(
            "Retrying 'Failing A' after HTTP 403 (retry 2/2) in guild 42" in rec.message
            for rec in caplog.records
            if rec.levelno == logging.INFO
        )
        assert any(
            "HTTP 403 retries exhausted (2/2) for 'Failing A' in guild 42" in rec.message
            for rec in caplog.records
        )

    asyncio.run(scenario())


def test_non_403_exception_and_plain_load_failed_do_not_retry(caplog):
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        _use_real_sleep(music)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        track_a = playable("yt-other-a", "Other Exc A")
        track_b = playable("yt-lf-b", "Plain LoadFailed B")
        track_c = playable("yt-ok-c", "Good C")
        session = music._session(guild.id)
        session.put(MusicEntry(track_a, ctx))
        session.put(MusicEntry(track_b, ctx))
        session.put(MusicEntry(track_c, ctx))

        orig_play = player.play

        async def scripted_play(track, **kwargs):
            await orig_play(track, **kwargs)

            async def emit():
                await asyncio.sleep(0)
                player._current = None
                player._playing = False
                if track is track_a:
                    await music.on_wavelink_track_exception(
                        wavelink.TrackExceptionEventPayload(
                            player=player, track=track, exception=NON_403_EXCEPTION
                        )
                    )
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player, track=track, reason="loadFailed"
                        )
                    )
                elif track is track_b:
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player, track=track, reason="loadFailed"
                        )
                    )
                else:
                    clock.now += 60.0
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player, track=track, reason="finished"
                        )
                    )

            asyncio.create_task(emit())

        player.play = scripted_play

        with caplog.at_level(logging.WARNING, logger=music_module.__name__):
            await asyncio.wait_for(music._run_guild_player(session), timeout=1.0)
        assert player.played == [track_a, track_b, track_c]
        assert player.stopped == 0
        _assert_no_track_end_timeout(caplog)

    asyncio.run(scenario())


def test_user_skip_stop_node_disconnect_radio_and_pause_prevent_403_retry(caplog):
    async def scenario():
        # 1. User skip around a 403 -> no retry, advances to B.
        clock = _Clock(1000.0)
        music = _music(clock)
        _use_real_sleep(music)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        track_a = playable("skip-a", "Track A")
        track_b = playable("skip-b", "Track B")
        session = music._session(guild.id)
        session.put(MusicEntry(track_a, ctx))
        session.put(MusicEntry(track_b, ctx))

        orig_play = player.play

        async def skip_play(track, **kwargs):
            await orig_play(track, **kwargs)

            async def emit():
                await asyncio.sleep(0)
                if track is track_a:
                    await music.on_wavelink_track_exception(
                        wavelink.TrackExceptionEventPayload(
                            player=player, track=track, exception=HTTP_403_EXCEPTION
                        )
                    )
                    await music._skip_playing(guild)
                else:
                    player._current = None
                    player._playing = False
                    clock.now += 60.0
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player, track=track, reason="finished"
                        )
                    )

            asyncio.create_task(emit())

        player.play = skip_play
        await asyncio.wait_for(music._run_guild_player(session), timeout=1.0)
        assert player.played == [track_a, track_b]

        # 2. User stop (halt) around a 403 -> no retry, queue stops.
        guild2, vc_chan2, player2 = _setup_voice(guild_id=43)
        ctx2 = _FakeCtx(guild2, voice_channel=vc_chan2)
        track_s1 = playable("stop-a", "Stop A")
        track_s2 = playable("stop-b", "Stop B")
        session2 = music._session(guild2.id)
        session2.put(MusicEntry(track_s1, ctx2))
        session2.put(MusicEntry(track_s2, ctx2))

        orig_play2 = player2.play

        async def stop_play(track, **kwargs):
            await orig_play2(track, **kwargs)

            async def emit():
                await asyncio.sleep(0)
                await music.on_wavelink_track_exception(
                    wavelink.TrackExceptionEventPayload(
                        player=player2, track=track, exception=HTTP_403_EXCEPTION
                    )
                )
                await music._stop_session(guild2)

            asyncio.create_task(emit())

        player2.play = stop_play
        await asyncio.wait_for(music._run_guild_player(session2), timeout=1.0)
        assert player2.played == [track_s1]

        # 3. Node disconnect around a 403 -> no retry, player task exits.
        guild3, vc_chan3, player3 = _setup_voice(guild_id=44)
        ctx3 = _FakeCtx(guild3, voice_channel=vc_chan3)
        track_n1 = playable("node-a", "Node A")
        session3 = music._session(guild3.id)
        session3.put(MusicEntry(track_n1, ctx3))

        orig_play3 = player3.play

        async def node_play(track, **kwargs):
            await orig_play3(track, **kwargs)

            async def emit():
                await asyncio.sleep(0)
                session3.node_disconnected = True
                await music.on_wavelink_track_exception(
                    wavelink.TrackExceptionEventPayload(
                        player=player3, track=track, exception=HTTP_403_EXCEPTION
                    )
                )

            asyncio.create_task(emit())

        player3.play = node_play
        await asyncio.wait_for(music._run_guild_player(session3), timeout=1.0)
        assert player3.played == [track_n1]

        # 4. Radio active or player paused -> no retry.
        guild4, vc_chan4, player4 = _setup_voice(guild_id=45)
        ctx4 = _FakeCtx(guild4, voice_channel=vc_chan4)
        track_r1 = playable("radio-a", "Radio Conflict A")
        session4 = music._session(guild4.id)
        session4.put(MusicEntry(track_r1, ctx4))

        orig_play4 = player4.play

        async def radio_play(track, **kwargs):
            await orig_play4(track, **kwargs)

            async def emit():
                await asyncio.sleep(0)
                await music.on_wavelink_track_exception(
                    wavelink.TrackExceptionEventPayload(
                        player=player4, track=track, exception=HTTP_403_EXCEPTION
                    )
                )
                session4.radio = RadioState(DEFAULT_RADIO_STATIONS[0], ctx4, idle_seconds=120.0)

            asyncio.create_task(emit())

        player4.play = radio_play
        await asyncio.wait_for(music._run_guild_player(session4), timeout=1.0)
        assert player4.played == [track_r1]

        guild5, vc_chan5, player5 = _setup_voice(guild_id=46)
        ctx5 = _FakeCtx(guild5, voice_channel=vc_chan5)
        track_p1 = playable("pause-a", "Paused A")
        session5 = music._session(guild5.id)
        session5.put(MusicEntry(track_p1, ctx5))

        orig_play5 = player5.play

        async def pause_play(track, **kwargs):
            await orig_play5(track, **kwargs)

            async def emit():
                await asyncio.sleep(0)
                await player5.pause(True)
                await music.on_wavelink_track_exception(
                    wavelink.TrackExceptionEventPayload(
                        player=player5, track=track, exception=HTTP_403_EXCEPTION
                    )
                )

            asyncio.create_task(emit())

        player5.play = pause_play
        with caplog.at_level(logging.WARNING, logger=music_module.__name__):
            await asyncio.wait_for(music._run_guild_player(session5), timeout=1.0)
        assert player5.played == [track_p1]
        assert player.stopped == 0
        assert player3.stopped == 0
        assert player4.stopped == 0
        assert player5.stopped == 0
        _assert_no_track_end_timeout(caplog)

    asyncio.run(scenario())


def test_loop_mode_403_retry_does_not_duplicate_entry_and_resets_retries_next_pass(caplog):
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        _use_real_sleep(music)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        track_a = playable("loop-a", "Loop A")
        track_b = playable("loop-b", "Loop B")
        entry_a = MusicEntry(track_a, ctx)
        entry_b = MusicEntry(track_b, ctx)

        session = music._session(guild.id)
        session.loop_enabled = True
        session.put(entry_a)
        session.put(entry_b)

        orig_play = player.play
        a_plays = 0
        b_plays = 0
        queue_snapshots_on_a: list[list[MusicEntry]] = []

        async def scripted_play(track, **kwargs):
            nonlocal a_plays, b_plays
            await orig_play(track, **kwargs)
            if track is track_a:
                queue_snapshots_on_a.append(list(session.music_queue._queue))

            async def emit():
                nonlocal a_plays, b_plays
                await asyncio.sleep(0)
                player._current = None
                player._playing = False
                if track is track_a:
                    a_plays += 1
                    # Pass 1: 403 twice, then succeed on 3rd play.
                    # Pass 2 (after B): 403 once, then succeed -> proves retry counter reset!
                    if a_plays in (1, 2, 4):
                        clock.now += 2.0
                        await music.on_wavelink_track_exception(
                            wavelink.TrackExceptionEventPayload(
                                player=player, track=track, exception=HTTP_403_EXCEPTION
                            )
                        )
                        await music.on_wavelink_track_end(
                            wavelink.TrackEndEventPayload(
                                player=player, track=track, reason="loadFailed"
                            )
                        )
                        return
                    if a_plays == 5:
                        session.loop_enabled = False
                else:
                    b_plays += 1
                    if b_plays >= 2:
                        session.loop_enabled = False
                clock.now += 60.0
                await music.on_wavelink_track_end(
                    wavelink.TrackEndEventPayload(
                        player=player, track=track, reason="finished"
                    )
                )

            asyncio.create_task(emit())

        player.play = scripted_play
        with caplog.at_level(logging.WARNING, logger=music_module.__name__):
            await asyncio.wait_for(music._run_guild_player(session), timeout=1.0)
        assert player.stopped == 0
        _assert_no_track_end_timeout(caplog)

        # Pass 1 of A: 3 plays (1 + 2 retries), then Pass 1 of B (re-queues B),
        # then Pass 2 of A (re-queues A on start): 2 plays (1 + 1 retry, disables loop on finish),
        # then the already-queued B and A drain without re-queueing.
        assert player.played == [
            track_a,
            track_a,
            track_a,
            track_b,
            track_a,
            track_a,
            track_b,
            track_a,
        ]
        # During Pass 1 retries, queue always contained exactly [entry_b, entry_a] (no duplicate entry_a!).
        assert queue_snapshots_on_a[0] == [entry_b, entry_a]
        assert queue_snapshots_on_a[1] == [entry_b, entry_a]
        assert queue_snapshots_on_a[2] == [entry_b, entry_a]
        # During Pass 2 retries, queue always contained exactly [entry_b, entry_a] as well.
        assert queue_snapshots_on_a[3] == [entry_b, entry_a]
        assert queue_snapshots_on_a[4] == [entry_b, entry_a]
        # Final drain play after loop was disabled leaves queue empty.
        assert queue_snapshots_on_a[5] == []

    asyncio.run(scenario())


def test_repeat_mode_keeps_repeated_entry_and_still_respects_failure_cap(caplog):
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        _use_real_sleep(music, instant_backoff=True)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        track_a = playable("rep-403", "Repeating 403")
        entry_a = MusicEntry(track_a, ctx)
        session = music._session(guild.id)
        session.repeat_enabled = True
        session.put(entry_a)

        orig_play = player.play
        max_plays = TRACK_CONSECUTIVE_FAILURE_CAP * (TRACK_HTTP_403_MAX_RETRIES + 1) + 4

        async def always_403(track, **kwargs):
            assert len(player.played) < max_plays, "repeat 403 loop never stopped"
            await orig_play(track, **kwargs)
            assert session.repeated_entry is entry_a

            async def emit():
                await asyncio.sleep(0)
                player._current = None
                player._playing = False
                clock.now += 2.0
                await music.on_wavelink_track_exception(
                    wavelink.TrackExceptionEventPayload(
                        player=player, track=track, exception=HTTP_403_EXCEPTION
                    )
                )
                await music.on_wavelink_track_end(
                    wavelink.TrackEndEventPayload(
                        player=player, track=track, reason="loadFailed"
                    )
                )

            asyncio.create_task(emit())

        player.play = always_403
        with caplog.at_level(logging.WARNING, logger=music_module.__name__):
            await asyncio.wait_for(music._run_guild_player(session), timeout=1.0)

        # Each repeat pass plays 3 times (1 + 2 retries), and F2 stops repeat after 3 failed passes.
        assert len(player.played) == TRACK_CONSECUTIVE_FAILURE_CAP * (TRACK_HTTP_403_MAX_RETRIES + 1)
        assert player.stopped == 0
        _assert_no_track_end_timeout(caplog)
        assert session.repeat_enabled is False
        assert session.repeated_entry is None

    asyncio.run(scenario())


def test_403_followed_by_delayed_load_failed_does_not_double_advance_or_extra_retry(caplog):
    async def scenario():
        # Case A: Same track object, where TrackEnd(loadFailed) from attempt 1 arrives
        # WHILE retry #1's await player.play(track_a) is still in flight.
        clock = _Clock(1000.0)
        music = _music(clock)
        _use_real_sleep(music)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        track_a = playable("race-a", "Race Track A")
        track_b = playable("race-b", "Race Track B")
        session = music._session(guild.id)
        session.put(MusicEntry(track_a, ctx))
        session.put(MusicEntry(track_b, ctx))

        orig_play = player.play
        a_attempts = 0
        retry_in_play = asyncio.Event()
        release_retry_play = asyncio.Event()

        async def racing_play(track, **kwargs):
            nonlocal a_attempts
            await orig_play(track, **kwargs)
            if track is track_a:
                a_attempts += 1
                if a_attempts == 1:
                    async def emit_exception_only():
                        await asyncio.sleep(0)
                        player._current = None
                        player._playing = False
                        # Only TrackException arrives first; loadFailed is delayed!
                        await music.on_wavelink_track_exception(
                            wavelink.TrackExceptionEventPayload(
                                player=player, track=track_a, exception=HTTP_403_EXCEPTION
                            )
                        )

                    asyncio.create_task(emit_exception_only())
                elif a_attempts == 2:
                    retry_in_play.set()
                    await release_retry_play.wait()
                    async def finish_retry():
                        await asyncio.sleep(0)
                        player._current = None
                        player._playing = False
                        clock.now += 60.0
                        await music.on_wavelink_track_end(
                            wavelink.TrackEndEventPayload(
                                player=player, track=track_a, reason="finished"
                            )
                        )

                    asyncio.create_task(finish_retry())
            else:
                async def finish_b():
                    await asyncio.sleep(0)
                    player._current = None
                    player._playing = False
                    clock.now += 60.0
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player, track=track_b, reason="finished"
                        )
                    )

                asyncio.create_task(finish_b())

        player.play = racing_play
        runner = asyncio.create_task(music._run_guild_player(session))
        await asyncio.wait_for(retry_in_play.wait(), timeout=1.0)

        # Deliver attempt 1's delayed loadFailed while retry #1 is in player.play().
        await music.on_wavelink_track_end(
            wavelink.TrackEndEventPayload(player=player, track=track_a, reason="loadFailed")
        )
        release_retry_play.set()

        await asyncio.wait_for(runner, timeout=1.0)
        assert player.played == [track_a, track_a, track_b]

        # Case B: Mirrored Spotify track (Lavalink reports a YouTube mirror on start/exception/end)
        # retries the original Spotify MusicEntry cleanly without double advance or extra retry.
        guild2, vc_chan2, player2 = _setup_voice(guild_id=43)
        ctx2 = _FakeCtx(guild2, voice_channel=vc_chan2)
        sp_track = playable("sp-id-1", "Spotify Song", uri="https://open.spotify.com/track/sp1")
        yt_mirror = playable("yt-mirror-1", "Spotify Song", uri="https://www.youtube.com/watch?v=yt1")
        next_track = playable("sp-id-2", "Next Song", uri="https://open.spotify.com/track/sp2")
        session2 = music._session(guild2.id)
        session2.put(MusicEntry(sp_track, ctx2))
        session2.put(MusicEntry(next_track, ctx2))

        orig_play2 = player2.play
        sp_attempts = 0

        async def mirrored_play(track, **kwargs):
            nonlocal sp_attempts
            await orig_play2(track, **kwargs)

            async def emit():
                nonlocal sp_attempts
                await asyncio.sleep(0)
                if track is sp_track:
                    sp_attempts += 1
                    await music.on_wavelink_track_start(
                        wavelink.TrackStartEventPayload(player=player2, track=yt_mirror)
                    )
                    if sp_attempts == 1:
                        player2._current = None
                        player2._playing = False
                        await music.on_wavelink_track_exception(
                            wavelink.TrackExceptionEventPayload(
                                player=player2, track=yt_mirror, exception=HTTP_403_EXCEPTION
                            )
                        )
                        await music.on_wavelink_track_end(
                            wavelink.TrackEndEventPayload(
                                player=player2, track=yt_mirror, reason="loadFailed"
                            )
                        )
                        return
                    player2._current = None
                    player2._playing = False
                    clock.now += 60.0
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player2, track=yt_mirror, reason="finished"
                        )
                    )
                else:
                    player2._current = None
                    player2._playing = False
                    clock.now += 60.0
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player2, track=next_track, reason="finished"
                        )
                    )

            asyncio.create_task(emit())

        player2.play = mirrored_play
        with caplog.at_level(logging.WARNING, logger=music_module.__name__):
            await asyncio.wait_for(music._run_guild_player(session2), timeout=1.0)
        assert player2.played == [sp_track, sp_track, next_track]
        assert player.stopped == 0
        assert player2.stopped == 0
        _assert_no_track_end_timeout(caplog)

    asyncio.run(scenario())


def test_delayed_load_failed_after_retry_play_does_not_cut_off_retry(caplog):
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        _use_real_sleep(music)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        track_a = playable("delayed-a", "Track A")
        track_b = playable("delayed-b", "Track B")
        entry_a = MusicEntry(track_a, ctx)
        entry_b = MusicEntry(track_b, ctx)

        session = music._session(guild.id)
        session.put(entry_a)
        session.put(entry_b)

        orig_play = player.play
        a_attempts = 0
        retry_playing = asyncio.Event()
        allow_retry_finish = asyncio.Event()
        b_started = asyncio.Event()

        async def scripted_play(track, **kwargs):
            nonlocal a_attempts
            await orig_play(track, **kwargs)
            if track is track_a:
                a_attempts += 1
                if a_attempts == 1:
                    async def emit_403_only():
                        await asyncio.sleep(0)
                        player._current = None
                        player._playing = False
                        await music.on_wavelink_track_exception(
                            wavelink.TrackExceptionEventPayload(
                                player=player, track=track_a, exception=HTTP_403_EXCEPTION
                            )
                        )

                    asyncio.create_task(emit_403_only())
                elif a_attempts == 2:
                    async def play_retry_until_released():
                        await asyncio.sleep(0)
                        await music.on_wavelink_track_start(
                            wavelink.TrackStartEventPayload(player=player, track=track_a)
                        )
                        retry_playing.set()
                        await allow_retry_finish.wait()
                        player._current = None
                        player._playing = False
                        clock.now += 60.0
                        await music.on_wavelink_track_end(
                            wavelink.TrackEndEventPayload(
                                player=player, track=track_a, reason="finished"
                            )
                        )

                    asyncio.create_task(play_retry_until_released())
            else:
                b_started.set()

                async def finish_b():
                    await asyncio.sleep(0)
                    player._current = None
                    player._playing = False
                    clock.now += 60.0
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player, track=track_b, reason="finished"
                        )
                    )

                asyncio.create_task(finish_b())

        player.play = scripted_play

        with caplog.at_level(logging.INFO, logger=music_module.__name__):
            runner = asyncio.create_task(music._run_guild_player(session))
            await asyncio.wait_for(retry_playing.wait(), timeout=1.0)
            for _ in range(3):
                await asyncio.sleep(0)
            assert player.played == [track_a, track_a]
            assert not b_started.is_set()

            # Deliver attempt 1's delayed loadFailed while retry 1 is actively playing.
            await music.on_wavelink_track_end(
                wavelink.TrackEndEventPayload(player=player, track=track_a, reason="loadFailed")
            )
            for _ in range(5):
                await asyncio.sleep(0)

            assert not session.next_song.is_set()
            assert not b_started.is_set()
            assert session.current_entry is entry_a
            assert player.played == [track_a, track_a]

            allow_retry_finish.set()
            await asyncio.wait_for(runner, timeout=1.0)

        assert player.played == [track_a, track_a, track_b]
        assert player.stopped == 0
        _assert_no_track_end_timeout(caplog)

    asyncio.run(scenario())


def test_delayed_load_failed_during_retry_still_allows_second_403_retry(caplog):
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        _use_real_sleep(music)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        track_a = playable("delayed2-a", "Track A")
        track_b = playable("delayed2-b", "Track B")
        entry_a = MusicEntry(track_a, ctx)
        entry_b = MusicEntry(track_b, ctx)

        session = music._session(guild.id)
        session.put(entry_a)
        session.put(entry_b)

        orig_play = player.play
        a_attempts = 0
        retry1_playing = asyncio.Event()
        trigger_retry1_403 = asyncio.Event()
        retry2_playing = asyncio.Event()
        allow_retry2_finish = asyncio.Event()
        b_started = asyncio.Event()

        async def scripted_play(track, **kwargs):
            nonlocal a_attempts
            await orig_play(track, **kwargs)
            if track is track_a:
                a_attempts += 1
                if a_attempts == 1:
                    async def emit_attempt1_403_only():
                        await asyncio.sleep(0)
                        player._current = None
                        player._playing = False
                        await music.on_wavelink_track_exception(
                            wavelink.TrackExceptionEventPayload(
                                player=player, track=track_a, exception=HTTP_403_EXCEPTION
                            )
                        )

                    asyncio.create_task(emit_attempt1_403_only())
                elif a_attempts == 2:
                    async def run_retry1():
                        await asyncio.sleep(0)
                        await music.on_wavelink_track_start(
                            wavelink.TrackStartEventPayload(player=player, track=track_a)
                        )
                        retry1_playing.set()
                        await trigger_retry1_403.wait()
                        player._current = None
                        player._playing = False
                        clock.now += 2.0
                        await music.on_wavelink_track_exception(
                            wavelink.TrackExceptionEventPayload(
                                player=player, track=track_a, exception=HTTP_403_EXCEPTION
                            )
                        )
                        await music.on_wavelink_track_end(
                            wavelink.TrackEndEventPayload(
                                player=player, track=track_a, reason="loadFailed"
                            )
                        )

                    asyncio.create_task(run_retry1())
                elif a_attempts == 3:
                    async def run_retry2():
                        await asyncio.sleep(0)
                        await music.on_wavelink_track_start(
                            wavelink.TrackStartEventPayload(player=player, track=track_a)
                        )
                        retry2_playing.set()
                        await allow_retry2_finish.wait()
                        player._current = None
                        player._playing = False
                        clock.now += 60.0
                        await music.on_wavelink_track_end(
                            wavelink.TrackEndEventPayload(
                                player=player, track=track_a, reason="finished"
                            )
                        )

                    asyncio.create_task(run_retry2())
            else:
                b_started.set()

                async def finish_b():
                    await asyncio.sleep(0)
                    player._current = None
                    player._playing = False
                    clock.now += 60.0
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player, track=track_b, reason="finished"
                        )
                    )

                asyncio.create_task(finish_b())

        player.play = scripted_play

        with caplog.at_level(logging.INFO, logger=music_module.__name__):
            runner = asyncio.create_task(music._run_guild_player(session))
            await asyncio.wait_for(retry1_playing.wait(), timeout=1.0)
            for _ in range(3):
                await asyncio.sleep(0)

            # Deliver attempt 1's delayed loadFailed while retry 1 is playing.
            await music.on_wavelink_track_end(
                wavelink.TrackEndEventPayload(player=player, track=track_a, reason="loadFailed")
            )
            for _ in range(5):
                await asyncio.sleep(0)
            assert not session.next_song.is_set()
            assert not retry2_playing.is_set()
            assert not b_started.is_set()
            assert player.played == [track_a, track_a]

            # Now retry 1 itself hits 403 -> must trigger retry 2/2.
            trigger_retry1_403.set()
            await asyncio.wait_for(retry2_playing.wait(), timeout=1.0)
            assert not b_started.is_set()
            assert player.played == [track_a, track_a, track_a]

            allow_retry2_finish.set()
            await asyncio.wait_for(runner, timeout=1.0)

        assert player.played == [track_a, track_a, track_a, track_b]
        assert player.stopped == 0
        _assert_no_track_end_timeout(caplog)
        assert any(
            "Retrying 'Track A' after HTTP 403 (retry 1/2) in guild 42" in rec.message
            for rec in caplog.records
            if rec.levelno == logging.INFO
        )
        assert any(
            "Retrying 'Track A' after HTTP 403 (retry 2/2) in guild 42" in rec.message
            for rec in caplog.records
            if rec.levelno == logging.INFO
        )

    asyncio.run(scenario())


def test_delayed_load_failed_spotify_mirror_does_not_cut_off_retry(caplog):
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        _use_real_sleep(music)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        sp_track = playable(
            "sp-delayed-1", "Spotify Song", uri="https://open.spotify.com/track/sp-delayed-1"
        )
        yt_mirror = playable(
            "yt-mirror-delayed-1",
            "Spotify Song",
            uri="https://www.youtube.com/watch?v=yt-delayed-1",
        )
        next_track = playable(
            "sp-delayed-2", "Next Song", uri="https://open.spotify.com/track/sp-delayed-2"
        )
        entry_sp = MusicEntry(sp_track, ctx)
        entry_next = MusicEntry(next_track, ctx)

        session = music._session(guild.id)
        session.put(entry_sp)
        session.put(entry_next)

        orig_play = player.play
        sp_attempts = 0
        retry_playing = asyncio.Event()
        allow_retry_finish = asyncio.Event()
        next_started = asyncio.Event()

        async def scripted_play(track, **kwargs):
            nonlocal sp_attempts
            await orig_play(track, **kwargs)
            if track is sp_track:
                sp_attempts += 1
                if sp_attempts == 1:
                    async def emit_mirror_403_only():
                        await asyncio.sleep(0)
                        await music.on_wavelink_track_start(
                            wavelink.TrackStartEventPayload(player=player, track=yt_mirror)
                        )
                        player._current = None
                        player._playing = False
                        await music.on_wavelink_track_exception(
                            wavelink.TrackExceptionEventPayload(
                                player=player, track=yt_mirror, exception=HTTP_403_EXCEPTION
                            )
                        )

                    asyncio.create_task(emit_mirror_403_only())
                elif sp_attempts == 2:
                    async def play_retry_until_released():
                        await asyncio.sleep(0)
                        await music.on_wavelink_track_start(
                            wavelink.TrackStartEventPayload(player=player, track=yt_mirror)
                        )
                        retry_playing.set()
                        await allow_retry_finish.wait()
                        player._current = None
                        player._playing = False
                        clock.now += 60.0
                        await music.on_wavelink_track_end(
                            wavelink.TrackEndEventPayload(
                                player=player, track=yt_mirror, reason="finished"
                            )
                        )

                    asyncio.create_task(play_retry_until_released())
            else:
                next_started.set()

                async def finish_next():
                    await asyncio.sleep(0)
                    player._current = None
                    player._playing = False
                    clock.now += 60.0
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player, track=next_track, reason="finished"
                        )
                    )

                asyncio.create_task(finish_next())

        player.play = scripted_play

        with caplog.at_level(logging.INFO, logger=music_module.__name__):
            runner = asyncio.create_task(music._run_guild_player(session))
            await asyncio.wait_for(retry_playing.wait(), timeout=1.0)
            for _ in range(3):
                await asyncio.sleep(0)
            assert player.played == [sp_track, sp_track]
            assert not next_started.is_set()

            # Deliver attempt 1's delayed loadFailed reporting the YouTube mirror track.
            await music.on_wavelink_track_end(
                wavelink.TrackEndEventPayload(
                    player=player, track=yt_mirror, reason="loadFailed"
                )
            )
            for _ in range(5):
                await asyncio.sleep(0)

            assert not session.next_song.is_set()
            assert not next_started.is_set()
            assert session.current_entry is entry_sp
            assert player.played == [sp_track, sp_track]

            allow_retry_finish.set()
            await asyncio.wait_for(runner, timeout=1.0)

        assert player.played == [sp_track, sp_track, next_track]
        assert player.stopped == 0
        _assert_no_track_end_timeout(caplog)

    asyncio.run(scenario())


def test_retry_own_non_403_exception_and_plain_load_failed_advance_normally(caplog):
    async def scenario():
        # Case 1: Attempt 1 fails with 403 + its own loadFailed; retry 1 then fails with a
        # plain loadFailed (no TrackException) -> must NOT be suppressed, advances to B.
        clock = _Clock(1000.0)
        music = _music(clock)
        _use_real_sleep(music)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        track_a = playable("plain-lf-a", "Track A")
        track_b = playable("plain-lf-b", "Track B")
        session = music._session(guild.id)
        session.put(MusicEntry(track_a, ctx))
        session.put(MusicEntry(track_b, ctx))

        orig_play = player.play
        a_attempts = 0

        async def play_case1(track, **kwargs):
            nonlocal a_attempts
            await orig_play(track, **kwargs)

            async def emit():
                nonlocal a_attempts
                await asyncio.sleep(0)
                if track is track_a:
                    a_attempts += 1
                    if a_attempts == 1:
                        player._current = None
                        player._playing = False
                        await music.on_wavelink_track_exception(
                            wavelink.TrackExceptionEventPayload(
                                player=player, track=track_a, exception=HTTP_403_EXCEPTION
                            )
                        )
                        await music.on_wavelink_track_end(
                            wavelink.TrackEndEventPayload(
                                player=player, track=track_a, reason="loadFailed"
                            )
                        )
                        return
                    await music.on_wavelink_track_start(
                        wavelink.TrackStartEventPayload(player=player, track=track_a)
                    )
                    player._current = None
                    player._playing = False
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player, track=track_a, reason="loadFailed"
                        )
                    )
                else:
                    player._current = None
                    player._playing = False
                    clock.now += 60.0
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player, track=track_b, reason="finished"
                        )
                    )

            asyncio.create_task(emit())

        player.play = play_case1
        with caplog.at_level(logging.WARNING, logger=music_module.__name__):
            await asyncio.wait_for(music._run_guild_player(session), timeout=1.0)
        assert player.played == [track_a, track_a, track_b]
        assert player.stopped == 0

        # Case 2: Attempt 1 fails with 403 (missing loadFailed); retry 1 fails with a
        # non-403 exception -> must NOT retry again, advances to B.
        guild2, vc_chan2, player2 = _setup_voice(guild_id=43)
        ctx2 = _FakeCtx(guild2, voice_channel=vc_chan2)
        track_c = playable("non403-a", "Track C")
        track_d = playable("non403-b", "Track D")
        session2 = music._session(guild2.id)
        session2.put(MusicEntry(track_c, ctx2))
        session2.put(MusicEntry(track_d, ctx2))

        orig_play2 = player2.play
        c_attempts = 0

        async def play_case2(track, **kwargs):
            nonlocal c_attempts
            await orig_play2(track, **kwargs)

            async def emit():
                nonlocal c_attempts
                await asyncio.sleep(0)
                if track is track_c:
                    c_attempts += 1
                    player2._current = None
                    player2._playing = False
                    if c_attempts == 1:
                        await music.on_wavelink_track_exception(
                            wavelink.TrackExceptionEventPayload(
                                player=player2, track=track_c, exception=HTTP_403_EXCEPTION
                            )
                        )
                        return
                    await music.on_wavelink_track_exception(
                        wavelink.TrackExceptionEventPayload(
                            player=player2, track=track_c, exception=NON_403_EXCEPTION
                        )
                    )
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player2, track=track_c, reason="loadFailed"
                        )
                    )
                else:
                    player2._current = None
                    player2._playing = False
                    clock.now += 60.0
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player2, track=track_d, reason="finished"
                        )
                    )

            asyncio.create_task(emit())

        player2.play = play_case2
        with caplog.at_level(logging.WARNING, logger=music_module.__name__):
            await asyncio.wait_for(music._run_guild_player(session2), timeout=1.0)
        assert player2.played == [track_c, track_c, track_d]
        assert player2.stopped == 0
        _assert_no_track_end_timeout(caplog)

    asyncio.run(scenario())


def test_sequence_4_finished_end_before_403_exception_retries(caplog):
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        _use_real_sleep(music)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        track_a = playable("seq4-a", "Sequence 4 Track", length=3 * 3600 * 1000)
        session = music._session(guild.id)
        session.put(MusicEntry(track_a, ctx))

        orig_play = player.play
        attempts = 0

        async def scripted_play(track, **kwargs):
            nonlocal attempts
            await orig_play(track, **kwargs)

            async def emit():
                nonlocal attempts
                await asyncio.sleep(0)
                attempts += 1
                if attempts == 1:
                    await music.on_wavelink_track_start(
                        wavelink.TrackStartEventPayload(player=player, track=track)
                    )
                    clock.now += 2.6
                    player._current = None
                    player._playing = False
                    # TrackEnd("finished") handled first, then 403 TrackException before decision.
                    t_end = asyncio.create_task(
                        music.on_wavelink_track_end(
                            wavelink.TrackEndEventPayload(
                                player=player, track=track, reason="finished"
                            )
                        )
                    )
                    t_exc = asyncio.create_task(
                        music.on_wavelink_track_exception(
                            wavelink.TrackExceptionEventPayload(
                                player=player, track=track, exception=HTTP_403_EXCEPTION
                            )
                        )
                    )
                    await asyncio.gather(t_end, t_exc)
                else:
                    clock.now += 60.0
                    player._current = None
                    player._playing = False
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player, track=track, reason="finished"
                        )
                    )

            asyncio.create_task(emit())

        player.play = scripted_play

        with caplog.at_level(logging.INFO, logger=music_module.__name__):
            await asyncio.wait_for(music._run_guild_player(session), timeout=1.5)

        assert player.played == [track_a, track_a]
        assert player.stopped == 0
        assert len(ctx.channel.sent) == 1
        _assert_no_track_end_timeout(caplog)
        assert any(
            "end_reason=finished" in rec.message
            and "had_http_403=True" in rec.message
            and "retry=True" in rec.message
            for rec in caplog.records
            if rec.levelno == logging.INFO
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("end_reason", ["loadFailed", "finished"])
def test_sequences_6a_and_6b_end_then_delayed_403_exception_retries(caplog, end_reason):
    """Covers both brief-wait wake-up and post-decision late-403 during card invalidation."""

    async def scenario():
        # Subcase 1: 403 arrives shortly after TrackEnd while the loop is waiting briefly
        # before the decision (wakes early without sleeping the full wait).
        clock = _Clock(1000.0)
        music = _music(clock)
        _use_real_sleep(music)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        track_a = playable(f"seq6-{end_reason}-a", "Delayed 403 Track", length=3 * 3600 * 1000)
        session = music._session(guild.id)
        session.put(MusicEntry(track_a, ctx))

        orig_play = player.play
        attempts = 0

        async def scripted_play(track, **kwargs):
            nonlocal attempts
            await orig_play(track, **kwargs)

            async def emit():
                nonlocal attempts
                await asyncio.sleep(0)
                attempts += 1
                if attempts == 1:
                    await music.on_wavelink_track_start(
                        wavelink.TrackStartEventPayload(player=player, track=track)
                    )
                    clock.now += 2.6
                    player._current = None
                    player._playing = False
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player, track=track, reason=end_reason
                        )
                    )
                    # Let the player loop wake from _wait_for_track_end and enter the brief wait.
                    for _ in range(15):
                        await asyncio.sleep(0)
                    await music.on_wavelink_track_exception(
                        wavelink.TrackExceptionEventPayload(
                            player=player, track=track, exception=HTTP_403_EXCEPTION
                        )
                    )
                else:
                    clock.now += 60.0
                    player._current = None
                    player._playing = False
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player, track=track, reason="finished"
                        )
                    )

            asyncio.create_task(emit())

        player.play = scripted_play

        with caplog.at_level(logging.INFO, logger=music_module.__name__):
            await asyncio.wait_for(music._run_guild_player(session), timeout=1.5)

        assert player.played == [track_a, track_a]
        assert player.stopped == 0
        assert len(ctx.channel.sent) == 1
        _assert_no_track_end_timeout(caplog)
        assert any(
            f"end_reason={end_reason}" in rec.message
            and "had_http_403=True" in rec.message
            and "retry=True" in rec.message
            for rec in caplog.records
            if rec.levelno == logging.INFO
        )

        # Subcase 2: 403 arrives AFTER the brief wait already expired and the decision ran
        # (while invalidate_current_np is in flight).
        clock2 = _Clock(1000.0)
        music2 = _music(clock2)
        _use_real_sleep(music2)
        guild2, vc_chan2, player2 = _setup_voice(guild_id=43)
        ctx2 = _FakeCtx(guild2, voice_channel=vc_chan2)

        track_b = playable(f"seq6-late-{end_reason}", "Post-Decision 403 Track", length=3 * 3600 * 1000)
        session2 = music2._session(guild2.id)
        session2.put(MusicEntry(track_b, ctx2))

        in_invalidate = asyncio.Event()
        release_invalidate = asyncio.Event()
        invalidate_calls = 0

        async def slow_invalidate(gid, entry=None):
            nonlocal invalidate_calls
            invalidate_calls += 1
            if invalidate_calls == 2:
                # 1st call is inside present_now_playing; 2nd call is after decision chose not to retry.
                in_invalidate.set()
                await release_invalidate.wait()

        music2.invalidate_current_np = slow_invalidate

        orig_play2 = player2.play
        attempts2 = 0

        async def scripted_play2(track, **kwargs):
            nonlocal attempts2
            await orig_play2(track, **kwargs)

            async def emit():
                nonlocal attempts2
                await asyncio.sleep(0)
                attempts2 += 1
                if attempts2 == 1:
                    await music2.on_wavelink_track_start(
                        wavelink.TrackStartEventPayload(player=player2, track=track)
                    )
                    clock2.now += 2.6
                    player2._current = None
                    player2._playing = False
                    await music2.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player2, track=track, reason=end_reason
                        )
                    )
                    # Wait until the brief wait expires, decision runs, and card edit starts.
                    await in_invalidate.wait()
                    assert session2.current_entry is None
                    await music2.on_wavelink_track_exception(
                        wavelink.TrackExceptionEventPayload(
                            player=player2, track=track, exception=HTTP_403_EXCEPTION
                        )
                    )
                    release_invalidate.set()
                else:
                    clock2.now += 60.0
                    player2._current = None
                    player2._playing = False
                    await music2.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player2, track=track, reason="finished"
                        )
                    )

            asyncio.create_task(emit())

        player2.play = scripted_play2

        with caplog.at_level(logging.INFO, logger=music_module.__name__):
            await asyncio.wait_for(music2._run_guild_player(session2), timeout=2.0)

        assert player2.played == [track_b, track_b]
        assert player2.stopped == 0
        assert len(ctx2.channel.sent) == 1
        _assert_no_track_end_timeout(caplog)
        assert any(
            "after late HTTP 403 (retry 1/2)" in rec.message
            for rec in caplog.records
            if rec.levelno == logging.INFO
        )

    asyncio.run(scenario())


def test_late_403_after_player_task_finished_retries_once_without_double_play(caplog, monkeypatch):
    monkeypatch.setattr(music_module, "TRACK_HTTP_403_EXCEPTION_WAIT_SECONDS", 0.05)

    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        _use_real_sleep(music)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        track_a = playable("late-empty-a", "Empty Queue 403 Track", length=3 * 3600 * 1000)
        unrelated = playable("unrelated-old", "Unrelated Old Track", length=180_000)
        session = music._session(guild.id)
        session.put(MusicEntry(track_a, ctx))

        orig_play = player.play
        attempts = 0
        retry_finished = asyncio.Event()

        async def scripted_play(track, **kwargs):
            nonlocal attempts
            await orig_play(track, **kwargs)

            async def emit():
                nonlocal attempts
                await asyncio.sleep(0)
                attempts += 1
                if attempts == 1:
                    await music.on_wavelink_track_start(
                        wavelink.TrackStartEventPayload(player=player, track=track)
                    )
                    clock.now += 2.6
                    player._current = None
                    player._playing = False
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player, track=track, reason="loadFailed"
                        )
                    )
                else:
                    clock.now += 60.0
                    player._current = None
                    player._playing = False
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player, track=track, reason="finished"
                        )
                    )
                    retry_finished.set()

            asyncio.create_task(emit())

        player.play = scripted_play

        with caplog.at_level(logging.INFO, logger=music_module.__name__):
            async with session.lock:
                music._ensure_player_task(session)
            assert session.task is not None
            await asyncio.wait_for(session.task, timeout=1.5)

            # Player task has completely finished with an empty queue.
            assert session.task is None
            assert session.running is False
            assert session.current_entry is None
            assert player.played == [track_a]

            # A 403 for an unrelated old track must NOT trigger a replay or clear the candidate.
            await music.on_wavelink_track_exception(
                wavelink.TrackExceptionEventPayload(
                    player=player, track=unrelated, exception=HTTP_403_EXCEPTION
                )
            )
            assert session.task is None
            assert player.played == [track_a]

            # Now two matching late 403 exceptions arrive back-to-back -> must retry ONCE, never double-play.
            await asyncio.gather(
                music.on_wavelink_track_exception(
                    wavelink.TrackExceptionEventPayload(
                        player=player, track=track_a, exception=HTTP_403_EXCEPTION
                    )
                ),
                music.on_wavelink_track_exception(
                    wavelink.TrackExceptionEventPayload(
                        player=player, track=track_a, exception=HTTP_403_EXCEPTION
                    )
                ),
            )
            await asyncio.wait_for(retry_finished.wait(), timeout=1.5)
            if session.task is not None:
                await asyncio.wait_for(session.task, timeout=1.5)

        assert player.played == [track_a, track_a]
        assert player.stopped == 0
        assert len(ctx.channel.sent) == 1
        _assert_no_track_end_timeout(caplog)
        assert any(
            "Ignoring late track exception for old track in guild 42" in rec.message
            and "Unrelated Old Track" in rec.message
            and "unrelated-old" in rec.message
            for rec in caplog.records
            if rec.levelno == logging.INFO
        )
        assert any(
            "Retrying 'Empty Queue 403 Track' after late HTTP 403 (retry 1/2) in guild 42" in rec.message
            for rec in caplog.records
            if rec.levelno == logging.INFO
        )

    asyncio.run(scenario())


def test_late_403_after_queue_advanced_to_different_track_does_not_replay_old_track(caplog, monkeypatch):
    monkeypatch.setattr(music_module, "TRACK_HTTP_403_EXCEPTION_WAIT_SECONDS", 0.05)

    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        _use_real_sleep(music)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        track_a = playable("adv-a", "Old Track A", length=180_000)
        track_b = playable("adv-b", "New Track B", length=180_000)
        entry_b = MusicEntry(track_b, ctx)
        session = music._session(guild.id)
        session.put(MusicEntry(track_a, ctx))
        session.put(entry_b)

        b_playing = asyncio.Event()
        allow_b_finish = asyncio.Event()
        orig_play = player.play

        async def scripted_play(track, **kwargs):
            await orig_play(track, **kwargs)
            if track is track_a:
                async def fail_a():
                    await asyncio.sleep(0)
                    await music.on_wavelink_track_start(
                        wavelink.TrackStartEventPayload(player=player, track=track_a)
                    )
                    clock.now += 2.0
                    player._current = None
                    player._playing = False
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player, track=track_a, reason="loadFailed"
                        )
                    )

                asyncio.create_task(fail_a())
            else:
                async def play_b():
                    await asyncio.sleep(0)
                    await music.on_wavelink_track_start(
                        wavelink.TrackStartEventPayload(player=player, track=track_b)
                    )
                    b_playing.set()
                    await allow_b_finish.wait()
                    clock.now += 60.0
                    player._current = None
                    player._playing = False
                    await music.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player, track=track_b, reason="finished"
                        )
                    )

                asyncio.create_task(play_b())

        player.play = scripted_play

        with caplog.at_level(logging.INFO, logger=music_module.__name__):
            runner = asyncio.create_task(music._run_guild_player(session))
            await asyncio.wait_for(b_playing.wait(), timeout=1.5)
            assert session.current_entry is entry_b
            assert session.late_403_candidate is None

            # Late 403 for old Track A arrives while Track B is playing -> must be ignored at INFO.
            await music.on_wavelink_track_exception(
                wavelink.TrackExceptionEventPayload(
                    player=player, track=track_a, exception=HTTP_403_EXCEPTION
                )
            )
            for _ in range(5):
                await asyncio.sleep(0)
            assert session.current_entry is entry_b
            assert not session.next_song.is_set()
            assert player.played == [track_a, track_b]

            allow_b_finish.set()
            await asyncio.wait_for(runner, timeout=1.5)

        assert player.played == [track_a, track_b]
        assert player.stopped == 0
        _assert_no_track_end_timeout(caplog)
        assert any(
            "Ignoring late track exception for old track in guild 42" in rec.message
            and "Old Track A" in rec.message
            and "adv-a" in rec.message
            and "New Track B" in rec.message
            and "adv-b" in rec.message
            for rec in caplog.records
            if rec.levelno == logging.INFO
        )

    asyncio.run(scenario())


def test_normal_full_length_finish_is_not_delayed_and_not_retried(caplog):
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        _use_real_sleep(music)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        track_a = playable("full-a", "Normal Full Track", length=180_000)
        session = music._session(guild.id)
        session.put(MusicEntry(track_a, ctx))

        orig_play = player.play

        async def scripted_play(track, **kwargs):
            await orig_play(track, **kwargs)

            async def emit():
                await asyncio.sleep(0)
                await music.on_wavelink_track_start(
                    wavelink.TrackStartEventPayload(player=player, track=track)
                )
                clock.now += 180.0
                player._current = None
                player._playing = False
                await music.on_wavelink_track_end(
                    wavelink.TrackEndEventPayload(
                        player=player, track=track, reason="finished"
                    )
                )

            asyncio.create_task(emit())

        player.play = scripted_play

        with caplog.at_level(logging.INFO, logger=music_module.__name__):
            await asyncio.wait_for(music._run_guild_player(session), timeout=1.0)

        assert player.played == [track_a]
        assert player.stopped == 0
        # No brief 403 wait was scheduled for a normal full-length finish.
        assert TRACK_HTTP_403_EXCEPTION_WAIT_SECONDS not in music._slept
        assert all(s >= TRACK_END_GRACE_SECONDS for s in music._slept)
        _assert_no_track_end_timeout(caplog)
        assert any(
            "end_reason=finished" in rec.message
            and "had_http_403=False" in rec.message
            and "retry=False" in rec.message
            for rec in caplog.records
            if rec.levelno == logging.INFO
        )

    asyncio.run(scenario())


def test_late_403_path_respects_all_guards_and_retry_cap(caplog, monkeypatch):
    monkeypatch.setattr(music_module, "TRACK_HTTP_403_EXCEPTION_WAIT_SECONDS", 0.02)

    async def _run_until_idle(music, guild_id: int, track):
        guild, vc_chan, player = _setup_voice(guild_id=guild_id)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)
        session = music._session(guild.id)
        session.put(MusicEntry(track, ctx))
        orig_play = player.play

        async def fail_once(t, **kwargs):
            await orig_play(t, **kwargs)

            async def emit():
                await asyncio.sleep(0)
                await music.on_wavelink_track_start(
                    wavelink.TrackStartEventPayload(player=player, track=t)
                )
                music._clock.now += 2.0
                player._current = None
                player._playing = False
                await music.on_wavelink_track_end(
                    wavelink.TrackEndEventPayload(player=player, track=t, reason="loadFailed")
                )

            asyncio.create_task(emit())

        player.play = fail_once
        async with session.lock:
            music._ensure_player_task(session)
        await asyncio.wait_for(session.task, timeout=1.0)
        assert session.task is None
        assert player.played == [track]
        return guild, ctx, player, session

    async def scenario():
        # 1. User skip after idle -> late 403 must NOT replay.
        music1 = _music(_Clock(1000.0))
        _use_real_sleep(music1)
        t1 = playable("guard-skip", "Guard Skip")
        guild1, _ctx1, player1, session1 = await _run_until_idle(music1, 51, t1)
        await music1._skip_playing(guild1)
        await music1.on_wavelink_track_exception(
            wavelink.TrackExceptionEventPayload(player=player1, track=t1, exception=HTTP_403_EXCEPTION)
        )
        await asyncio.sleep(0.02)
        assert session1.task is None
        assert player1.played == [t1]

        # 2. User stop after idle -> late 403 must NOT replay.
        music2 = _music(_Clock(1000.0))
        _use_real_sleep(music2)
        t2 = playable("guard-stop", "Guard Stop")
        guild2, _ctx2, player2, session2 = await _run_until_idle(music2, 52, t2)
        await music2._stop_session(guild2)
        await music2.on_wavelink_track_exception(
            wavelink.TrackExceptionEventPayload(player=player2, track=t2, exception=HTTP_403_EXCEPTION)
        )
        await asyncio.sleep(0.02)
        assert session2.task is None
        assert player2.played == [t2]

        # 3. Paused player -> late 403 must NOT replay.
        music3 = _music(_Clock(1000.0))
        _use_real_sleep(music3)
        t3 = playable("guard-pause", "Guard Pause")
        _guild3, _ctx3, player3, session3 = await _run_until_idle(music3, 53, t3)
        await player3.pause(True)
        await music3.on_wavelink_track_exception(
            wavelink.TrackExceptionEventPayload(player=player3, track=t3, exception=HTTP_403_EXCEPTION)
        )
        await asyncio.sleep(0.02)
        assert session3.task is None
        assert player3.played == [t3]

        # 4. Radio active -> late 403 must NOT replay.
        music4 = _music(_Clock(1000.0))
        _use_real_sleep(music4)
        t4 = playable("guard-radio", "Guard Radio")
        _guild4, ctx4, player4, session4 = await _run_until_idle(music4, 54, t4)
        session4.radio = RadioState(DEFAULT_RADIO_STATIONS[0], ctx4, idle_seconds=120.0)
        await music4.on_wavelink_track_exception(
            wavelink.TrackExceptionEventPayload(player=player4, track=t4, exception=HTTP_403_EXCEPTION)
        )
        await asyncio.sleep(0.02)
        assert session4.task is None
        assert player4.played == [t4]

        # 5. Node lost -> late 403 must NOT replay.
        music5 = _music(_Clock(1000.0))
        _use_real_sleep(music5)
        t5 = playable("guard-node", "Guard Node")
        _guild5, _ctx5, player5, session5 = await _run_until_idle(music5, 55, t5)
        session5.node_disconnected = True
        await music5.on_wavelink_track_exception(
            wavelink.TrackExceptionEventPayload(player=player5, track=t5, exception=HTTP_403_EXCEPTION)
        )
        await asyncio.sleep(0.02)
        assert session5.task is None
        assert player5.played == [t5]

        # 6. Retry cap of 2 still enforced across late-403 retries.
        music6 = _music(_Clock(1000.0))
        _use_real_sleep(music6)
        t6 = playable("guard-cap", "Guard Cap")
        _guild6, _ctx6, player6, session6 = await _run_until_idle(music6, 56, t6)

        with caplog.at_level(logging.INFO, logger=music_module.__name__):
            # Late 403 #1 -> retry 1/2 (also fails with loadFailed, then finishes idle).
            await music6.on_wavelink_track_exception(
                wavelink.TrackExceptionEventPayload(player=player6, track=t6, exception=HTTP_403_EXCEPTION)
            )
            assert session6.task is not None
            await asyncio.wait_for(session6.task, timeout=1.0)
            assert player6.played == [t6, t6]

            # Late 403 #2 -> retry 2/2 (also fails with loadFailed, then finishes idle).
            await music6.on_wavelink_track_exception(
                wavelink.TrackExceptionEventPayload(player=player6, track=t6, exception=HTTP_403_EXCEPTION)
            )
            assert session6.task is not None
            await asyncio.wait_for(session6.task, timeout=1.0)
            assert player6.played == [t6, t6, t6]

            # Late 403 #3 -> cap of 2 already reached, must NOT retry a 3rd time!
            await music6.on_wavelink_track_exception(
                wavelink.TrackExceptionEventPayload(player=player6, track=t6, exception=HTTP_403_EXCEPTION)
            )
            await asyncio.sleep(0.02)
            assert session6.task is None
            assert player6.played == [t6, t6, t6]

        _assert_no_track_end_timeout(caplog)

    asyncio.run(scenario())


def test_late_403_after_normal_full_length_finish_does_not_replay(caplog):
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        _use_real_sleep(music)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        track_a = playable("full-idle-a", "Normal Full Track", length=180_000)
        session = music._session(guild.id)
        session.put(MusicEntry(track_a, ctx))

        orig_play = player.play

        async def scripted_play(track, **kwargs):
            await orig_play(track, **kwargs)

            async def emit():
                await asyncio.sleep(0)
                await music.on_wavelink_track_start(
                    wavelink.TrackStartEventPayload(player=player, track=track)
                )
                clock.now += 180.0
                player._current = None
                player._playing = False
                await music.on_wavelink_track_end(
                    wavelink.TrackEndEventPayload(
                        player=player, track=track, reason="finished"
                    )
                )

            asyncio.create_task(emit())

        player.play = scripted_play

        with caplog.at_level(logging.INFO, logger=music_module.__name__):
            async with session.lock:
                music._ensure_player_task(session)
            assert session.task is not None
            await asyncio.wait_for(session.task, timeout=1.0)

            assert session.task is None
            assert session.running is False
            assert session.current_entry is None
            assert session.late_403_candidate is None
            assert player.played == [track_a]

            await music.on_wavelink_track_exception(
                wavelink.TrackExceptionEventPayload(
                    player=player, track=track_a, exception=HTTP_403_EXCEPTION
                )
            )
            await asyncio.sleep(0.02)

        assert session.task is None
        assert session.running is False
        assert session.pending_late_403_retry is None
        assert player.played == [track_a]
        assert player.stopped == 0
        _assert_no_track_end_timeout(caplog)
        assert any(
            "Ignoring late track exception for old track in guild 42" in rec.message
            and "Normal Full Track" in rec.message
            and "full-idle-a" in rec.message
            for rec in caplog.records
            if rec.levelno == logging.INFO
        )

    asyncio.run(scenario())


def test_late_403_after_track_end_timeout_reason_none_does_not_replay(caplog):
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        track_a = playable("timeout-none-a", "Timed Out Track", length=30_000)
        session = music._session(guild.id)
        session.put(MusicEntry(track_a, ctx))

        orig_play = player.play

        async def scripted_play(track, **kwargs):
            await orig_play(track, **kwargs)
            await music.on_wavelink_track_start(
                wavelink.TrackStartEventPayload(player=player, track=track)
            )

        player.play = scripted_play

        with caplog.at_level(logging.INFO, logger=music_module.__name__):
            async with session.lock:
                music._ensure_player_task(session)
            assert session.task is not None
            await asyncio.wait_for(session.task, timeout=1.0)

            assert session.task is None
            assert session.running is False
            assert session.current_entry is None
            assert session.last_end_reason is None
            assert session.late_403_candidate is None
            assert player.played == [track_a]

            await music.on_wavelink_track_exception(
                wavelink.TrackExceptionEventPayload(
                    player=player, track=track_a, exception=HTTP_403_EXCEPTION
                )
            )
            await asyncio.sleep(0.02)

        assert session.task is None
        assert session.running is False
        assert session.pending_late_403_retry is None
        assert player.played == [track_a]
        assert any(
            "No track-end event" in rec.message for rec in caplog.records
        )

    asyncio.run(scenario())


def test_late_403_candidate_expires_after_ttl(caplog, monkeypatch):
    monkeypatch.setattr(music_module, "TRACK_HTTP_403_EXCEPTION_WAIT_SECONDS", 0.02)

    async def scenario():
        # 1. Past TTL -> candidate expires and late 403 does not replay.
        clock1 = _Clock(1000.0)
        music1 = _music(clock1)
        _use_real_sleep(music1)
        guild1, vc_chan1, player1 = _setup_voice(guild_id=61)
        ctx1 = _FakeCtx(guild1, voice_channel=vc_chan1)
        track1 = playable("ttl-expired", "Expired Candidate", length=180_000)
        session1 = music1._session(guild1.id)
        session1.put(MusicEntry(track1, ctx1))

        orig_play1 = player1.play

        async def fail_early1(track, **kwargs):
            await orig_play1(track, **kwargs)

            async def emit():
                await asyncio.sleep(0)
                await music1.on_wavelink_track_start(
                    wavelink.TrackStartEventPayload(player=player1, track=track)
                )
                clock1.now += 2.0
                player1._current = None
                player1._playing = False
                await music1.on_wavelink_track_end(
                    wavelink.TrackEndEventPayload(
                        player=player1, track=track, reason="loadFailed"
                    )
                )

            asyncio.create_task(emit())

        player1.play = fail_early1

        with caplog.at_level(logging.INFO, logger=music_module.__name__):
            async with session1.lock:
                music1._ensure_player_task(session1)
            assert session1.task is not None
            await asyncio.wait_for(session1.task, timeout=1.0)
            assert session1.late_403_candidate is not None

            clock1.now += TRACK_HTTP_403_LATE_CANDIDATE_TTL_SECONDS
            await music1.on_wavelink_track_exception(
                wavelink.TrackExceptionEventPayload(
                    player=player1, track=track1, exception=HTTP_403_EXCEPTION
                )
            )
            await asyncio.sleep(0.02)

        assert session1.task is None
        assert session1.running is False
        assert session1.late_403_candidate is None
        assert player1.played == [track1]
        _assert_no_track_end_timeout(caplog)

        # 2. Within TTL -> late 403 still retries.
        clock2 = _Clock(2000.0)
        music2 = _music(clock2)
        _use_real_sleep(music2)
        guild2, vc_chan2, player2 = _setup_voice(guild_id=62)
        ctx2 = _FakeCtx(guild2, voice_channel=vc_chan2)
        track2 = playable("ttl-valid", "Valid Candidate", length=180_000)
        session2 = music2._session(guild2.id)
        session2.put(MusicEntry(track2, ctx2))

        orig_play2 = player2.play
        attempts2 = 0

        async def fail_then_ok(track, **kwargs):
            nonlocal attempts2
            await orig_play2(track, **kwargs)

            async def emit():
                nonlocal attempts2
                await asyncio.sleep(0)
                attempts2 += 1
                await music2.on_wavelink_track_start(
                    wavelink.TrackStartEventPayload(player=player2, track=track)
                )
                player2._current = None
                player2._playing = False
                if attempts2 == 1:
                    clock2.now += 2.0
                    await music2.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player2, track=track, reason="finished"
                        )
                    )
                else:
                    clock2.now += 180.0
                    await music2.on_wavelink_track_end(
                        wavelink.TrackEndEventPayload(
                            player=player2, track=track, reason="finished"
                        )
                    )

            asyncio.create_task(emit())

        player2.play = fail_then_ok

        async with session2.lock:
            music2._ensure_player_task(session2)
        assert session2.task is not None
        await asyncio.wait_for(session2.task, timeout=1.0)
        assert session2.late_403_candidate is not None

        clock2.now += TRACK_HTTP_403_LATE_CANDIDATE_TTL_SECONDS - 0.1
        await music2.on_wavelink_track_exception(
            wavelink.TrackExceptionEventPayload(
                player=player2, track=track2, exception=HTTP_403_EXCEPTION
            )
        )
        assert session2.task is not None
        await asyncio.wait_for(session2.task, timeout=1.0)
        assert player2.played == [track2, track2]

    asyncio.run(scenario())
